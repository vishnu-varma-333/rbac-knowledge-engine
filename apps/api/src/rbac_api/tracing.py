"""Optional traces to Langfuse, over its OpenTelemetry HTTP endpoint. Off unless configured.

What leaves the process is built here from an explicit list of fields: ids, scores, counts,
stage times, outcome codes and exception type names. Never a question, a quote, chunk text, a
title or a heading (section anchors are made from headings, so they are left out), and nothing
about what was denied. There is no SDK and no auto-instrumentation that could capture more.

Sending happens in the background with a short deadline. When too many sends are waiting,
traces are dropped. No failure here reaches a request.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from rbac_authz import Principal
from rbac_grounding import GroundingRetriever
from rbac_grounding.types import Answering, QueryResponse
from rbac_retrieval import RetrievalConfig, RetrievalResult, RetrievedChunk, SupersededNote

log = logging.getLogger("rbac_api")

PATH = "/api/public/otel/v1/traces"
TIMEOUT_S = 2.0
MAX_PENDING = 64

Span = dict[str, Any]

# The spans of the answer being made in this task, if there is one.
_current: ContextVar[list[Span] | None] = ContextVar("rbac_trace", default=None)


def _value(value: object) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": value if isinstance(value, str) else json.dumps(value)}


def _attributes(fields: dict[str, object]) -> list[dict[str, Any]]:
    return [{"key": key, "value": _value(value)} for key, value in fields.items()]


def _span(name: str, kind: str, started_ns: int, **metadata: object) -> Span:
    fields: dict[str, object] = {"langfuse.observation.type": kind}
    fields |= {f"langfuse.observation.metadata.{key}": value for key, value in metadata.items()}
    return {
        "spanId": uuid.uuid4().hex[:16],
        "name": name,
        "kind": 1,
        "startTimeUnixNano": str(started_ns),
        "endTimeUnixNano": str(time.time_ns()),
        "attributes": _attributes(fields),
    }


class Tracer:
    def __init__(self, http: httpx.AsyncClient) -> None:
        """http carries the base URL, the credentials and the timeout."""
        self._http = http
        self._pending: set[asyncio.Task[None]] = set()

    def send(self, principal: Principal, root: Span, children: Sequence[Span] = ()) -> None:
        """Returns at once and never raises."""
        try:
            if len(self._pending) >= MAX_PENDING:
                log.warning("trace dropped: too many waiting")
                return
            trace_id = uuid.uuid4().hex
            trace = _attributes(
                {
                    "langfuse.trace.name": root["name"],
                    "user.id": principal.ref,
                    "langfuse.trace.metadata.tenant_id": principal.tenant_id,
                }
            )
            spans = [
                span
                | {"traceId": trace_id, "attributes": span["attributes"] + trace}
                | ({} if span is root else {"parentSpanId": root["spanId"]})
                for span in (root, *children)
            ]
            service = _attributes({"service.name": "rbac-knowledge-engine"})
            body = {
                "resourceSpans": [
                    {
                        "resource": {"attributes": service},
                        "scopeSpans": [{"scope": {"name": "rbac_api.tracing"}, "spans": spans}],
                    }
                ]
            }
            task = asyncio.create_task(self._post(body))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)
        except Exception as error:
            log.warning("trace not sent: %s", type(error).__name__)

    async def _post(self, body: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(TIMEOUT_S):
                response = await self._http.post(PATH, json=body)
            if response.status_code >= 300:
                log.warning("trace refused: %d", response.status_code)
        except Exception as error:
            log.warning("trace not sent: %s", type(error).__name__)

    async def flush(self) -> None:
        """Wait a little for what is being sent, then give up on it."""
        if self._pending:
            _, late = await asyncio.wait(self._pending, timeout=TIMEOUT_S)
            for task in late:
                task.cancel()


@asynccontextmanager
async def tracer(
    url: str, public_key: str, secret_key: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[Tracer]:
    async with httpx.AsyncClient(
        base_url=url,
        auth=(public_key, secret_key),
        headers={"x-langfuse-ingestion-version": "4"},
        timeout=TIMEOUT_S,
        transport=transport,
    ) as http:
        built = Tracer(http)
        try:
            yield built
        finally:
            await built.flush()


def _retrieval_span(started_ns: int, result: RetrievalResult) -> Span:
    return _span(
        "retrieve",
        "retriever",
        started_ns,
        hits=[
            {"doc_id": c.doc_id, "chunk_id": c.chunk_id, "score": c.score} for c in result.chunks
        ],
        timings_ms={k: round(v, 1) for k, v in result.stats.timings_ms.items()},
    )


class TracedRetriever:
    """A GroundingRetriever that records each retrieval."""

    def __init__(self, inner: GroundingRetriever, traces: Tracer) -> None:
        self._inner = inner
        self._traces = traces

    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        started = time.time_ns()
        result = await self._inner.retrieve(principal, query, config)
        try:
            span = _retrieval_span(started, result)
            spans = _current.get()
            if spans is None:
                self._traces.send(principal, span)  # a search on its own
            else:
                spans.append(span)
        except Exception as error:
            log.warning("trace not built: %s", type(error).__name__)
        return result

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        return await self._inner.replaced(principal, doc_ids)

    async def unchanged(
        self,
        principal: Principal,
        chunks: Sequence[RetrievedChunk],
        *,
        include_superseded: bool = False,
        also: Collection[str] = (),
    ) -> bool:
        return await self._inner.unchanged(
            principal, chunks, include_superseded=include_superseded, also=also
        )


class TracedAnswering:
    """Records each answer, with its retrieval underneath."""

    def __init__(self, inner: Answering, traces: Tracer) -> None:
        self._inner = inner
        self._traces = traces

    async def answer(self, principal: Principal, question: str) -> QueryResponse:
        started = time.time_ns()
        spans: list[Span] = []
        token = _current.set(spans)
        response: QueryResponse | None = None
        failure = "cancelled"
        try:
            response = await self._inner.answer(principal, question)
            return response
        except Exception as error:
            failure = type(error).__name__
            raise
        finally:
            _current.reset(token)
            self._record(principal, started, spans, response, failure)

    def _record(
        self,
        principal: Principal,
        started_ns: int,
        spans: list[Span],
        response: QueryResponse | None,
        failure: str,
    ) -> None:
        try:
            if response is None:
                root = _span("answer", "chain", started_ns, error=failure)
            else:
                root = _span(
                    "answer",
                    "chain",
                    started_ns,
                    answer_id=response.request_id,
                    outcome=response.outcome.value,
                    cited_chunk_ids=sorted(
                        {c.chunk_id for claim in response.claims for c in claim.citations}
                    ),
                )
            self._traces.send(principal, root, spans)
        except Exception as error:
            log.warning("trace not built: %s", type(error).__name__)
