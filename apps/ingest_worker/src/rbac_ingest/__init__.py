"""Content-hash delta indexer: Markdown documents into Qdrant, state in Postgres."""

from rbac_ingest.embed import Embedder, Embedding, FakeEmbedder, FastEmbedEmbedder, SparseVector
from rbac_ingest.indexer import (
    INDEX_FORMAT,
    Indexer,
    IngestRejected,
    IngestResult,
    Parser,
)
from rbac_ingest.registry import DocumentRow, DocumentSession, PostgresRegistry, Registry
from rbac_ingest.store import QdrantStore, VectorStore

__all__ = [
    "INDEX_FORMAT",
    "DocumentRow",
    "DocumentSession",
    "Embedder",
    "Embedding",
    "FakeEmbedder",
    "FastEmbedEmbedder",
    "Indexer",
    "IngestRejected",
    "IngestResult",
    "Parser",
    "PostgresRegistry",
    "QdrantStore",
    "Registry",
    "SparseVector",
    "VectorStore",
]
