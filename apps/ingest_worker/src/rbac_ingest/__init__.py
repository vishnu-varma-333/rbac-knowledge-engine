"""Content-hash delta indexer: Markdown documents into Qdrant, state in Postgres."""

from rbac_index.embed import Embedder, Embedding, FakeEmbedder, FastEmbedEmbedder, SparseVector
from rbac_index.registry import DocumentRow, DocumentSession, PostgresRegistry, Registry
from rbac_index.store import QdrantStore, VectorStore

from rbac_ingest.indexer import (
    INDEX_FORMAT,
    Indexer,
    IngestRejected,
    IngestResult,
    Parser,
    Publication,
    Rejection,
)
from rbac_ingest.ledger import PostgresLedger, SubmissionLedger
from rbac_ingest.queue import Broker, Delivery, IngestConsumer, RedisIngestQueue
from rbac_ingest.sqs import SqsIngestQueue

__all__ = [
    "INDEX_FORMAT",
    "Broker",
    "Delivery",
    "DocumentRow",
    "DocumentSession",
    "Embedder",
    "Embedding",
    "FakeEmbedder",
    "FastEmbedEmbedder",
    "Indexer",
    "IngestConsumer",
    "IngestRejected",
    "IngestResult",
    "Parser",
    "PostgresLedger",
    "PostgresRegistry",
    "Publication",
    "QdrantStore",
    "RedisIngestQueue",
    "Registry",
    "Rejection",
    "SparseVector",
    "SqsIngestQueue",
    "SubmissionLedger",
    "VectorStore",
]
