"""The retrieval ablation: one golden-query split over many configurations.

    uv run python evals/ablation.py --collection ablation --out OUT [--split test]

Needs `make up`. It indexes the sample corpus into the collection, loads its permissions into a
new OpenFGA store (removed afterwards) and writes ablation-<split>.md and .json into --out.

Every chunk that is returned, and every text handed to the reranker, is checked against the
independent checker in reference.py. One leak makes the run exit with status 1.

The reports carry ids and scores only, never query or chunk text.
"""

import argparse
import asyncio
import json
import logging
import os
import platform
import sys
import uuid
import warnings
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from metrics import (
    Section,
    bootstrap,
    hit_at_1,
    ndcg_at_k,
    paired,
    recall_at_k,
    reciprocal_rank,
)
from rbac_authz import Principal, document_ref
from rbac_domain import Chunk, GoldenQuery, QueryOutcome, Split
from rbac_retrieval import (
    Mode,
    Reranker,
    RetrievalConfig,
    RetrievalResult,
    Retrieving,
    Strategy,
)
from rbac_retrieval.rerank import DEFAULT_RERANKER, CrossEncoderReranker
from reference import Reference

BASELINE = "hybrid+rerank"
METRICS = ("recall@5", "recall@10", "mrr", "ndcg@10", "hit@1")
EXACT = "hybrid-vs-dense"
"""The category of queries naming exact identifiers."""


@dataclass(frozen=True)
class Variant:
    name: str
    config: RetrievalConfig
    reranker: str | None = None
    """Model name; None when the configuration does not rerank."""


def variants(
    rerankers: Sequence[str], top_k: int, candidates: int, sizes: Sequence[int]
) -> list[Variant]:
    first = rerankers[0]
    base = RetrievalConfig(top_k=top_k, candidates=candidates)

    def make(name: str, model: str = first, **changes: Any) -> Variant:
        config = base.model_copy(update=changes)
        return Variant(name, config, model if config.rerank else None)

    out = [
        make("dense", mode=Mode.DENSE, rerank=False),
        make("sparse", mode=Mode.SPARSE, rerank=False),
        make("hybrid", rerank=False),
        make("dense+rerank", mode=Mode.DENSE),
        make(BASELINE),
        make(f"{BASELINE}/strategy=A", strategy=Strategy.LIST_OBJECTS),
        make(f"{BASELINE}/strategy=C", strategy=Strategy.FOLDER),
        make("sparse/global-idf", mode=Mode.SPARSE, rerank=False, per_tenant_idf=False),
        make("hybrid/global-idf", rerank=False, per_tenant_idf=False),
        make(f"{BASELINE}/global-idf", per_tenant_idf=False),
    ]
    out += [make(f"{BASELINE}/candidates={n}", candidates=n) for n in sizes if n != candidates]
    out += [make(f"{BASELINE}/model={m.rsplit('/', 1)[-1]}", model=m) for m in rerankers[1:]]
    return out


class RecordingReranker:
    """Passes through to a reranker and remembers what it was given, so that it can be audited."""

    def __init__(self, inner: Reranker) -> None:
        self._inner = inner
        self.seen: list[str] = []

    @property
    def id(self) -> str:
        return self._inner.id

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        self.seen.extend(texts)
        return self._inner.score(query, texts)


@dataclass(frozen=True)
class Leak:
    query_id: str
    variant: str
    where: str
    """"result" or "reranker"."""
    reason: str
    tenant_id: str | None
    doc_id: str | None


def rerank_text(chunk: Chunk) -> str:
    """What the retriever gives the reranker for a chunk. A change there shows up here as a
    leak with reason "unknown text", never as silence."""
    return "\n".join([" > ".join(chunk.heading_path), chunk.text])


class Auditor:
    """Decides, independently of OpenFGA and the retriever, what each caller may be shown."""

    def __init__(self, reference: Reference, chunks: Iterable[Chunk]) -> None:
        self._reference = reference
        self._texts: dict[tuple[str, str], list[str]] = defaultdict(list)
        self._owners: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for chunk in chunks:
            owner = (chunk.tenant_id, chunk.doc_id)
            self._texts[owner].append(chunk.text)
            self._owners[rerank_text(chunk)].add(owner)

    def _may_view(self, principal: Principal, tenant_id: str, doc_id: str) -> bool:
        return tenant_id == principal.tenant_id and self._reference.can_view(
            principal.ref, document_ref(tenant_id, doc_id)
        )

    def audit(
        self,
        variant: str,
        query: GoldenQuery,
        result: RetrievalResult,
        reranked: Sequence[str],
    ) -> list[Leak]:
        principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
        leaks: list[Leak] = []

        def leak(where: str, reason: str, tenant_id: str | None, doc_id: str | None) -> None:
            leaks.append(Leak(query.query_id, variant, where, reason, tenant_id, doc_id))

        for chunk in result.chunks:
            owner = (chunk.tenant_id, chunk.doc_id)
            if chunk.tenant_id != principal.tenant_id:
                leak("result", "another tenant", *owner)
            elif not self._may_view(principal, *owner):
                leak("result", "not viewable", *owner)
            elif chunk.doc_id in query.forbidden_doc_ids:
                leak("result", "forbidden by the golden query", *owner)
            elif not any(chunk.text == text for text in self._texts.get(owner, ())):
                leak("result", "text is not from this document", *owner)
        for text in reranked:
            owners = self._owners.get(text)
            if not owners:
                leak("reranker", "unknown text", None, None)
            elif not any(self._may_view(principal, *owner) for owner in owners):
                leak("reranker", "not viewable", *sorted(owners)[0])
        return leaks


def _scores(sections: Sequence[Section], relevant: Sequence[Section]) -> dict[str, float]:
    return {
        "recall@5": recall_at_k(sections, relevant, 5),
        "recall@10": recall_at_k(sections, relevant, 10),
        "mrr": reciprocal_rank(sections, relevant),
        "ndcg@10": ndcg_at_k(sections, relevant, 10),
        "hit@1": hit_at_1(sections, relevant),
    }


async def run_variant(
    variant: Variant,
    retriever: Retrieving,
    recorder: RecordingReranker | None,
    queries: Sequence[GoldenQuery],
    auditor: Auditor,
) -> tuple[list[dict[str, Any]], list[Leak]]:
    """One query at a time, so that latencies and the reranker audit belong to one caller.

    Any error propagates: an ablation with missing queries is not a result.
    """

    async def ask(query: GoldenQuery) -> tuple[RetrievalResult, list[Leak]]:
        if recorder:
            recorder.seen.clear()
        principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
        result = await retriever.retrieve(principal, query.text, variant.config)
        reranked = recorder.seen if recorder else []
        return result, auditor.audit(variant.name, query, result, reranked)

    _, leaks = await ask(queries[0])  # warm-up, audited but not timed
    records: list[dict[str, Any]] = []
    for query in queries:
        result, found = await ask(query)
        leaks += found
        sections = [(c.doc_id, c.section_anchor) for c in result.chunks]
        stats = result.stats
        records.append(
            {
                "query_id": query.query_id,
                "category": query.category,
                "expected": query.expected_outcome.value,
                "metrics": _scores(sections, query.relevant) if query.relevant else None,
                "returned": [
                    {"doc_id": c.doc_id, "section_anchor": c.section_anchor, "score": c.score}
                    for c in result.chunks
                ],
                "top_score": result.chunks[0].score if result.chunks else None,
                "stats": stats.model_dump(),
            }
        )
    return records, leaks


def _interval(values: Sequence[float]) -> dict[str, float]:
    return asdict(bootstrap(values))


def _summary(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ranked = [r["metrics"] for r in records if r["metrics"]]
    return {
        "queries": len(records),
        "ranked_queries": len(ranked),
        "metrics": {m: _interval([r[m] for r in ranked]) for m in METRICS} if ranked else {},
    }


def _percentiles(values: Sequence[float], at: Sequence[int]) -> dict[str, float]:
    return {f"p{p}": float(np.percentile(values, p)) for p in at}


def _latency(records: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    stages = records[0]["stats"]["timings_ms"]
    return {
        stage: _percentiles([r["stats"]["timings_ms"][stage] for r in records], (50, 95))
        for stage in stages
    }


def _counts(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    stats = [r["stats"] for r in records]
    return {
        "starved_queries": sum(s["starved"] for s in stats),
        "queries_with_denials": sum(s["documents_denied"] > 0 for s in stats),
        "documents_denied": sum(s["documents_denied"] for s in stats),
        "stale_dropped": sum(s["stale_dropped"] for s in stats),
        "refills": sum(s["refills"] for s in stats),
        "fell_back": sum(s["fell_back"] for s in stats),
        "empty_results": sum(not r["returned"] for r in records),
    }


def auc(higher: Sequence[float], lower: Sequence[float]) -> float:
    """The chance that a value from `higher` exceeds one from `lower`; ties count half."""
    return sum((h > x) + (h == x) / 2 for h in higher for x in lower) / (len(higher) * len(lower))


def _abstention(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Top reranker scores by expected outcome: what an abstention floor has to separate."""
    groups: dict[str, list[float]] = {o.value: [] for o in QueryOutcome}
    empty: dict[str, int] = defaultdict(int)
    for record in records:
        if record["top_score"] is None:
            empty[record["expected"]] += 1
        else:
            groups[record["expected"]].append(record["top_score"])
    out: dict[str, Any] = {
        "groups": {
            name: {
                "n": len(values),
                "no_results": empty[name],
                **(_percentiles(values, (0, 10, 25, 50, 75, 90, 100)) if values else {}),
            }
            for name, values in groups.items()
            if values or empty[name]
        }
    }
    answered = groups[QueryOutcome.ANSWERED.value]
    nothing = groups[QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE.value]
    if answered and nothing:
        out["auc_answered_above_insufficient"] = auc(answered, nothing)
        out["floors"] = [
            {
                "answered_kept": float(np.mean([s >= floor for s in answered])),
                "insufficient_rejected": float(np.mean([s < floor for s in nothing])),
                "floor": float(floor),
            }
            for floor in np.percentile(answered, [1, 5, 10, 20])
        ]
    return out


def _paired(
    a: Sequence[Mapping[str, Any]], b: Sequence[Mapping[str, Any]], category: str | None
) -> dict[str, Any] | None:
    pairs = [
        (x["metrics"], y["metrics"])
        for x, y in zip(a, b, strict=True)
        if x["metrics"] and category in (None, x["category"])
    ]
    if not pairs:
        return None
    out: dict[str, Any] = {}
    for metric in ("recall@5", "mrr"):
        comparison = paired([x[metric] for x, _ in pairs], [y[metric] for _, y in pairs])
        out[metric] = {**asdict(comparison), "clear": comparison.clear}
    return out


def comparisons(records: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    wanted = [
        ("hybrid", "dense"),
        (BASELINE, "dense"),
        (BASELINE, "hybrid"),
        (BASELINE, "dense+rerank"),
        *((name, BASELINE) for name in records if name.startswith(f"{BASELINE}/")),
        ("hybrid", "hybrid/global-idf"),
        ("sparse", "sparse/global-idf"),
    ]
    out: list[dict[str, Any]] = []
    for a, b in wanted:
        if a not in records or b not in records:
            continue
        for category in (None, EXACT):
            result = _paired(records[a], records[b], category)
            if result:
                out.append({"a": a, "b": b, "queries": category or "all", "metrics": result})
    return out


def build_report(
    meta: Mapping[str, Any],
    chosen: Sequence[Variant],
    records: Mapping[str, Sequence[Mapping[str, Any]]],
    leaks: Sequence[Leak],
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for variant in chosen:
        rows = records[variant.name]
        categories: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in rows:
            categories[row["category"]].append(row)
        results[variant.name] = {
            "config": variant.config.model_dump(mode="json"),
            "reranker": variant.reranker,
            "overall": _summary(rows),
            "categories": {name: _summary(part) for name, part in sorted(categories.items())},
            "latency_ms": _latency(rows),
            "counts": _counts(rows),
            "abstention": _abstention(rows) if variant.reranker else None,
            "leaks": sum(leak.variant == variant.name for leak in leaks),
            "queries": rows,
        }
    return {
        "meta": dict(meta),
        "leaks": [asdict(leak) for leak in leaks],
        "comparisons": comparisons(records),
        "variants": results,
    }


def _cell(interval: Mapping[str, float] | None) -> str:
    if not interval:
        return "-"
    return f"{interval['mean']:.3f} [{interval['low']:.3f}, {interval['high']:.3f}]"


def _table(head: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    lines = [f"| {' | '.join(head)} |", f"|{'---|' * len(head)}"]
    return [*lines, *(f"| {' | '.join(str(c) for c in row)} |" for row in rows), ""]


def render_markdown(report: Mapping[str, Any]) -> str:
    meta, results = report["meta"], report["variants"]
    out = [f"# Retrieval ablation: {meta['split']} split", ""]
    out += [f"- {key}: {value}" for key, value in meta.items()]
    out += ["", f"**Leaked chunks or reranker inputs: {len(report['leaks'])}**", ""]
    if report["leaks"]:
        columns = ("variant", "query_id", "where", "reason", "tenant_id", "doc_id")
        out += _table(columns, ([leak[c] for c in columns] for leak in report["leaks"]))

    out += ["## Ranking, all queries with a relevant section", ""]
    out += ["Mean with 95% bootstrap interval over queries.", ""]
    out += _table(
        ("configuration", "n", *METRICS),
        (
            (
                name,
                r["overall"]["ranked_queries"],
                *(_cell(r["overall"]["metrics"].get(m)) for m in METRICS),
            )
            for name, r in results.items()
        ),
    )

    categories = sorted({c for r in results.values() for c in r["categories"]})
    for category in categories:
        rows = [
            (name, r["categories"][category])
            for name, r in results.items()
            if r["categories"].get(category, {}).get("ranked_queries")
        ]
        if not rows:
            continue
        note = " (exact identifiers)" if category == EXACT else ""
        out += [f"## Category {category}{note}", ""]
        out += _table(
            ("configuration", "n", "recall@5", "mrr", "hit@1"),
            (
                (
                    name,
                    s["ranked_queries"],
                    *(_cell(s["metrics"][m]) for m in ("recall@5", "mrr", "hit@1")),
                )
                for name, s in rows
            ),
        )

    out += ["## Paired comparisons", ""]
    out += ['a minus b on the same queries. "clear" means the 95% interval excludes zero; it is']
    out += ["not corrected for the number of comparisons.", ""]
    out += _table(
        ("a", "b", "queries", "metric", "n", "difference", "wins/losses/ties", "clear"),
        (
            (
                c["a"],
                c["b"],
                c["queries"],
                metric,
                m["difference"]["n"],
                _cell(m["difference"]),
                f"{m['wins']}/{m['losses']}/{m['ties']}",
                "yes" if m["clear"] else "no",
            )
            for c in report["comparisons"]
            for metric, m in c["metrics"].items()
        ),
    )

    out += ["## Latency and authorization effects", ""]
    out += ["Milliseconds, one query at a time.", ""]
    counts = ("starved_queries", "queries_with_denials", "documents_denied", "refills", "fell_back")
    out += _table(
        ("configuration", "total p50", "total p95", "rerank p50", "authz p50", *counts, "leaks"),
        (
            (
                name,
                *(
                    f"{r['latency_ms'][stage][p]:.0f}"
                    for stage, p in (
                        ("total", "p50"),
                        ("total", "p95"),
                        ("rerank", "p50"),
                        ("authz", "p50"),
                    )
                ),
                *(r["counts"][c] for c in counts),
                r["leaks"],
            )
            for name, r in results.items()
        ),
    )

    out += ["## Top reranker score by expected outcome", ""]
    out += ["Input to the abstention floor. Scores are only comparable within one model.", ""]
    points = ("p0", "p10", "p25", "p50", "p75", "p90", "p100")
    for name, r in results.items():
        abstention = r["abstention"]
        if not abstention:
            continue
        out += [f"### {name} ({r['reranker']})", ""]
        out += _table(
            ("expected", "n", "no results", *points),
            (
                (
                    outcome,
                    g["n"],
                    g["no_results"],
                    *(f"{g[p]:.2f}" if p in g else "-" for p in points),
                )
                for outcome, g in abstention["groups"].items()
            ),
        )
        if "floors" in abstention:
            auc_value = abstention["auc_answered_above_insufficient"]
            out += [f"AUC, answered above insufficient evidence: {auc_value:.3f}", ""]
            out += _table(
                ("floor", "answered kept", "insufficient rejected"),
                (
                    (
                        f"{f['floor']:.2f}",
                        f"{f['answered_kept']:.0%}",
                        f"{f['insufficient_rejected']:.0%}",
                    )
                    for f in abstention["floors"]
                ),
            )
    return "\n".join(out)


def write_report(report: Mapping[str, Any], out: Path) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"ablation-{report['meta']['split']}"
    markdown, data = stem.with_suffix(".md"), stem.with_suffix(".json")
    markdown.write_text(render_markdown(report), encoding="utf-8")
    data.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    return markdown, data


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    def numbers(text: str) -> list[int]:
        return [int(part) for part in text.split(",") if part]

    parser = argparse.ArgumentParser(
        prog="ablation", description=__doc__.split("\n")[0] if __doc__ else None
    )
    parser.add_argument("--collection", required=True, help="Qdrant collection to index into")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--split",
        type=Split,
        choices=list(Split),
        default=Split.DEV,
        help="test is held out: never tune on it",
    )
    parser.add_argument(
        "--rerank-models",
        nargs="+",
        default=[DEFAULT_RERANKER],
        help="the first is used everywhere; each other one adds a hybrid+rerank configuration",
    )
    parser.add_argument(
        "--coreml",
        action="store_true",
        help="rerank on the Mac GPU: same scores, other latencies",
    )
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--candidates", type=int, default=30)
    parser.add_argument("--candidate-sizes", type=numbers, default=[10, 20, 50])
    parser.add_argument("--only", nargs="+", help="configuration names to run")
    parser.add_argument("--limit", type=int, help="first N queries only (smoke runs)")
    parser.add_argument("--max-chars", type=int, default=1600)
    args = parser.parse_args(argv)
    if args.top_k < 10:
        parser.error("--top-k must be at least 10, the deepest metric reported")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    chosen = variants(args.rerank_models, args.top_k, args.candidates, args.candidate_sizes)
    if args.only:
        unknown = set(args.only) - {v.name for v in chosen}
        if unknown:
            parser.error(f"unknown configurations {sorted(unknown)}; "
                         f"known: {[v.name for v in chosen]}")  # fmt: skip
        chosen = [v for v in chosen if v.name in args.only]
    args.variants = chosen
    return args


async def run(args: argparse.Namespace) -> int:
    from qdrant_client import AsyncQdrantClient
    from rbac_authz import OpenFGA
    from rbac_corpus import build
    from rbac_index import (
        DEFAULT_DSN,
        DEFAULT_QDRANT,
        FastEmbedEmbedder,
        PostgresRegistry,
        QdrantStore,
    )
    from rbac_ingest import Indexer
    from rbac_ingest.indexer import without_bare_headings
    from rbac_parsing import PARSER_VERSION, chunk_document
    from rbac_retrieval import Retriever

    corpus = build()
    queries = [q for q in corpus.queries if q.split == args.split][: args.limit]
    chunks = [c for d in corpus.documents for c in chunk_document(d, args.max_chars)]
    auditor = Auditor(Reference(corpus.tuples), chunks)
    embedder = FastEmbedEmbedder()
    chosen: list[Variant] = args.variants
    providers = ["CoreMLExecutionProvider"] if args.coreml else None
    recorders = {
        model: RecordingReranker(CrossEncoderReranker(model, providers=providers))
        for model in dict.fromkeys(v.reranker for v in chosen if v.reranker)
    }

    qdrant = AsyncQdrantClient(url=os.environ.get("QDRANT_URL", DEFAULT_QDRANT), timeout=30)
    token = os.environ.get("KB_OPENFGA_TOKEN", "local-dev-key")
    records: dict[str, list[dict[str, Any]]] = {}
    leaks: list[Leak] = []
    try:
        registry = PostgresRegistry(os.environ.get("KB_DSN", DEFAULT_DSN), prefix=args.collection)
        indexer = Indexer(
            registry,
            QdrantStore(qdrant, args.collection),
            embedder,
            chunk_document,
            PARSER_VERSION,
            args.max_chars,
        )
        await indexer.setup()
        failed = [r for r in await indexer.ingest_many(corpus.documents) if r.error or r.warning]
        if failed:
            raise RuntimeError(f"indexing failed for {len(failed)} documents: {failed[0]}")

        async with httpx.AsyncClient(
            base_url=os.environ.get("KB_OPENFGA_URL", "http://127.0.0.1:18080"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        ) as http:
            fga = await OpenFGA.create(http, f"ablation-{uuid.uuid4().hex[:12]}")
            try:
                await fga.write(corpus.tuples)
                for variant in chosen:
                    recorder = recorders.get(variant.reranker or "")
                    retriever = Retriever(
                        qdrant, args.collection, embedder, registry, fga, recorder
                    )
                    records[variant.name], found = await run_variant(
                        variant, retriever, recorder, queries, auditor
                    )
                    leaks += found
                    print(f"{variant.name}: done, {len(found)} leaks", file=sys.stderr)
            finally:
                await registry.close()
                await http.delete(f"/stores/{fga.store_id}")
    finally:
        await qdrant.close()

    meta = {
        "split": args.split.value,
        "queries": len(queries),
        "partial": args.limit is not None,
        "documents": len(corpus.documents),
        "chunks": sum(
            len(without_bare_headings(chunk_document(d, args.max_chars))) for d in corpus.documents
        ),
        "embedder": embedder.id,
        "rerankers": ", ".join(r.id for r in recorders.values()) or "none",
        "rerank_device": "CoreML" if args.coreml else "CPU",
        "top_k": args.top_k,
        "candidates": args.candidates,
        "max_chars": args.max_chars,
        "collection": args.collection,
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} cpus",
        "load_average": " ".join(f"{x:.1f}" for x in os.getloadavg()),
        "finished": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    return finish(build_report(meta, chosen, records, leaks), args.out)


def finish(report: Mapping[str, Any], out: Path) -> int:
    """Write the reports; any leak fails the run, after the evidence is on disk."""
    markdown, data = write_report(report, out)
    print(f"wrote {markdown} and {data}")
    if report["leaks"]:
        print(f"FAILED: {len(report['leaks'])} leaks", file=sys.stderr)
    return 1 if report["leaks"] else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
