"""The retrieval contract: what the API, the grounding gate and the evaluations rely on."""

from collections.abc import Sequence
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rbac_authz import Principal


class Strategy(StrEnum):
    LIST_OBJECTS = "A"
    """Ask OpenFGA for every viewable document, then search only those."""
    BATCH_CHECK = "B"
    """Search the tenant, then check the candidates. The default."""
    FOLDER = "C"
    """Narrow the search by viewable folders, then check the candidates."""


class Mode(StrEnum):
    DENSE = "dense"
    SPARSE = "sparse"
    HYBRID = "hybrid"


class RetrievalError(Exception):
    """Retrieval failed and nothing is returned. Messages carry ids only, never text."""


class RetrievalTimeout(RetrievalError, TimeoutError):
    pass


class _Model(BaseModel):
    # Validation errors would otherwise quote their input, which can be document text.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class RetrievalConfig(_Model):
    strategy: Strategy = Strategy.BATCH_CHECK
    mode: Mode = Mode.HYBRID
    rerank: bool = True
    top_k: int = Field(default=5, ge=1, le=50)
    """Chunks returned."""
    candidates: int = Field(default=30, ge=1, le=200)
    """Authorized chunks to gather before reranking. At least top_k."""
    max_refills: int = Field(default=3, ge=0, le=10)
    """Extra search rounds when too many candidates were denied or stale."""
    include_superseded: bool = False
    per_tenant_idf: bool = True

    @model_validator(mode="after")
    def _enough_candidates(self) -> "RetrievalConfig":
        if self.candidates < self.top_k:
            raise ValueError("candidates must be at least top_k")
        return self


class SupersededNote(_Model):
    """A document the caller may view has replaced another one they may view. Built only when
    both are true at the time it is returned: a successor the caller may not view leaves no
    trace."""

    doc_id: str
    """The old document."""
    title: str = Field(repr=False)
    status: Literal["SUPERSEDED"] = "SUPERSEDED"
    replaced_by: str


class RetrievedChunk(_Model):
    tenant_id: str
    doc_id: str
    chunk_id: str
    section_anchor: str
    heading_path: tuple[str, ...] = Field(repr=False)
    title: str = Field(repr=False)
    text: str = Field(repr=False)
    start_line: int
    end_line: int
    start_byte: int | None = None
    """UTF-8 offsets into the source. None only for points indexed before parser version 2."""
    end_byte: int | None = None
    score: float
    """Reranker score when reranked, else the search score. Not comparable across modes.

    Without reranking, chunks keep arrival order. After a refill their scores are not comparable
    either: hybrid (RRF) and IDF scores are relative to the points that round searched, so a
    later chunk can carry a higher score than an earlier one.
    """
    superseded: bool = False
    """For this caller: a successor they may view was served when the chunk was last checked."""
    index_key: str | None = None
    """The served version the text belongs to, for Retriever.unchanged()."""


class RetrievalStats(_Model):
    candidates_seen: int
    documents_checked: int
    documents_denied: int
    stale_dropped: int
    """Points dropped on the registry's word: not the served version, gone, or superseded for
    this caller."""
    refills: int
    starved: bool
    """Fewer than `candidates` authorized chunks although the search was not exhausted."""
    fell_back: bool = False
    """Strategy A or C ran as B because its ListObjects answer may have been incomplete."""
    timings_ms: dict[str, float]


class RetrievalResult(_Model):
    chunks: tuple[RetrievedChunk, ...]
    stats: RetrievalStats


class Reranker(Protocol):
    """Synchronous and CPU-bound; callers run it off the event loop."""

    @property
    def id(self) -> str: ...

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """One score per text, higher is more relevant."""


class Retrieving(Protocol):
    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        """Raises rbac_authz.AuthzUnavailable rather than returning unchecked content."""

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        """What these documents replaced, of what the caller may view. Raises as retrieve."""
