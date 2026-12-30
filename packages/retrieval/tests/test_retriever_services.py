"""The retriever on the real Qdrant, Postgres and OpenFGA, over the sample corpus."""

import uuid
import warnings
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from qdrant_client import AsyncQdrantClient, models
from rbac_authz import OpenFGA, Principal, TupleKey
from rbac_corpus import MERIDIAN, Corpus, build
from rbac_domain import DocumentSource, Tier
from rbac_index import (
    DEFAULT_DSN,
    DEFAULT_QDRANT,
    SPARSE,
    FakeEmbedder,
    PostgresRegistry,
    QdrantStore,
)
from rbac_ingest import Indexer
from rbac_parsing import PARSER_VERSION, chunk_document
from rbac_retrieval import Mode, RetrievalConfig, Retriever, Strategy

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@dataclass
class Services:
    client: AsyncQdrantClient
    name: str
    indexer: Indexer
    registry: PostgresRegistry
    fga: OpenFGA
    corpus: Corpus

    def retriever(self) -> Retriever:
        return Retriever(self.client, self.name, FakeEmbedder(), self.registry, self.fga)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def services() -> AsyncIterator[Services]:
    name = f"test_{uuid.uuid4().hex[:12]}"
    client = AsyncQdrantClient(url=DEFAULT_QDRANT, timeout=30)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080",
        headers={"Authorization": "Bearer local-dev-key"},
        timeout=10,
    ) as http:
        fga: OpenFGA | None = None
        try:
            fga = await OpenFGA.create(http, name.replace("_", "-"))
            corpus = build()
            await fga.write(corpus.tuples)
            registry = PostgresRegistry(DEFAULT_DSN, name)
            indexer = Indexer(
                registry, QdrantStore(client, name), FakeEmbedder(), chunk_document, PARSER_VERSION
            )
            await indexer.setup()
            results = await indexer.ingest_many(corpus.documents, concurrency=8)
            assert not [r for r in results if r.error]
            yield Services(client, name, indexer, registry, fga, corpus)
            await registry.close()
        finally:
            if fga:
                await http.delete(f"/stores/{fga.store_id}")
            await client.delete_collection(name)
            await client.close()
            async with await psycopg.AsyncConnection.connect(DEFAULT_DSN, autocommit=True) as conn:
                for suffix in ("documents", "migrations"):
                    await conn.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}").format(
                            sql.Identifier(f"{name}_{suffix}")
                        )
                    )


def _user(user: str, tenant: str = MERIDIAN) -> Principal:
    return Principal(tenant_id=tenant, user_id=user)


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("strategy", list(Strategy))
async def test_direct_grant_and_exclusion(
    services: Services, strategy: Strategy, mode: Mode
) -> None:
    """dev-maya holds one post-mortem directly; intern-excluded is denied another by name."""
    retriever = services.retriever()
    config = RetrievalConfig(
        strategy=strategy, mode=mode, rerank=False, top_k=50, candidates=50, max_refills=10
    )
    for user, doc_id, expected in (
        ("dev-maya", "sec-postmortem-017", True),
        ("sec-lead", "sec-postmortem-014", True),
        ("intern-excluded", "sec-postmortem-014", False),
    ):
        document = next(
            d for d in services.corpus.documents if (d.tenant_id, d.doc_id) == (MERIDIAN, doc_id)
        )
        chunk = chunk_document(document, 1600)[0]
        result = await retriever.retrieve(_user(user), chunk.text, config)
        assert (doc_id in {c.doc_id for c in result.chunks}) is expected, (user, doc_id)
        assert not result.stats.fell_back


async def test_folder_strategy_sees_a_new_direct_grant(services: Services) -> None:
    grant = TupleKey(
        user=f"user:{MERIDIAN}/newhire-noor",
        relation="direct_viewer",
        object=f"document:{MERIDIAN}/sec-postmortem-019",
    )
    config = RetrievalConfig(
        strategy=Strategy.FOLDER, mode=Mode.SPARSE, rerank=False, top_k=50, candidates=200
    )
    query = "dependency confusion package imitating meridian-ledger-utils"

    async def found() -> bool:
        result = await services.retriever().retrieve(_user("newhire-noor"), query, config)
        return "sec-postmortem-019" in {c.doc_id for c in result.chunks}

    assert not await found()
    await services.fga.write([grant])
    try:
        assert await found()
    finally:
        await services.fga.write(deletes=[grant])
    assert not await found()


async def test_an_edit_is_served_and_the_old_version_is_not(services: Services) -> None:
    def version(word: str) -> DocumentSource:
        return DocumentSource(
            tenant_id=MERIDIAN,
            doc_id="edit-probe",
            title="Edit probe",
            folder_id="handbook.onboarding",
            tier=Tier.PUBLIC_INTERNAL,
            content=f"# Edit probe\n\n## Body\n\nxylophonic marker {word}\n",
        )

    tuples = [
        TupleKey(user=user, relation=relation, object=f"document:{MERIDIAN}/edit-probe")
        for user, relation in (
            (f"tenant:{MERIDIAN}", "parent_tenant"),
            (f"folder:{MERIDIAN}/handbook.onboarding", "parent_folder"),
        )
    ]
    await services.fga.write(tuples)
    config = RetrievalConfig(mode=Mode.SPARSE, rerank=False)
    try:
        for word in ("before", "after"):
            await services.indexer.ingest(version(word))
            result = await services.retriever().retrieve(
                _user("newhire-noor"), "xylophonic marker", config
            )
            assert [word in c.text for c in result.chunks if "xylophonic" in c.text] == [True]
    finally:
        await services.indexer.delete(MERIDIAN, "edit-probe")
        await services.fga.write(deletes=tuples)


async def test_per_tenant_idf_changes_sparse_scores_and_ranking() -> None:
    """In tenant alpha "zebra" is rare and "queue" common; beta's documents reverse that."""
    name = f"test_{uuid.uuid4().hex[:12]}"
    client = AsyncQdrantClient(url=DEFAULT_QDRANT, timeout=30)
    embedder = FakeEmbedder()
    texts = [("alpha", "zebra")] + [("alpha", "queue")] * 4 + [("beta", "zebra")] * 40
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            await QdrantStore(client, name).ensure(embedder.dim)
        points = []
        for n, (tenant, word) in enumerate(texts):
            vector = embedder.embed_query(word)
            points.append(
                models.PointStruct(
                    id=n,
                    payload={"tenant_id": tenant},
                    vector={
                        SPARSE: models.SparseVector(
                            indices=vector.sparse.indices, values=vector.sparse.values
                        ),
                    },
                )
            )
        await client.upsert(name, points=points, wait=True)
        query = embedder.embed_query("zebra queue").sparse
        alpha = models.Filter(
            must=[models.FieldCondition(key="tenant_id", match=models.MatchValue(value="alpha"))]
        )

        async def top(params: models.SearchParams | None) -> tuple[int | str, float]:
            response = await client.query_points(
                name,
                query=models.SparseVector(indices=query.indices, values=query.values),
                using=SPARSE,
                query_filter=alpha,
                search_params=params,
                limit=1,
            )
            point = response.points[0]
            assert isinstance(point.id, int)
            return point.id, point.score

        pooled_id, pooled = await top(None)
        own_id, own = await top(models.SearchParams(idf=models.IdfCorpusParams(corpus=alpha)))
        assert pooled_id != 0, "beta's documents should make zebra look common"
        assert own_id == 0
        assert own != pytest.approx(pooled)
        print(f"\nsparse top score: all tenants {pooled:.3f}, own tenant {own:.3f}")
    finally:
        await client.delete_collection(name)
        await client.close()


async def test_retriever_uses_per_tenant_idf(services: Services) -> None:
    retriever = services.retriever()
    query = "how do I retry the card payment webhook"

    async def scores(per_tenant: bool) -> list[float]:
        config = RetrievalConfig(mode=Mode.SPARSE, rerank=False, per_tenant_idf=per_tenant)
        result = await retriever.retrieve(_user("dev-maya"), query, config)
        return [c.score for c in result.chunks]

    own, pooled = await scores(True), await scores(False)
    assert own and pooled
    assert own != pytest.approx(pooled)
