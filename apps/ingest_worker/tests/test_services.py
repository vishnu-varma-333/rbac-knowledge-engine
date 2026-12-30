"""Things only the real services, parser and models can show."""

from typing import Any

import pytest
from qdrant_client import AsyncQdrantClient, models
from rbac_domain import DocumentSource, IngestState, Tier
from rbac_ingest import FastEmbedEmbedder, Indexer, PostgresRegistry, QdrantStore
from rbac_ingest.__main__ import DEFAULT_DSN
from rbac_ingest.store import document_filter
from rbac_parsing import PARSER_VERSION, chunk_document

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("world", ["services"], indirect=True)
async def test_collection_schema(world: Any) -> None:
    await world.indexer.setup()  # idempotent
    info = await world.client.get_collection(world.collection)
    assert info.config.params.sparse_vectors is not None
    assert info.config.params.sparse_vectors["sparse"].modifier == models.Modifier.IDF
    schema = info.payload_schema
    assert set(schema) == {
        "tenant_id",
        "doc_id",
        "folder_id",
        "status",
        "sensitivity_tier",
        "index_key",
    }
    assert schema["tenant_id"].params.is_tenant is True
    with pytest.raises(RuntimeError, match="incompatible"):
        await world.store.ensure(world.embedder.dim + 1)


def _doc(doc_id: str, content: str) -> DocumentSource:
    return DocumentSource(
        tenant_id="alpha",
        doc_id=doc_id,
        title=doc_id,
        folder_id="operations.runbooks",
        tier=Tier.PUBLIC_INTERNAL,
        content=content,
    )


async def test_real_parser_and_models(service_names: tuple[str, AsyncQdrantClient]) -> None:
    """Downloads the two public models on first run."""
    name, client = service_names
    embedder = FastEmbedEmbedder()
    indexer = Indexer(
        PostgresRegistry(DEFAULT_DSN, name),
        QdrantStore(client, name),
        embedder,
        chunk_document,
        PARSER_VERSION,
    )
    await indexer.setup()
    results = await indexer.ingest_many(
        [
            _doc("xid", "# Database\n\nERR_PG_XID_WRAPAROUND: run an aggressive vacuum.\n"),
            _doc("redis", "# Cache\n\nWhen the cluster loses quorum, promote a replica.\n"),
            _doc("tls", "# Certificates\n\nRotate the ingress certificates every ninety days.\n"),
        ]
    )
    assert [r.outcome for r in results] == [IngestState.INDEXED] * 3
    question = embedder.embed_query("how do I recover when redis loses its majority?")
    keyword = embedder.embed_query("ERR_PG_XID_WRAPAROUND")
    sparse = models.SparseVector(indices=keyword.sparse.indices, values=keyword.sparse.values)
    for using, query, expected in (("dense", question.dense, "redis"), ("sparse", sparse, "xid")):
        found = await client.query_points(name, query=query, using=using, limit=1)
        assert found.points[0].payload is not None
        assert found.points[0].payload["doc_id"] == expected
    count = await client.count(name, count_filter=document_filter("beta", "xid"))
    assert count.count == 0


def test_dense_model_silently_truncates_long_text() -> None:
    """Pins a retrieval limit: only BM25 sees past the dense model's 512 tokens."""
    head = "replica " * 600
    short, long = FastEmbedEmbedder().embed_documents([head, head + "ERR_PG_XID_WRAPAROUND"])
    assert short.dense == pytest.approx(long.dense, abs=1e-6)
    assert set(short.sparse.indices) < set(long.sparse.indices)
