"""Cross-encoder rerankers. score() is synchronous and CPU-bound; call it off the event loop."""

import re
import threading
from collections.abc import Sequence

DEFAULT_RERANKER = "BAAI/bge-reranker-base"
SMALL_RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"


class CrossEncoderReranker:
    """A local ONNX cross-encoder; the first construction downloads it.

    Scores are raw logits: unbounded, often negative, and not comparable between models.

    The model reads query and text together, up to 512 tokens for both models named above,
    and silently drops the rest (from the longer of the two first). A relevant sentence near
    the end of a long chunk does not influence its score.
    """

    def __init__(
        self,
        model: str = DEFAULT_RERANKER,
        batch_size: int = 16,
        providers: Sequence[str] | None = None,
    ) -> None:
        """providers are ONNX Runtime execution providers; the default is the CPU.

        ["CoreMLExecutionProvider"] uses the GPU of a Mac, after a slow one-off compilation.
        """
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self._id = f"fastembed:{model}"
        self._batch_size = batch_size
        self._model = TextCrossEncoder(model, providers=providers)
        self._lock = threading.Lock()

    @property
    def id(self) -> str:
        return self._id

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        with self._lock:
            return [
                float(s)
                for s in self._model.rerank(query, list(texts), batch_size=self._batch_size)
            ]


class FakeReranker:
    """Share of the query's words found in the text, for tests. Says nothing about quality."""

    id = "fake:overlap-v1"

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        words = set(re.findall(r"\w+", query.lower()))
        return [
            len(words & set(re.findall(r"\w+", text.lower()))) / max(len(words), 1)
            for text in texts
        ]
