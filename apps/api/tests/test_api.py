"""The API's own behaviour, on fakes."""

import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr, ValidationError
from rbac_acl.types import AclInvalid, AclStatus
from rbac_api import Settings, create_app
from rbac_api.auth import InvalidToken, JwtVerifier
from rbac_api.fakes import SECRET_DOC, SECRET_TEXT, FakeWorld
from rbac_api.ratelimit import RateLimiter
from rbac_api.tokens import mint
from rbac_authz import AuthzUnavailable
from rbac_domain import QueryOutcome
from rbac_retrieval import RetrievalError, RetrievalTimeout

SETTINGS = Settings(jwt_secret=SecretStr("k" * 40), rate_burst=1000, rate_per_minute=60_000)
QUESTION = "what happened to the zanzibar-marker key?"


def auth(user: str = "sec-lead", tenant: str = "meridian-eng", **claims: object) -> dict[str, str]:
    token = mint(SETTINGS, tenant, user, SETTINGS.jwt_audience, claims=claims)
    return {"Authorization": f"Bearer {token}"}


def client_for(
    world: FakeWorld, settings: Settings = SETTINGS, peer: str = "127.0.0.1", **kwargs: Any
) -> httpx.AsyncClient:
    app = create_app(world.services(), settings, **kwargs)
    transport = httpx.ASGITransport(app=app, client=(peer, 50000), raise_app_exceptions=True)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000")


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture
async def client(world: FakeWorld) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(world) as http:
        yield http


async def test_query_answers_and_abstains(client: httpx.AsyncClient) -> None:
    answered = await client.post("/query", json={"question": QUESTION}, headers=auth())
    assert answered.status_code == 200
    assert answered.json()["outcome"] == "ANSWERED"
    assert answered.json()["request_id"] == answered.headers["x-request-id"]
    assert answered.headers["cache-control"] == "no-store"
    other = await client.post("/query", json={"question": QUESTION}, headers=auth("dev-maya"))
    assert other.json()["outcome"] == "ABSTAINED_INSUFFICIENT_EVIDENCE"
    assert SECRET_DOC not in other.text and SECRET_TEXT not in other.text


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer nonsense"},
        {"Authorization": "Basic abc"},
        auth(aud="someone-else"),
        auth(aud=["rbac-api", "another"]),
        auth(iss="https://evil.test"),
        auth(exp=1),
        auth(exp=None),
        auth(aud=None),
        auth(tenant_id=None),
        auth(sub="../x"),
        auth(exp=2**40),
        {"X-Test-Principal": "meridian-eng/sec-lead"},
    ],
)
async def test_bad_identity_is_401_and_reaches_nothing(
    world: FakeWorld, client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.post("/query", json={"question": QUESTION}, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"
    assert world.fail.calls == []


async def test_unsigned_and_wrong_key_tokens_are_refused() -> None:
    claims = jwt.decode(auth()["Authorization"][7:], options={"verify_signature": False})
    verifier = JwtVerifier.from_settings(SETTINGS, SETTINGS.jwt_audience)
    for token in (
        jwt.encode(claims, key="", algorithm="none"),
        jwt.encode(claims, "x" * 40, algorithm="HS256"),
        jwt.encode(claims, "k" * 64, algorithm="HS512"),
    ):
        with pytest.raises(InvalidToken):
            await verifier.verify(token)


async def test_an_asymmetric_key_resolver_works() -> None:
    """The JWKS path: the same verifier with a public key per token."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = JwtVerifier("iss", "aud", "RS256", lambda _: private.public_key())
    claims = {"iss": "iss", "aud": "aud", "sub": "u", "tenant_id": "t", "iat": 2**31 - 100}
    with pytest.raises(InvalidToken):  # HS256 is not accepted, whatever it is signed with
        await verifier.verify(jwt.encode(claims | {"exp": 2**31}, "k" * 40, algorithm="HS256"))
    now = jwt.decode(auth()["Authorization"][7:], options={"verify_signature": False})["iat"]
    token = jwt.encode(claims | {"iat": now, "exp": now + 60}, private, algorithm="RS256")
    assert (await verifier.verify(token)).principal.ref == "user:t/u"


async def test_identity_in_the_body_is_refused(world: FakeWorld, client: httpx.AsyncClient) -> None:
    body = {"question": QUESTION, "user_id": "sec-lead"}
    response = await client.post("/query", json=body, headers=auth("dev-maya"))
    assert response.status_code == 422
    assert "zanzibar-marker" not in response.text
    assert world.fail.calls == []


async def test_test_principal_only_with_the_flag_on_loopback(world: FakeWorld) -> None:
    settings = SETTINGS.model_copy(update={"dev_test_principal": True})
    header = {"X-Test-Principal": "meridian-eng/sec-lead"}
    body = {"question": QUESTION}
    async with client_for(world, settings) as http:
        assert (await http.post("/query", json=body, headers=header)).status_code == 200
        for extra in (auth(), {"X-Forwarded-For": "10.0.0.1"}, {"Host": "evil.example"}):
            response = await http.post("/query", json=body, headers=header | extra)
            assert response.status_code == 401, extra
    async with client_for(world, settings, peer="10.0.0.5") as http:
        assert (await http.post("/query", json=body, headers=header)).status_code == 401


def test_dev_flag_needs_a_loopback_bind_and_secrets_are_checked() -> None:
    secret = SecretStr("k" * 40)
    for bad in (
        {"jwt_secret": secret, "dev_test_principal": True, "host": "0.0.0.0"},  # noqa: S104
        {"jwt_secret": SecretStr("short")},
        {},
        {"jwt_secret": secret, "jwt_algorithm": "none"},
        {"jwt_jwks_url": "https://i.test/jwks", "jwt_algorithm": "HS256"},
    ):
        with pytest.raises(ValidationError):
            Settings.model_validate(bad)
    assert Settings(jwt_jwks_url="https://i.test/jwks").algorithm == "RS256"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (AuthzUnavailable(SECRET_TEXT), 503, "AUTHZ_UNAVAILABLE"),
        (RetrievalError(SECRET_TEXT), 503, "UNAVAILABLE"),
        (RetrievalTimeout(SECRET_TEXT), 504, "TIMEOUT"),
        (psycopg.OperationalError(SECRET_TEXT), 503, "UNAVAILABLE"),
        (RuntimeError(SECRET_TEXT), 500, "INTERNAL"),
    ],
)
async def test_failures_carry_a_code_and_nothing_else(
    world: FakeWorld,
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    status: int,
    code: str,
) -> None:
    world.fail.error = error
    caplog.set_level(logging.DEBUG)
    for method, path, body in (
        ("POST", "/query", {"question": QUESTION}),
        ("GET", f"/documents/{SECRET_DOC}", None),
    ):
        response = await client.request(method, path, json=body, headers=auth())
        assert response.status_code == status
        assert response.json() == {
            "request_id": response.headers["x-request-id"],
            "error": {"code": code, "message": response.json()["error"]["message"]},
        }
        assert SECRET_TEXT not in response.text
    assert SECRET_TEXT not in caplog.text and "zanzibar-marker" not in caplog.text


async def test_an_authz_outcome_is_also_503(world: FakeWorld, client: httpx.AsyncClient) -> None:
    world.outcome = QueryOutcome.AUTHZ_UNAVAILABLE
    response = await client.post("/query", json={"question": QUESTION}, headers=auth())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTHZ_UNAVAILABLE"


async def test_logs_have_ids_but_no_question_or_text(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="rbac_api")
    await client.post("/query", json={"question": QUESTION}, headers=auth())
    await client.get("/no/zanzibar-marker", headers=auth())
    events = [json.loads(r.message) for r in caplog.records if r.name == "rbac_api"]
    request = next(e for e in events if e["event"] == "request")
    assert request["user_id"] == "sec-lead" and request["outcome"] == "ANSWERED"
    # The test client logs the URLs it calls; only our own lines are the subject here.
    assert all("zanzibar-marker" not in r.message for r in caplog.records if r.name == "rbac_api")
    assert SECRET_TEXT not in caplog.text


async def test_denied_and_missing_documents_look_the_same(client: httpx.AsyncClient) -> None:
    allowed = await client.get(f"/documents/{SECRET_DOC}", headers=auth())
    assert allowed.status_code == 200
    assert allowed.json()["sections"][0]["text"] == SECRET_TEXT
    assert set(allowed.json()) == {"doc_id", "title", "sections", "superseded_by"}
    assert allowed.json()["superseded_by"] is None
    seen = []
    for doc_id in (SECRET_DOC, "no-such-document", "NOT_AN_ID"):
        response = await client.get(f"/documents/{doc_id}", headers=auth("dev-maya"))
        body = response.json()
        body.pop("request_id")
        headers = {k: v for k, v in response.headers.items() if k != "x-request-id"}
        seen.append((response.status_code, body, headers))
    assert seen[0][0] == 404 and seen[0] == seen[1] == seen[2]


GRANT = {
    "op": "GRANT",
    "tuple_key": {
        "user": "user:meridian-eng/dev-maya",
        "relation": "direct_viewer",
        "object": "document:meridian-eng/sec-postmortem-014",
    },
}


async def test_acl_and_audit_are_for_admins(world: FakeWorld, client: httpx.AsyncClient) -> None:
    for method, path, body in (("POST", "/acl", GRANT), ("GET", "/audit", None)):
        response = await client.request(method, path, json=body, headers=auth("dev-maya"))
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
    changed = await client.post("/acl", json=GRANT, headers=auth("admin-ada"))
    assert changed.status_code == 200 and changed.json()["status"] == "SYNCED"
    world.status = AclStatus.PENDING_SYNC
    assert (await client.post("/acl", json=GRANT, headers=auth("admin-ada"))).status_code == 202
    audit = await client.get("/audit?limit=1", headers=auth("admin-ada"))
    assert [r["seq"] for r in audit.json()["records"]] == [2]
    assert audit.json()["uploads"] == []
    added = await client.post("/documents", json=DOCUMENT, headers=auth("admin-ada"))
    assert added.status_code == 202
    uploads = (await client.get("/audit", headers=auth("admin-ada"))).json()["uploads"]
    assert [u["doc_id"] for u in uploads] == ["rfc-999"]
    assert "content" not in uploads[0]
    assert (await client.get("/audit?limit=0", headers=auth("admin-ada"))).status_code == 422
    world.fail.error = AclInvalid(SECRET_TEXT)
    refused = await client.post("/acl", json=GRANT, headers=auth("admin-ada"))
    assert refused.status_code == 422 and SECRET_TEXT not in refused.text


DOCUMENT = {
    "doc_id": "rfc-999",
    "title": "A title",
    "folder_id": "architecture.rfcs",
    "tier": "TEAM_CONFIDENTIAL",
    "content": "# A title\n\nbody\n",
}


async def test_documents_are_registered_then_queued_in_the_callers_tenant(
    world: FakeWorld, client: httpx.AsyncClient
) -> None:
    denied = await client.post("/documents", json=DOCUMENT, headers=auth("dev-maya"))
    assert denied.status_code == 403 and not world.submitted and not world.registered
    foreign = DOCUMENT | {"tenant_id": "orbit-labs"}
    refused = await client.post("/documents", json=foreign, headers=auth("admin-ada"))
    assert refused.status_code == 422 and not world.submitted
    accepted = await client.post("/documents", json=DOCUMENT, headers=auth("admin-ada"))
    assert accepted.status_code == 202
    assert accepted.json() == {"doc_id": "rfc-999", "job_id": "job-1", "state": "PENDING_INGEST"}
    assert [d.tenant_id for d in world.registered + world.submitted] == ["meridian-eng"] * 2
    assert [name for name, _ in world.fail.calls][-4:] == [
        "require_admin",
        "require_admin",
        "reserve",
        "submit",
    ]
    assert world.numbers == [1]  # the number taken at acceptance is the one queued


async def test_size_limits(world: FakeWorld) -> None:
    settings = SETTINGS.model_copy(update={"max_document_bytes": 100, "max_body_bytes": 1000})
    admin = auth("admin-ada")
    async with client_for(world, settings) as http:
        big = DOCUMENT | {"content": "x" * 101}
        assert (await http.post("/documents", json=big, headers=admin)).status_code == 413
        huge = DOCUMENT | {"content": "x" * 5000}
        assert (await http.post("/documents", json=huge, headers=admin)).status_code == 413
        long = {"question": "q" * 2000}
        assert (await http.post("/query", json=long, headers=admin)).status_code == 413

        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(20):
                yield b"x" * 100

        response = await http.post("/query", content=chunks(), headers=admin)
        assert response.status_code == 413
    assert not world.submitted


async def test_rate_limit_is_per_principal(world: FakeWorld) -> None:
    now = [0.0]
    limiter = RateLimiter(60, 2, clock=lambda: now[0])
    async with client_for(world, limiter=limiter) as http:

        async def ask(user: str) -> httpx.Response:
            return await http.post("/query", json={"question": "q"}, headers=auth(user))

        assert [(await ask("sec-lead")).status_code for _ in range(3)] == [200, 200, 429]
        assert (await ask("dev-maya")).status_code == 200
        assert (await ask("sec-lead")).headers["retry-after"] == "1"
        now[0] = 1.0
        assert (await ask("sec-lead")).status_code == 200


async def test_health_and_readiness(world: FakeWorld) -> None:
    async def up() -> None:
        return None

    async def down() -> None:
        raise ConnectionError(SECRET_TEXT)

    services = world.services()
    object.__setattr__(services, "probes", {"openfga": down, "qdrant": up})
    transport = httpx.ASGITransport(app=create_app(services, SETTINGS))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        assert (await http.get("/healthz")).json()["status"] == "ok"
        ready = await http.get("/readyz")
    assert ready.status_code == 503
    assert ready.json()["checks"] == {"openfga": "unavailable", "qdrant": "ok"}


async def test_taking_access_away_has_its_own_allowance(world: FakeWorld) -> None:
    async with client_for(
        world,
        limiter=RateLimiter(60, 1, clock=lambda: 0.0),
        revocation_limiter=RateLimiter(60, 3, clock=lambda: 0.0),
    ) as http:

        async def change(op: str, relation: str, user: str = "admin-ada") -> int:
            key = {
                "user": "user:meridian-eng/dev-maya",
                "relation": relation,
                "object": "document:meridian-eng/sec-postmortem-014",
            }
            body = {"op": op, "tuple_key": key}
            return (await http.post("/acl", json=body, headers=auth(user))).status_code

        assert await change("GRANT", "direct_viewer") == 200
        assert await change("GRANT", "direct_viewer") == 429  # the ordinary allowance is used up
        assert await change("REVOKE", "restricted_exclude") == 429  # that one gives access
        assert await change("REVOKE", "direct_viewer") == 200
        assert await change("GRANT", "restricted_exclude") == 200  # takes access away
        assert await change("REVOKE", "member") == 200
        assert await change("REVOKE", "member") == 429
        # Someone else is refused before anything is changed, and has their own bucket.
        before = len(world.records)
        assert await change("REVOKE", "member", "dev-maya") == 403
        assert len(world.records) == before


@pytest.mark.parametrize(
    "url",
    [
        "http://keys.example/jwks",
        "http://127.0.0.1@keys.example/jwks",
        "http://10.0.0.5/jwks",
        "ftp://127.0.0.1/jwks",
        "file:///etc/jwks",
        "https:///jwks",
    ],
)
def test_keys_are_fetched_over_https_unless_on_loopback(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(jwt_jwks_url=url)
    Settings(jwt_jwks_url="https://keys.example/jwks")
    Settings(jwt_jwks_url="http://localhost:9000/jwks")


@pytest.mark.parametrize("status", [200, 500])
async def test_unknown_key_ids_cannot_cause_repeated_fetches(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key())) | {"kid": "current", "use": "sig"}
    fetches: list[str] = []

    class KeyServer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            fetches.append(self.path)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({"keys": [jwk]}).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), KeyServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        settings = Settings(jwt_jwks_url=f"http://127.0.0.1:{server.server_port}/jwks")
        verifier = JwtVerifier.from_settings(settings, "rbac-api")
        now = int(time.time())
        claims = {"iss": settings.jwt_issuer, "aud": "rbac-api", "sub": "u", "tenant_id": "t"}

        def signed(kid: str) -> str:
            return jwt.encode(
                claims | {"iat": now, "exp": now + 60},
                private,
                algorithm="RS256",
                headers={"kid": kid},
            )

        if status == 200:
            assert (await verifier.verify(signed("current"))).principal.ref == "user:t/u"
        for n in range(20):
            with pytest.raises(InvalidToken):
                await verifier.verify(signed(f"made-up-{n}"))
        assert len(fetches) == 1
        if status == 200:  # the known key still works
            await verifier.verify(signed("current"))
    finally:
        server.shutdown()
        server.server_close()


async def test_upload_status_is_for_admins_of_the_tenant_only(
    world: FakeWorld, client: httpx.AsyncClient
) -> None:
    url = f"/documents/{DOCUMENT['doc_id']}/status"
    assert (await client.get(url, headers=auth("admin-ada"))).status_code == 404
    await client.post("/documents", json=DOCUMENT, headers=auth("admin-ada"))
    found = await client.get(url, headers=auth("admin-ada"))
    assert found.status_code == 200 and found.json()["state"] == "PENDING_INGEST"
    assert "content" not in found.json()
    looked_up = len(world.fail.calls)
    assert (await client.get(url, headers=auth("dev-maya"))).status_code == 403
    assert not [c for c in world.fail.calls[looked_up:] if c[0] == "registry_get"]
    assert (await client.get(url)).status_code == 401
