"""A development view of one retrieval: the caller's own hits, scores and stage times.

Only chunks the caller may view are here, and nothing of RetrievalStats except its timings:
its counts say how many documents were denied. The times are still indirect evidence (denied
candidates cost extra search rounds), which is why this is behind a development flag.
"""

from pydantic import BaseModel
from rbac_retrieval import RetrievalResult


class TraceHit(BaseModel):
    rank: int
    doc_id: str
    section_anchor: str
    chunk_id: str
    score: float | None
    """The reranker's score, of this query and this text only. None without a reranker: search
    scores are relative to everything searched, denied documents included."""


class Trace(BaseModel):
    reranked: bool
    hits: tuple[TraceHit, ...]
    timings_ms: dict[str, float]


def trace_of(result: RetrievalResult, reranked: bool) -> Trace:
    return Trace(
        reranked=reranked,
        hits=tuple(
            TraceHit(
                rank=rank,
                doc_id=chunk.doc_id,
                section_anchor=chunk.section_anchor,
                chunk_id=chunk.chunk_id,
                score=chunk.score if reranked else None,
            )
            for rank, chunk in enumerate(result.chunks, start=1)
        ),
        timings_ms={k: round(v, 1) for k, v in result.stats.timings_ms.items()},
    )
