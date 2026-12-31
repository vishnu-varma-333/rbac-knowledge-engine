"""Delta indexing.

Postgres and Qdrant share no transaction, so nothing is changed in place. Each version of a
document's text has an index_key and its own points, and one Postgres commit decides which
key is served (see Registry.servable):

1. Parse and embed. Nothing is written; a failure leaves the previous version served.
2. Under the tenant lock, record PENDING_INGEST and upsert the new key's points. They are
   not served yet.
3. Commit served_key. This is the switch-over.
4. Delete the other keys' points and bring payload statuses up to date. Failure here leaves
   garbage or a lagging status, which a later ingest or reconcile() repairs.

A change to title, folder, tier or supersedes alone updates payloads without embedding.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from rbac_domain import Chunk, DocumentSource, IngestState, PolicyViolation
from rbac_index.embed import Embedder, Embedding
from rbac_index.registry import DocumentRow, DocumentSession, Registry
from rbac_index.store import ACTIVE, SUPERSEDED, VectorStore

INDEX_FORMAT = "2"
"""Bump when the payload or the embedded text changes shape."""

log = logging.getLogger("rbac_ingest")

Parser = Callable[[DocumentSource, int], Sequence[Chunk]]
"""(document, max_chars) -> chunks."""


class IngestRejected(Exception):
    """The document or its chunks are invalid. Messages carry ids only, never text."""


MAX_CHUNKS = 2000
"""Per document: a megabyte of headings would otherwise be hundreds of thousands."""


class Publication(Protocol):
    """Keeps who may see a document in step with which version of it is served.

    Called under the document's lock. rbac_acl.AclService implements it.
    """

    async def withdraw(self, document: DocumentSource) -> None:
        """Before this version can be served: remove any folder that is not its own."""

    async def publish(self, document: DocumentSource) -> None:
        """This version is served: give it to its folder."""

    async def retract(self, tenant_id: str, doc_id: str) -> None:
        """The document is being deleted."""


class Rejection(StrEnum):
    """Why retrying the same document would not help."""

    STALE = "stale"
    """An older or already deleted revision."""
    SUPERSEDED = "superseded"
    """The caller knows of a later submission."""
    INVALID = "invalid"


@dataclass(frozen=True)
class IngestResult:
    tenant_id: str
    doc_id: str
    outcome: IngestState
    chunk_count: int = 0
    error: str | None = None
    warning: str | None = None
    """The version is served, but cleanup after the switch-over failed."""
    rejected: Rejection | None = None


def embedding_text(chunk: Chunk) -> str:
    """The headings give a chunk its context; some chunks are nothing but a heading."""
    return "\n".join([" > ".join(chunk.heading_path), chunk.text]).lstrip("\n")


def without_bare_headings(chunks: Sequence[Chunk]) -> list[Chunk]:
    """Drop a chunk that is only a heading line which other chunks already carry.

    It has no content of its own, yet matches queries that echo the title and takes a
    result slot from a chunk that could answer them.
    """
    # Every path that has a longer one under it. A heading path is at most six long, so
    # this is linear in the number of chunks.
    parents = {c.heading_path[:n] for c in chunks for n in range(len(c.heading_path))}

    def bare(chunk: Chunk) -> bool:
        text = chunk.text.strip()
        return text.startswith("#") and "\n" not in text and chunk.heading_path in parents

    return [c for c in chunks if not bare(c)]


class Indexer:
    def __init__(
        self,
        registry: Registry,
        store: VectorStore,
        embedder: Embedder,
        parser: Parser,
        parser_version: str,
        max_chars: int = 1600,
        *,
        publication: Publication | None = None,
        max_chunks: int = MAX_CHUNKS,
    ) -> None:
        self._publication = publication
        self._max_chunks = max_chunks
        self._registry = registry
        self._store = store
        self._embedder = embedder
        self._parse = parser
        self._parser_version = parser_version
        self._max_chars = max_chars

    async def setup(self) -> None:
        await self._registry.setup()
        if not await self._store.exists():
            # Before creating it: a crash in between must not leave served keys for an
            # empty collection, which would skip every document.
            await self._registry.reset_index()
        await self._store.ensure(self._embedder.dim)

    def index_key(self, doc: DocumentSource) -> str:
        """Identifies the vectors: everything that changes them, and nothing else."""
        fields = [
            hashlib.sha256(doc.content.encode()).hexdigest(),
            self._parser_version,
            self._embedder.id,
            self._max_chars,
            INDEX_FORMAT,
        ]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    async def ingest_many(
        self, docs: Iterable[DocumentSource], concurrency: int = 4
    ) -> list[IngestResult]:
        limit = asyncio.Semaphore(concurrency)

        async def one(doc: DocumentSource) -> IngestResult:
            async with limit:
                return await self.ingest(doc)

        return list(await asyncio.gather(*(one(doc) for doc in docs)))

    async def ingest(
        self, doc: DocumentSource, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> IngestResult:
        """Index one document. Failures are recorded and returned, not raised.

        A stale or already deleted revision is returned as failed without touching the
        row. Raises only if a failure cannot be recorded (the registry is unreachable).

        still_current is asked under the document's lock; False drops the submission
        without touching anything. Queues use it, since revisions cannot order everything.
        """
        key = self.index_key(doc)
        async with self._registry.document(doc.tenant_id, doc.doc_id) as session:
            stage = "check"
            try:
                row = await session.get()
                stale = self._stale(doc, row)
                if stale:
                    return self._failed(doc, f"check: IngestRejected: {stale}", Rejection.STALE)
                if still_current is not None and not await still_current():
                    message = "check: a later submission replaces this one"
                    return self._failed(doc, message, Rejection.SUPERSEDED)
                if self._publication is not None:
                    stage = "withdraw"
                    await self._publication.withdraw(doc)
                if row is not None and row.served_key == key:
                    stage = "write"
                    if row.meta_hash == doc.content_hash:
                        result = await self._unchanged(session, doc, row)
                    else:
                        result = await self._update_metadata(session, doc, row, key)
                else:
                    stage = "parse"
                    if doc.supersedes_doc_id == doc.doc_id:
                        raise IngestRejected("document supersedes itself")
                    chunks = await asyncio.to_thread(self._chunks, doc)
                    stage = "embed"
                    texts = [embedding_text(c) for c in chunks]
                    embeddings = (
                        await asyncio.to_thread(self._embedder.embed_documents, texts)
                        if texts
                        else []
                    )
                    stage = "write"
                    result = await self._replace(session, doc, row, key, chunks, embeddings)
                if self._publication is not None:
                    stage = "publish"
                    await self._publication.publish(doc)
                return result
            except Exception as error:
                # Exception messages from libraries can echo document text.
                ours = isinstance(error, IngestRejected | PolicyViolation)
                detail = f": {error}" if ours else ""
                message = f"{stage}: {type(error).__name__}{detail}"
                log.warning("ingest failed %s/%s %s", doc.tenant_id, doc.doc_id, message)
                await session.fail(message, doc.revision)
                invalid = Rejection.INVALID if ours else None
                return self._failed(doc, message, invalid)

    async def delete(self, tenant_id: str, doc_id: str, revision: int = 0) -> None:
        """Stop serving a document, then remove its points. Raises on failure.

        Calling again finishes the job. The tombstone rejects redelivery of any revision up
        to the higher of `revision` and the stored one; unversioned documents can return.
        """
        async with self._registry.document(tenant_id, doc_id) as session, session.tenant_lock():
            row = await session.get()
            if row is not None and revision and revision < row.revision:
                raise IngestRejected(f"stale delete: revision {revision} < {row.revision}")
            if self._publication is not None:
                await self._publication.retract(tenant_id, doc_id)
            affected: set[str] = set()
            if row is not None:
                affected = set(row.pending_status)
                if row.supersedes_doc_id:
                    affected.add(row.supersedes_doc_id)
            if row is not None or revision:
                await session.tombstone(revision, affected)
            await self._store.delete_points(tenant_id, doc_id)
            await self._sync_status(session, tenant_id, affected)
            if affected:
                await session.synced()

    async def reconcile(self) -> int:
        """Delete every point that is not served and repair payload statuses.

        Returns the number of points deleted. Safe to run while documents are ingested.
        """
        removed = 0
        for tenant_id, doc_id in await self._registry.keys():
            async with (
                self._registry.document(tenant_id, doc_id) as session,
                session.tenant_lock(),
            ):
                row = await session.get()
                if row is None:
                    continue
                removed += await self._store.delete_points(tenant_id, doc_id, row.served_key)
                await self._sync_status(session, tenant_id, self._roots(row))
                if row.pending_status:
                    await session.synced()
        return removed

    @staticmethod
    def _stale(doc: DocumentSource, row: DocumentRow | None) -> str | None:
        if row is None:
            return None
        if row.deleted and row.revision and doc.revision <= row.revision:
            return f"revision {doc.revision} was deleted at revision {row.revision}"
        if doc.revision < row.revision and not row.deleted:
            return f"stale revision {doc.revision} < {row.revision}"
        return None

    @staticmethod
    def _failed(
        doc: DocumentSource, message: str, rejected: Rejection | None = None
    ) -> IngestResult:
        return IngestResult(
            doc.tenant_id,
            doc.doc_id,
            IngestState.INGEST_FAILED,
            error=message,
            rejected=rejected,
        )

    @staticmethod
    def _roots(row: DocumentRow) -> set[str]:
        """The documents whose payload status this row has a say in, itself included."""
        roots = {row.doc_id, *row.pending_status}
        if row.supersedes_doc_id:
            roots.add(row.supersedes_doc_id)
        return roots

    async def _unchanged(
        self, session: DocumentSession, doc: DocumentSource, row: DocumentRow
    ) -> IngestResult:
        async with session.tenant_lock():
            if row.state is IngestState.INGEST_FAILED or doc.revision > row.revision:
                # A later version failed before the switch-over; this one is still served.
                await session.restore(doc.revision)
            warning = await self._after_commit(
                doc, self._sync_status(session, doc.tenant_id, self._roots(row))
            )
            if row.pending_status and not warning:
                await session.synced()
        return IngestResult(
            doc.tenant_id,
            doc.doc_id,
            IngestState.SKIPPED_UNCHANGED,
            row.chunk_count,
            warning=warning,
        )

    async def _replace(
        self,
        session: DocumentSession,
        doc: DocumentSource,
        row: DocumentRow | None,
        key: str,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Embedding],
    ) -> IngestResult:
        async with session.tenant_lock():
            superseded = await self._check_graph(session, doc)
            await session.begin(doc.revision)
            if chunks:
                status = SUPERSEDED if superseded else ACTIVE
                await self._store.upsert(doc, key, chunks, embeddings, status)
            return await self._switch(session, doc, row, key, len(chunks))

    async def _update_metadata(
        self, session: DocumentSession, doc: DocumentSource, row: DocumentRow, key: str
    ) -> IngestResult:
        async with session.tenant_lock():
            await self._check_graph(session, doc)
            await session.begin(doc.revision)
            await self._store.set_metadata(doc)
            return await self._switch(session, doc, row, key, row.chunk_count)

    async def _check_graph(self, session: DocumentSession, doc: DocumentSource) -> bool:
        """Reject a supersede cycle; returns whether this document is superseded."""
        target = doc.supersedes_doc_id
        if target and doc.doc_id in await session.chain([target]):
            raise IngestRejected(f"supersede cycle through {target}")
        return await session.is_superseded(doc.doc_id)

    async def _switch(
        self,
        session: DocumentSession,
        doc: DocumentSource,
        row: DocumentRow | None,
        key: str,
        chunk_count: int,
    ) -> IngestResult:
        affected = {doc.supersedes_doc_id} if doc.supersedes_doc_id else set()
        if row is not None:
            affected.update(row.pending_status)
            if row.supersedes_doc_id:
                affected.add(row.supersedes_doc_id)
        await session.commit(
            served_key=key,
            meta_hash=doc.content_hash,
            chunk_count=chunk_count,
            revision=doc.revision,
            supersedes=doc.supersedes_doc_id,
            affected=affected,
        )

        async def clean_up() -> None:
            await self._store.delete_points(doc.tenant_id, doc.doc_id, key)
            await self._sync_status(session, doc.tenant_id, {doc.doc_id, *affected})
            await session.synced()

        warning = await self._after_commit(doc, clean_up())
        superseded = await session.is_superseded(doc.doc_id)
        outcome = IngestState.SUPERSEDED if superseded else IngestState.INDEXED
        return IngestResult(doc.tenant_id, doc.doc_id, outcome, chunk_count, warning=warning)

    @staticmethod
    async def _after_commit(doc: DocumentSource, work: Awaitable[None]) -> str | None:
        """The served version is already right, so a failure here must not mark it failed."""
        try:
            await work
        except Exception as error:
            warning = f"cleanup: {type(error).__name__}"
            log.warning("cleanup failed %s/%s %s", doc.tenant_id, doc.doc_id, warning)
            return warning
        return None

    async def _sync_status(
        self, session: DocumentSession, tenant_id: str, roots: Iterable[str]
    ) -> None:
        """Make payload statuses match the registry, writing only where they differ."""
        for doc_id, superseded in (await session.refresh(await session.chain(roots))).items():
            status = SUPERSEDED if superseded else ACTIVE
            if await self._store.has_other_status(tenant_id, doc_id, status):
                await self._store.set_status(tenant_id, doc_id, status)

    def _chunks(self, doc: DocumentSource) -> Sequence[Chunk]:
        """Parse and validate. CPU-bound: run off the event loop."""
        chunks = self._parse(doc, self._max_chars)
        if len(chunks) > self._max_chunks:
            raise IngestRejected(f"more than {self._max_chunks} chunks")
        return self._validated(doc, chunks)

    @staticmethod
    def _validated(doc: DocumentSource, chunks: Sequence[Chunk]) -> Sequence[Chunk]:
        if any((c.tenant_id, c.doc_id) != (doc.tenant_id, doc.doc_id) for c in chunks):
            raise IngestRejected("chunk belongs to another document")
        if len({c.chunk_id for c in chunks}) != len(chunks):
            raise IngestRejected("duplicate chunk_id")
        if any(c.text != doc.content[c.start_char : c.end_char] for c in chunks):
            raise IngestRejected("chunk text does not match its source span")
        encoded = doc.content.encode()
        if any(c.text.encode() != encoded[c.start_byte : c.end_byte] for c in chunks):
            raise IngestRejected("chunk text does not match its byte span")
        return without_bare_headings(chunks)
