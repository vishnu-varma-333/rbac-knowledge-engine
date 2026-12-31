"""The HTTP API. Build it with create_app(services, settings)."""

import asyncio
import logging
import math
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from qdrant_client.http.exceptions import ApiException, ResponseHandlingException
from rbac_acl.tuples import narrows
from rbac_acl.types import AclForbidden, AclInvalid, AclOp, AclRecord, AclStatus, UploadRecord
from rbac_authz import AuthzUnavailable, Principal, TupleKey
from rbac_domain import DocumentSource, Id, IngestState, QueryOutcome, Tier
from rbac_grounding import AnswerUnavailable
from rbac_grounding.types import QueryResponse
from rbac_retrieval import RetrievalError
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

from rbac_api import leak_report, logs
from rbac_api.admin import AccessOverview
from rbac_api.auth import InvalidToken, JwtVerifier
from rbac_api.config import LOOPBACK_HOSTS, Settings
from rbac_api.denials import Denial, surface
from rbac_api.documents import DocumentView
from rbac_api.errors import MESSAGES, ApiError, code_for
from rbac_api.middleware import RequestMiddleware, error_body
from rbac_api.ratelimit import RateLimiter
from rbac_api.services import Probe, Services
from rbac_api.status import DocumentStatus
from rbac_api.trace import Trace, trace_of

TEST_PRINCIPAL_HEADER = "x-test-principal"
PROBE_TIMEOUT_S = 3.0
MAX_QUESTION_CHARS = 2000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class QueryRequest(_Body):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS, pattern=r"\S")


class TupleInput(_Body):
    user: str = Field(min_length=1, max_length=256)
    relation: str = Field(min_length=1, max_length=64)
    object: str = Field(min_length=1, max_length=256)


class AclRequest(_Body):
    op: AclOp
    tuple_key: TupleInput


class DocumentRequest(_Body):
    """A DocumentSource without the tenant, which is the caller's."""

    doc_id: Id
    title: str = Field(min_length=1, max_length=512)
    folder_id: Id
    tier: Tier
    content: str = Field(min_length=1)
    supersedes_doc_id: Id | None = None
    revision: int = Field(default=0, ge=0, le=2**62)


class DocumentAccepted(BaseModel):
    doc_id: str
    job_id: str
    state: IngestState = IngestState.PENDING_INGEST


class AuditLog(BaseModel):
    records: tuple[AclRecord, ...]
    uploads: tuple[UploadRecord, ...]
    denials: tuple[Denial, ...] = ()
    """Refused documents, latest first. See rbac_api.denials for what counts."""
    leak_tests: leak_report.LeakReport | None = None
    """The eval suite's last summary. None: there is none on this server."""


class Health(BaseModel):
    status: str
    checks: dict[str, str] = Field(default_factory=dict)


def _local_request(request: Request) -> bool:
    """Whether it came over loopback, directly: not through a proxy or a rebound DNS name."""
    server = request.scope.get("server")
    client = request.client
    return (
        client is not None
        and client.host in LOOPBACK_HOSTS
        and server is not None
        and server[0] in LOOPBACK_HOSTS
        and request.url.hostname in LOOPBACK_HOSTS
        and not any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-real-ip"))
    )


def create_app(
    services: Services,
    settings: Settings,
    *,
    verifier: JwtVerifier | None = None,
    limiter: RateLimiter | None = None,
    revocation_limiter: RateLimiter | None = None,
) -> FastAPI:
    tokens = verifier or JwtVerifier.from_settings(settings, settings.jwt_audience)
    limits = limiter or RateLimiter(settings.rate_per_minute, settings.rate_burst)
    revocations = revocation_limiter or RateLimiter(
        settings.revocation_rate_per_minute, settings.revocation_rate_burst
    )
    # No interactive docs: they load scripts from a CDN.
    app = FastAPI(title="rbac-knowledge-engine", docs_url=None, redoc_url=None)

    def body_limit(path: str) -> int:
        if path.rstrip("/") == "/documents":
            # JSON escaping can grow the content.
            return settings.max_document_bytes * 2 + settings.max_body_bytes
        return settings.max_body_bytes

    app.add_middleware(RequestMiddleware, body_limit=body_limit)

    def error(request: Request, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
        request.state.error = code
        return JSONResponse(
            error_body(request.state.request_id, code), MESSAGES[code][0], headers=headers
        )

    async def known(request: Request, exception: Exception) -> JSONResponse:
        code = code_for(exception)
        if MESSAGES[code][0] >= 500:
            logs.event(
                "dependency_failed",
                logging.ERROR,
                request_id=request.state.request_id,
                error_type=type(exception).__name__,
            )
        headers = exception.headers if isinstance(exception, ApiError) else None
        return error(request, code, headers)

    for kind in (
        ApiError,
        AuthzUnavailable,
        AclForbidden,
        AclInvalid,
        RetrievalError,
        AnswerUnavailable,
        TimeoutError,
        psycopg.OperationalError,
        RedisError,
        ApiException,
        ResponseHandlingException,
    ):
        app.add_exception_handler(kind, known)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, _: RequestValidationError) -> JSONResponse:
        # The default echoes the rejected input back.
        return error(request, "INVALID_REQUEST")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exception: HTTPException) -> JSONResponse:
        codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        return error(request, codes.get(exception.status_code, "INVALID_REQUEST"))

    async def authenticated(request: Request) -> Principal:
        authorization = request.headers.get("authorization")
        test_principal = request.headers.get(TEST_PRINCIPAL_HEADER)
        unauthenticated = ApiError("UNAUTHENTICATED", {"WWW-Authenticate": "Bearer"})
        caller: Principal
        if test_principal is not None and settings.dev_test_principal:
            tenant_id, _, user_id = test_principal.partition("/")
            if authorization is not None or not _local_request(request):
                raise unauthenticated
            try:
                caller = Principal(tenant_id=tenant_id, user_id=user_id)
            except ValueError:
                raise unauthenticated from None
        else:
            scheme, _, token = (authorization or "").partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise unauthenticated
            try:
                caller = (await tokens.verify(token.strip())).principal
            except InvalidToken:
                raise unauthenticated from None
        request.state.tenant_id = caller.tenant_id
        request.state.user_id = caller.user_id
        return caller

    def charge(bucket: RateLimiter, caller: Principal) -> None:
        wait = bucket.retry_after(caller.ref)
        if wait:
            raise ApiError("RATE_LIMITED", {"Retry-After": str(math.ceil(wait))})

    async def principal(caller: Annotated[Principal, Depends(authenticated)]) -> Principal:
        charge(limits, caller)
        return caller

    async def acl_principal(
        request: Request, caller: Annotated[Principal, Depends(authenticated)]
    ) -> Principal:
        """An admin taking access away is not held back by their other requests."""
        takes_access = False
        try:
            body = await request.json()
            takes_access = narrows(AclOp(body["op"]), body["tuple_key"]["relation"])
        except (ValueError, KeyError, TypeError):
            pass  # not a valid change; it counts as an ordinary request
        if not takes_access:
            charge(limits, caller)
            return caller
        charge(revocations, caller)
        # Before anything is locked: others must not get the larger allowance for that.
        await services.acl.require_admin(caller)
        return caller

    Caller = Annotated[Principal, Depends(principal)]
    AclCaller = Annotated[Principal, Depends(acl_principal)]

    @app.post("/query")
    async def query(body: QueryRequest, caller: Caller, request: Request) -> QueryResponse:
        async with asyncio.timeout(settings.request_timeout_s):
            with surface("POST /query"):
                answer = await services.answering.answer(caller, body.question)
        request.state.outcome = answer.outcome.value
        # Ties the service's own log lines to ours.
        logs.event("query", request_id=request.state.request_id, answer_id=answer.request_id)
        if answer.outcome is QueryOutcome.AUTHZ_UNAVAILABLE:
            raise ApiError("AUTHZ_UNAVAILABLE")
        return answer.model_copy(update={"request_id": request.state.request_id})

    @app.post("/acl")
    async def change_acl(body: AclRequest, caller: AclCaller, response: Response) -> AclRecord:
        key = TupleKey.model_validate(body.tuple_key.model_dump())
        record = await services.acl.change(caller, body.op, key)
        if record.status is not AclStatus.SYNCED:
            response.status_code = 202
        return record

    @app.get("/audit")
    async def audit(caller: Caller, limit: Annotated[int, Query(ge=1, le=500)] = 100) -> AuditLog:
        # history() first: it refuses anyone who is not an admin of their tenant.
        records = await services.acl.history(caller, limit)
        uploads = await services.acl.uploads(caller, limit)
        denials = services.denials
        return AuditLog(
            records=tuple(records),
            uploads=tuple(uploads),
            denials=tuple(await denials.recent(caller.tenant_id, limit)) if denials else (),
            leak_tests=await asyncio.to_thread(leak_report.load, settings.leak_report_path),
        )

    @app.get("/admin/access")
    async def access(caller: Caller) -> AccessOverview:
        async with asyncio.timeout(settings.request_timeout_s):
            return await services.access.overview(caller)

    if settings.dev_trace:

        @app.post("/trace")
        async def trace(body: QueryRequest, caller: Caller, request: Request) -> Trace:
            if not _local_request(request):
                raise ApiError("NOT_FOUND")
            config = services.search_config
            async with asyncio.timeout(settings.request_timeout_s):
                with surface("POST /trace"):
                    result = await services.retrieval.retrieve(caller, body.question, config)
                    notes = await services.retrieval.replaced(
                        caller, sorted({c.doc_id for c in result.chunks})
                    )
                    # The lookup took time: check again that all of it may still be shown.
                    if not await services.retrieval.unchanged(
                        caller,
                        result.chunks,
                        include_superseded=config.include_superseded,
                        also={note.doc_id for note in notes},
                    ):
                        result, notes = result.model_copy(update={"chunks": ()}), ()
            return trace_of(result, config.rerank, notes)

    @app.post("/documents", status_code=202)
    async def add_document(
        body: DocumentRequest, caller: Caller, request: Request
    ) -> DocumentAccepted:
        await services.acl.require_admin(caller)
        if len(body.content.encode()) > settings.max_document_bytes:
            raise ApiError("PAYLOAD_TOO_LARGE")
        document = DocumentSource(tenant_id=caller.tenant_id, **body.model_dump())
        # Audits the upload and removes a previous folder. Access to the new folder is given
        # by the ingest worker, together with the version that belongs there.
        # Numbered in the same step, so that folder changes and versions keep one order.
        number = await services.acl.register_document(
            caller, document, lambda: services.queue.reserve(document)
        )
        job_id = await services.queue.submit(document, number)
        logs.event(
            "document_queued",
            request_id=request.state.request_id,
            doc_id=document.doc_id,
            job_id=job_id,
        )
        return DocumentAccepted(doc_id=document.doc_id, job_id=job_id)

    @app.get("/documents/{doc_id}")
    async def read_document(doc_id: str, caller: Caller) -> DocumentView:
        async with asyncio.timeout(settings.request_timeout_s):
            with surface("GET /documents"):
                view = await services.documents.read(caller, doc_id)
        if view is None:
            raise ApiError("NOT_FOUND")
        return view

    @app.get("/documents/{doc_id}/status")
    async def document_status(doc_id: str, caller: Caller) -> DocumentStatus:
        async with asyncio.timeout(settings.request_timeout_s):
            found = await services.status.read(caller, doc_id)
        if found is None:
            raise ApiError("NOT_FOUND")
        return found

    @app.get("/healthz")
    async def health() -> Health:
        return Health(status="ok")

    @app.get("/readyz", response_model=Health)
    async def ready(response: Response) -> Health:
        async def check(probe: Probe) -> str:
            try:
                async with asyncio.timeout(PROBE_TIMEOUT_S):
                    await probe()
            except Exception:
                return "unavailable"
            return "ok"

        results = await asyncio.gather(*(check(p) for p in services.probes.values()))
        checks = dict(zip(services.probes, results, strict=True))
        if "unavailable" in results:
            response.status_code = 503
            return Health(status="unavailable", checks=checks)
        return Health(status="ok", checks=checks)

    return app
