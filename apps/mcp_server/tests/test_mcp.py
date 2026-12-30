"""A real MCP client over HTTP against the server, on fakes."""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr
from rbac_api.config import Settings
from rbac_api.fakes import SECRET_DOC, SECRET_TEXT, FakeWorld
from rbac_api.tokens import mint
from rbac_authz import AuthzUnavailable
from rbac_mcp import create_app, create_server

BASE = Settings(jwt_secret=SecretStr("k" * 40), rate_burst=1000, rate_per_minute=60_000)


@asynccontextmanager
async def serving(world: FakeWorld, base: Settings = BASE) -> AsyncIterator[Settings]:
    """The server on a free loopback port; its resource URL names that port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    settings = base.model_copy(update={"mcp_resource_url": f"http://127.0.0.1:{port}/mcp"})
    app = create_app(create_server(world.services(), settings), settings)
    config = uvicorn.Config(app, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:  # noqa: ASYNC110 - uvicorn offers no event
            await asyncio.sleep(0.01)
        yield settings
    finally:
        server.should_exit = True
        await task


def token(settings: Settings, user: str, audience: str | None = None, **claims: object) -> str:
    audience = audience or settings.mcp_resource_url
    return mint(settings, "meridian-eng", user, audience, claims=claims)


@asynccontextmanager
async def connected(settings: Settings, user: str) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {token(settings, user)}"}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=10) as http,
        Client(streamable_http_client(settings.mcp_resource_url, http_client=http)) as client,
    ):
        yield client


async def call(client: Client, tool: str, **arguments: str) -> tuple[bool, str]:
    result = await client.call_tool(tool, arguments)
    return result.is_error, result.model_dump_json()


async def results(client: Client) -> list[tuple[bool, str]]:
    return [
        await call(client, "search", query="key incident"),
        await call(client, "ask", question="what happened to the key?"),
        await call(client, "fetch_section", doc_id=SECRET_DOC, section_anchor="summary"),
    ]


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld()


async def test_tools_are_read_only(world: FakeWorld) -> None:
    async with serving(world) as settings, connected(settings, "sec-lead") as client:
        tools = (await client.list_tools()).tools
    assert sorted(t.name for t in tools) == ["ask", "fetch_section", "search"]
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    # No tool takes an identity.
    names = {name for t in tools for name in t.input_schema["properties"]}
    assert names == {"query", "question", "doc_id", "section_anchor"}


async def test_the_token_decides_what_is_visible(world: FakeWorld) -> None:
    async with serving(world) as settings:
        async with connected(settings, "sec-lead") as client:
            security = await results(client)
        async with connected(settings, "dev-maya") as client:
            low = await results(client)
    assert all(not error and SECRET_TEXT in body for error, body in security)
    assert all(SECRET_TEXT not in body and SECRET_DOC not in body for _, body in low)
    assert [error for error, _ in low] == [False, False, True]
    assert "NOT_FOUND" in low[2][1]
    callers = {detail[0].user_id for _, detail in world.fail.calls}  # type: ignore[index]
    assert callers == {"sec-lead", "dev-maya"}


@pytest.mark.parametrize(
    ("error", "code"),
    [(AuthzUnavailable(SECRET_TEXT), "AUTHZ_UNAVAILABLE"), (RuntimeError(SECRET_TEXT), "INTERNAL")],
)
async def test_failures_return_a_code_and_no_content(
    world: FakeWorld, caplog: pytest.LogCaptureFixture, error: Exception, code: str
) -> None:
    world.fail.error = error
    caplog.set_level(logging.DEBUG, logger="rbac_api")
    caplog.set_level(logging.DEBUG, logger="mcp")
    async with serving(world) as settings, connected(settings, "sec-lead") as client:
        for is_error, body in await results(client):
            assert is_error and code in body
            assert SECRET_TEXT not in body and SECRET_DOC not in body
    assert SECRET_TEXT not in caplog.text


async def test_tool_calls_are_rate_limited(world: FakeWorld) -> None:
    limited = BASE.model_copy(update={"rate_burst": 1, "rate_per_minute": 1})
    async with serving(world, limited) as settings, connected(settings, "sec-lead") as client:
        first, _ = await call(client, "search", query="q")
        second, body = await call(client, "search", query="q")
    assert not first and second and "RATE_LIMITED" in body


async def test_without_a_token_a_tool_does_nothing(world: FakeWorld) -> None:
    async with Client(create_server(world.services(), BASE)) as client:  # in process: no auth
        is_error, body = await call(client, "search", query="q")
    assert is_error and "UNAUTHENTICATED" in body and not world.fail.calls


async def test_blank_and_malformed_calls_are_invalid_limited_and_logged(
    world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="rbac_api")
    limited = BASE.model_copy(update={"rate_burst": 5, "rate_per_minute": 1})
    async with serving(world, limited) as settings, connected(settings, "sec-lead") as client:
        bad: list[tuple[str, dict[str, str]]] = [
            ("ask", {"question": "   "}),
            ("search", {"query": ""}),
            ("search", {"query": "zanzibar-marker" * 200}),
            ("fetch_section", {"doc_id": SECRET_DOC}),
            ("zanzibar-marker", {}),
        ]
        for tool, arguments in bad:
            is_error, body = await call(client, tool, **arguments)
            assert is_error and "INVALID_REQUEST" in body, (tool, body)
            assert "zanzibar-marker" not in body
        is_error, body = await call(client, "ask", question=" ")
    assert is_error and "RATE_LIMITED" in body  # the malformed calls used up the allowance
    assert not world.fail.calls
    events = [json.loads(r.message) for r in caplog.records if r.name == "rbac_api"]
    calls = [e for e in events if e["event"] == "tool"]
    assert [e["tool"] for e in calls] == [
        "ask",
        "search",
        "search",
        "fetch_section",
        "unknown",
        "ask",
    ]
    assert [e["error"] for e in calls] == ["INVALID_REQUEST"] * 5 + ["RATE_LIMITED"]
    assert all(e["user_id"] == "sec-lead" for e in calls)
    assert all("zanzibar-marker" not in r.message for r in caplog.records if r.name == "rbac_api")


async def post(url: str, bearer: str | None) -> httpx2.Response:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with httpx2.AsyncClient() as http:
        return await http.post(url, headers=headers, content=json.dumps(body))


async def test_only_tokens_for_this_server_are_accepted(world: FakeWorld) -> None:
    async with serving(world) as settings:
        url = settings.mcp_resource_url
        refused = [
            None,
            "garbage",
            token(settings, "sec-lead", audience=settings.jwt_audience),  # the API's token
            token(settings, "sec-lead", audience="http://127.0.0.1:1/mcp"),
            token(settings, "sec-lead", aud=[url, settings.jwt_audience]),
            token(settings, "sec-lead", exp=1),
            token(settings, "sec-lead", iss="https://evil.test"),
        ]
        for bearer in refused:
            response = await post(url, bearer)
            assert response.status_code == 401, bearer
            assert "resource_metadata=" in response.headers["www-authenticate"]
        base = url.removesuffix("/mcp")
        async with httpx2.AsyncClient() as http:
            metadata = await http.get(f"{base}/.well-known/oauth-protected-resource/mcp")
    assert metadata.status_code == 200
    assert metadata.json()["resource"] == url
    assert metadata.json()["authorization_servers"] == [settings.jwt_issuer]
    assert not world.fail.calls
