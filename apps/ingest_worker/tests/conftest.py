"""Every scenario runs twice: in memory (unit) and on real Postgres + Qdrant (integration)."""

import asyncio
import io
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from botocore.exceptions import ClientError
from psycopg import sql
from qdrant_client import AsyncQdrantClient
from rbac_domain import Chunk, DocumentSource, IngestState, Tier
from rbac_index import DEFAULT_DSN, DEFAULT_QDRANT, Served
from rbac_ingest import (
    DocumentRow,
    Embedding,
    FakeEmbedder,
    Indexer,
    PostgresRegistry,
    QdrantStore,
    Registry,
    SqsIngestQueue,
)

QUEUE_URL = "https://sqs.test/000000000000/ingest"
DEAD_URL = "https://sqs.test/000000000000/ingest-dead"
BUCKET = "claims"


def client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "secret detail"}}, operation)


class FakeSqs:
    """The parts of SQS the adapter relies on: visibility timeouts, receive counts, receipts.

    It uses its own visibility_s, since SQS's whole seconds would make the tests slow, and
    records what was asked for.
    """

    def __init__(self, visibility_s: float) -> None:
        self.visibility_s = visibility_s
        self.queues: dict[str, list[dict[str, Any]]] = {QUEUE_URL: [], DEAD_URL: []}
        self.requested: list[int] = []

    def send_message(self, *, QueueUrl: str, MessageBody: str, **extra: Any) -> dict[str, str]:
        entry = {"body": MessageBody, "hidden_until": 0.0, "receives": 0, "receipt": "", **extra}
        self.queues[QueueUrl].append(entry)
        return {"MessageId": str(len(self.queues[QueueUrl]))}

    def receive_message(
        self,
        *,
        QueueUrl: str,
        VisibilityTimeout: int,
        **_: Any,
    ) -> dict[str, Any]:
        self.requested.append(VisibilityTimeout)
        now = time.monotonic()
        for entry in self.queues[QueueUrl]:
            if entry["hidden_until"] <= now:
                entry["receives"] += 1
                entry["receipt"] = uuid.uuid4().hex
                entry["hidden_until"] = now + self.visibility_s
                return {
                    "Messages": [
                        {
                            "Body": entry["body"],
                            "ReceiptHandle": entry["receipt"],
                            "Attributes": {"ApproximateReceiveCount": str(entry["receives"])},
                        }
                    ]
                }
        time.sleep(0.01)
        return {}

    def change_message_visibility(
        self,
        *,
        QueueUrl: str,
        ReceiptHandle: str,
        VisibilityTimeout: int,
    ) -> None:
        self.requested.append(VisibilityTimeout)
        for entry in self.queues[QueueUrl]:
            if entry["receipt"] == ReceiptHandle:
                entry["hidden_until"] = time.monotonic() + self.visibility_s
                return
        raise client_error("ReceiptHandleIsInvalid", "ChangeMessageVisibility")

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        # A stale receipt deletes nothing and is not an error, as on a standard queue.
        queue = self.queues[QueueUrl]
        queue[:] = [e for e in queue if e["receipt"] != ReceiptHandle]

    def get_queue_attributes(self, **_: Any) -> dict[str, Any]:
        return {"Attributes": {}}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[(Bucket, Key)] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise client_error("NoSuchKey", "GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


class MemoryLedger:
    def __init__(self) -> None:
        self.seq = 0
        self.newest: dict[tuple[str, str], tuple[int, int]] = {}

    async def setup(self) -> None:
        pass

    async def register(self, tenant_id: str, doc_id: str, revision: int) -> int:
        self.seq += 1
        held = self.newest.get((tenant_id, doc_id))
        if held is None or revision >= held[1]:
            self.newest[(tenant_id, doc_id)] = (self.seq, revision)
        return self.seq

    async def latest(self, tenant_id: str, doc_id: str) -> tuple[int, int] | None:
        return self.newest.get((tenant_id, doc_id))


class SqsWorld:
    def __init__(self, visibility_s: float) -> None:
        self.sqs, self.s3, self.ledger = FakeSqs(visibility_s), FakeS3(), MemoryLedger()
        self.queue = SqsIngestQueue(
            self.sqs,
            self.s3,
            self.ledger,
            queue_url=QUEUE_URL,
            dead_letter_url=DEAD_URL,
            bucket=BUCKET,
            visibility_s=visibility_s,
            wait_s=0,
        )

    @property
    def messages(self) -> list[dict[str, Any]]:
        return self.sqs.queues[QUEUE_URL]

    @property
    def dead(self) -> list[dict[str, str]]:
        return [
            {name: a["StringValue"] for name, a in e["MessageAttributes"].items()}
            | {"body": e["body"]}
            for e in self.sqs.queues[DEAD_URL]
        ]


@pytest.fixture
def sqs_world() -> Callable[[float], SqsWorld]:
    return SqsWorld


class Crash(BaseException):
    """A process death: not an Exception, so nothing records it."""


class Faults:
    """Named points around every write. `arm` makes one of them fail once."""

    def __init__(self) -> None:
        self.at: str | None = None
        self.error: type[BaseException] = Crash
        self.log: list[str] = []

    def arm(self, at: str, error: type[BaseException] = Crash) -> None:
        self.at, self.error = at, error

    def hit(self, point: str) -> None:
        if point == self.at:
            self.at = None
            raise self.error(point)


class Spy:
    """Wraps an object's async methods with fault points and a call log."""

    def __init__(self, inner: Any, name: str, faults: Faults, writes: set[str]) -> None:
        self._inner, self._name, self._faults, self._writes = inner, name, faults, writes

    def __getattr__(self, attribute: str) -> Any:
        target = getattr(self._inner, attribute)
        if attribute not in self._writes:
            return target

        async def call(*args: Any, **kwargs: Any) -> Any:
            point = f"{self._name}.{attribute}"
            self._faults.hit(f"before:{point}")
            result = await target(*args, **kwargs)
            self._faults.log.append(point)
            self._faults.hit(f"after:{point}")
            return result

        return call


class SpyRegistry(Spy):
    @asynccontextmanager
    async def document(self, tenant_id: str, doc_id: str) -> AsyncIterator[Any]:
        async with self._inner.document(tenant_id, doc_id) as session:
            writes = {"begin", "commit", "restore", "fail", "tombstone", "synced"}
            yield Spy(session, "registry", self._faults, writes)


class MemoryRegistry:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], DocumentRow] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def setup(self) -> None:
        pass

    async def reset_index(self) -> None:
        for key, row in self.rows.items():
            live = row.state in (IngestState.INDEXED, IngestState.SUPERSEDED)
            state = IngestState.PENDING_INGEST if live else row.state
            self.rows[key] = replace(row, served_key=None, meta_hash=None, state=state)

    async def get(self, tenant_id: str, doc_id: str) -> DocumentRow | None:
        return self.rows.get((tenant_id, doc_id))

    async def keys(self) -> list[tuple[str, str]]:
        return sorted(self.rows)

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        rows = (self.rows.get((tenant_id, doc_id)) for doc_id in doc_ids)
        return {r.doc_id: Served(r.served_key, r.superseded) for r in rows if r and r.served_key}

    @asynccontextmanager
    async def document(self, tenant_id: str, doc_id: str) -> AsyncIterator["MemorySession"]:
        async with self.lock(f"doc|{tenant_id}|{doc_id}"):
            yield MemorySession(self, (tenant_id, doc_id))


class MemorySession:
    def __init__(self, registry: MemoryRegistry, key: tuple[str, str]) -> None:
        self.registry, self.key = registry, key

    async def get(self) -> DocumentRow | None:
        return self.registry.rows.get(self.key)

    @asynccontextmanager
    async def tenant_lock(self) -> AsyncIterator[None]:
        async with self.registry.lock(f"tenant|{self.key[0]}"):
            yield

    def _rows(self) -> list[DocumentRow]:
        return [r for r in self.registry.rows.values() if r.tenant_id == self.key[0]]

    async def is_superseded(self, doc_id: str) -> bool:
        seen: set[str] = set()
        queue = [doc_id]
        while queue:
            target = queue.pop()
            for row in self._rows():
                if row.supersedes_doc_id == target and row.doc_id not in seen:
                    if not row.deleted:
                        return True
                    seen.add(row.doc_id)
                    queue.append(row.doc_id)
        return False

    async def chain(self, roots: Iterable[str]) -> set[str]:
        edges = {r.doc_id: r.supersedes_doc_id for r in self._rows()}
        found: set[str] = set()
        queue = list(roots)
        while queue:
            doc_id = queue.pop()
            if doc_id not in found:
                found.add(doc_id)
                target = edges.get(doc_id)
                if target:
                    queue.append(target)
        return found

    def _update(self, **changes: Any) -> DocumentRow:
        now = datetime.now(UTC)
        empty = DocumentRow(
            *self.key, None, False, None, None, 0, 0, None, [], None, now, now, None
        )
        row = self.registry.rows.get(self.key, empty)
        row = replace(row, updated_at=now, **changes)
        self.registry.rows[self.key] = row
        return row

    async def _revision(self, revision: int) -> int:
        row = await self.get()
        return max(revision, row.revision if row else 0)

    async def _unfinished_revision(self, revision: int) -> int:
        row = await self.get()
        return row.revision if row and row.deleted else await self._revision(revision)

    async def begin(self, revision: int) -> None:
        self._update(
            state=IngestState.PENDING_INGEST,
            meta_hash=None,
            error=None,
            revision=await self._unfinished_revision(revision),
        )
        await self.refresh([self.key[1]])

    async def commit(
        self,
        *,
        served_key: str,
        meta_hash: str,
        chunk_count: int,
        revision: int,
        supersedes: str | None,
        affected: Iterable[str],
    ) -> None:
        row = self._update(
            state=IngestState.INDEXED,
            deleted=False,
            served_key=served_key,
            meta_hash=meta_hash,
            chunk_count=chunk_count,
            revision=await self._revision(revision),
            supersedes_doc_id=supersedes,
            error=None,
        )
        self._update(pending_status=sorted({*row.pending_status, *affected}))
        await self.refresh({self.key[1], *await self.chain(affected)})

    async def tombstone(self, revision: int, affected: Iterable[str]) -> None:
        row = self._update(
            state=None,
            deleted=True,
            served_key=None,
            meta_hash=None,
            chunk_count=0,
            error=None,
            revision=await self._revision(revision),
        )
        self._update(pending_status=sorted({*row.pending_status, *affected}))
        await self.refresh({self.key[1], *await self.chain(affected)})

    async def refresh(self, doc_ids: Iterable[str]) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for doc_id in sorted(set(doc_ids)):
            flags[doc_id] = await self.is_superseded(doc_id)
            row = self.registry.rows.get((self.key[0], doc_id))
            if row is None:
                continue
            state = row.state
            if state in (IngestState.INDEXED, IngestState.SUPERSEDED):
                state = IngestState.SUPERSEDED if flags[doc_id] else IngestState.INDEXED
            self.registry.rows[(self.key[0], doc_id)] = replace(
                row, state=state, superseded=flags[doc_id]
            )
        return flags

    async def synced(self) -> None:
        self._update(pending_status=[])

    async def restore(self, revision: int) -> None:
        self._update(state=IngestState.INDEXED, error=None, revision=await self._revision(revision))
        await self.refresh([self.key[1]])

    async def fail(self, error: str, revision: int) -> None:
        self._update(
            state=IngestState.INGEST_FAILED,
            error=error,
            revision=await self._unfinished_revision(revision),
        )
        await self.refresh([self.key[1]])


class CountingEmbedder(FakeEmbedder):
    def __init__(self, faults: Faults) -> None:
        self.calls = 0
        self.texts: list[str] = []
        self.faults = faults

    def embed_documents(self, texts: Sequence[str]) -> list[Embedding]:
        self.calls += 1
        self.texts.extend(texts)
        self.faults.hit("embed")
        return super().embed_documents(texts)


class CountingParser:
    """One chunk per "## " section. Stands in for rbac_parsing so these tests isolate indexing."""

    def __init__(self, faults: Faults) -> None:
        self.calls = 0
        self.faults = faults

    def __call__(self, doc: DocumentSource, max_chars: int) -> tuple[Chunk, ...]:
        self.calls += 1
        self.faults.hit("parse")
        chunks: list[Chunk] = []
        start = 0
        for ordinal, part in enumerate(p for p in doc.content.split("\n## ") if p.strip()):
            start = doc.content.index(part, start)
            anchor = part.split("\n", 1)[0].strip("# ").lower().replace(" ", "-")
            line = doc.content.count("\n", 0, start) + 1
            name = f"{doc.tenant_id}/{doc.doc_id}/{anchor}"
            chunks.append(
                Chunk(
                    chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
                    tenant_id=doc.tenant_id,
                    doc_id=doc.doc_id,
                    section_anchor=anchor,
                    heading_path=(anchor,),
                    ordinal=ordinal,
                    text=part,
                    start_char=start,
                    end_char=start + len(part),
                    start_line=line,
                    end_line=line + part.count("\n"),
                    start_byte=len(doc.content[:start].encode()),
                    end_byte=len(doc.content[: start + len(part)].encode()),
                )
            )
        return tuple(chunks)


class World:
    def __init__(self, registry: Registry, client: AsyncQdrantClient, collection: str) -> None:
        self.faults = Faults()
        self.registry = registry
        self.client = client
        self.collection = collection
        self.embedder = CountingEmbedder(self.faults)
        self.parser = CountingParser(self.faults)
        self.store = QdrantStore(client, collection)
        self.indexer = self.make_indexer("p1")

    def make_indexer(
        self, parser_version: str, embedder: Any = None, max_chars: int = 1600
    ) -> Indexer:
        writes = {"upsert", "delete_points", "set_metadata", "set_status"}
        return Indexer(
            SpyRegistry(self.registry, "registry", self.faults, set()),
            Spy(self.store, "store", self.faults, writes),
            embedder or self.embedder,
            self.parser,
            parser_version,
            max_chars,
        )

    @staticmethod
    def doc(
        doc_id: str = "rfc-1",
        *sections: str,
        tenant: str = "alpha",
        supersedes: str | None = None,
        revision: int = 0,
    ) -> DocumentSource:
        sections = sections or ("intro", "design")
        return DocumentSource(
            tenant_id=tenant,
            doc_id=doc_id,
            title=f"Title {doc_id}",
            folder_id="architecture.rfcs",
            tier=Tier.TEAM_CONFIDENTIAL,
            content="".join(f"\n## {s}\nbody of {s} in {doc_id}\n" for s in sections),
            supersedes_doc_id=supersedes,
            revision=revision,
        )

    async def points(self, doc_id: str | None = None, tenant: str = "alpha") -> list[Any]:
        records, _ = await self.client.scroll(self.collection, limit=1000, with_vectors=True)
        return [
            r
            for r in records
            if (p := r.payload or {})["tenant_id"] == tenant and doc_id in (None, p["doc_id"])
        ]

    async def served(self, doc_id: str = "rfc-1", tenant: str = "alpha") -> list[Any]:
        """What a reader may see: the points that pass the servable() contract."""
        keys = await self.registry.servable(tenant, [doc_id])
        return [
            p
            for p in await self.points(doc_id, tenant)
            if (p.payload or {})["index_key"] == getattr(keys.get(doc_id), "index_key", None)
        ]

    async def anchors(self, doc_id: str = "rfc-1", tenant: str = "alpha") -> list[str]:
        return sorted(p.payload["section_anchor"] for p in await self.served(doc_id, tenant))

    async def statuses(self, doc_id: str) -> set[str]:
        return {(p.payload or {})["status"] for p in await self.points(doc_id)}

    async def state(self, doc_id: str = "rfc-1", tenant: str = "alpha") -> IngestState | None:
        row = await self.registry.get(tenant, doc_id)
        return None if row is None else row.state


async def drop_tables(prefix: str) -> None:
    async with await psycopg.AsyncConnection.connect(DEFAULT_DSN, autocommit=True) as conn:
        for suffix in ("documents", "migrations"):
            await conn.execute(
                sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(f"{prefix}_{suffix}"))
            )


@asynccontextmanager
async def services() -> AsyncIterator[tuple[str, AsyncQdrantClient]]:
    """A unique collection (and table prefix) on the real services, removed afterwards."""
    name = f"test_{uuid.uuid4().hex[:12]}"
    client = AsyncQdrantClient(url=DEFAULT_QDRANT, timeout=30)
    try:
        yield name, client
    finally:
        await client.delete_collection(name)
        await client.close()
        await drop_tables(name)


@pytest.fixture
async def service_names() -> AsyncIterator[tuple[str, AsyncQdrantClient]]:
    async with services() as names:
        yield names


@asynccontextmanager
async def in_memory() -> AsyncIterator[tuple[str, AsyncQdrantClient]]:
    yield "memory", AsyncQdrantClient(":memory:")


@pytest.fixture(params=["memory", pytest.param("services", marks=pytest.mark.integration)])
async def world(request: pytest.FixtureRequest) -> AsyncIterator[World]:
    real = request.param == "services"
    async with services() if real else in_memory() as (name, client):
        registry = PostgresRegistry(DEFAULT_DSN, name) if real else MemoryRegistry()
        built = World(registry, client, name)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Payload indexes have no effect")
            await built.indexer.setup()
            yield built
