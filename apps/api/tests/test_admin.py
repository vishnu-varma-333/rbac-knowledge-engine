"""The admin access listing, the development trace and the UI's identities."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from rbac_api import Settings, create_app
from rbac_api.fakes import SECRET_DOC, SECRET_TEXT, FakeWorld
from rbac_api.tokens import mint
from rbac_authz import AuthzUnavailable, TupleKey
from rbac_corpus import build

SETTINGS = Settings(jwt_secret=SecretStr("k" * 40), rate_burst=1000, rate_per_minute=60_000)
TRACING = SETTINGS.model_copy(update={"dev_trace": True})
ADMIN = "admin-ada"
MEMBER = TupleKey(
    user="user:meridian-eng/sec-lead", relation="member", object="team:meridian-eng/security-eng"
)
EXCLUDED = TupleKey(
    user="user:meridian-eng/intern-excluded",
    relation="restricted_exclude",
    object=f"document:meridian-eng/{SECRET_DOC}",
)
ORBIT_MEMBER = TupleKey(
    user="user:orbit-labs/orbit-eng", relation="member", object="team:orbit-labs/orbit-eng"
)


def auth(user: str = "sec-lead", tenant: str = "meridian-eng") -> dict[str, str]:
    token = mint(SETTINGS, tenant, user, SETTINGS.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


def client_for(
    world: FakeWorld, settings: Settings = SETTINGS, peer: str = "127.0.0.1"
) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(world.services(), settings), client=(peer, 1))
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000")


def _world() -> FakeWorld:
    world = FakeWorld()
    parents = [
        TupleKey(user=f"tenant:{t}", relation="parent_tenant", object=o)
        for t, o in (
            ("meridian-eng", "team:meridian-eng/security-eng"),
            ("meridian-eng", f"document:meridian-eng/{SECRET_DOC}"),
            ("orbit-labs", "team:orbit-labs/orbit-eng"),
        )
    ]
    world.tuple_store.tuples = [*parents, MEMBER, EXCLUDED, ORBIT_MEMBER]
    return world


@pytest.fixture
def world() -> FakeWorld:
    return _world()


@pytest.fixture
async def client(world: FakeWorld) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(world, TRACING) as http:
        yield http


async def test_admin_sees_their_tenants_entries_only(client: httpx.AsyncClient) -> None:
    response = await client.get("/admin/access", headers=auth(ADMIN))
    assert response.status_code == 200
    body = response.json()
    assert body["truncated"] is False
    found = [(e["kind"], e["tuple_key"], e["present"]) for e in body["entries"]]
    assert found == [
        ("membership", MEMBER.model_dump(), True),
        ("exclusion", EXCLUDED.model_dump(), True),
    ]
    assert "orbit" not in response.text


async def test_a_removed_entry_stays_listed_with_its_change(
    world: FakeWorld, client: httpx.AsyncClient
) -> None:
    body = {"op": "REVOKE", "tuple_key": MEMBER.model_dump()}
    assert (await client.post("/acl", json=body, headers=auth(ADMIN))).status_code == 200
    world.tuple_store.tuples.remove(MEMBER)
    entries = (await client.get("/admin/access", headers=auth(ADMIN))).json()["entries"]
    member = next(e for e in entries if e["kind"] == "membership")
    assert member["present"] is False
    assert member["last_change"]["op"] == "REVOKE"
    assert member["last_change"]["status"] == "SYNCED"


@pytest.mark.parametrize(
    ("user", "tenant"),
    [
        ("sec-lead", "meridian-eng"),
        ("dev-maya", "meridian-eng"),
        # An admin's user id in the other tenant is nobody there.
        (ADMIN, "orbit-labs"),
        ("orbit-eng", "orbit-labs"),
    ],
)
async def test_non_admins_are_refused_before_anything_is_read(
    world: FakeWorld, client: httpx.AsyncClient, user: str, tenant: str
) -> None:
    response = await client.get("/admin/access", headers=auth(user, tenant))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert "security-eng" not in response.text and SECRET_DOC not in response.text
    assert [name for name, _ in world.fail.calls] == ["require_admin"]


async def test_access_listing_needs_identity_and_fails_closed(
    world: FakeWorld, client: httpx.AsyncClient
) -> None:
    assert (await client.get("/admin/access")).status_code == 401
    world.fail.error = AuthzUnavailable("down")
    response = await client.get("/admin/access", headers=auth(ADMIN))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTHZ_UNAVAILABLE"


async def test_trace_gives_the_callers_hits_and_nothing_about_denials(
    client: httpx.AsyncClient,
) -> None:
    body = {"question": "what happened to the key?"}
    allowed = (await client.post("/trace", json=body, headers=auth())).json()
    assert [h["doc_id"] for h in allowed["hits"]] == [SECRET_DOC]
    denied = await client.post("/trace", json=body, headers=auth("dev-maya"))
    assert denied.json()["hits"] == []
    # No counts of what was seen, checked or denied, and no text.
    assert set(denied.json()) == {"reranked", "hits", "timings_ms", "notes"}
    assert SECRET_DOC not in denied.text and SECRET_TEXT not in denied.text


async def test_trace_fails_closed(world: FakeWorld, client: httpx.AsyncClient) -> None:
    world.fail.error = AuthzUnavailable("down")
    response = await client.post("/trace", json={"question": "q"}, headers=auth())
    assert response.status_code == 503
    assert "hits" not in response.json()


async def test_trace_is_off_by_default_and_only_local(world: FakeWorld) -> None:
    body = {"question": "q"}
    async with client_for(world) as http:
        assert (await http.post("/trace", json=body, headers=auth())).status_code == 404
    async with client_for(world, TRACING, peer="10.0.0.5") as http:
        assert (await http.post("/trace", json=body, headers=auth())).status_code == 404
    assert world.fail.calls == []
    with pytest.raises(ValidationError):
        Settings.model_validate(
            {"jwt_secret": "k" * 40, "dev_trace": True, "host": "0.0.0.0"}  # noqa: S104
        )


def test_the_ui_identities_exist_in_the_corpus() -> None:
    path = Path(__file__).parents[3] / "ui" / "src" / "personas.json"
    corpus = build()
    users = {(u.tenant_id, u.user_id) for u in corpus.users}
    admins = {t.user for t in corpus.tuples if t.relation == "admin"}
    personas = json.loads(path.read_text())
    assert {p["tenant"] for p in personas} == {"meridian-eng", "orbit-labs"}
    for persona in personas:
        key = (persona["tenant"], persona["user"])
        assert key in users
        assert persona.get("admin", False) == (f"user:{key[0]}/{key[1]}" in admins)
