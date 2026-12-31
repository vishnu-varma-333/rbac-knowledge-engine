"""The composition root: the only place that knows which concrete classes are used."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from qdrant_client import AsyncQdrantClient
from rbac_acl import AclService, PostgresOutbox, RevocationGuard
from rbac_authz import OpenFGA
from rbac_grounding import (
    DEFAULT_SCORE_FLOOR,
    AnswerModel,
    AnswerService,
    GroundingRetriever,
    OpenAIAnswerModel,
)
from rbac_grounding.fake import FakeModel, readable
from rbac_grounding.types import Answering
from rbac_index import Embedder, FastEmbedEmbedder, PostgresRegistry
from rbac_index.queue import IngestQueue
from rbac_ingest import PostgresLedger, RedisIngestQueue, SqsIngestQueue
from rbac_retrieval import Reranker, RetrievalConfig, Retriever
from redis.asyncio import Redis

from rbac_api import logs
from rbac_api.admin import AccessReader
from rbac_api.config import Settings
from rbac_api.denials import DenialKind, DenialLog
from rbac_api.documents import IndexedDocumentReader
from rbac_api.services import Services
from rbac_api.status import StatusReader
from rbac_api.tracing import TracedAnswering, TracedRetriever, Tracer, tracer

OPENFGA_TIMEOUT_S = 3.0


@asynccontextmanager
async def build_services(
    settings: Settings,
    *,
    queue: IngestQueue | None = None,
    embedder: Embedder | None = None,
    reranker: Reranker | None = None,
    answer_model: AnswerModel | None = None,
    score_floor: float | None = DEFAULT_SCORE_FLOOR,
) -> AsyncIterator[Services]:
    """The keyword arguments replace the defaults, which load models and need API keys.

    OpenFGA is not contacted here: a server started during an outage comes up, reports
    itself not ready and answers 503.
    """
    store_id, model_id = settings.fga_store_id, settings.fga_model_id
    if not store_id or not model_id:
        raise RuntimeError(
            "set KB_OPENFGA_STORE_ID and KB_OPENFGA_MODEL_ID; `python -m rbac_api seed` makes them"
        )
    if embedder is None:
        embedder = FastEmbedEmbedder()
    if reranker is None and settings.rerank:
        from rbac_retrieval.rerank import CrossEncoderReranker

        reranker = CrossEncoderReranker()
    if answer_model is None:
        if settings.answer_model == "fake":
            logs.event("fake_answer_model", logging.WARNING)
            answer_model = FakeModel(readable)
        else:
            answer_model = OpenAIAnswerModel()

    # Connects on first use.
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5)
    sqs: SqsIngestQueue | None = None
    if queue is None:
        if settings.queue_backend == "sqs":
            queue = sqs = _sqs_queue(settings)
        else:
            queue = RedisIngestQueue(redis, settings.ingest_stream)
    qdrant_key = settings.qdrant_api_key
    qdrant = AsyncQdrantClient(
        url=settings.qdrant_url,
        api_key=qdrant_key.get_secret_value() if qdrant_key else None,
        timeout=10,
    )
    # The table name follows the collection, as in ingestion.
    registry = PostgresRegistry(settings.dsn, prefix=settings.collection)
    outbox: PostgresOutbox | None = None
    denials = DenialLog(
        settings.dsn,
        settings.acl_prefix,
        registry,
        retention_days=settings.denial_retention_days,
    )
    try:
        async with httpx.AsyncClient(
            base_url=settings.fga_api_url,
            headers={"Authorization": f"Bearer {settings.fga_api_token.get_secret_value()}"},
            timeout=OPENFGA_TIMEOUT_S,
        ) as http:
            authz = OpenFGA(http, store_id, model_id)
            outbox = PostgresOutbox(settings.dsn, settings.acl_prefix)
            acl = AclService(outbox, authz)
            reads = RevocationGuard(outbox, http, store_id, model_id)
            await registry.setup()
            await acl.setup()
            await denials.setup()
            if sqs is not None:
                await sqs.setup()  # after the registry, which creates the database
            retriever = Retriever(
                qdrant,
                settings.collection,
                embedder,
                registry,
                reads,
                reranker,
                on_denied=lambda who, ids: denials.record(who, ids, DenialKind.RETRIEVAL_DROP),
            )
            config = RetrievalConfig(rerank=reranker is not None)

            async with _tracing(settings) as traces:
                searching: GroundingRetriever = retriever
                if traces is not None:
                    searching = TracedRetriever(retriever, traces)
                answering: Answering = AnswerService(
                    searching,
                    answer_model,
                    config=config,
                    # The floor is a score of the reranker; without one it means nothing.
                    score_floor=score_floor if config.rerank else None,
                )
                if traces is not None:
                    answering = TracedAnswering(answering, traces)

                async def openfga() -> None:
                    # Also proves that the store and model ids are right.
                    await authz.check_many("user:probe/probe", "member", ["tenant:probe"])

                async def qdrant_ready() -> None:
                    if not await qdrant.collection_exists(settings.collection):
                        raise RuntimeError("no collection; run ingestion first")

                async def postgres() -> None:
                    await registry.servable("probe", ["probe"])

                async def redis_ready() -> None:
                    await redis.ping()

                yield Services(
                    answering=answering,
                    retrieval=searching,
                    documents=IndexedDocumentReader(
                        qdrant,
                        settings.collection,
                        registry,
                        reads,
                        on_denied=lambda who, ids: denials.record(
                            who, ids, DenialKind.DOCUMENT_REQUEST
                        ),
                    ),
                    denials=denials,
                    acl=acl,
                    queue=queue,
                    access=AccessReader(authz, acl),
                    status=StatusReader(acl, registry),
                    search_config=config,
                    probes={
                        "openfga": openfga,
                        "qdrant": qdrant_ready,
                        "postgres": postgres,
                        **({"sqs": sqs.ready} if sqs is not None else {"redis": redis_ready}),
                    },
                )
    finally:
        await denials.close()  # before the registry, which it reads
        if outbox is not None:
            await outbox.close()
        await registry.close()
        await qdrant.close()
        await redis.aclose()
        if isinstance(answer_model, OpenAIAnswerModel):
            await answer_model.close()


@asynccontextmanager
async def _tracing(settings: Settings) -> AsyncIterator[Tracer | None]:
    url, public, secret = (
        settings.langfuse_url,
        settings.langfuse_public_key,
        settings.langfuse_secret_key,
    )
    if url is None or public is None or secret is None:
        yield None
        return
    async with tracer(url, public, secret.get_secret_value()) as traces:
        yield traces


def _sqs_queue(settings: Settings) -> SqsIngestQueue:
    import boto3
    from rbac_ingest.sqs import client_config

    queue_url, dead_url = settings.sqs_queue_url, settings.sqs_dead_letter_url
    bucket = settings.s3_bucket
    assert queue_url and dead_url and bucket  # noqa: S101 - Settings requires them
    return SqsIngestQueue(
        boto3.client("sqs", config=client_config()),
        boto3.client("s3", config=client_config()),
        PostgresLedger(settings.dsn, prefix=settings.collection),
        queue_url=queue_url,
        dead_letter_url=dead_url,
        bucket=bucket,
    )
