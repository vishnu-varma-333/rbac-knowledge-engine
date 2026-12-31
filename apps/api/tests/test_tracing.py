"""Langfuse tracing: ids, scores and times only, off unless set, and never in the way.

The server is a stand-in transport; nothing here has run against a real Langfuse.
"""

import asyncio
import base64
import json
from collections.abc import Collection, Sequence
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from rbac_api import Settings
from rbac_api.tracing import MAX_PENDING, PATH, TracedAnswering, TracedRetriever, tracer
from rbac_authz import AuthzUnavailable, Principal
from rbac_grounding import AnswerService
from rbac_grounding.fake import FakeModel, readable
from rbac_retrieval import (
    RetrievalConfig,
    RetrievalResult,
    RetrievalStats,
    RetrievedChunk,
    SupersededNote,
)

WHO = Principal(tenant_id="alpha", user_id="maya")
QUESTION = "what is the QUESTIONMARKER retention period?"
SECRETS = ("QUESTIONMARKER", "TEXTMARKER", "TITLEMARKER", "HEADINGMARKER", "headingmarker")


class Retriever:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.chunk = RetrievedChunk(
            tenant_id="alpha",
            doc_id="rfc-1",
            chunk_id="chunk-1",
            section_anchor="headingmarker",
            heading_path=("HEADINGMARKER",),
            title="TITLEMARKER",
            text="The TEXTMARKER retention period is thirty days.",
            start_line=1,
            end_line=1,
            score=1.5,
        )

    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        if self.error:
            raise self.error
        stats = RetrievalStats(
            candidates_seen=1,
            documents_checked=1,
            documents_denied=0,
            stale_dropped=0,
            refills=0,
            starved=False,
            timings_ms={"total": 12.34},
        )
        return RetrievalResult(chunks=(self.chunk,), stats=stats)

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        return ()

    async def unchanged(
        self,
        principal: Principal,
        chunks: Sequence[RetrievedChunk],
        *,
        include_superseded: bool = False,
        also: Collection[str] = (),
    ) -> bool:
        return True


def answering(retriever: Any) -> AnswerService:
    config = RetrievalConfig(rerank=False)
    return AnswerService(retriever, FakeModel(readable), config=config, score_floor=None)


def spans(request: httpx.Request) -> list[dict[str, Any]]:
    body = json.loads(request.content)
    found: list[dict[str, Any]] = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    return found


def attributes(span: dict[str, Any]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


async def test_an_answer_is_traced_without_any_text() -> None:
    sent: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    async with tracer(
        "http://127.0.0.1:13000", "pk", "sk", transport=httpx.MockTransport(server)
    ) as traces:
        service = TracedAnswering(answering(TracedRetriever(Retriever(), traces)), traces)
        response = await service.answer(WHO, QUESTION)
    assert response.claims, "the answer must quote the chunk for this test to mean anything"

    (request,) = sent
    assert request.url.path == PATH
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"pk:sk").decode()
    for marker in SECRETS:
        assert marker not in request.content.decode()
    root, child = spans(request)
    assert (root["name"], child["name"]) == ("answer", "retrieve")
    assert child["parentSpanId"] == root["spanId"] and child["traceId"] == root["traceId"]
    top, found = attributes(root), attributes(child)
    assert top["user.id"] == WHO.ref
    assert top["langfuse.observation.metadata.outcome"] == response.outcome.value
    assert json.loads(top["langfuse.observation.metadata.cited_chunk_ids"]) == ["chunk-1"]
    assert json.loads(found["langfuse.observation.metadata.hits"]) == [
        {"doc_id": "rfc-1", "chunk_id": "chunk-1", "score": 1.5}
    ]
    assert json.loads(found["langfuse.observation.metadata.timings_ms"]) == {"total": 12.3}


async def test_a_failed_answer_records_the_error_type_only() -> None:
    sent: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    retriever = Retriever()
    retriever.error = AuthzUnavailable("TEXTMARKER")
    async with tracer("http://127.0.0.1:1", "pk", "sk", transport=httpx.MockTransport(server)) as t:
        service = TracedAnswering(answering(TracedRetriever(retriever, t)), t)
        with pytest.raises(AuthzUnavailable):
            await service.answer(WHO, QUESTION)
    (request,) = sent
    assert not any(marker in request.content.decode() for marker in SECRETS)
    assert attributes(spans(request)[0])["langfuse.observation.metadata.error"] == (
        "AuthzUnavailable"
    )


@pytest.mark.parametrize("failure", ["refused", "500", "broken"])
async def test_a_tracing_failure_never_reaches_the_request(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    def server(request: httpx.Request) -> httpx.Response:
        if failure == "refused":
            raise httpx.ConnectError("TEXTMARKER")
        if failure == "broken":
            raise RuntimeError("TEXTMARKER")
        return httpx.Response(500)

    async with tracer("http://127.0.0.1:1", "pk", "sk", transport=httpx.MockTransport(server)) as t:
        service = TracedAnswering(answering(TracedRetriever(Retriever(), t)), t)
        assert (await service.answer(WHO, QUESTION)).claims
    assert "trace" in caplog.text and "TEXTMARKER" not in caplog.text


async def test_a_slow_server_neither_delays_requests_nor_piles_up() -> None:
    started: list[int] = []

    async def server(request: httpx.Request) -> httpx.Response:
        started.append(1)
        await asyncio.sleep(60)
        return httpx.Response(200)

    async with asyncio.timeout(20):
        async with tracer(
            "http://127.0.0.1:1", "pk", "sk", transport=httpx.MockTransport(server)
        ) as traces:
            search = TracedRetriever(Retriever(), traces)
            for _ in range(MAX_PENDING + 10):
                await search.retrieve(WHO, QUESTION, RetrievalConfig())
            await asyncio.sleep(0)
    assert len(started) == MAX_PENDING


def test_tracing_is_off_unless_fully_and_safely_configured() -> None:
    secret = SecretStr("k" * 40)
    assert Settings(jwt_secret=secret).langfuse_url is None
    keys: dict[str, Any] = {"langfuse_public_key": "pk", "langfuse_secret_key": SecretStr("sk")}
    Settings(jwt_secret=secret, langfuse_url="http://127.0.0.1:13000", **keys)
    Settings(jwt_secret=secret, langfuse_url="https://traces.example.test", **keys)
    for bad in (
        {"langfuse_url": "http://127.0.0.1:13000"},
        keys,
        {"langfuse_url": "http://traces.example.test", **keys},
    ):
        with pytest.raises(ValidationError):
            Settings(jwt_secret=secret, **bad)
