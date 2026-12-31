"""The sweep's safeguards and arithmetic. No service and no model is called."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ragas_sweep
from answer_eval import Auditor, Budgeted, BudgetExceeded, Recorder
from ragas.metrics.collections.faithfulness.util import (
    NLIStatementOutput,
    StatementGeneratorOutput,
)
from ragas_sweep import (
    JUDGE_PRICES,
    Judge,
    JudgeFailed,
    Judging,
    Retrieved,
    Sources,
    call_ceiling,
    estimate,
    judge_all,
    parse_args,
    retrieval_metrics,
    select,
    summarise,
    sweep_retrieval,
)
from rbac_authz import AuthzUnavailable
from rbac_corpus import build
from rbac_domain import Split
from rbac_grounding import AnswerService
from rbac_grounding.fake import FakeModel
from rbac_grounding.pricing import PRICES
from rbac_parsing import chunk_document
from rbac_retrieval import RetrievalConfig, RetrievedChunk

PRICE = JUDGE_PRICES["gpt-6.1-terra"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--metrics", "faithfulness"],
        ["--metrics", "faithfulness", "--paid"],
        ["--metrics", "context_precision", "--max-usd", "1"],
        ["--metrics", "faithfulness", "--paid", "--max-usd", "0"],
        ["--metrics", "faithfulness", "--paid", "--max-usd", "nan"],
        ["--metrics", "faithfulness", "--paid", "--max-usd", "inf"],
        ["--paid"],
        ["--max-usd", "1"],
    ],
)
def test_judged_metrics_need_both_flags(extra: list[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--out", str(tmp_path), *extra])


def test_the_default_run_is_free(tmp_path: Path) -> None:
    args = parse_args(["--out", str(tmp_path)])
    assert not args.metrics and not args.paid


class Client:
    """Stands in for openai.AsyncOpenAI."""

    def __init__(self, text: str = '{"statements": ["a"]}', status: str = "completed") -> None:
        self.requests: list[dict[str, Any]] = []
        self.fail = False
        self.responses = SimpleNamespace(create=self.create)
        self._reply = SimpleNamespace(
            status=status,
            output_text=text,
            usage=SimpleNamespace(input_tokens=1000, output_tokens=100, input_tokens_details=None),
        )

    async def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if self.fail:
            raise TimeoutError("secret document text")
        return self._reply


def judge(client: Client, max_usd: float = 1.0) -> Judge:
    budget = Budgeted(FakeModel(), PRICES["gpt-6-luna"], max_usd)
    return Judge(client, "gpt-6.1-terra", PRICE, budget)  # type: ignore[arg-type]


async def test_the_cap_stops_a_judge_call_before_it_is_made() -> None:
    client = Client()
    llm = judge(client, max_usd=0.001)
    with pytest.raises(BudgetExceeded):
        await llm.agenerate("prompt", StatementGeneratorOutput)
    assert client.requests == [] and llm.budget.spent == 0


async def test_a_judge_call_is_settled_at_its_usage() -> None:
    client = Client()
    llm = judge(client)
    assert (await llm.agenerate("p", StatementGeneratorOutput)).statements == ["a"]
    assert llm.budget.spent == pytest.approx((1000 * 1.0 + 100 * 5.0) / 1e6)
    sent = client.requests[0]
    assert sent["store"] is False and sent["text"]["format"]["strict"] is True
    assert "tools" not in sent


async def test_a_failed_call_stays_reserved_and_says_nothing_of_the_text() -> None:
    client = Client()
    client.fail = True
    llm = judge(client)
    with pytest.raises(JudgeFailed) as error:
        await llm.agenerate("p", NLIStatementOutput)
    assert "secret" not in str(error.value)
    assert llm.budget.spent == pytest.approx(call_ceiling(PRICE, "p", NLIStatementOutput, 2000))


@pytest.mark.parametrize(
    "client", [Client(status="incomplete"), Client(text="no"), Client(text="")]
)
async def test_unusable_replies_are_paid_for_and_rejected(client: Client) -> None:
    llm = judge(client)
    with pytest.raises(JudgeFailed):
        await llm.agenerate("p", StatementGeneratorOutput)
    assert llm.budget.spent > 0


async def test_retrieval_metrics() -> None:
    ranked = [("a", "x"), ("a", "x"), ("b", "y"), ("c", "z")]
    values = await retrieval_metrics(ranked, [("b", "y"), ("d", "w")])
    assert values["recall@1"] == 0 and values["recall@3"] == 0.5
    assert values["id_context_recall"] == 0.5
    assert values["id_context_precision"] == pytest.approx(1 / 3)
    assert set((await retrieval_metrics([], [("a", "x")])).values()) == {0.0}


def _shown() -> tuple[list[Any], dict[str, tuple[RetrievedChunk, ...]], Sources]:
    corpus = build()
    query = next(q for q in corpus.queries if q.relevant and q.split == Split.DEV)
    chunks = [c for d in corpus.documents for c in chunk_document(d, 1600)]
    shown = RetrievedChunk(
        tenant_id=chunks[0].tenant_id,
        doc_id=chunks[0].doc_id,
        chunk_id=chunks[0].chunk_id,
        section_anchor=chunks[0].section_anchor,
        heading_path=chunks[0].heading_path,
        title="t",
        text=chunks[0].text,
        start_line=1,
        end_line=2,
        score=1.0,
    )
    return [query], {query.query_id: (shown,)}, Sources(chunks)


async def test_judging_stops_at_the_cap() -> None:
    queries, chunks, sources = _shown()
    client = Client()
    found = Retrieved(rows=[{}], chunks=chunks)
    judging = Judging(judge(client, max_usd=0.001), ["context_precision"], sources)
    stopped = await judge_all(judging, queries, found)
    assert stopped and "spent" in stopped and client.requests == []


async def test_context_precision_through_ragas() -> None:
    queries, chunks, sources = _shown()
    client = Client(text='{"reason": "r", "verdict": 1}')
    found = Retrieved(rows=[{}], chunks=chunks)
    judging = Judging(judge(client), ["context_precision"], sources)
    assert await judge_all(judging, queries, found) is None
    assert found.rows[0]["judged"]["context_precision"] == pytest.approx(1.0)


async def test_the_cap_holds_with_several_workers() -> None:
    queries, chunks, sources = _shown()
    many = queries * 80
    client = Client(text='{"reason": "r", "verdict": 1}')
    found = Retrieved(rows=[{} for _ in many], chunks=chunks)
    shared = judge(client, max_usd=0.05)

    def fork() -> Judging:
        return Judging(shared, ["context_precision"], sources)

    stopped = await judge_all(fork(), many, found, fork, workers=5)
    assert stopped and "spent" in stopped
    assert 0 < len(client.requests) < len(many)
    assert shared.budget.spent <= shared.budget.max_usd


def test_the_estimate_prices_every_call() -> None:
    queries, chunks, sources = _shown()
    out = estimate(queries, chunks, sources, "gpt-6.1-terra")
    assert {name: e.calls for name, e in out.items()} == {
        "answers": 1,
        "faithfulness": 2,
        "context_precision": 1,
    }
    assert all(0 < e.expected_usd < e.worst_usd for e in out.values())


def test_splits_are_not_pooled_and_unlabelled_queries_are_not_scored() -> None:
    rows: list[dict[str, Any]] = [
        {"split": "dev", "category": "c", "metrics": {"recall@5": 1.0}},
        {"split": "test", "category": "c", "metrics": {"recall@5": 0.0}},
        {"split": "test", "category": "n", "metrics": None},
    ]
    out = summarise(rows)
    assert out["test"]["all"]["ranked_queries"] == 1 and out["test"]["all"]["queries"] == 2
    assert out["dev"]["all"]["metrics"]["recall@5"]["mean"] == 1.0
    queries = select(build().queries, "all", 2)
    assert [q.split for q in queries] == [Split.DEV] * 2 + [Split.TEST] * 2


async def test_faithfulness_is_judged_on_what_the_answer_model_was_sent() -> None:
    corpus = build()
    queries, chunks, sources = _shown()
    query = queries[0]
    shown = chunks[query.query_id]

    class Retriever:
        async def retrieve(self, *_: Any) -> Any:
            return SimpleNamespace(chunks=shown)

        async def unchanged(self, *_: Any, **__: Any) -> bool:
            return True

        async def replaced(self, *_: Any) -> tuple[()]:
            return ()

    client = Client()
    verdict = '{"statement": "%s", "reason": "r", "verdict": %d}'
    verdicts = ", ".join([verdict % ("a", 1), verdict % ("b", 0)])
    replies = iter(['{"statements": ["a", "b"]}', f'{{"statements": [{verdicts}]}}'])

    async def create(**request: Any) -> Any:
        client.requests.append(request)
        client._reply.output_text = next(replies)
        return client._reply

    client.responses.create = create
    recorder = Recorder(FakeModel())
    service = AnswerService(
        Retriever(),  # type: ignore[arg-type, unused-ignore]
        recorder,
        config=RetrievalConfig(rerank=False),
        score_floor=None,
    )
    auditor = Auditor(corpus)
    auditor.prompt_leaks = lambda *_: []  # type: ignore[method-assign, assignment, unused-ignore]
    judging = Judging(judge(client), ["faithfulness"], sources, service, recorder, auditor)
    found = Retrieved(rows=[{}], chunks=chunks)
    assert await judge_all(judging, queries, found) is None
    assert found.rows[0]["judged"] == {"faithfulness": 0.5}
    assert shown[0].text[:40] in client.requests[1]["input"]


async def test_a_missed_permission_deadline_is_retried_then_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ragas_sweep, "_BACKOFF_S", 0.0)
    queries, _, _ = _shown()

    class Retriever:
        failures = 1

        async def retrieve(self, *_: Any) -> Any:
            if self.failures:
                self.failures -= 1
                raise AuthzUnavailable("deadline")
            return SimpleNamespace(chunks=())

    auditor: Any = SimpleNamespace(audit=lambda *_: [])
    retriever: Any = Retriever()
    found = await sweep_retrieval(retriever, queries, RetrievalConfig(), auditor)
    assert found.authz_retries == 1 and len(found.rows) == 1
    retriever.failures = 100
    with pytest.raises(AuthzUnavailable):
        await sweep_retrieval(retriever, queries, RetrievalConfig(), auditor)
