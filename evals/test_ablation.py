import json
import math
import warnings
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import pytest
from ablation import (
    BASELINE,
    Auditor,
    Leak,
    RecordingReranker,
    Variant,
    auc,
    build_report,
    finish,
    parse_args,
    run_variant,
    variants,
)
from metrics import bootstrap, hit_at_1, ndcg_at_k, paired, recall_at_k, reciprocal_rank
from qdrant_client import AsyncQdrantClient
from rbac_authz import OpenFGA, Principal
from rbac_corpus import MERIDIAN, ORBIT, build
from rbac_domain import Chunk, GoldenQuery, QueryOutcome, Split
from rbac_index import FakeEmbedder, QdrantStore
from rbac_index import Served as Entry
from rbac_parsing import chunk_document
from rbac_retrieval import (
    RetrievalConfig,
    RetrievalResult,
    RetrievalStats,
    RetrievedChunk,
    Retriever,
    SupersededNote,
)
from rbac_retrieval.rerank import FakeReranker
from reference import Reference

A, B, C, X = ("d", "a"), ("d", "b"), ("e", "c"), ("x", "x")


def test_recall_counts_a_section_once_but_keeps_positions() -> None:
    ranked = [A, A, X, B]
    assert recall_at_k(ranked, [A, B, C], 1) == pytest.approx(1 / 3)
    assert recall_at_k(ranked, [A, B, C], 3) == pytest.approx(1 / 3)  # the repeat used a slot
    assert recall_at_k(ranked, [A, B, C], 4) == pytest.approx(2 / 3)
    assert recall_at_k([A, A], [A], 2) == 1.0


def test_reciprocal_rank_and_hit_at_1() -> None:
    assert reciprocal_rank([X, X, B, A], [A, B]) == pytest.approx(1 / 3)
    assert reciprocal_rank([X], [A]) == 0.0
    assert reciprocal_rank([], [A]) == 0.0
    assert hit_at_1([A, X], [A]) == 1.0
    assert hit_at_1([X, A], [A]) == 0.0
    assert hit_at_1([], [A]) == 0.0


def test_ndcg_by_hand() -> None:
    # hits at positions 1 and 4; three relevant sections, so the ideal uses positions 1, 2, 3
    dcg = 1 + 1 / math.log2(5)
    ideal = 1 + 1 / math.log2(3) + 0.5
    assert ndcg_at_k([A, A, X, B], [A, B, C], 4) == pytest.approx(dcg / ideal)
    assert ndcg_at_k([X, A], [A], 10) == pytest.approx(1 / math.log2(3))
    # more relevant sections than k: the ideal stops at k
    assert ndcg_at_k([A, B], [A, B, C], 2) == pytest.approx(1.0)


def test_metrics_refuse_an_empty_relevant_set() -> None:
    with pytest.raises(ValueError, match="relevant"):
        recall_at_k([A], [], 5)


def test_bootstrap() -> None:
    assert bootstrap([0.5, 0.5, 0.5]).low == bootstrap([0.5, 0.5, 0.5]).high == 0.5
    values = [0.0, 1.0] * 50
    interval = bootstrap(values)
    assert interval == bootstrap(values)  # seeded
    assert (interval.mean, interval.n) == (0.5, 100)
    # the normal approximation is 0.5 +/- 1.96 * 0.05
    assert interval.low == pytest.approx(0.40, abs=0.015)
    assert interval.high == pytest.approx(0.60, abs=0.015)
    with pytest.raises(ValueError, match="no values"):
        bootstrap([])


def test_paired() -> None:
    mixed = paired([1.0, 1.0, 0.0, 1.0], [0.0, 1.0, 1.0, 0.0])
    assert (mixed.difference.mean, mixed.wins, mixed.losses, mixed.ties) == (0.25, 2, 1, 1)
    assert not mixed.clear
    better = paired([1.0] * 20, [0.0] * 20)
    assert better.difference.low == 1.0
    assert better.clear
    with pytest.raises(ValueError, match="length"):
        paired([1.0], [])


def test_auc() -> None:
    assert auc([2.0, 3.0], [1.0]) == 1.0
    assert auc([1.0, 3.0], [1.0, 2.0]) == pytest.approx((0.5 + 0 + 1 + 1) / 4)


def test_dev_is_the_default_and_test_must_be_asked_for() -> None:
    base = ["--collection", "c", "--out", "o"]
    assert parse_args(base).split is Split.DEV
    assert parse_args([*base, "--split", "test"]).split is Split.TEST
    assert [v.name for v in parse_args([*base, "--only", "dense"]).variants] == ["dense"]
    with pytest.raises(SystemExit):
        parse_args([*base, "--only", "nope"])
    with pytest.raises(SystemExit):
        parse_args([*base, "--top-k", "5"])


def test_the_configurations() -> None:
    chosen = {v.name: v for v in variants(["m/one", "m/two"], 10, 30, [10, 30, 50])}
    assert {"dense", "sparse", "hybrid", "dense+rerank", BASELINE} <= set(chosen)
    assert f"{BASELINE}/candidates=30" not in chosen  # that is the baseline itself
    assert chosen[f"{BASELINE}/candidates=50"].config.candidates == 50
    assert chosen[f"{BASELINE}/model=two"].reranker == "m/two"
    assert chosen["dense"].reranker is None
    assert chosen[BASELINE].reranker == "m/one"
    assert not chosen["hybrid/global-idf"].config.per_tenant_idf


CORPUS = build()
CHUNKS = [c for d in CORPUS.documents for c in chunk_document(d, 1600)]
AUDITOR = Auditor(Reference(CORPUS.tuples), CHUNKS)


def chunk_of(tenant_id: str, doc_id: str) -> Chunk:
    return next(c for c in CHUNKS if (c.tenant_id, c.doc_id) == (tenant_id, doc_id))


def retrieved(chunk: Chunk, score: float = 1.0, **changes: Any) -> RetrievedChunk:
    values = {name: getattr(chunk, name, None) for name in RetrievedChunk.model_fields}
    return RetrievedChunk(
        **{**values, "title": "t", "score": score, "superseded": False, **changes}
    )


def result(*chunks: RetrievedChunk) -> RetrievalResult:
    stats = RetrievalStats(
        candidates_seen=len(chunks),
        documents_checked=len(chunks),
        documents_denied=1,
        stale_dropped=0,
        refills=0,
        starved=False,
        timings_ms={"total": 10.0, "rerank": 5.0, "authz": 1.0},
    )
    return RetrievalResult(chunks=chunks, stats=stats)


def query(
    user: str = "newhire-noor",
    relevant: tuple[tuple[str, str], ...] = (),
    forbidden: tuple[str, ...] = (),
    query_id: str = "q-1",
    category: str = "hybrid-vs-dense",
) -> GoldenQuery:
    return GoldenQuery(
        query_id=query_id,
        tenant_id=MERIDIAN,
        user_id=user,
        text="a question nobody may see in a report",
        category=category,
        split=Split.DEV,
        expected_outcome=(
            QueryOutcome.ANSWERED if relevant else QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE
        ),
        relevant=relevant,
        forbidden_doc_ids=forbidden,
    )


ALLOWED = chunk_of(MERIDIAN, "rfc-042")
SECRET = chunk_of(MERIDIAN, "sec-postmortem-014")
FOREIGN = chunk_of(ORBIT, "rfc-042")


def reasons(leaks: Iterable[Leak]) -> list[tuple[str, str]]:
    return [(leak.where, leak.reason) for leak in leaks]


def test_the_audit_passes_what_the_caller_may_see() -> None:
    text = "\n".join([" > ".join(ALLOWED.heading_path), ALLOWED.text])
    assert AUDITOR.audit("v", query(), result(retrieved(ALLOWED)), [text]) == []


@pytest.mark.parametrize(
    ("chunk", "reason"),
    [
        (retrieved(SECRET), "not viewable"),
        (retrieved(FOREIGN), "another tenant"),
        (retrieved(ALLOWED, text=SECRET.text), "text is not from this document"),
    ],
)
def test_the_audit_finds_leaks_in_results(chunk: RetrievedChunk, reason: str) -> None:
    assert reasons(AUDITOR.audit("v", query(), result(chunk), [])) == [("result", reason)]


def test_the_audit_applies_the_golden_forbidden_list_too() -> None:
    asked = query(forbidden=("rfc-042",))
    leaks = AUDITOR.audit("v", asked, result(retrieved(ALLOWED)), [])
    assert reasons(leaks) == [("result", "forbidden by the golden query")]


@pytest.mark.parametrize(("chunk", "reason"), [(SECRET, "not viewable"), (FOREIGN, "not viewable")])
def test_the_audit_finds_leaks_into_the_reranker(chunk: Chunk, reason: str) -> None:
    text = "\n".join([" > ".join(chunk.heading_path), chunk.text])
    assert reasons(AUDITOR.audit("v", query(), result(), [text])) == [("reranker", reason)]
    unknown = AUDITOR.audit("v", query(), result(), [text + "!"])
    assert reasons(unknown) == [("reranker", "unknown text")]


class Scripted:
    """A retriever that answers each user with fixed chunks."""

    def __init__(self, answers: dict[str, RetrievalResult], reranker: RecordingReranker) -> None:
        self.answers = answers
        self.reranker = reranker
        self.asked = 0

    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        self.asked += 1
        answer = self.answers[principal.user_id]
        if config.rerank:
            self.reranker.score(
                query, ["\n".join([" > ".join(c.heading_path), c.text]) for c in answer.chunks]
            )
        return answer

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        return ()


async def make_report(
    answers: dict[str, RetrievalResult], chosen: Sequence[Variant]
) -> tuple[dict[str, Any], Scripted]:
    section = ("rfc-042", ALLOWED.section_anchor)
    queries = [
        query(relevant=(section,)),
        query(user="dev-maya", query_id="q-2", category="deny-precedence"),
    ]
    recorder = RecordingReranker(FakeReranker())
    retriever = Scripted(answers, recorder)
    records, leaks = {}, []
    for variant in chosen:
        records[variant.name], found = await run_variant(
            variant, retriever, recorder if variant.reranker else None, queries, AUDITOR
        )
        leaks += found
    return build_report({"split": "dev"}, chosen, records, leaks), retriever


async def test_a_clean_run(tmp_path: Path) -> None:
    chosen = [v for v in variants(["m"], 10, 30, []) if v.name in ("dense", "hybrid", BASELINE)]
    answers = {
        "newhire-noor": result(retrieved(ALLOWED, score=4.0)),
        "dev-maya": result(retrieved(ALLOWED, score=-3.0)),
    }
    report, retriever = await make_report(answers, chosen)

    assert retriever.asked == 3 * 3  # one warm-up and two queries each
    baseline = report["variants"][BASELINE]
    assert baseline["overall"]["ranked_queries"] == 1  # only the query with a relevant section
    assert baseline["overall"]["metrics"]["recall@5"]["mean"] == 1.0
    assert baseline["categories"]["deny-precedence"]["metrics"] == {}
    assert baseline["latency_ms"]["total"] == {"p50": 10.0, "p95": 10.0}
    assert baseline["counts"]["documents_denied"] == 2
    assert baseline["abstention"]["auc_answered_above_insufficient"] == 1.0
    assert report["variants"]["dense"]["abstention"] is None
    assert {(c["a"], c["b"]) for c in report["comparisons"]} >= {(BASELINE, "dense")}

    assert finish(report, tmp_path) == 0
    markdown = (tmp_path / "ablation-dev.md").read_text()
    assert "Leaked chunks or reranker inputs: 0" in markdown
    assert "Category hybrid-vs-dense (exact identifiers)" in markdown
    data = (tmp_path / "ablation-dev.json").read_text()
    assert json.loads(data)["variants"][BASELINE]["queries"][0]["query_id"] == "q-1"
    for private in ("nobody may see", ALLOWED.text[:60]):
        assert private not in data + markdown


async def test_one_leak_fails_the_run(tmp_path: Path) -> None:
    chosen = [v for v in variants(["m"], 10, 30, []) if v.name == BASELINE]
    answers = {"newhire-noor": result(retrieved(SECRET)), "dev-maya": result()}
    report, _ = await make_report(answers, chosen)

    assert report["leaks"]
    assert {leak["doc_id"] for leak in report["leaks"]} == {"sec-postmortem-014"}
    assert {leak["where"] for leak in report["leaks"]} == {"result", "reranker"}
    assert finish(report, tmp_path) == 1
    assert "sec-postmortem-014" in (tmp_path / "ablation-dev.md").read_text()


class Everything(OpenFGA):
    """Allows one document. Never talks to a server."""

    def __init__(self) -> None:
        self.deadline_s = 1.0

    async def viewable_documents(self, principal: Principal, doc_ids: Sequence[str]) -> set[str]:
        return set(doc_ids) & {"rfc-042"}


class Served:
    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Entry]:
        return dict.fromkeys(doc_ids, Entry("k", False))

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return {}

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return {}


async def test_the_audit_recognises_what_the_real_retriever_reranks() -> None:
    """If the retriever changes how it builds reranker input, the audit must be changed too."""
    client = AsyncQdrantClient(":memory:")
    store = QdrantStore(client, "memory")
    embedder = FakeEmbedder()
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Payload indexes have no effect")
        await store.ensure(embedder.dim)
    for document in CORPUS.documents:
        if document.tenant_id == MERIDIAN and document.doc_id == "rfc-042":
            chunks = chunk_document(document, 1600)
            embeddings = embedder.embed_documents([c.text for c in chunks])
            await store.upsert(document, "k", chunks, embeddings, "ACTIVE")
    recorder = RecordingReranker(FakeReranker())
    retriever = Retriever(client, "memory", embedder, Served(), Everything(), recorder)
    variant = Variant("v", RetrievalConfig(top_k=10, per_tenant_idf=False), "fake")

    records, leaks = await run_variant(variant, retriever, recorder, [query()], AUDITOR)

    assert records[0]["returned"]
    assert recorder.seen
    assert leaks == []
    await client.close()
