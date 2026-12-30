"""Every way OpenFGA can fail must end in an exception, never in an allow or a partial answer."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from rbac_authz import AuthzUnavailable, OpenFGA, Principal, load_model

MAYA = Principal(tenant_id="meridian", user_id="maya")
Handler = Callable[[httpx.Request], httpx.Response]


def fga(handler: Any, deadline_s: float = 3.0) -> OpenFGA:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fga")
    return OpenFGA(http, "store", "model", deadline_s=deadline_s)


def allow_all(request: httpx.Request) -> httpx.Response:
    checks = json.loads(request.content)["checks"]
    return httpx.Response(200, json={"result": {c["correlation_id"]: {"allowed": True}
                                                for c in checks}})  # fmt: skip


def answer(status: int = 200, **kwargs: Any) -> Handler:
    return lambda _: httpx.Response(status, **kwargs)


def refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        refuse,
        answer(500, json={}),
        answer(429, json={}),
        answer(401, json={}),
        answer(200, content=b"<html>"),
        answer(200, json=[]),
        answer(200, json={}),
        answer(200, json={"result": {}}),
        answer(200, json={"result": {"0": {"allowed": "true"}}}),
        answer(200, json={"result": {"0": {"allowed": True, "error": {"message": "x"}}}}),
        answer(200, json={"result": {"0": {"allowed": True}}}),  # the second check is missing
    ],
)
async def test_any_failure_gives_no_decision(handler: Handler) -> None:
    with pytest.raises(AuthzUnavailable):
        await fga(handler).viewable_documents(MAYA, ["a", "b"])


async def test_a_slow_server_hits_the_deadline() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return allow_all(request)

    with pytest.raises(AuthzUnavailable, match="deadline"):
        await fga(slow, deadline_s=0.05).viewable_documents(MAYA, ["a"])


async def test_one_failed_batch_discards_the_others() -> None:
    def second_batch_fails(request: httpx.Request) -> httpx.Response:
        first = json.loads(request.content)["checks"][0]["tuple_key"]["object"]
        return allow_all(request) if first.endswith("/d0") else httpx.Response(500)

    with pytest.raises(AuthzUnavailable):
        await fga(second_batch_fails).viewable_documents(MAYA, [f"d{n}" for n in range(60)])


async def test_checks_are_deduplicated_batched_and_strongly_consistent() -> None:
    sent: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return allow_all(request)

    ids = [f"d{n}" for n in range(120)]
    assert await fga(record).viewable_documents(MAYA, ids + ids) == set(ids)
    assert sorted(len(body["checks"]) for body in sent) == [20, 50, 50]
    assert {body["consistency"] for body in sent} == {"HIGHER_CONSISTENCY"}
    objects = [c["tuple_key"]["object"] for body in sent for c in body["checks"]]
    assert all(o.startswith("document:meridian/") for o in objects)


@pytest.mark.parametrize("bad", ["", "orbit/rfc-042", "a b", "x#member", "A", "a:b"])
async def test_an_id_cannot_reach_another_tenant(bad: str) -> None:
    with pytest.raises(ValueError):
        await fga(allow_all).viewable_documents(MAYA, [bad])
    with pytest.raises(ValidationError):
        Principal(tenant_id=bad, user_id="u")


def test_the_model_requires_tenant_membership_and_applies_exclusions() -> None:
    types = {t["type"]: t for t in load_model()["type_definitions"]}
    viewer = types["document"]["relations"]["viewer"]
    assert viewer["difference"]["subtract"] == {
        "computedUserset": {"relation": "restricted_exclude"}
    }
    assert len(viewer["difference"]["base"]["intersection"]["child"]) == 2


async def test_read_follows_every_page() -> None:
    def pages(request: httpx.Request) -> httpx.Response:
        token = json.loads(request.content)["continuation_token"]
        key = {"user": f"user:m/{token or 'a'}", "relation": "member", "object": "team:m/t"}
        return httpx.Response(
            200, json={"tuples": [{"key": key}], "continuation_token": "" if token else "b"}
        )

    assert [t.user for t in await fga(pages).read("team:m/t")] == ["user:m/a", "user:m/b"]


@pytest.mark.parametrize(
    "handler",
    [
        refuse,
        answer(500, json={}),
        answer(200, json={}),
        answer(200, json={"tuples": []}),
        answer(200, json={"tuples": [{}], "continuation_token": ""}),
    ],
)
async def test_a_failed_read_returns_no_tuples(handler: Handler) -> None:
    with pytest.raises(AuthzUnavailable):
        await fga(handler).read("team:m/t", "member")
