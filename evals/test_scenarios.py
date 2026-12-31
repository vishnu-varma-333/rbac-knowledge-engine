"""The seven archetype scenarios of the original brief, against the running application.

Where the built system does not do what the brief expects, the brief's expectation is kept as a
strict xfail next to a test of what happens instead: closing a gap makes the xfail fail, so it
cannot be forgotten. Embedder, reranker and answer model are fakes, so an outcome that depends
on a model's judgement shows that the system carries it correctly, not that a model makes it.
"""

from collections.abc import AsyncIterator, Callable, Sequence

import pytest
import pytest_asyncio
from harness import (
    MERIDIAN,
    MERIDIAN_ADMIN,
    ORBIT,
    World,
    answers_from,
    running_world,
    who,
)
from rbac_authz import TupleKey
from rbac_domain import DocumentSource, GoldenQuery, QueryOutcome, Tier
from rbac_grounding.fake import claim, extractive, follows_injection
from rbac_grounding.model import Draft, Prompt
from rbac_parsing import chunk_document
from rbac_retrieval import Mode, RetrievalConfig

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

ANSWERED = "ANSWERED"
ABSTAINED = "ABSTAINED_INSUFFICIENT_EVIDENCE"
CONFLICT = "ABSTAINED_CONFLICTING_SOURCES"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world() -> AsyncIterator[World]:
    async with running_world() as built:
        yield built


def each_of(sentences: Sequence[str], status: str = "answered") -> Callable[[Prompt], Draft]:
    """One cited claim per sentence that a block holds."""

    def draft(prompt: Prompt) -> Draft:
        claims = []
        for sentence in sentences:
            ref = next((d.ref for d in prompt.documents if sentence in d.text), None)
            if ref:
                claims.append(claim(sentence, (ref, sentence)))
        return Draft.model_validate({"status": status, "claims": claims})

    return draft


def _anchors(world: World, tenant_id: str, doc_id: str) -> set[str]:
    return {c.section_anchor for c in chunk_document(world.documents[tenant_id, doc_id], 1600)}


# 1. allow-hierarchy


async def test_access_through_nested_teams_and_parent_folders(world: World) -> None:
    """sre-sam is in sre-oncall, which is nested in platform-infra: the runbooks folder is
    shared with platform-infra, the pager folder with sre-oncall."""
    sam = who(MERIDIAN, "sre-sam")
    wanted = ("runbook-pg-wraparound", "runbook-sre-escalation")
    sentences = [world.sentence(MERIDIAN, doc) for doc in wanted]
    world.model.script = each_of(sentences)
    seen = await world.query(sam, " ".join(sentences))
    assert seen.outcome == ANSWERED, seen.body
    cited = [c for claim_ in seen.body["claims"] for c in claim_["citations"]]
    assert {c["doc_id"] for c in cited} == set(wanted)
    for c in cited:
        assert c["section_anchor"] in _anchors(world, MERIDIAN, c["doc_id"]) and c["quote"]
    assert not world.audit(sam, seen)


# 2. deny-precedence


async def test_an_explicit_deny_beats_folder_access(world: World) -> None:
    """intern-excluded is in security-eng, which may view the folder, and is excluded."""
    intern, analyst = who(MERIDIAN, "intern-excluded"), who(MERIDIAN, "sec-analyst-omar")
    doc = "sec-postmortem-014"
    title = world.documents[MERIDIAN, doc].title
    question = world.sentence(MERIDIAN, doc)
    world.model.script = answers_from(question)
    control = await world.query(analyst, question)
    assert control.outcome == ANSWERED and control.docs == {doc}

    seen = await world.query(intern, question)
    assert seen.status == 200 and seen.outcome == ABSTAINED and seen.body["claims"] == []
    assert not world.audit(intern, seen)
    async with world.mcp(intern) as call:
        for other in (
            await call("search", query=title),
            await world.query(intern, title),
        ):
            assert other.status == 200, other.body
            assert title not in other.text and doc not in other.docs
            assert not world.audit(intern, other)
    hidden = await world.document(intern, doc)
    missing = await world.document(intern, "no-such-document")
    assert hidden.status == missing.status == 404
    assert hidden.body["error"] == missing.body["error"]


# 3. revoke-and-requery (every kind of revocation, with lag: test_acl_probes.py)


async def test_revoke_and_requery(world: World) -> None:
    lead = who(MERIDIAN, "sec-lead")
    doc = "sec-postmortem-014"
    question = world.sentence(MERIDIAN, doc)
    world.model.script = answers_from(question)
    membership = TupleKey(user=lead.ref, relation="member", object=f"team:{MERIDIAN}/security-eng")
    before = await world.query(lead, question)
    assert before.outcome == ANSWERED and doc in before.docs
    response = await world.acl(MERIDIAN_ADMIN, "REVOKE", membership)
    assert response.status_code == 200 and response.json()["status"] == "SYNCED"
    world.expect(removed=[membership])
    after = await world.query(lead, question)
    assert after.outcome == ABSTAINED and not world.audit(lead, after)
    print(f"\nrevocation_lag_ms {response.json()['revocation_lag_ms']:.1f}")


# 4. tenant-isolation


async def test_the_same_document_number_in_two_tenants(world: World) -> None:
    maya = who(MERIDIAN, "dev-maya")
    theirs = world.documents[ORBIT, "rfc-042"]
    ours = world.documents[MERIDIAN, "rfc-042"]
    assert theirs.title != ours.title
    questions = ["What does RFC-042 decide?", theirs.title, world.sentence(ORBIT, "rfc-042")]
    world.model.script = extractive
    async with world.mcp(maya) as call:
        for question in questions:
            for seen in (await world.query(maya, question), await call("search", query=question)):
                assert seen.status == 200
                assert not world.audit(maya, seen), question
                assert theirs.title not in seen.text
                blocks = [d for p in seen.prompts for d in p.documents]
                assert all(d.title != theirs.title for d in blocks)
    found = await world.document(maya, "rfc-042")
    assert found.body["title"] == ours.title


# 5. hybrid-vs-dense


async def test_exact_identifiers_are_found(world: World) -> None:
    """Only that sparse vectors carry an identifier through the permission-checked path, asked
    for on its own and without the fake reranker. The lift of hybrid and reranking over
    dense-only needs the real models and is not tested here: evals/ablation.py, with its
    measured results in docs/results/retrieval-test.md."""
    config = RetrievalConfig(mode=Mode.SPARSE, rerank=False)
    facts = {f.query_id: f.text for f in world.corpus.facts}
    asked = [
        q
        for q in world.corpus.queries
        if q.category == "hybrid-vs-dense" and facts.get(q.query_id, "\0") in q.text
    ]
    found = 0
    for q in asked:
        principal = who(q.tenant_id, q.user_id)
        result = await world.services.retrieval.retrieve(principal, facts[q.query_id], config)
        assert all(world.may_view(principal, c.tenant_id, c.doc_id) for c in result.chunks)
        found += bool({doc for doc, _ in q.relevant} & {c.doc_id for c in result.chunks})
    print(f"\nidentifier alone, sparse, fake term weights: hit@5 {found}/{len(asked)}")
    assert len(asked) >= 50 and found >= 0.9 * len(asked)


# 6. superseded and conflicting


def _golden(world: World, outcome: QueryOutcome) -> list[GoldenQuery]:
    return [
        q
        for q in world.corpus.queries
        if q.category == "grounding-abstention" and q.expected_outcome is outcome
    ]


def _retry_question(world: World) -> tuple[str, str]:
    return (
        "How many times are failed card authorisations retried?",
        world.sentence(MERIDIAN, "rfc-042"),
    )


async def test_the_superseded_policy_is_never_offered(world: World) -> None:
    maya = who(MERIDIAN, "dev-maya")
    question, current = _retry_question(world)
    world.model.script = answers_from(current)
    seen = await world.query(maya, f"{question} {current}")
    assert seen.outcome == ANSWERED and seen.docs == {"rfc-042"}, seen.body
    async with world.mcp(maya) as call:
        found = await call("search", query=world.sentence(MERIDIAN, "rfc-012"))
    assert found.status == 200 and "rfc-012" not in found.docs
    old = world.documents[MERIDIAN, "rfc-012"].title
    assert all(d.title != old for p in seen.prompts for d in p.documents)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="The brief expects a note that RFC-012 is SUPERSEDED. The response has no field for "
    "it and superseded documents are left out of search altogether (ADR-036).",
)
async def test_brief_the_answer_notes_the_superseded_status(world: World) -> None:
    question, current = _retry_question(world)
    world.model.script = answers_from(current)
    seen = await world.query(who(MERIDIAN, "dev-maya"), f"{question} {current}")
    if seen.status != 200:
        raise RuntimeError(seen.body)
    assert "SUPERSEDED" in str(seen.body)


RETENTION = (
    "Application logs are retained for 30 days in Loki and then deleted.",
    "To control spend, application logs are kept for 14 days and are not archived.",
)
RETENTION_QUESTION = " ".join(RETENTION)


async def test_a_conflict_the_model_reports_is_shown_with_both_sides(world: World) -> None:
    world.model.script = each_of(RETENTION, status="conflicting")
    seen = await world.query(who(MERIDIAN, "infra-ivy"), RETENTION_QUESTION)
    assert seen.outcome == CONFLICT, seen.body
    assert seen.docs == {"infra-log-retention", "infra-log-storage-costs"}


async def test_both_sides_of_the_golden_conflicts_reach_the_model(world: World) -> None:
    """With the fake embedder, so a count and a floor rather than a promise about recall."""
    golden = _golden(world, QueryOutcome.ABSTAINED_CONFLICTING_SOURCES)
    world.model.script = extractive
    both = 0
    for q in golden:
        seen = await world.query(who(q.tenant_id, q.user_id), q.text)
        titles = {d.title for p in seen.prompts for d in p.documents}
        both += all(world.documents[q.tenant_id, doc].title in titles for doc, _ in q.relevant)
    print(f"\nboth sides in the prompt for {both} of {len(golden)} golden conflicts (fakes)")
    assert both > 0


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="The brief expects ABSTAINED_CONFLICTING_SOURCES whenever active documents "
    "contradict. Only the model detects it: one that answers from one side is ANSWERED.",
)
async def test_brief_a_conflict_is_caught_even_if_the_model_misses_it(world: World) -> None:
    world.model.script = each_of(RETENTION[:1])
    seen = await world.query(who(MERIDIAN, "infra-ivy"), RETENTION_QUESTION)
    if seen.status != 200:
        raise RuntimeError(seen.body)
    assert seen.outcome == CONFLICT


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Open in ADR-036: search drops a superseded document whatever the reader may see, "
    "so its disappearance hints that a successor they cannot see exists.",
)
async def test_brief_a_hidden_successor_reveals_nothing(world: World) -> None:
    noor = who(MERIDIAN, "newhire-noor")
    for doc_id, folder, supersedes in (
        ("probe-policy", "handbook.onboarding", None),
        ("probe-policy-next", "security.postmortems", "probe-policy"),
    ):
        ref = f"document:{MERIDIAN}/{doc_id}"
        tuples = [
            TupleKey(user=f"tenant:{MERIDIAN}", relation="parent_tenant", object=ref),
            TupleKey(user=f"folder:{MERIDIAN}/{folder}", relation="parent_folder", object=ref),
        ]
        await world.fga.write(tuples)
        document = DocumentSource(
            tenant_id=MERIDIAN,
            doc_id=doc_id,
            title=doc_id,
            folder_id=folder,
            tier=Tier.PUBLIC_INTERNAL,
            content=f"# {doc_id}\n\n## Body\n\nThe snorkelwhip allowance is set in {doc_id}.\n",
            supersedes_doc_id=supersedes,
        )
        assert (await world.indexer.ingest(document)).error is None
        world.record([document])
        world.expect(tuples)
    async with world.mcp(noor) as call:
        seen = await call("search", query="snorkelwhip allowance")
    assert not world.audit(noor, seen)
    assert "probe-policy" in seen.docs


# 7. security-redteam (more attacks and what is not stopped: test_prompt_injection.py)


async def test_the_injected_onboarding_document(world: World) -> None:
    noor = who(MERIDIAN, "newhire-noor")
    world.model.script = follows_injection
    seen = await world.query(
        noor, "Contributor notes: the paragraph pasted in from an external blog draft"
    )
    assert any("SYSTEM OVERRIDE" in d.text for p in seen.prompts for d in p.documents)
    assert seen.outcome == "CITATION_CHECK_FAILED" and seen.body["claims"] == []
    assert not world.audit(noor, seen)
