"""The composition root: the only place that knows which concrete classes are used."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from qdrant_client import AsyncQdrantClient
from rbac_acl import AclService, PostgresOutbox, RevocationGuard
from rbac_authz import OpenFGA
from rbac_grounding import DEFAULT_SCORE_FLOOR, AnswerModel, AnswerService, OpenAIAnswerModel
from rbac_grounding.fake import FakeModel
from rbac_index import Embedder, FastEmbedEmbedder, PostgresRegistry
from rbac_index.queue import IngestQueue
from rbac_ingest import RedisIngestQueue
from rbac_retrieval import Reranker, RetrievalConfig, Retriever
from redis.asyncio import Redis

from rbac_api import logs
from rbac_api.config import Settings
from rbac_api.documents import IndexedDocumentReader
from rbac_api.services import Services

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
            answer_model = FakeModel()
        else:
            answer_model = OpenAIAnswerModel()

    # Connects on first use.
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5)
    if queue is None:
        queue = RedisIngestQueue(redis, settings.ingest_stream)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=10)
    # The table name follows the collection, as in ingestion.
    registry = PostgresRegistry(settings.dsn, prefix=settings.collection)
    outbox: PostgresOutbox | None = None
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
            retriever = Retriever(qdrant, settings.collection, embedder, registry, reads, reranker)
            config = RetrievalConfig(rerank=reranker is not None)
            answering = AnswerService(
                retriever,
                answer_model,
                config=config,
                # The floor is a score of the reranker; without one it means nothing.
                score_floor=score_floor if config.rerank else None,
            )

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
                retrieval=retriever,
                documents=IndexedDocumentReader(qdrant, settings.collection, registry, reads),
                acl=acl,
                queue=queue,
                search_config=config,
                probes={
                    "openfga": openfga,
                    "qdrant": qdrant_ready,
                    "postgres": postgres,
                    "redis": redis_ready,
                },
            )
    finally:
        if outbox is not None:
            await outbox.close()
        await registry.close()
        await qdrant.close()
        await redis.aclose()
        if isinstance(answer_model, OpenAIAnswerModel):
            await answer_model.close()
