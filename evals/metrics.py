"""Ranking metrics over sections, and bootstrap intervals over queries.

The unit of relevance is a (doc_id, section_anchor) pair, the unit of rank is a returned chunk.
Several chunks of one section count once: only the first earns anything, but the others still
occupy their positions, because that is what a reader of the top k actually gets. Gains are
binary.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

Section = tuple[str, str]
"""(doc_id, section_anchor)."""

RESAMPLES = 10_000
SEED = 20_260_101


def _first_hits(ranked: Sequence[Section], relevant: Sequence[Section], k: int) -> list[int]:
    """1-based positions, within the top k, at which a relevant section first appears."""
    if k < 1:
        raise ValueError("k must be at least 1")
    wanted = set(relevant)
    if not wanted:
        raise ValueError("ranking metrics need at least one relevant section")
    hits: list[int] = []
    for position, section in enumerate(ranked[:k], start=1):
        if section in wanted:
            wanted.remove(section)
            hits.append(position)
    return hits


def recall_at_k(ranked: Sequence[Section], relevant: Sequence[Section], k: int) -> float:
    return len(_first_hits(ranked, relevant, k)) / len(set(relevant))


def reciprocal_rank(ranked: Sequence[Section], relevant: Sequence[Section]) -> float:
    """Over everything returned; 0 if nothing relevant was. Its mean is MRR."""
    hits = _first_hits(ranked, relevant, max(len(ranked), 1))
    return 1 / hits[0] if hits else 0.0


def ndcg_at_k(ranked: Sequence[Section], relevant: Sequence[Section], k: int) -> float:
    gain = sum(1 / math.log2(p + 1) for p in _first_hits(ranked, relevant, k))
    ideal = sum(1 / math.log2(p + 1) for p in range(1, min(len(set(relevant)), k) + 1))
    return gain / ideal


def hit_at_1(ranked: Sequence[Section], relevant: Sequence[Section]) -> float:
    return float(bool(_first_hits(ranked, relevant, 1)))


@dataclass(frozen=True)
class Interval:
    mean: float
    low: float
    high: float
    n: int


def bootstrap(
    values: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = RESAMPLES,
    seed: int = SEED,
) -> Interval:
    """The mean and its percentile bootstrap interval, resampling queries.

    It treats queries as independent. Paraphrases of one question are not, so the interval is
    narrower than it should be.
    """
    if not values:
        raise ValueError("no values")
    data = np.asarray(values, dtype=np.float64)
    picks = np.random.default_rng(seed).integers(0, len(data), size=(resamples, len(data)))
    means = data[picks].mean(axis=1)
    tail = (1 - confidence) / 2 * 100
    low, high = np.percentile(means, [tail, 100 - tail])
    return Interval(float(data.mean()), float(low), float(high), len(data))


@dataclass(frozen=True)
class Comparison:
    difference: Interval
    """a minus b, query by query."""
    wins: int
    losses: int
    ties: int

    @property
    def clear(self) -> bool:
        """The interval excludes zero. Not corrected for the number of comparisons made."""
        return self.difference.low > 0 or self.difference.high < 0


def paired(
    a: Sequence[float],
    b: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = RESAMPLES,
    seed: int = SEED,
) -> Comparison:
    """Compare two systems on the same queries, given in the same order."""
    if len(a) != len(b):
        raise ValueError("paired values differ in length")
    differences = [x - y for x, y in zip(a, b, strict=True)]
    wins = sum(d > 1e-12 for d in differences)
    losses = sum(d < -1e-12 for d in differences)
    return Comparison(
        bootstrap(differences, confidence=confidence, resamples=resamples, seed=seed),
        wins,
        losses,
        len(differences) - wins - losses,
    )
