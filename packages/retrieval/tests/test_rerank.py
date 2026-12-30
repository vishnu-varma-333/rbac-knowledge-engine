import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastembed.rerank import cross_encoder
from rbac_retrieval.rerank import (
    DEFAULT_RERANKER,
    SMALL_RERANKER,
    CrossEncoderReranker,
    FakeReranker,
)


class StubModel:
    """Scores a text by its length, and notices two threads inside it at once."""

    calls: list[tuple[str, list[str], int]]

    def __init__(self, name: str, providers: list[str] | None = None) -> None:
        self.name = name
        self.providers = providers
        self.calls = []
        self.inside = 0
        self.most_inside = 0
        self._guard = threading.Lock()

    def rerank(self, query: str, documents: list[str], batch_size: int) -> Iterator[float]:
        self.calls.append((query, documents, batch_size))
        with self._guard:
            self.inside += 1
            self.most_inside = max(self.most_inside, self.inside)
        for text in documents:
            time.sleep(0.001)
            yield len(text)
        with self._guard:
            self.inside -= 1


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cross_encoder, "TextCrossEncoder", StubModel)


@pytest.mark.usefixtures("stubbed")
def test_one_float_per_text_in_the_given_order() -> None:
    reranker = CrossEncoderReranker(batch_size=2)
    scores = reranker.score("q", ("ccc", "a", "bb"))
    assert scores == [3.0, 1.0, 2.0]
    assert all(type(s) is float for s in scores)
    assert reranker.id == f"fastembed:{DEFAULT_RERANKER}"


@pytest.mark.usefixtures("stubbed")
def test_no_texts_does_not_call_the_model() -> None:
    reranker = CrossEncoderReranker()
    assert reranker.score("q", []) == []
    assert reranker._model.calls == []  # type: ignore[attr-defined]


@pytest.mark.usefixtures("stubbed")
def test_only_one_thread_is_in_the_model_at_a_time() -> None:
    reranker = CrossEncoderReranker()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda n: reranker.score("q", ["x" * n] * 3), range(16)))
    assert results == [[float(n)] * 3 for n in range(16)]
    assert reranker._model.most_inside == 1  # type: ignore[attr-defined]


def test_fake_reranker_is_deterministic_word_overlap() -> None:
    reranker = FakeReranker()
    texts = ["the retry schedule", "RETRY", "nothing here"]
    assert reranker.score("retry schedule", texts) == [1.0, 0.5, 0.0]
    assert reranker.score("retry schedule", texts) == [1.0, 0.5, 0.0]
    assert reranker.score("", texts) == [0.0, 0.0, 0.0]
    assert reranker.score("retry", []) == []


@pytest.mark.integration
def test_real_cross_encoder_ranks_and_truncates() -> None:
    reranker = CrossEncoderReranker(SMALL_RERANKER)
    query = "How do I recover from ERR_PG_XID_WRAPAROUND?"
    answer = " To recover from ERR_PG_XID_WRAPAROUND, run VACUUM FREEZE. "
    filler = "Lunch is served at noon and the menu changes every week. " * 80
    head, tail, none = reranker.score(query, [answer + filler, filler + answer, filler])
    assert head > none
    # The model never reads past its limit, so an answer at the end changes nothing.
    assert tail == pytest.approx(none, abs=1e-4)
