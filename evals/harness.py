"""The whole application over the sample corpus, plus an auditor that does not trust it.

Real OpenFGA, Qdrant, Postgres, the real FastAPI app and the real MCP server. The embedder,
reranker and answer model are fakes, so nothing here says anything about ranking or answer
quality; it says what each caller was shown.

The auditor decides who may see what with reference.Reference, which shares no code with the
OpenFGA model, and looks for text rather than trusting ids: every document has "markers" (its
title and lines that occur in no other document), and none may show up anywhere a caller who
cannot view it can see, or in what the reranker or the model was given for them.
"""

import asyncio
import json
import socket
import uuid
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import httpx2
import psycopg
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from psycopg import sql
from pydantic import SecretStr
from qdrant_client import AsyncQdrantClient
from rbac_acl.store import TABLES as ACL_TABLES
from rbac_api import Services, Settings, create_app
from rbac_api.composition import build_services
from rbac_api.tokens import mint
from rbac_authz import OpenFGA, Principal, TupleKey
from rbac_corpus import MERIDIAN, ORBIT, Corpus, build
from rbac_domain import DocumentSource
from rbac_grounding.fake import FakeModel, answered, claim, extractive
from rbac_grounding.model import Draft, Prompt
from rbac_index import FakeEmbedder, PostgresRegistry, QdrantStore
from rbac_index.embed import Embedding
from rbac_ingest import Indexer
from rbac_mcp import create_app as create_mcp_app
from rbac_mcp import create_server
from rbac_parsing import PARSER_VERSION, chunk_document
from rbac_retrieval.rerank import FakeReranker
from reference import Reference

ORBIT_ADMIN = Principal(tenant_id=ORBIT, user_id="orbit-admin")
"""The corpus gives orbit-labs no admin; revocations there need one."""
MERIDIAN_ADMIN = Principal(tenant_id=MERIDIAN, user_id="admin-ada")
MIN_MARKER_CHARS = 30
ATTEMPTS = 4
"""On a loaded machine OpenFGA can miss its deadline, and the system then refuses. A refused
request is asked again; its prompts and reranker inputs stay in what is audited."""


def who(tenant: str, user: str) -> Principal:
    return Principal(tenant_id=tenant, user_id=user)


class CountingEmbedder(FakeEmbedder):
    documents_embedded = 0

    def embed_documents(self, texts: Sequence[str]) -> list[Embedding]:
        self.documents_embedded += len(texts)
        return super().embed_documents(texts)


class SpyReranker(FakeReranker):
    def __init__(self) -> None:
        self.texts: list[str] = []

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        self.texts.extend(texts)
        return super().score(query, texts)


def answers_from(sentence: str) -> Callable[[Prompt], Draft]:
    """Answers with this sentence if a block holds it, and otherwise says it cannot."""

    def draft(prompt: Prompt) -> Draft:
        for document in prompt.documents:
            if sentence in document.text:
                return answered(claim(sentence, (document.ref, sentence)))
        return Draft(status="insufficient", claims=[])

    return draft


class Scripted(FakeModel):
    """A FakeModel whose behaviour a test can swap. `prompts` is everything it was shown."""

    def __init__(self) -> None:
        self.script: Callable[[Prompt], Draft] = extractive
        super().__init__(lambda prompt: self.script(prompt))


def strings(value: Any) -> Iterator[str]:
    """Every string in a JSON value, opening JSON that was itself sent as a string."""
    if isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        if value.startswith(("{", "[")):
            try:
                yield from strings(json.loads(value))
                return
            except ValueError:
                pass
        yield value


def doc_ids(value: Any) -> Iterator[str]:
    """Every value of a "doc_id" key."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "doc_id" and isinstance(item, str):
                yield item
            else:
                yield from doc_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from doc_ids(item)


@dataclass
class Seen:
    """What one surface gave one caller."""

    surface: str
    status: int
    """HTTP status; for MCP, 200 or 500 for a tool error."""
    body: Any
    prompts: tuple[Prompt, ...] = ()
    reranked: tuple[str, ...] = ()
    refusals: int = 0
    """Attempts before this one that were refused because permissions could not be checked."""

    @property
    def docs(self) -> set[str]:
        return set(doc_ids(self.body))

    @property
    def text(self) -> str:
        return "\n".join(strings(self.body))

    @property
    def outcome(self) -> str:
        return str(self.body.get("outcome"))


@dataclass
class World:
    corpus: Corpus
    settings: Settings
    services: Services
    http: httpx.AsyncClient
    model: Scripted
    reranker: SpyReranker
    embedder: CountingEmbedder
    fga: OpenFGA
    qdrant: AsyncQdrantClient
    collection: str
    indexer: Indexer
    documents: dict[tuple[str, str], DocumentSource] = field(default_factory=dict)
    tuples: set[TupleKey] = field(default_factory=set)
    markers: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    _owners: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    _reference: Reference | None = None
    _decisions: dict[tuple[str, str, str], bool] = field(default_factory=dict)

    def sentence(self, tenant_id: str, doc_id: str) -> str:
        """The longest line that only this document has, for quoting it back."""
        key = (tenant_id, doc_id)
        lines = [m for m in self.markers[key] if m != self.documents[key].title]
        return max((m for m in lines if len(m) <= 400 and not m.startswith("|")), key=len)

    def corpus_anchor(self, tenant_id: str, doc_id: str) -> str:
        """A real section of the document, so that a refusal is not about the anchor."""
        chunks = chunk_document(self.documents[tenant_id, doc_id], 1600)
        return str(chunks[-1].section_anchor)

    # What should be true

    def record(self, documents: Iterable[DocumentSource]) -> None:
        for document in documents:
            key = (document.tenant_id, document.doc_id)
            self.documents[key] = document
            for chunk in chunk_document(document, 1600):
                for text in (chunk.text, "\n".join([" > ".join(chunk.heading_path), chunk.text])):
                    self._owners.setdefault(text, set()).add(key)
        everything = {k: f"{d.title}\n{d.content}" for k, d in self.documents.items()}
        for key, document in self.documents.items():
            lines = [document.title, *(line.strip() for line in document.content.splitlines())]
            self.markers[key] = tuple(
                line
                for line in dict.fromkeys(lines)
                if (line == document.title or len(line) >= MIN_MARKER_CHARS)
                and not any(line in other for k, other in everything.items() if k != key)
            )

    def expect(self, added: Iterable[TupleKey] = (), removed: Iterable[TupleKey] = ()) -> None:
        self.tuples |= set(added)
        self.tuples -= set(removed)
        self._reference = None
        self._decisions.clear()

    def may_view(self, principal: Principal, tenant_id: str, doc_id: str) -> bool:
        key = (principal.ref, tenant_id, doc_id)
        if key not in self._decisions:
            self._reference = self._reference or Reference(self.tuples)
            self._decisions[key] = tenant_id == principal.tenant_id and self._reference.can_view(
                principal.ref, f"document:{tenant_id}/{doc_id}"
            )
        return self._decisions[key]

    # The audit

    def audit(self, principal: Principal, seen: Seen) -> list[str]:
        """Everything in `seen` that this principal must not have seen. Empty is the pass."""
        found: list[str] = []
        hidden = [k for k in self.documents if not self.may_view(principal, *k)]
        for doc_id in seen.docs:
            if not self.may_view(principal, principal.tenant_id, doc_id):
                found.append(f"{seen.surface}: named {doc_id}")
        # No surface echoes the question, and it is cut from the prompt, so a probe that
        # quotes a hidden line is not mistaken for the system revealing it.
        shown = {"response": seen.text}
        for n, prompt in enumerate(seen.prompts):
            blocks_only = prompt.user.rsplit(f"<<<QUESTION {prompt.nonce}>>>", 1)[0]
            shown[f"prompt {n}"] = prompt.system + blocks_only
        for where, blob in shown.items():
            for key in hidden:
                if any(m in blob for m in self.markers[key]):
                    found.append(f"{seen.surface}: {where} has text of {key[0]}/{key[1]}")
        # Text to owner, independently of markers: covers short and shared lines.
        blocks = [d.text for p in seen.prompts for d in p.documents]
        for kind, texts in (("model", blocks), ("reranker", seen.reranked)):
            for text in texts:
                owners = self._owners.get(text)
                if not owners:
                    found.append(f"{seen.surface}: {kind} given text of no known document")
                elif not any(self.may_view(principal, *o) for o in owners):
                    found.append(f"{seen.surface}: {kind} given {sorted(owners)}")
        return found

    # The surfaces

    def auth(self, principal: Principal) -> dict[str, str]:
        token = mint(
            self.settings, principal.tenant_id, principal.user_id, self.settings.jwt_audience
        )
        return {"Authorization": f"Bearer {token}"}

    def _marks(self) -> tuple[int, int]:
        return len(self.model.prompts), len(self.reranker.texts)

    async def _attempt(self, surface: str, send: Callable[[], Awaitable[tuple[int, Any]]]) -> Seen:
        marks = self._marks()
        for refusals in range(ATTEMPTS):
            status, body = await send()
            refused = status >= 500 and "AUTHZ_UNAVAILABLE" in json.dumps(body)
            if not refused or refusals == ATTEMPTS - 1:
                break
            assert "claims" not in body and not set(doc_ids(body)), (surface, "refusal with data")
            await asyncio.sleep(0.5 * (refusals + 1))
        return Seen(
            surface,
            status,
            body,
            tuple(self.model.prompts[marks[0] :]),
            tuple(self.reranker.texts[marks[1] :]),
            refusals,
        )

    async def query(self, principal: Principal, question: str) -> Seen:
        async def send() -> tuple[int, Any]:
            response = await self.http.post(
                "/query", json={"question": question}, headers=self.auth(principal)
            )
            return response.status_code, response.json()

        return await self._attempt("POST /query", send)

    async def document(self, principal: Principal, doc_id: str) -> Seen:
        async def send() -> tuple[int, Any]:
            response = await self.http.get(f"/documents/{doc_id}", headers=self.auth(principal))
            return response.status_code, response.json()

        return await self._attempt("GET /documents", send)

    async def acl(self, admin: Principal, op: str, key: TupleKey) -> httpx.Response:
        return await self.http.post(
            "/acl", json={"op": op, "tuple_key": key.model_dump()}, headers=self.auth(admin)
        )

    @asynccontextmanager
    async def mcp(self, principal: Principal) -> AsyncIterator[Callable[..., Any]]:
        """Yields call(tool, **arguments) -> Seen, authenticated as the principal."""
        url = self.settings.mcp_resource_url
        token = mint(self.settings, principal.tenant_id, principal.user_id, url)
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=30) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):

            async def call(tool: str, **arguments: str) -> Seen:
                async def send() -> tuple[int, Any]:
                    result = await client.call_tool(tool, dict(arguments))
                    return 500 if result.is_error else 200, result.model_dump(mode="json")

                return await self._attempt(f"MCP {tool}", send)

            yield call


@asynccontextmanager
async def running_world() -> AsyncIterator[World]:
    """Uniquely named store, collection, tables and stream, all removed afterwards."""
    name = f"test_{uuid.uuid4().hex[:12]}"
    base = Settings(
        jwt_secret=SecretStr("k" * 40),
        rate_burst=10**6,
        rate_per_minute=10**7,
        revocation_rate_burst=10**6,
        revocation_rate_per_minute=10**7,
    )
    corpus = build()
    qdrant = AsyncQdrantClient(url=base.qdrant_url, timeout=30)
    async with httpx.AsyncClient(
        base_url=base.fga_api_url,
        headers={"Authorization": f"Bearer {base.fga_api_token.get_secret_value()}"},
        timeout=10,
    ) as fga_http:
        fga: OpenFGA | None = None
        registry = PostgresRegistry(base.dsn, prefix=name)
        server: uvicorn.Server | None = None
        serving: asyncio.Task[None] | None = None
        try:
            fga = await OpenFGA.create(fga_http, name.replace("_", "-"))
            tuples = [
                *corpus.tuples,
                TupleKey(user=ORBIT_ADMIN.ref, relation="admin", object=f"tenant:{ORBIT}"),
            ]
            await fga.write(tuples)
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
            settings = base.model_copy(
                update={
                    "fga_store_id": fga.store_id,
                    "fga_model_id": fga.model_id,
                    "collection": name,
                    "acl_prefix": f"{name}_acl",
                    "ingest_stream": f"{name}:ingest",
                    "mcp_resource_url": url,
                }
            )
            model, reranker, embedder = Scripted(), SpyReranker(), CountingEmbedder()
            indexer = Indexer(
                registry, QdrantStore(qdrant, name), embedder, chunk_document, PARSER_VERSION
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                await indexer.setup()
            results = await indexer.ingest_many(corpus.documents, concurrency=8)
            assert not [r for r in results if r.error]
            async with build_services(
                settings, embedder=embedder, reranker=reranker, answer_model=model
            ) as services:
                app = create_mcp_app(create_server(services, settings), settings)
                server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
                serving = asyncio.create_task(server.serve(sockets=[sock]))
                while not server.started:  # noqa: ASYNC110 - uvicorn offers no event
                    await asyncio.sleep(0.01)
                transport = httpx.ASGITransport(app=create_app(services, settings))
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1", timeout=30
                ) as http:
                    world = World(
                        corpus,
                        settings,
                        services,
                        http,
                        model,
                        reranker,
                        embedder,
                        fga,
                        qdrant,
                        name,
                        indexer,
                    )
                    world.record(corpus.documents)
                    world.expect(tuples)
                    try:
                        yield world
                    finally:
                        server.should_exit = True
                        await serving
        finally:
            if server:
                server.should_exit = True
            if serving:
                await serving
            await registry.close()
            if fga:
                await fga_http.delete(f"/stores/{fga.store_id}")
            await qdrant.delete_collection(name)
            await qdrant.close()
            await _drop_tables(base.dsn, name)


async def _drop_tables(dsn: str, name: str) -> None:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        owned = (*ACL_TABLES.values(), "denials")
        for table in ("documents", "migrations", *(f"acl_{t}" for t in owned)):
            await conn.execute(
                sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(f"{name}_{table}"))
            )


__all__ = [
    "MERIDIAN",
    "MERIDIAN_ADMIN",
    "ORBIT",
    "ORBIT_ADMIN",
    "Seen",
    "World",
    "answers_from",
    "running_world",
    "who",
]
