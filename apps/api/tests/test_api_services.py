"""The API and the MCP server end to end: real OpenFGA, Postgres and Qdrant, fake models."""

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

import httpx
import httpx2
import psycopg
import pytest
import pytest_asyncio
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from psycopg import sql
from pydantic import SecretStr
from qdrant_client import AsyncQdrantClient
from rbac_acl import AclOp, AclService
from rbac_acl.store import TABLES as ACL_TABLES
from rbac_api import Services, Settings, create_app
from rbac_api.composition import build_services
from rbac_api.documents import IndexedDocumentReader
from rbac_api.tokens import mint
from rbac_authz import AuthzUnavailable, OpenFGA, Principal, TupleKey
from rbac_grounding.fake import FakeModel
from rbac_index import FakeEmbedder, PostgresRegistry, QdrantStore
from rbac_ingest import Indexer, IngestConsumer, RedisIngestQueue
from rbac_mcp import create_app as create_mcp_app
from rbac_mcp import create_server
from rbac_parsing import PARSER_VERSION, chunk_document
from rbac_retrieval.rerank import FakeReranker
from redis.asyncio import Redis

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

TENANT = "acme"
MARKER = "quetzalcoatl"
QUESTION = f"Which {MARKER} signing key leaked into a build log?"


@dataclass
class World:
    settings: Settings
    services: Services
    http: httpx.AsyncClient

    def auth(self, user: str) -> dict[str, str]:
        token = mint(self.settings, TENANT, user, self.settings.jwt_audience)
        return {"Authorization": f"Bearer {token}"}


def _tuples() -> list[TupleKey]:
    tenant = f"tenant:{TENANT}"
    triples = [(f"user:{TENANT}/ada", "admin", tenant)]
    triples += [(f"user:{TENANT}/{u}", "member", tenant) for u in ("sasha", "devon")]
    triples += [
        (tenant, "parent_tenant", f"team:{TENANT}/security"),
        (f"user:{TENANT}/sasha", "member", f"team:{TENANT}/security"),
        # A second team, or the security folder would be one the whole tenant can view and the
        # tier rule would refuse the postmortem.
        (tenant, "parent_tenant", f"team:{TENANT}/eng"),
        (f"user:{TENANT}/devon", "member", f"team:{TENANT}/eng"),
        (tenant, "parent_tenant", f"folder:{TENANT}/security"),
        (f"team:{TENANT}/security#member", "viewer", f"folder:{TENANT}/security"),
        (tenant, "parent_tenant", f"folder:{TENANT}/handbook"),
        *(
            (f"user:{TENANT}/{u}", "viewer", f"folder:{TENANT}/handbook")
            for u in ("sasha", "devon")
        ),
    ]
    return [TupleKey(user=u, relation=r, object=o) for u, r, o in triples]


@asynccontextmanager
async def app_client(services: Services, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(services, settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        yield http


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world() -> AsyncIterator[World]:
    name = f"test_{uuid.uuid4().hex[:12]}"
    base = Settings(jwt_secret=SecretStr("k" * 40), rate_burst=1000, rate_per_minute=60_000)
    qdrant = AsyncQdrantClient(url=base.qdrant_url, timeout=30)
    async with httpx.AsyncClient(
        base_url=base.fga_api_url,
        headers={"Authorization": f"Bearer {base.fga_api_token.get_secret_value()}"},
        timeout=10,
    ) as fga_http:
        fga = await OpenFGA.create(fga_http, name.replace("_", "-"))
        registry = PostgresRegistry(base.dsn, prefix=name)
        redis = Redis.from_url(base.redis_url, decode_responses=True)
        stop = asyncio.Event()
        worker: asyncio.Task[None] | None = None
        try:
            await fga.write(_tuples())
            settings = base.model_copy(
                update={
                    "fga_store_id": fga.store_id,
                    "fga_model_id": fga.model_id,
                    "collection": name,
                    "acl_prefix": f"{name}_acl",
                    "ingest_stream": f"{name}:ingest",
                }
            )
            async with (
                build_services(
                    settings,
                    embedder=FakeEmbedder(),
                    reranker=FakeReranker(),
                    answer_model=FakeModel(),
                ) as services,
                app_client(services, settings) as http,
            ):
                indexer = Indexer(
                    registry,
                    QdrantStore(qdrant, name),
                    FakeEmbedder(),
                    chunk_document,
                    PARSER_VERSION,
                    # The same object the API uses; the real worker builds its own.
                    publication=cast(AclService, services.acl),
                )
                await indexer.setup()
                queue = RedisIngestQueue(redis, f"{name}:ingest")
                consumer = IngestConsumer(queue, indexer, "t-0")
                worker = asyncio.create_task(consumer.run(stop))
                built = World(settings, services, http)
                await _add_documents(built)
                yield built
        finally:
            stop.set()
            if worker:
                await worker
            keys = [key async for key in redis.scan_iter(f"{name}:ingest*")]
            if keys:
                await redis.delete(*keys)
            await redis.aclose()
            await registry.close()
            await fga_http.delete(f"/stores/{fga.store_id}")
            await qdrant.delete_collection(name)
            await qdrant.close()
            async with await psycopg.AsyncConnection.connect(base.dsn, autocommit=True) as conn:
                for table in (
                    "documents",
                    "migrations",
                    *(f"acl_{name_}" for name_ in ACL_TABLES.values()),
                    "acl_denials",
                ):
                    await conn.execute(
                        sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(
                            sql.Identifier(f"{name}_{table}")
                        )
                    )


async def _add_documents(world: World) -> None:
    for doc_id, folder, tier, content in (
        (
            "postmortem-1",
            "security",
            "RESTRICTED_SECURITY",
            f"# Signing key\n\n## Summary\n\nThe {MARKER} signing key leaked into a build log.\n",
        ),
        (
            "guide-1",
            "handbook",
            "PUBLIC_INTERNAL",
            "# Guide\n\n## Signing\n\nEvery signing key incident is reported to the on-call.\n",
        ),
    ):
        body = {
            "doc_id": doc_id,
            "title": f"Document {doc_id}",
            "folder_id": folder,
            "tier": tier,
            "content": content,
        }
        response = await world.http.post("/documents", json=body, headers=world.auth("ada"))
        assert response.status_code == 202, response.text
    async with asyncio.timeout(30):  # the worker indexes them from the Redis stream
        for doc_id in ("postmortem-1", "guide-1"):
            url = f"/documents/{doc_id}"
            while not (await world.http.get(url, headers=world.auth("sasha"))).is_success:  # noqa: ASYNC110
                await asyncio.sleep(0.05)


async def _query(world: World, user: str) -> httpx.Response:
    return await world.http.post("/query", json={"question": QUESTION}, headers=world.auth(user))


def _cited(response: httpx.Response) -> set[str]:
    return {c["doc_id"] for claim in response.json()["claims"] for c in claim["citations"]}


@asynccontextmanager
async def mcp_client(world: World, services: Services, user: str) -> AsyncIterator[Client]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    settings = world.settings.model_copy(update={"mcp_resource_url": url})
    app = create_mcp_app(create_server(services, settings), settings)
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:  # noqa: ASYNC110 - uvicorn offers no event
            await asyncio.sleep(0.01)
        headers = {"Authorization": f"Bearer {mint(settings, TENANT, user, url)}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=20) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):
            yield client
    finally:
        server.should_exit = True
        await task


async def _tools(client: Client) -> list[tuple[bool, str]]:
    calls: list[tuple[str, dict[str, str]]] = [
        ("search", {"query": QUESTION}),
        ("ask", {"question": QUESTION}),
        ("fetch_section", {"doc_id": "postmortem-1", "section_anchor": "summary"}),
    ]
    results = [await client.call_tool(tool, dict(args)) for tool, args in calls]
    return [(r.is_error, r.model_dump_json()) for r in results]


async def test_only_the_security_team_sees_the_postmortem(world: World) -> None:
    allowed = await _query(world, "sasha")
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["outcome"] == "ANSWERED" and MARKER in allowed.text
    assert (await world.http.get("/documents/postmortem-1", headers=world.auth("sasha"))).is_success

    denied = await _query(world, "devon")
    assert denied.status_code == 200
    assert MARKER not in denied.text and "postmortem-1" not in denied.text
    assert _cited(denied) <= {"guide-1"}
    hidden = await world.http.get("/documents/postmortem-1", headers=world.auth("devon"))
    missing = await world.http.get("/documents/nothing-here", headers=world.auth("devon"))
    assert (hidden.status_code, hidden.json()["error"]) == (404, missing.json()["error"])
    ready = await world.http.get("/readyz")
    assert ready.status_code == 200, ready.text


async def test_mcp_applies_the_same_permissions(world: World) -> None:
    async with mcp_client(world, world.services, "sasha") as client:
        security = await _tools(client)
    async with mcp_client(world, world.services, "devon") as client:
        low = await _tools(client)
    assert all(not error for error, _ in security), security
    assert MARKER in security[0][1] and MARKER in security[2][1]
    assert all("leaked into a build log" not in body for _, body in low)
    assert all("postmortem-1" not in body for _, body in low)
    assert low[2][0] and "NOT_FOUND" in low[2][1]


async def test_with_openfga_unreachable_everything_is_503_and_empty(world: World) -> None:
    with socket.socket() as sock:  # a port nothing listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = world.settings.model_copy(update={"fga_api_url": f"http://127.0.0.1:{port}"})
    grant = {
        "user": f"user:{TENANT}/devon",
        "relation": "direct_viewer",
        "object": f"document:{TENANT}/postmortem-1",
    }
    document = {
        "doc_id": "guide-2",
        "title": "t",
        "folder_id": "handbook",
        "tier": "PUBLIC_INTERNAL",
        "content": "# t\n\nbody\n",
    }
    async with build_services(
        settings,
        embedder=FakeEmbedder(),
        reranker=FakeReranker(),
        answer_model=FakeModel(),
    ) as services:
        async with app_client(services, settings) as http:
            for method, path, user, body in (
                ("POST", "/query", "sasha", {"question": QUESTION}),
                ("GET", "/documents/postmortem-1", "sasha", None),
                ("GET", "/documents/nothing-here", "sasha", None),
                ("POST", "/acl", "ada", {"op": "GRANT", "tuple_key": grant}),
                ("GET", "/audit", "ada", None),
                ("POST", "/documents", "ada", document),
            ):
                response = await http.request(method, path, json=body, headers=world.auth(user))
                assert response.status_code == 503, (path, response.text)
                assert response.json()["error"]["code"] == "AUTHZ_UNAVAILABLE"
                assert set(response.json()) == {"request_id", "error"}
                assert MARKER not in response.text
            ready = await http.get("/readyz")
            assert ready.status_code == 503 and ready.json()["checks"]["openfga"] == "unavailable"
        async with mcp_client(world, services, "sasha") as client:
            for is_error, text in await _tools(client):
                assert is_error and "AUTHZ_UNAVAILABLE" in text
                assert "leaked into a build log" not in text


async def test_a_revocation_openfga_did_not_take_stops_every_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenFGA still grants what was meant to be gone, so the tenant's reads must fail."""
    acl = world.services.acl
    assert isinstance(acl, AclService)
    handbook = {
        "user": f"user:{TENANT}/devon",
        "relation": "viewer",
        "object": f"folder:{TENANT}/handbook",
    }

    async def refuse(*args: object, **kwargs: object) -> None:
        raise AuthzUnavailable("injected write failure")

    with monkeypatch.context() as patch:
        patch.setattr(acl._fga, "write", refuse)  # only the writer: reads use another client
        body = {"op": "REVOKE", "tuple_key": handbook}
        failed = await world.http.post("/acl", json=body, headers=world.auth("ada"))
        assert failed.status_code == 503, failed.text

        for user in ("sasha", "devon"):
            for response in (
                await _query(world, user),
                await world.http.get("/documents/postmortem-1", headers=world.auth(user)),
                await world.http.get("/documents/guide-1", headers=world.auth(user)),
            ):
                assert response.status_code == 503, response.text
                assert response.json()["error"]["code"] == "AUTHZ_UNAVAILABLE"
                assert set(response.json()) == {"request_id", "error"}
        async with mcp_client(world, world.services, "sasha") as client:
            for is_error, text in await _tools(client):
                assert is_error and "AUTHZ_UNAVAILABLE" in text
                assert "leaked into a build log" not in text

    async with asyncio.timeout(20):  # what the drain worker does
        while (await _query(world, "sasha")).status_code != 200:
            await acl.drain_once()
            await asyncio.sleep(0.1)
    gone = await world.http.get("/documents/guide-1", headers=world.auth("devon"))
    assert gone.status_code == 404


async def test_a_revocation_during_a_document_read_hides_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It lands after the first permission check and before the content is returned."""
    acl, reader = world.services.acl, world.services.documents
    assert isinstance(acl, AclService) and isinstance(reader, IndexedDocumentReader)
    admin = Principal(tenant_id=TENANT, user_id="ada")
    grant = TupleKey(
        user=f"user:{TENANT}/devon",
        relation="direct_viewer",
        object=f"document:{TENANT}/postmortem-1",
    )
    scroll = reader._client.scroll
    revoked = 0

    async def revoke_then_scroll(*args: Any, **kwargs: Any) -> Any:
        nonlocal revoked
        found = await scroll(*args, **kwargs)
        await acl.change(admin, AclOp.REVOKE, grant)
        revoked += 1
        return found

    async def granted() -> None:
        await acl.change(admin, AclOp.GRANT, grant)
        await acl.drain_once()
        view = await world.http.get("/documents/postmortem-1", headers=world.auth("devon"))
        assert view.status_code == 200 and MARKER in view.text
        assert set(view.json()) == {"doc_id", "title", "sections", "superseded_by"}

    await granted()
    with monkeypatch.context() as patch:
        patch.setattr(reader._client, "scroll", revoke_then_scroll)
        response = await world.http.get("/documents/postmortem-1", headers=world.auth("devon"))
    assert response.status_code == 404, response.text
    assert MARKER not in response.text

    await granted()
    async with mcp_client(world, world.services, "devon") as client:
        with monkeypatch.context() as patch:
            patch.setattr(reader._client, "scroll", revoke_then_scroll)
            result = await client.call_tool(
                "fetch_section", {"doc_id": "postmortem-1", "section_anchor": "summary"}
            )
    text = result.model_dump_json()
    assert result.is_error and "NOT_FOUND" in text and MARKER not in text
    assert revoked == 2


async def test_a_revocation_applies_before_it_is_acknowledged(world: World) -> None:
    """Last: it takes sasha out of the team."""
    membership = {
        "user": f"user:{TENANT}/sasha",
        "relation": "member",
        "object": f"team:{TENANT}/security",
    }
    body = {"op": "REVOKE", "tuple_key": membership}
    refused = await world.http.post("/acl", json=body, headers=world.auth("devon"))
    assert refused.status_code == 403
    changed = await world.http.post("/acl", json=body, headers=world.auth("ada"))
    assert changed.status_code == 200, changed.text
    assert changed.json()["status"] == "SYNCED"

    after = await _query(world, "sasha")
    assert after.status_code == 200
    assert MARKER not in after.text and "postmortem-1" not in after.text
    gone = await world.http.get("/documents/postmortem-1", headers=world.auth("sasha"))
    assert gone.status_code == 404
    async with mcp_client(world, world.services, "sasha") as client:
        assert all("leaked into a build log" not in text for _, text in await _tools(client))
    audit = await world.http.get("/audit", headers=world.auth("ada"))
    newest = audit.json()["records"][0]
    assert (newest["op"], newest["actor"]) == ("REVOKE", f"user:{TENANT}/ada")


async def test_access_listing_follows_a_revocation_and_stays_in_its_tenant(world: World) -> None:
    exclusion = {
        "user": f"user:{TENANT}/sasha",
        "relation": "restricted_exclude",
        "object": f"document:{TENANT}/guide-1",
    }

    async def entry() -> dict[str, Any] | None:
        response = await world.http.get("/admin/access", headers=world.auth("ada"))
        assert response.status_code == 200, response.text
        found = [e for e in response.json()["entries"] if e["tuple_key"] == exclusion]
        return found[0] if found else None

    assert await entry() is None
    url = "/documents/guide-1"
    assert (await world.http.get(url, headers=world.auth("sasha"))).status_code == 200
    for op, present, status in (("GRANT", True, 404), ("REVOKE", False, 200)):
        body = {"op": op, "tuple_key": exclusion}
        response = await world.http.post("/acl", json=body, headers=world.auth("ada"))
        assert response.status_code == 200, response.text
        listed = await entry()
        assert listed is not None
        assert listed["present"] is present
        assert listed["last_change"]["status"] == "SYNCED"
        assert (await world.http.get(url, headers=world.auth("sasha"))).status_code == status
    final = await entry()
    assert final is not None and final["last_change"]["op"] == "REVOKE"

    listing = "/admin/access"
    assert (await world.http.get(listing, headers=world.auth("devon"))).status_code == 403
    stranger = mint(world.settings, "globex", "ada", world.settings.jwt_audience)
    response = await world.http.get(listing, headers={"Authorization": f"Bearer {stranger}"})
    assert response.status_code == 403
    assert TENANT not in response.text


async def test_upload_status_reports_indexed_and_failed(world: World) -> None:
    url = "/documents/guide-1/status"
    indexed = await world.http.get(url, headers=world.auth("ada"))
    assert indexed.status_code == 200 and indexed.json()["state"] == "INDEXED"
    assert (await world.http.get(url, headers=world.auth("sasha"))).status_code == 403
    missing = await world.http.get("/documents/nothing/status", headers=world.auth("ada"))
    assert missing.status_code == 404
    body = {
        "doc_id": "loop-1",
        "title": "Replaces itself",
        "folder_id": "handbook",
        "tier": "PUBLIC_INTERNAL",
        "content": "# Loop\n\nText.\n",
        "supersedes_doc_id": "loop-1",
    }
    accepted = await world.http.post("/documents", json=body, headers=world.auth("ada"))
    assert accepted.status_code == 202, accepted.text
    async with asyncio.timeout(30):
        while True:
            found = (
                await world.http.get("/documents/loop-1/status", headers=world.auth("ada"))
            ).json()
            if found["state"] != "PENDING_INGEST":
                break
            await asyncio.sleep(0.05)
    assert found["state"] == "INGEST_FAILED" and "supersedes itself" in found["error"]
