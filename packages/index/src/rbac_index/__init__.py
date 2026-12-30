"""The search index shared by ingestion and retrieval: vectors, points and the registry."""

from rbac_index.embed import Embedder, Embedding, FakeEmbedder, FastEmbedEmbedder, SparseVector
from rbac_index.registry import DocumentRow, DocumentSession, PostgresRegistry, Registry, Served
from rbac_index.store import (
    ACTIVE,
    DENSE,
    SPARSE,
    SUPERSEDED,
    QdrantStore,
    VectorStore,
)

DEFAULT_DSN = "postgresql://kb:kb_local@127.0.0.1:15432/kb"
DEFAULT_QDRANT = "http://127.0.0.1:16333"
DEFAULT_COLLECTION = "kb_chunks"

__all__ = [
    "ACTIVE",
    "DEFAULT_COLLECTION",
    "DEFAULT_DSN",
    "DEFAULT_QDRANT",
    "DENSE",
    "SPARSE",
    "SUPERSEDED",
    "DocumentRow",
    "DocumentSession",
    "Embedder",
    "Embedding",
    "FakeEmbedder",
    "FastEmbedEmbedder",
    "PostgresRegistry",
    "QdrantStore",
    "Registry",
    "Served",
    "SparseVector",
    "VectorStore",
]
