"""Dense + sparse embedders. Methods are synchronous and CPU-bound; call them off the event loop."""

import hashlib
import math
import re
import threading
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class SparseVector:
    indices: list[int]
    values: list[float]


@dataclass(frozen=True)
class Embedding:
    dense: list[float]
    sparse: SparseVector


class Embedder(Protocol):
    """Must accept a text of any length (chunk sizes are a target, not a bound)."""

    @property
    def id(self) -> str:
        """Changes whenever the vectors produced for the same text would change."""

    @property
    def dim(self) -> int: ...

    def embed_documents(self, texts: Sequence[str]) -> list[Embedding]: ...

    def embed_query(self, text: str) -> Embedding: ...


def _digest(token: str) -> int:
    return int.from_bytes(hashlib.sha256(token.encode()).digest()[:4])


class FakeEmbedder:
    """Deterministic bag-of-words hashing, for tests. Not meaningful for retrieval quality."""

    id = "fake:bow-v1"
    dim = 32

    def embed_documents(self, texts: Sequence[str]) -> list[Embedding]:
        return [self.embed_query(text) for text in texts]

    def embed_query(self, text: str) -> Embedding:
        counts = Counter(_digest(t) for t in re.findall(r"\w+", text.lower()))
        dense = [0.0] * self.dim
        for index, n in counts.items():
            dense[index % self.dim] += n
        norm = math.sqrt(sum(v * v for v in dense)) or 1.0
        indices = sorted(counts)
        return Embedding(
            dense=[v / norm for v in dense],
            sparse=SparseVector(indices=indices, values=[float(counts[i]) for i in indices]),
        )


class FastEmbedEmbedder:
    """Local ONNX models; the first construction downloads them.

    The dense model reads only the first 512 tokens of a text and drops the rest without
    saying so. BM25 reads all of it, so the tail of a long chunk is found by keyword only.
    """

    dim = 384

    def __init__(
        self,
        dense_model: str = "BAAI/bge-small-en-v1.5",
        sparse_model: str = "Qdrant/bm25",
        bm25_avg_len: float = 40,
    ) -> None:
        from fastembed import SparseTextEmbedding, TextEmbedding

        # BM25 penalises text longer than average. The library assumes 256 tokens; section
        # chunks here are far shorter. Set it to what the corpus actually looks like.
        self._id = f"fastembed:{dense_model}+{sparse_model}@avg_len={bm25_avg_len:g}"
        self._dense = TextEmbedding(dense_model)
        self._sparse = SparseTextEmbedding(sparse_model, avg_len=bm25_avg_len)
        self._lock = threading.Lock()

    @property
    def id(self) -> str:
        return self._id

    def embed_documents(self, texts: Sequence[str]) -> list[Embedding]:
        with self._lock:
            dense = list(self._dense.passage_embed(list(texts)))
            sparse = list(self._sparse.embed(list(texts)))
        return [self._pack(d, s) for d, s in zip(dense, sparse, strict=True)]

    def embed_query(self, text: str) -> Embedding:
        with self._lock:
            dense = next(iter(self._dense.query_embed(text)))
            sparse = next(iter(self._sparse.query_embed(text)))
        return self._pack(dense, sparse)

    @staticmethod
    def _pack(dense: Any, sparse: Any) -> Embedding:
        return Embedding(
            dense=dense.tolist(),
            sparse=SparseVector(indices=sparse.indices.tolist(), values=sparse.values.tolist()),
        )
