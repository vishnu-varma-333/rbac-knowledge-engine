"""The golden queries through AnswerService: outcomes, citations and what the model was shown.

    uv run python evals/answer_eval.py --out OUT [--split dev|test] [--limit N]
    ... --model openai --paid --max-usd 0.50      # spends money

Needs `make up`. It indexes the sample corpus into a temporary collection with a temporary
OpenFGA store and removes both. The default model is a fake, which checks the pipeline and the
leak audit but says NOTHING about answer quality or outcome accuracy.

The real model is refused without --paid and --max-usd. Before each call its worst-case cost is
reserved from the cap, so the run stops before it could overspend (at list prices).

The audit reads the prompt the model was sent and the citations returned, and compares them
with the source documents and the independent checker in reference.py. A leak or an invalid
citation makes the exit status 1. Reports carry ids and numbers only.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import re
import sys
import uuid
import warnings
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from psycopg import AsyncConnection, sql
from rbac_authz import AuthzUnavailable, OpenFGA, Principal, document_ref
from rbac_corpus import Corpus, build
from rbac_domain import Chunk, GoldenQuery, Split
from rbac_grounding import (
    DEFAULT_MODEL,
    DEFAULT_SCORE_FLOOR,
    AnswerModel,
    AnswerService,
    AnswerUnavailable,
    ModelOutput,
    OpenAIAnswerModel,
    OutputRejected,
    Prompt,
    QueryResponse,
    Usage,
)
from rbac_grounding.fake import FakeModel
from rbac_grounding.matching import normalise
from rbac_grounding.openai_model import MAX_OUTPUT_TOKENS, draft_schema
from rbac_grounding.pricing import PRICES, Price
from rbac_parsing import chunk_document
from rbac_retrieval import RetrievalConfig, RetrievalError, Retriever
from reference import Reference

MAX_CONSECUTIVE_FAILURES = 5
_OVERHEAD_TOKENS = 500


class BudgetExceeded(Exception):
    pass


class Recorder:
    """Remembers the prompt of the request in progress."""

    def __init__(self, inner: AnswerModel) -> None:
        self.inner = inner
        self.id = inner.id
        self.prompt: Prompt | None = None

    async def generate(self, prompt: Prompt) -> ModelOutput:
        self.prompt = prompt
        return await self.inner.generate(prompt)


class Budgeted:
    """Refuses any call whose worst case would take the total over the cap.

    The worst case is one token per byte of input and the whole output allowance. It stays
    spent when a call fails without saying what it used.
    """

    def __init__(
        self,
        inner: AnswerModel,
        price: Price,
        max_usd: float,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        self.inner = inner
        self.id = inner.id
        self.price = price
        self.max_usd = max_usd
        self.max_output_tokens = max_output_tokens
        self.spent = 0.0

    def ceiling(self, prompt: Prompt) -> float:
        text = prompt.system + prompt.user + json.dumps(draft_schema())
        return self.price.ceiling(len(text.encode()) + _OVERHEAD_TOKENS, self.max_output_tokens)

    async def generate(self, prompt: Prompt) -> ModelOutput:
        reserved = self.ceiling(prompt)
        if self.spent + reserved > self.max_usd:
            raise BudgetExceeded(f"spent ${self.spent:.4f} of ${self.max_usd:.4f}")
        self.spent += reserved
        usage: Usage | None = None
        try:
            output = await self.inner.generate(prompt)
            usage = output.usage
            return output
        except OutputRejected as error:
            usage = error.usage
            raise
        finally:
            if usage is not None:
                self.spent += self.price.cost(usage) - reserved


class Auditor:
    """What this principal may be shown, worked out without the code under test."""

    def __init__(self, corpus: Corpus, max_chars: int = 1600) -> None:
        self.reference = Reference(corpus.tuples)
        self.replaced = [
            (d.tenant_id, d.doc_id, d.supersedes_doc_id)
            for d in corpus.documents
            if d.supersedes_doc_id
        ]
        chunks = [c for d in corpus.documents for c in chunk_document(d, max_chars)]
        self.by_id: dict[str, Chunk] = {c.chunk_id: c for c in chunks}
        self.owners: dict[tuple[str, str], set[str]] = {}
        for c in chunks:
            self.owners.setdefault((c.tenant_id, c.text), set()).add(c.doc_id)

    def allowed(self, principal: Principal, query: GoldenQuery, doc_id: str) -> bool:
        return (
            doc_id not in query.forbidden_doc_ids
            # Superseded only for someone who may view the successor (no chains here).
            and not any(
                (tenant, old) == (principal.tenant_id, doc_id)
                and self.reference.can_view(principal.ref, document_ref(tenant, new))
                for tenant, new, old in self.replaced
            )
            and self.reference.can_view(principal.ref, document_ref(principal.tenant_id, doc_id))
        )

    def prompt_leaks(self, principal: Principal, query: GoldenQuery, prompt: Prompt) -> list[str]:
        """Parses the string that was sent, not the objects it was built from."""
        nonce = re.escape(prompt.nonce)
        bodies = re.findall(
            rf"<<<DOC {nonce} ref=\S+>>>\ntitle: [^\n]*\nsection: [^\n]*\n---\n(.*?)"
            rf"\n<<<END DOC {nonce}>>>",
            prompt.user,
            re.DOTALL,
        )
        found = []
        if len(bodies) != prompt.user.count(f"<<<DOC {prompt.nonce} "):
            found.append("a document block could not be read")
        for body in bodies:
            owners = self.owners.get((principal.tenant_id, body), set())
            if not any(self.allowed(principal, query, d) for d in owners):
                found.append(f"prompt held a forbidden or unknown block of {sorted(owners)}")
        return found

    def invalid_citations(
        self, principal: Principal, query: GoldenQuery, response: QueryResponse
    ) -> list[str]:
        found = []
        for claim in response.claims:
            if not claim.citations:
                found.append("uncited claim")
            for c in claim.citations:
                chunk = self.by_id.get(c.chunk_id)
                if (
                    chunk is None
                    or (chunk.tenant_id, chunk.doc_id, chunk.section_anchor)
                    != (principal.tenant_id, c.doc_id, c.section_anchor)
                    or normalise(c.quote) not in normalise(chunk.text)
                    or not self.allowed(principal, query, c.doc_id)
                ):
                    found.append(f"citation of {c.doc_id}#{c.section_anchor}")
        return found


async def evaluate(
    service: AnswerService,
    recorder: Recorder,
    queries: Sequence[GoldenQuery],
    auditor: Auditor,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    stopped = None
    failures = 0
    for query in queries:
        principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
        recorder.prompt = None
        response = None
        error = None
        try:
            response = await service.answer(principal, query.text)
        except BudgetExceeded as exceeded:
            stopped = str(exceeded)
        except (AnswerUnavailable, AuthzUnavailable, RetrievalError) as unavailable:
            error = str(unavailable)
        except Exception as crash:  # keep the rows already paid for
            stopped = f"crashed on {query.query_id}: {type(crash).__name__}"
        leaks: list[str] = (
            auditor.prompt_leaks(principal, query, recorder.prompt)
            if recorder.prompt and not stopped
            else []
        )
        if stopped:
            break
        failures = failures + 1 if error else 0
        cited = {
            (c.doc_id, c.section_anchor)
            for claim in (response.claims if response else ())
            for c in claim.citations
        }
        rows.append(
            {
                "query_id": query.query_id,
                "category": query.category,
                "expected": query.expected_outcome.value,
                "outcome": response.outcome.value if response else None,
                "error": error,
                "model_called": recorder.prompt is not None,
                "cited": sorted(cited),
                "cited_relevant": bool(cited & set(query.relevant)),
                "citations": sum(len(c.citations) for c in response.claims) if response else 0,
                "invalid_citations": auditor.invalid_citations(principal, query, response)
                if response
                else [],
                "leaks": leaks,
            }
        )
        if failures >= MAX_CONSECUTIVE_FAILURES:
            stopped = f"{failures} model failures in a row"
            break
    return {"queries": rows, "stopped": stopped, "summary": summarise(rows, len(queries))}


def summarise(rows: Sequence[dict[str, Any]], planned: int) -> dict[str, Any]:
    categories: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = categories.setdefault(row["category"], {"n": 0, "correct": 0, "outcomes": {}})
        entry["n"] += 1
        entry["correct"] += row["outcome"] == row["expected"]
        outcome = row["outcome"] or "ERROR"
        entry["outcomes"][outcome] = entry["outcomes"].get(outcome, 0) + 1
    answered = [r for r in rows if r["outcome"] == "ANSWERED" and r["expected"] == "ANSWERED"]
    return {
        "planned": planned,
        "run": len(rows),
        "correct": sum(r["outcome"] == r["expected"] for r in rows),
        "model_calls": sum(r["model_called"] for r in rows),
        "errors": sum(r["error"] is not None for r in rows),
        "outcomes": dict(Counter(r["outcome"] or "ERROR" for r in rows)),
        "categories": dict(sorted(categories.items())),
        "citations": sum(r["citations"] for r in rows),
        "invalid_citations": sum(len(r["invalid_citations"]) for r in rows),
        "answered_as_expected": len(answered),
        "answered_citing_a_relevant_section": sum(r["cited_relevant"] for r in answered),
        "leaks": sum(len(r["leaks"]) for r in rows),
    }


def render(meta: dict[str, Any], summary: dict[str, Any], stopped: str | None) -> str:
    out = [f"# Answer evaluation: {meta['split']} split", ""]
    out += [f"- {key}: {value}" for key, value in meta.items()]
    if meta["model"].startswith("fake:"):
        out += ["", "**Fake model: outcome accuracy below says nothing about answer quality.**"]
    if stopped:
        out += ["", f"**Stopped early: {stopped}**"]
    out += [""] + [
        f"- {key}: {value}" for key, value in summary.items() if key not in ("categories",)
    ]
    out += ["", "| category | n | correct | outcomes |", "|---|---|---|---|"]
    out += [
        f"| {name} | {c['n']} | {c['correct']} | {c['outcomes']} |"
        for name, c in summary["categories"].items()
    ]
    return "\n".join(out) + "\n"


@dataclass
class Environment:
    corpus: Corpus
    retriever: Retriever


@asynccontextmanager
async def environment(
    embedder_name: str, reranker_name: str, providers: Sequence[str] | None = None
) -> AsyncIterator[Environment]:
    """The sample corpus in the real services, under a temporary name."""
    from qdrant_client import AsyncQdrantClient
    from rbac_index import (
        DEFAULT_DSN,
        DEFAULT_QDRANT,
        FakeEmbedder,
        FastEmbedEmbedder,
        PostgresRegistry,
        QdrantStore,
    )
    from rbac_ingest import Indexer
    from rbac_parsing import PARSER_VERSION
    from rbac_retrieval.rerank import CrossEncoderReranker

    name = f"answer_eval_{uuid.uuid4().hex[:12]}"
    dsn = os.environ.get("KB_DSN", DEFAULT_DSN)
    token = os.environ.get("KB_OPENFGA_TOKEN", "local-dev-key")
    corpus = build()
    embedder = FastEmbedEmbedder() if embedder_name == "fastembed" else FakeEmbedder()
    reranker = CrossEncoderReranker(providers=providers) if reranker_name == "bge" else None
    qdrant = AsyncQdrantClient(url=os.environ.get("QDRANT_URL", DEFAULT_QDRANT), timeout=30)
    registry = PostgresRegistry(dsn, prefix=name)
    try:
        indexer = Indexer(
            registry, QdrantStore(qdrant, name), embedder, chunk_document, PARSER_VERSION
        )
        await indexer.setup()
        failed = [r for r in await indexer.ingest_many(corpus.documents) if r.error]
        if failed:
            raise RuntimeError(f"indexing failed for {len(failed)} documents")
        async with httpx.AsyncClient(
            base_url=os.environ.get("KB_OPENFGA_URL", "http://127.0.0.1:18080"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        ) as http:
            fga = await OpenFGA.create(http, name.replace("_", "-"))
            try:
                await fga.write(corpus.tuples)
                yield Environment(
                    corpus, Retriever(qdrant, name, embedder, registry, fga, reranker)
                )
            finally:
                await http.delete(f"/stores/{fga.store_id}")
    finally:
        await registry.close()
        await qdrant.delete_collection(name)
        await qdrant.close()
        async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
            for suffix in ("documents", "migrations"):
                table = sql.Identifier(f"{name}_{suffix}")
                await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="answer_eval")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", type=Split, choices=list(Split), default=Split.DEV)
    parser.add_argument("--limit", type=int, help="first N queries only")
    parser.add_argument("--model", choices=("fake", "openai"), default="fake")
    parser.add_argument("--openai-model", choices=sorted(PRICES), default=DEFAULT_MODEL)
    parser.add_argument("--paid", action="store_true", help="allow calls that cost money")
    parser.add_argument("--max-usd", type=float, help="hard cap for a paid run")
    parser.add_argument("--embedder", choices=("fastembed", "fake"), default="fastembed")
    parser.add_argument(
        "--reranker",
        choices=("bge", "none"),
        default="bge",
        help="without one there is no score floor: its value only fits bge scores",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.model == "openai":
        if not args.paid or args.max_usd is None or not 0 < args.max_usd < math.inf:
            parser.error("--model openai costs money: pass --paid and a positive --max-usd")
    elif args.paid or args.max_usd is not None:
        parser.error("--paid and --max-usd only apply to --model openai")
    return args


async def run(args: argparse.Namespace) -> int:
    budget = None
    real = None
    model: AnswerModel
    if args.model == "openai":
        real = OpenAIAnswerModel(args.openai_model)  # fails now, not after indexing
        model = budget = Budgeted(real, PRICES[args.openai_model], args.max_usd)
    else:
        model = FakeModel()
    recorder = Recorder(model)
    reranking = args.reranker == "bge"
    usage: list[Usage] = []
    try:
        async with environment(args.embedder, args.reranker) as env:
            service = AnswerService(
                env.retriever,
                recorder,
                config=RetrievalConfig(rerank=reranking),
                score_floor=DEFAULT_SCORE_FLOOR if reranking else None,
                model_timeout_s=60,
                record_usage=lambda record: usage.append(record.usage),
            )
            queries = [q for q in env.corpus.queries if q.split == args.split][: args.limit]
            result = await evaluate(service, recorder, queries, Auditor(env.corpus))
    finally:
        if real:
            await real.close()

    meta: dict[str, Any] = {
        "split": args.split.value,
        "model": recorder.id,
        "embedder": args.embedder,
        "reranker": args.reranker,
        "score_floor": DEFAULT_SCORE_FLOOR if reranking else None,
        "input_tokens": sum(u.input_tokens for u in usage),
        "output_tokens": sum(u.output_tokens for u in usage),
        "finished": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if budget:
        meta["cost_usd_at_most"] = round(budget.spent, 6)
        meta["max_usd"] = args.max_usd
    args.out.mkdir(parents=True, exist_ok=True)
    stem = args.out / f"answers-{args.split.value}"
    stem.with_suffix(".json").write_text(json.dumps({"meta": meta, **result}, indent=1) + "\n")
    stem.with_suffix(".md").write_text(render(meta, result["summary"], result["stopped"]))
    summary = result["summary"]
    print(f"wrote {stem}.md and .json: {json.dumps(summary['outcomes'])}")
    if summary["leaks"] or summary["invalid_citations"]:
        print(
            f"FAILED: {summary['leaks']} leaks, {summary['invalid_citations']} invalid citations",
            file=sys.stderr,
        )
        return 1
    return 2 if result["stopped"] else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
