"""Ragas baselines over the golden queries.

    uv run python evals/ragas_sweep.py --out OUT [--split dev|test|all] [--reranker bge|none]
    ... --estimate                                   # what judging would cost; calls no model
    ... --metrics faithfulness context_precision --paid --max-usd 2.00      # spends money

Needs `make up`. Like answer_eval.py it works in a temporary collection and OpenFGA store.

Free: recall@k over (doc_id, section_anchor) pairs, and Ragas' ID-based context precision and
recall over what the model would be shown. No model judges anything. The Ragas ID metrics
compare sets, so several chunks of one section count once, and with one labelled section and
five chunks precision cannot be much above 0.2 to 1.0 depending on how many sections they span.

Paid: Ragas faithfulness (of the verified claims to the blocks the answer model was sent) and
LLM context precision (with the text of the labelled sections as the reference, which is source
text, not a written answer). Both use our own Ragas LLM, not llm_factory: instructor retries
behind the caller's back, which a spending cap cannot allow. Every call, answer or judge, has
its worst-case cost reserved from --max-usd first.

Only chunks that passed the leak audit are sent to a judge. Reports carry ids and numbers only.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import openai
from ablation import Auditor as RetrievalAuditor
from answer_eval import (
    MAX_CONSECUTIVE_FAILURES,
    Auditor,
    Budgeted,
    BudgetExceeded,
    Recorder,
    environment,
)
from metrics import Section, bootstrap, recall_at_k
from pydantic import BaseModel
from ragas.dataset_schema import SingleTurnSample
from ragas.llms.base import InstructorBaseRagasLLM
from ragas.metrics import IDBasedContextPrecision, IDBasedContextRecall
from ragas.metrics.collections.context_precision import ContextPrecisionWithReference
from ragas.metrics.collections.context_precision.util import (
    ContextPrecisionInput,
    ContextPrecisionOutput,
    ContextPrecisionPrompt,
)
from ragas.metrics.collections.faithfulness import Faithfulness
from ragas.metrics.collections.faithfulness.util import (
    NLIStatementInput,
    NLIStatementOutput,
    NLIStatementPrompt,
    StatementGeneratorInput,
    StatementGeneratorOutput,
    StatementGeneratorPrompt,
)
from rbac_authz import AuthzUnavailable, Principal
from rbac_domain import Chunk, GoldenQuery, QueryOutcome, Split
from rbac_grounding import (
    DEFAULT_MODEL,
    DEFAULT_SCORE_FLOOR,
    AnswerModel,
    AnswerService,
    AnswerUnavailable,
    OpenAIAnswerModel,
    Usage,
    build_prompt,
)
from rbac_grounding.fake import FakeModel
from rbac_grounding.openai_model import BASE_URL, MAX_OUTPUT_TOKENS
from rbac_grounding.pricing import CHECKED, PRICES, SOURCE, Price
from rbac_grounding.verify import MAX_CLAIM_CHARS, MAX_CLAIMS
from rbac_parsing import chunk_document
from rbac_retrieval import RetrievalConfig, RetrievalError, RetrievedChunk, Retrieving

# Ragas sends usage analytics unless told not to. It reads this at its first event, not on import.
os.environ["RAGAS_DO_NOT_TRACK"] = "true"

RECALL_AT = (1, 3, 5, 10)
CONTEXT_K = RetrievalConfig().top_k
"""How many chunks the answer model is shown."""
LLM_METRICS = ("faithfulness", "context_precision")
_ATTEMPTS = 4
_BACKOFF_S = 2.0

JUDGE_PRICES = {
    # Checked on the date and page in rbac_grounding.pricing.
    "gpt-6.1-terra": Price(input=1.00, cached_input=0.05, cache_write=1.25, output=5.00),
    "gpt-6-luna": PRICES["gpt-6-luna"],
}
DEFAULT_JUDGE = "gpt-6.1-terra"
"""Not the answer model: a model grading its own answers is a weak check."""
_OVERHEAD_TOKENS = 500

# Guesses for the expected cost. Nothing here has been measured.
_ASSUMED_ANSWER_TOKENS = 500
_ASSUMED_ANSWER_CHARS = 600
_ASSUMED_JUDGE_TOKENS = {"statements": 300, "verdicts": 600, "context": 200}

T = TypeVar("T", bound=BaseModel)


class JudgeFailed(Exception):
    """The judge gave nothing usable. The message never carries text."""


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    return dict(openai.pydantic_function_tool(model)["function"]["parameters"])


def call_ceiling(price: Price, prompt: str, schema: type[BaseModel], max_output: int) -> float:
    """One token per byte of input and the whole output allowance, as answer_eval reserves."""
    size = len((prompt + json.dumps(strict_schema(schema))).encode())
    return price.ceiling(size + _OVERHEAD_TOKENS, max_output)


class Judge(InstructorBaseRagasLLM):
    """A Ragas LLM that spends from the same cap as the answer model."""

    def __init__(
        self,
        client: openai.AsyncOpenAI,
        model: str,
        price: Price,
        budget: Budgeted,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        self.client = client
        self.model = model
        self.price = price
        self.budget = budget
        self.max_output_tokens = max_output_tokens
        self.calls = 0
        self.usage: list[Usage] = []

    def generate(self, prompt: str, response_model: type[T]) -> T:
        raise NotImplementedError("async only")

    async def agenerate(self, prompt: str, response_model: type[T]) -> T:
        reserved = call_ceiling(self.price, prompt, response_model, self.max_output_tokens)
        if self.budget.spent + reserved > self.budget.max_usd:
            raise BudgetExceeded(f"spent ${self.budget.spent:.4f} of ${self.budget.max_usd:.4f}")
        self.budget.spent += reserved  # stays spent unless the reply says what it used
        self.calls += 1
        response: Any = None
        failure = None
        try:
            response = await self.client.responses.create(
                model=self.model,
                input=prompt,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": response_model.__name__,
                        "strict": True,
                        "schema": strict_schema(response_model),
                    }
                },
                max_output_tokens=self.max_output_tokens,
                reasoning={"effort": "low"},
                store=False,
                service_tier="default",
                # Without a breakpoint, explicit mode writes no cache.
                prompt_cache_options={"mode": "explicit"},
            )
        except Exception as error:
            failure = type(error).__name__
        if response is None:
            raise JudgeFailed(f"judge request failed: {failure}")
        if response.usage is not None:
            details = response.usage.input_tokens_details
            usage = Usage(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cached_tokens=getattr(details, "cached_tokens", 0) or 0,
                cache_write_tokens=getattr(details, "cache_write_tokens", 0) or 0,
            )
            self.usage.append(usage)
            self.budget.spent += self.price.cost(usage) - reserved
        if response.status != "completed":
            raise JudgeFailed(f"judge response {response.status}")
        parsed = None
        try:
            parsed = response_model.model_validate_json(response.output_text)
        except ValueError:
            failure = "malformed or refused"
        if parsed is None:
            raise JudgeFailed(f"judge output {failure}")
        return parsed


def section_id(section: Section) -> str:
    return f"{section[0]}#{section[1]}"


async def retrieval_metrics(
    ranked: Sequence[Section], relevant: Sequence[Section]
) -> dict[str, float]:
    """`relevant` must not be empty. Precision of an empty result is 0, not undefined."""
    values = {f"recall@{k}": recall_at_k(ranked, relevant, k) for k in RECALL_AT}
    shown = [section_id(s) for s in ranked[:CONTEXT_K]]
    sample = SingleTurnSample(
        retrieved_context_ids=shown,
        reference_context_ids=[section_id(s) for s in relevant],
    )
    for name, metric in (
        ("id_context_precision", IDBasedContextPrecision()),
        ("id_context_recall", IDBasedContextRecall()),
    ):
        values[name] = float(await metric.single_turn_ascore(sample)) if shown else 0.0
    return values


@dataclass
class Retrieved:
    rows: list[dict[str, Any]] = field(default_factory=list)
    chunks: dict[str, tuple[RetrievedChunk, ...]] = field(default_factory=dict)
    """By query_id, the CONTEXT_K shown to a model. Held in memory only."""
    leaks: list[dict[str, Any]] = field(default_factory=list)
    authz_retries: int = 0


async def sweep_retrieval(
    retriever: Retrieving,
    queries: Sequence[GoldenQuery],
    config: RetrievalConfig,
    auditor: RetrievalAuditor,
) -> Retrieved:
    out = Retrieved()
    for n, query in enumerate(queries, 1):
        principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
        # A busy machine can miss the permission deadline. Retrieval then returns nothing, and
        # asking again is the only thing done about it.
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                result = await retriever.retrieve(principal, query.text, config)
                break
            except AuthzUnavailable:
                if attempt == _ATTEMPTS:
                    raise
                out.authz_retries += 1
                await asyncio.sleep(_BACKOFF_S * attempt)
        leaks = [asdict(leak) for leak in auditor.audit("sweep", query, result, [])]
        out.leaks += leaks
        ranked = [(c.doc_id, c.section_anchor) for c in result.chunks]
        out.chunks[query.query_id] = () if leaks else result.chunks[:CONTEXT_K]
        out.rows.append(
            {
                "query_id": query.query_id,
                "split": query.split.value,
                "category": query.category,
                "expected": query.expected_outcome.value,
                "returned": [section_id(s) for s in ranked],
                "relevant": [section_id(s) for s in query.relevant],
                "metrics": await retrieval_metrics(ranked, query.relevant)
                if query.relevant
                else None,
            }
        )
        if n % 50 == 0:
            print(f"retrieved {n}/{len(queries)}", file=sys.stderr, flush=True)
    return out


def context_text(title: str, section: str, text: str) -> str:
    """A block as the answer model sees it, without the markers."""
    return f"{title}\n{section}\n{text}"


class Sources:
    """The text of each labelled section, from the corpus: the reference for context precision."""

    def __init__(self, chunks: Sequence[Chunk]) -> None:
        self._text: dict[tuple[str, str, str], list[str]] = {}
        for c in chunks:
            self._text.setdefault((c.tenant_id, c.doc_id, c.section_anchor), []).append(c.text)

    def reference(self, query: GoldenQuery) -> str:
        return "\n".join(t for s in query.relevant for t in self._text[(query.tenant_id, *s)])


@dataclass
class Judging:
    """What a paid run needs. `service` and `recorder` only for faithfulness."""

    llm: Judge
    metrics: Sequence[str]
    sources: Sources
    service: AnswerService | None = None
    recorder: Recorder | None = None
    auditor: Auditor | None = None


async def judge_query(
    judging: Judging,
    query: GoldenQuery,
    chunks: Sequence[RetrievedChunk],
    row: dict[str, Any],
) -> None:
    """Fills row["judged"] and row["leaks"]. Raises BudgetExceeded."""
    scores: dict[str, float | None] = {}
    row["judged"] = scores
    row["leaks"] = []
    if "context_precision" in judging.metrics and query.relevant and chunks:
        result = await ContextPrecisionWithReference(llm=judging.llm).ascore(
            user_input=query.text,
            reference=judging.sources.reference(query),
            retrieved_contexts=[
                context_text(c.title, " > ".join(c.heading_path), c.text) for c in chunks
            ],
        )
        scores["context_precision"] = _number(result.value)
    if "faithfulness" not in judging.metrics:
        return
    assert judging.service and judging.recorder and judging.auditor
    principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
    judging.recorder.prompt = None
    response = await judging.service.answer(principal, query.text)
    row["outcome"] = response.outcome.value
    prompt = judging.recorder.prompt
    if prompt:
        row["leaks"] = judging.auditor.prompt_leaks(principal, query, prompt)
    if row["leaks"] or prompt is None or response.outcome != QueryOutcome.ANSWERED:
        return
    result = await Faithfulness(llm=judging.llm).ascore(
        user_input=query.text,
        response=" ".join(claim.text for claim in response.claims),
        retrieved_contexts=[context_text(d.title, d.section, d.text) for d in prompt.documents],
    )
    scores["faithfulness"] = _number(result.value)


def _number(value: float) -> float | None:
    return None if math.isnan(value) else float(value)


async def judge_all(
    judging: Judging,
    queries: Sequence[GoldenQuery],
    found: Retrieved,
    fork: Callable[[], Judging] | None = None,
    workers: int = 1,
) -> str | None:
    """Returns why it stopped early, if it did.

    Workers share one budget, which reserves before it awaits, so the cap holds at any
    number of them. Each needs its own answer service and recorder, which `fork` makes.
    """
    pending = iter(zip(queries, found.rows, strict=True))
    stopped: str | None = None
    failures = 0

    async def work(own: Judging) -> None:
        nonlocal stopped, failures
        for query, row in pending:
            if stopped:
                return
            reason = None
            try:
                await judge_query(own, query, found.chunks[query.query_id], row)
                failures = 0
            except BudgetExceeded as exceeded:
                reason = str(exceeded)
            except (JudgeFailed, AnswerUnavailable, AuthzUnavailable, RetrievalError) as failed:
                row["judge_error"] = str(failed)
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    reason = f"{failures} failures in a row"
            except Exception as crash:  # type name only: messages can quote text
                reason = f"crashed on {query.query_id}: {type(crash).__name__}"
            if row.get("leaks"):
                reason = f"leak on {query.query_id}"
            stopped = stopped or reason

    extra = workers - 1 if fork else 0
    await asyncio.gather(work(judging), *(work(fork()) for _ in range(extra) if fork))
    return stopped


def _interval(values: Sequence[float]) -> dict[str, float]:
    return asdict(bootstrap(values))


def _averages(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ranked = [r["metrics"] for r in rows if r["metrics"]]
    out: dict[str, Any] = {"queries": len(rows), "ranked_queries": len(ranked), "metrics": {}}
    if ranked:
        out["metrics"] = {name: _interval([m[name] for m in ranked]) for name in ranked[0]}
    for name in LLM_METRICS:
        scores = [r["judged"][name] for r in rows if r.get("judged", {}).get(name) is not None]
        if scores:
            out["metrics"][name] = _interval(scores)
    return out


def summarise(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per split, overall and by category. Splits are never pooled: settings came from dev."""
    out: dict[str, Any] = {}
    for split in sorted({r["split"] for r in rows}):
        part = [r for r in rows if r["split"] == split]
        out[split] = {
            "all": _averages(part),
            "categories": {
                c: _averages([r for r in part if r["category"] == c])
                for c in sorted({r["category"] for r in part})
            },
        }
    return out


def render(meta: Mapping[str, Any], summary: Mapping[str, Any], stopped: str | None) -> str:
    out = ["# Ragas sweep", ""] + [f"- {key}: {value}" for key, value in meta.items()]
    if stopped:
        out += ["", f"**Stopped early: {stopped}**"]
    out += ["", "Mean [95% bootstrap interval] (n). ID metrics use the chunks shown to a model."]
    for split, part in summary.items():
        groups = {"all": part["all"], **part["categories"]}
        names = list(dict.fromkeys(n for g in groups.values() for n in g["metrics"]))
        out += ["", f"## {split}", "", f"| category | {' | '.join(names)} |"]
        out += [f"|{'---|' * (len(names) + 1)}"]
        for category, group in groups.items():
            if not group["metrics"]:
                continue
            cells = [
                f"{m['mean']:.3f} [{m['low']:.3f}, {m['high']:.3f}] ({m['n']})"
                if (m := group["metrics"].get(n))
                else "-"
                for n in names
            ]
            out.append(f"| {category} | {' | '.join(cells)} |")
    return "\n".join(out) + "\n"


@dataclass
class Estimate:
    calls: int = 0
    expected_usd: float = 0.0
    worst_usd: float = 0.0

    def add(self, expected: float | None, worst: float) -> None:
        """`expected` is None for a call that only the worst case makes."""
        self.calls += 1
        self.expected_usd += expected or 0.0
        self.worst_usd += worst


def estimate(
    queries: Sequence[GoldenQuery],
    chunks: Mapping[str, Sequence[RetrievedChunk]],
    sources: Sources,
    judge_model: str,
    answer_model: str = DEFAULT_MODEL,
) -> dict[str, Estimate]:
    """Prices the prompts Ragas would send. Expected: characters / 4 and assumed output sizes,
    judging faithfulness only where an answer is expected. Worst: every query answered at the
    longest verified length, priced as the cap reserves it. Calls below the score floor or
    refused by the verifier are not subtracted."""
    judge = JUDGE_PRICES[judge_model]
    answering = PRICES[answer_model]
    budget = Budgeted(FakeModel(), answering, 0)
    out = {name: Estimate() for name in ("answers", "faithfulness", "context_precision")}

    def judged(prompt: str, schema: type[BaseModel], tokens: str) -> float:
        size = (len(prompt) + len(json.dumps(strict_schema(schema)))) // 4
        used = Usage(input_tokens=size, output_tokens=_ASSUMED_JUDGE_TOKENS[tokens])
        return judge.cost(used)

    def ceiling(prompt: str, schema: type[BaseModel]) -> float:
        return call_ceiling(judge, prompt, schema, MAX_OUTPUT_TOKENS)

    for query in queries:
        shown = chunks[query.query_id]
        if not shown:
            continue
        contexts = [context_text(c.title, " > ".join(c.heading_path), c.text) for c in shown]
        if query.relevant:
            for context in contexts:
                prompt = ContextPrecisionPrompt().to_string(
                    ContextPrecisionInput(
                        question=query.text, context=context, answer=sources.reference(query)
                    )
                )
                out["context_precision"].add(
                    judged(prompt, ContextPrecisionOutput, "context"),
                    ceiling(prompt, ContextPrecisionOutput),
                )
        asked = build_prompt(query.text, shown)
        used = Usage(
            input_tokens=(len(asked.system) + len(asked.user)) // 4,
            output_tokens=_ASSUMED_ANSWER_TOKENS,
        )
        out["answers"].add(answering.cost(used), budget.ceiling(asked))

        likely = query.expected_outcome == QueryOutcome.ANSWERED
        longest = "x" * (MAX_CLAIMS * MAX_CLAIM_CHARS)
        context = "\n".join(contexts)

        def statements(answer: str, question: str = query.text) -> str:
            data = StatementGeneratorInput(question=question, answer=answer)
            return str(StatementGeneratorPrompt().to_string(data))

        def verdicts(items: list[str], context: str = context) -> str:
            data = NLIStatementInput(context=context, statements=items)
            return str(NLIStatementPrompt().to_string(data))

        short = statements("x" * _ASSUMED_ANSWER_CHARS)
        out["faithfulness"].add(
            judged(short, StatementGeneratorOutput, "statements") if likely else None,
            ceiling(statements(longest), StatementGeneratorOutput),
        )
        four = verdicts(["x" * 150] * 4)
        # The statements cannot be longer than the judge's output allowance.
        out["faithfulness"].add(
            judged(four, NLIStatementOutput, "verdicts") if likely else None,
            ceiling(verdicts(["x" * 4 * MAX_OUTPUT_TOKENS]), NLIStatementOutput),
        )
    return out


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ragas_sweep")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", choices=("dev", "test", "all"), default="all")
    parser.add_argument("--limit", type=int, help="first N queries of each split")
    parser.add_argument("--embedder", choices=("fastembed", "fake"), default="fastembed")
    parser.add_argument("--reranker", choices=("bge", "none"), default="bge")
    parser.add_argument("--coreml", action="store_true", help="rerank on the Mac's GPU")
    parser.add_argument("--estimate", action="store_true", help="price judging; calls no model")
    parser.add_argument(
        "--metrics", nargs="+", choices=LLM_METRICS, default=[], help="LLM-judged; costs money"
    )
    parser.add_argument("--judge-model", choices=sorted(JUDGE_PRICES), default=DEFAULT_JUDGE)
    parser.add_argument("--answer-model", choices=sorted(PRICES), default=DEFAULT_MODEL)
    parser.add_argument("--paid", action="store_true", help="allow calls that cost money")
    parser.add_argument("--max-usd", type=float, help="hard cap for a paid run")
    parser.add_argument("--workers", type=int, default=1, help="queries judged at once")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.metrics:
        capped = args.max_usd is not None and 0 < args.max_usd < math.inf
        if not args.paid or not capped:
            parser.error("--metrics costs money: pass --paid and a positive --max-usd")
        if args.estimate:
            parser.error("--estimate calls no model: do not combine it with --metrics")
    elif args.paid or args.max_usd is not None:
        parser.error("--paid and --max-usd only apply to --metrics")
    return args


def select(queries: Sequence[GoldenQuery], split: str, limit: int | None) -> list[GoldenQuery]:
    splits = list(Split) if split == "all" else [Split(split)]
    return [q for s in splits for q in [q for q in queries if q.split == s][:limit]]


async def run(args: argparse.Namespace) -> int:
    client = None
    answering = None
    if args.metrics:
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            print("OPENAI_API_KEY is not set", file=sys.stderr)
            return 2
        client = openai.AsyncOpenAI(api_key=key, base_url=BASE_URL, timeout=60, max_retries=0)
        answering = OpenAIAnswerModel(args.answer_model)
    reranking = args.reranker == "bge"
    providers = ["CoreMLExecutionProvider"] if args.coreml else None
    config = RetrievalConfig(top_k=max(RECALL_AT), rerank=reranking)
    estimates: dict[str, Estimate] = {}
    budget = judge = None
    stopped = None
    try:
        async with environment(args.embedder, args.reranker, providers) as env:
            queries = select(env.corpus.queries, args.split, args.limit)
            chunks = [c for d in env.corpus.documents for c in chunk_document(d, 1600)]
            sources = Sources(chunks)
            auditor = Auditor(env.corpus)
            found = await sweep_retrieval(
                env.retriever, queries, config, RetrievalAuditor(auditor.reference, chunks)
            )
            if args.estimate:
                estimates = estimate(
                    queries, found.chunks, sources, args.judge_model, args.answer_model
                )
            if client and answering and not found.leaks:
                model: AnswerModel = answering
                budget = Budgeted(model, PRICES[args.answer_model], args.max_usd)
                judge = Judge(client, args.judge_model, JUDGE_PRICES[args.judge_model], budget)

                def fork() -> Judging:
                    assert judge and budget
                    recorder = Recorder(budget)
                    service = AnswerService(
                        env.retriever,
                        recorder,
                        config=RetrievalConfig(rerank=reranking),
                        score_floor=DEFAULT_SCORE_FLOOR if reranking else None,
                        model_timeout_s=60,
                        record_usage=lambda _: None,
                    )
                    return Judging(judge, args.metrics, sources, service, recorder, auditor)

                stopped = await judge_all(fork(), queries, found, fork, args.workers)
    finally:
        if client:
            await client.close()
        if answering:
            await answering.close()

    meta: dict[str, Any] = {
        "split": args.split,
        "limit": args.limit,
        "queries": len(found.rows),
        "embedder": args.embedder,
        "reranker": args.reranker + (" (CoreML)" if args.coreml and reranking else ""),
        "context_k": CONTEXT_K,
        "authz_retries": found.authz_retries,
        "llm_metrics": args.metrics or "none",
        "leaks": len(found.leaks) + sum(len(r.get("leaks", [])) for r in found.rows),
        "finished": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if budget and judge:
        meta |= {
            "answer_model": args.answer_model,
            "judge_model": args.judge_model,
            "judge_calls": judge.calls,
            "judge_errors": sum("judge_error" in r for r in found.rows),
            "cost_usd_at_most": round(budget.spent, 6),
            "max_usd": args.max_usd,
        }
    summary = summarise(found.rows)
    report = {"meta": meta, "stopped": stopped, "summary": summary, "queries": found.rows}
    if estimates:
        report["estimate"] = {name: asdict(e) for name, e in estimates.items()}
        print(f"prices of {CHECKED} from {SOURCE}; judge {args.judge_model}")
        for name, e in estimates.items():
            print(
                f"estimate {name}: {e.calls} calls at most, expected ${e.expected_usd:.4f}, "
                f"worst ${e.worst_usd:.4f}"
            )
    args.out.mkdir(parents=True, exist_ok=True)
    stem = args.out / f"ragas-{args.split}-{args.reranker}"
    stem.with_suffix(".json").write_text(json.dumps(report, indent=1) + "\n")
    stem.with_suffix(".md").write_text(render(meta, summary, stopped))
    print(f"wrote {stem}.md and .json: {meta['queries']} queries, {meta['leaks']} leaks")
    if meta["leaks"]:
        return 1
    return 2 if stopped else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("ragas").setLevel(logging.ERROR)
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
