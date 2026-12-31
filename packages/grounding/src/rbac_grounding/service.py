"""question -> authorized chunks -> gate -> model -> verify -> re-check -> response.

Plain async rather than a LlamaIndex Workflow: this is one straight line with early exits, no
loop or fan-out. Retrieval, which does loop, is already a Workflow; wrapping this too would add
events that carry document text and a second cancellation path, and buy nothing.

Nothing here decides who may see a document. The model is shown only what retrieval authorized,
and everything it was shown is checked again before its answer is returned, cited or not: a
claim can draw on a block it does not cite.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from rbac_authz import AuthzUnavailable, Principal
from rbac_domain import QueryOutcome
from rbac_retrieval import RetrievalConfig, RetrievedChunk, Retrieving, SupersededNote

from rbac_grounding.model import AnswerModel, AnswerUnavailable, OutputRejected, Usage
from rbac_grounding.prompt import build_prompt
from rbac_grounding.types import Claim, QueryResponse
from rbac_grounding.verify import Verdict, verify

DEFAULT_SCORE_FLOOR = -7.52
"""A raw logit of BAAI/bge-reranker-base over hybrid candidates; meaningless for another model.

From the DEV split only (docs/results/retrieval-dev.md): the 1st percentile of the top score of
answerable queries. It keeps 99% of those and rejects 13% of the unanswerable ones. It is low
on purpose: the two distributions overlap heavily (AUC 0.77), a wrong abstention here cannot be
recovered, and a weak match that passes still meets the model's "insufficient" and the verifier.
It saves obviously hopeless calls; it is not the quality gate.
"""

MAX_QUESTION_CHARS = 2000

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UsageRecord:
    """For cost tracking: ids and numbers only."""

    request_id: str
    tenant_id: str
    model: str
    usage: Usage


class GroundingRetriever(Retrieving, Protocol):
    async def unchanged(
        self,
        principal: Principal,
        chunks: Sequence[RetrievedChunk],
        *,
        include_superseded: bool = False,
        also: Collection[str] = (),
    ) -> bool:
        """See rbac_retrieval.Retriever.unchanged."""


def _log_usage(record: UsageRecord) -> None:
    logger.info(
        "usage request_id=%s tenant=%s model=%s input=%d cached=%d cache_write=%d output=%d",
        record.request_id,
        record.tenant_id,
        record.model,
        record.usage.input_tokens,
        record.usage.cached_tokens,
        record.usage.cache_write_tokens,
        record.usage.output_tokens,
    )


class AnswerService:
    """Implements rbac_grounding.types.Answering."""

    def __init__(
        self,
        retriever: GroundingRetriever,
        model: AnswerModel,
        *,
        config: RetrievalConfig | None = None,
        score_floor: float | None = DEFAULT_SCORE_FLOOR,
        model_timeout_s: float = 30.0,
        recheck_timeout_s: float = 10.0,
        record_usage: Callable[[UsageRecord], None] = _log_usage,
    ) -> None:
        config = config or RetrievalConfig()
        if score_floor is not None and not config.rerank:
            raise ValueError("score_floor applies to reranker scores; pass None without rerank")
        self._retriever = retriever
        self._model = model
        self._config = config
        self._floor = score_floor
        self._model_timeout_s = model_timeout_s
        self._recheck_timeout_s = recheck_timeout_s
        self._record_usage = record_usage

    async def answer(self, principal: Principal, question: str) -> QueryResponse:
        """Raises rbac_authz.AuthzUnavailable; never answers from unchecked content.

        Also raises ValueError for an empty or oversized question, AnswerUnavailable when the
        model cannot be reached, and rbac_retrieval.RetrievalError when retrieval fails.
        """
        if not question.strip() or len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"question must be 1 to {MAX_QUESTION_CHARS} characters")
        request_id = uuid.uuid4().hex
        result = await self._retriever.retrieve(principal, question, self._config)
        chunks = result.chunks
        if any(chunk.tenant_id != principal.tenant_id for chunk in chunks):
            raise RuntimeError("retrieval returned a chunk outside the caller's tenant")

        notes: tuple[SupersededNote, ...] = ()
        top = max((chunk.score for chunk in chunks), default=None)
        if top is None or (self._floor is not None and not top >= self._floor):
            reason = "no_chunks" if top is None else "below_floor"
            verdict = Verdict(QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE, reason=reason)
        else:
            verdict = await self._drafted(request_id, principal, question, chunks)
            if verdict.claims:
                cited = {c.doc_id for claim in verdict.claims for c in claim.citations}
                notes, allowed = await self._confirm(principal, chunks, sorted(cited))
                if not allowed:
                    # The same response as for evidence that never existed.
                    notes = ()
                    verdict = Verdict(
                        QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE,
                        reason="changed_during_answer",
                    )

        logger.info(
            "answer request_id=%s tenant=%s user=%s outcome=%s reason=%s top_score=%s chunks=%s",
            request_id,
            principal.tenant_id,
            principal.user_id,
            verdict.outcome.value,
            verdict.reason,
            "-" if top is None else f"{top:.2f}",
            ",".join(chunk.chunk_id for chunk in chunks),
        )
        claims: tuple[Claim, ...] = verdict.claims
        return QueryResponse(
            request_id=request_id, outcome=verdict.outcome, claims=claims, notes=notes
        )

    async def _drafted(
        self,
        request_id: str,
        principal: Principal,
        question: str,
        chunks: Sequence[RetrievedChunk],
    ) -> Verdict:
        prompt = build_prompt(question, chunks)
        output = None
        rejected: OutputRejected | None = None
        try:
            async with asyncio.timeout(self._model_timeout_s):
                output = await self._model.generate(prompt)
        except OutputRejected as error:
            rejected = error
        except TimeoutError:
            pass
        usage = output.usage if output else rejected.usage if rejected else None
        if usage is not None:
            self._record_usage(UsageRecord(request_id, principal.tenant_id, self._model.id, usage))
        if rejected is not None:
            return Verdict(QueryOutcome.CITATION_CHECK_FAILED, reason=rejected.reason)
        if output is None:
            raise AnswerUnavailable("model deadline exceeded")
        by_ref = {d.ref: chunk for d, chunk in zip(prompt.documents, chunks, strict=True)}
        return verify(output.draft, by_ref, question)

    async def _confirm(
        self, principal: Principal, chunks: Sequence[RetrievedChunk], cited: Sequence[str]
    ) -> tuple[tuple[SupersededNote, ...], bool]:
        """The notes for the cited documents, and whether everything may still be returned.

        The re-check comes last and covers the documents the notes name as well.
        """
        try:
            async with asyncio.timeout(self._recheck_timeout_s):
                notes = await self._retriever.replaced(principal, cited)
                return notes, await self._retriever.unchanged(
                    principal,
                    chunks,
                    include_superseded=self._config.include_superseded,
                    also={note.doc_id for note in notes},
                )
        except TimeoutError as error:
            raise AuthzUnavailable("re-check deadline exceeded") from error
