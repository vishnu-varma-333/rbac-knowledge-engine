"""The evaluation's own safeguards: the paid flag, the cap and the audit."""

from pathlib import Path

import pytest
from answer_eval import Auditor, Budgeted, BudgetExceeded, parse_args
from rbac_authz import Principal
from rbac_corpus import build
from rbac_domain import QueryOutcome
from rbac_grounding import Citation, Claim, OutputRejected, Prompt, QueryResponse, Usage
from rbac_grounding.fake import FakeModel
from rbac_grounding.model import ModelOutput
from rbac_grounding.pricing import PRICES
from rbac_grounding.prompt import build_prompt
from rbac_parsing import chunk_document
from rbac_retrieval import RetrievedChunk

PRICE = PRICES["gpt-6-luna"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--model", "openai"],
        ["--model", "openai", "--paid"],
        ["--model", "openai", "--max-usd", "1"],
        ["--model", "openai", "--paid", "--max-usd", "0"],
        ["--model", "openai", "--paid", "--max-usd", "nan"],
        ["--paid"],
    ],
)
def test_the_real_model_needs_both_flags(extra: list[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--out", str(tmp_path), *extra])


PROMPT = Prompt(nonce="n", system="s" * 1000, user="u" * 4000, documents=())


async def test_the_cap_stops_the_call_before_it_is_made() -> None:
    inner = FakeModel(lambda _: pytest.fail("called over the cap"))
    budget = Budgeted(inner, PRICE, max_usd=0.0001)
    with pytest.raises(BudgetExceeded):
        await budget.generate(PROMPT)
    assert budget.spent == 0 and inner.prompts == []


async def test_spent_is_actual_usage_or_the_whole_reservation() -> None:
    class Model:
        id = "m"
        usage: Usage | None = Usage(input_tokens=1000, output_tokens=100)

        async def generate(self, prompt: Prompt) -> ModelOutput:
            raise OutputRejected("refusal", self.usage)

    model = Model()
    budget = Budgeted(model, PRICE, max_usd=1)
    with pytest.raises(OutputRejected):
        await budget.generate(PROMPT)
    assert budget.spent == pytest.approx(0.00015)
    model.usage = None
    with pytest.raises(OutputRejected):
        await budget.generate(PROMPT)
    assert budget.spent == pytest.approx(0.00015 + budget.ceiling(PROMPT))


def test_the_audit_catches_a_forbidden_block_and_a_bad_citation() -> None:
    corpus = build()
    auditor = Auditor(corpus)
    query = next(q for q in corpus.queries if q.forbidden_doc_ids)
    principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
    document = next(
        d
        for d in corpus.documents
        if (d.tenant_id, d.doc_id) == (query.tenant_id, query.forbidden_doc_ids[0])
    )
    source = chunk_document(document, 1600)[-1]
    chunk = RetrievedChunk(
        tenant_id=source.tenant_id,
        doc_id=source.doc_id,
        chunk_id=source.chunk_id,
        section_anchor=source.section_anchor,
        heading_path=source.heading_path,
        title=document.title,
        text=source.text,
        start_line=source.start_line,
        end_line=source.end_line,
        score=1.0,
    )
    prompt = build_prompt(query.text, [chunk])
    assert auditor.prompt_leaks(principal, query, prompt)
    forged = prompt.model_copy(update={"user": prompt.user.replace(source.text, "made up text")})
    assert auditor.prompt_leaks(principal, query, forged)
    citation = Citation(
        doc_id=chunk.doc_id,
        title=chunk.title,
        section_anchor=chunk.section_anchor,
        chunk_id=chunk.chunk_id,
        quote=source.text[:40],
        start_line=1,
        end_line=1,
    )
    response = QueryResponse(
        request_id="r",
        outcome=QueryOutcome.ANSWERED,
        claims=(Claim(text="x", citations=(citation,)),),
    )
    assert auditor.invalid_citations(principal, query, response)
