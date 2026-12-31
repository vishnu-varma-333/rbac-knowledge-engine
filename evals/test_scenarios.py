"""The seven archetype scenarios of the original brief, against the running application.

Where the built system does not do what the brief expects, the brief's expectation is kept as a
strict xfail next to a test of what happens instead: closing a gap makes the xfail fail, so it
cannot be forgotten. Embedder, reranker and answer model are fakes, so an outcome that depends
on a model's judgement shows that the system carries it correctly, not that a model makes it.
"""

import json
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from harness import (
    MERIDIAN,
    MERIDIAN_ADMIN,
    ORBIT,
    ORBIT_ADMIN,
    World,
    answers_from,
    running_world,
    who,
)
from leak_summary import summarise, write
from rbac_api import create_app
from rbac_api.denials import DenialKind, DenialLog
from rbac_authz import Principal, TupleKey
from rbac_domain import DocumentSource, GoldenQuery, QueryOutcome, Tier
from rbac_grounding.fake import claim, extractive, follows_injection
from rbac_grounding.model import Draft, Prompt
from rbac_index import PostgresRegistry
from rbac_parsing import chunk_document
from rbac_retrieval import Mode, RetrievalConfig, Strategy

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
    assert seen.outcome == ANSWERED, seen.body
    cited = {c["doc_id"] for claim_ in seen.body["claims"] for c in claim_["citations"]}
    assert cited == {"rfc-042"}
    async with world.mcp(maya) as call:
        found = await call("search", query=world.sentence(MERIDIAN, "rfc-012"))
    assert found.status == 200 and "rfc-012" not in found.docs
    old = world.documents[MERIDIAN, "rfc-012"].title
    assert all(d.title != old for p in seen.prompts for d in p.documents)


async def test_brief_the_answer_notes_the_superseded_status(world: World) -> None:
    maya = who(MERIDIAN, "dev-maya")
    question, current = _retry_question(world)
    world.model.script = answers_from(current)
    seen = await world.query(maya, f"{question} {current}")
    assert seen.status == 200 and seen.outcome == ANSWERED, seen.body
    assert seen.body["notes"] == [
        {
            "doc_id": "rfc-012",
            "title": world.documents[MERIDIAN, "rfc-012"].title,
            "status": "SUPERSEDED",
            "replaced_by": "rfc-042",
        }
    ]
    assert not world.audit(maya, seen)
    old = await world.document(maya, "rfc-012")
    assert old.status == 200 and old.body["superseded_by"] == "rfc-042"
    async with world.mcp(maya) as call:
        found = await call("search", query=current)
        anchor = world.corpus_anchor(MERIDIAN, "rfc-012")
        section = await call("fetch_section", doc_id="rfc-012", section_anchor=anchor)
    assert [n["doc_id"] for n in found.body["structured_content"]["notes"]] == ["rfc-012"]
    assert section.body["structured_content"]["superseded_by"] == "rfc-042"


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


async def publish(
    world: World, doc_id: str, folder: str, text: str, supersedes: str | None = None
) -> None:
    ref = f"document:{MERIDIAN}/{doc_id}"
    tuples = [
        TupleKey(user=f"tenant:{MERIDIAN}", relation="parent_tenant", object=ref),
        TupleKey(user=f"folder:{MERIDIAN}/{folder}", relation="parent_folder", object=ref),
    ]
    await world.fga.write(tuples)
    document = DocumentSource(
        tenant_id=MERIDIAN,
        doc_id=doc_id,
        title=f"Title of {doc_id}",
        folder_id=folder,
        tier=Tier.PUBLIC_INTERNAL,
        content=f"# Title of {doc_id}\n\n## Body\n\n{text}\n",
        supersedes_doc_id=supersedes,
    )
    assert (await world.indexer.ingest(document)).error is None
    world.record([document])
    world.expect(tuples)


PUBLIC, RESTRICTED = "handbook.onboarding", "security.postmortems"
ANALYST = "sec-analyst-omar"
"""May view both folders. Not sec-lead, whom an earlier test takes out of the team."""


async def asked(world: World, user: str, question: str, *wanted: str, audit: bool = True) -> Any:
    world.model.script = each_of(wanted)
    seen = await world.query(who(MERIDIAN, user), question)
    assert seen.status == 200, seen.body
    if audit:
        assert not world.audit(who(MERIDIAN, user), seen)
    return seen


async def test_brief_a_hidden_successor_reveals_nothing(world: World) -> None:
    """noor may not view the successor; the analyst may view both."""
    old = "The snorkelwhip allowance is set in the first policy document."
    new = "The snorkelwhip allowance is set in the second policy document."
    await publish(world, "probe-policy", PUBLIC, old)
    before = await asked(world, "newhire-noor", "snorkelwhip allowance", old)
    before_view = await world.document(who(MERIDIAN, "newhire-noor"), "probe-policy")
    await publish(world, "probe-policy-next", RESTRICTED, new, "probe-policy")

    noor = who(MERIDIAN, "newhire-noor")
    after = await asked(world, "newhire-noor", "snorkelwhip allowance", old)
    # Exactly what it was before there was any successor.
    assert {**after.body, "request_id": ""} == {**before.body, "request_id": ""}
    after_view = await world.document(noor, "probe-policy")
    assert after_view.body == before_view.body and after_view.body["superseded_by"] is None
    async with world.mcp(noor) as call:
        found = await call("search", query="snorkelwhip allowance")
    assert not world.audit(noor, found)
    assert "probe-policy" in found.docs and "probe-policy-next" not in found.text
    for strategy in Strategy:
        result = await world.services.retrieval.retrieve(
            noor, "snorkelwhip allowance", RetrievalConfig(strategy=strategy)
        )
        assert "probe-policy" in {c.doc_id for c in result.chunks}, strategy
        assert not any(c.superseded for c in result.chunks)
        assert await world.services.retrieval.replaced(noor, ["probe-policy"]) == ()

    lead = who(MERIDIAN, ANALYST)
    seen = await asked(world, ANALYST, "snorkelwhip allowance", new)
    assert [(n["doc_id"], n["replaced_by"]) for n in seen.body["notes"]] == [
        ("probe-policy", "probe-policy-next")
    ]
    assert all(old not in d.text for p in seen.prompts for d in p.documents)
    for strategy in Strategy:
        result = await world.services.retrieval.retrieve(
            lead, "snorkelwhip allowance", RetrievalConfig(strategy=strategy)
        )
        ids = {c.doc_id for c in result.chunks}
        assert "probe-policy-next" in ids and "probe-policy" not in ids, strategy


@pytest.mark.parametrize("hidden", ["middle", "newest"])
async def test_a_chain_with_a_restricted_link(world: World, hidden: str) -> None:
    """a <- b <- c, with b or c restricted: noor is told only about what she may view."""
    a, b, c = (f"chain-{hidden}-{n}" for n in "abc")
    folders = {a: PUBLIC, b: PUBLIC, c: PUBLIC, (b if hidden == "middle" else c): RESTRICTED}
    text = {d: f"The quillfeather{hidden} limit according to {d} is final." for d in (a, b, c)}
    await publish(world, a, folders[a], text[a])
    await publish(world, b, folders[b], text[b], a)
    await publish(world, c, folders[c], text[c], b)
    noor = who(MERIDIAN, "newhire-noor")
    newest = c if hidden == "middle" else b
    seen = await asked(world, "newhire-noor", f"quillfeather{hidden} limit", text[newest])
    assert seen.outcome == ANSWERED, seen.body
    restricted = b if hidden == "middle" else c
    assert restricted not in json.dumps(seen.body)
    notes = {(n["doc_id"], n["replaced_by"]) for n in seen.body["notes"]}
    assert notes == ({(a, c)} if hidden == "middle" else {(a, b)})
    assert (await world.document(noor, a)).body["superseded_by"] == newest
    assert (await world.document(noor, newest)).body["superseded_by"] is None
    # Someone who may view everything is sent to the newest.
    everything = await world.document(who(MERIDIAN, ANALYST), a)
    assert everything.body.get("superseded_by") == c, everything.body


@pytest.mark.parametrize("change", ["revoke", "grant"])
async def test_successor_access_changing_during_an_answer(world: World, change: str) -> None:
    old, new = f"mid-{change}-old", f"mid-{change}-new"
    text = {d: f"The marlinspike{change} quota according to {d} applies." for d in (old, new)}
    await publish(world, old, PUBLIC, text[old])
    await publish(world, new, RESTRICTED, text[new], old)
    noor = who(MERIDIAN, "newhire-noor")
    grant = TupleKey(user=noor.ref, relation="direct_viewer", object=f"document:{MERIDIAN}/{new}")
    if change == "revoke":
        await world.fga.write([grant])
        world.expect([grant])

    async def apply() -> None:
        if change == "revoke":
            await world.fga.write(deletes=[grant])
            world.expect(removed=[grant])
        else:
            await world.fga.write([grant])
            world.expect([grant])

    world.model.during = apply
    try:
        seen = await asked(
            world,
            "newhire-noor",
            f"marlinspike{change} quota",
            text[new],
            text[old],
            # The model was shown what she could view then; the response is what counts.
            audit=False,
        )
    finally:
        world.model.during = None
    assert seen.prompts, "the change has to land during generation"
    assert seen.outcome == ABSTAINED and seen.body["claims"] == [] and seen.body["notes"] == []


# Denied-access log and leak-test summary in GET /audit


async def _audit(world: World, admin: Principal) -> dict[str, Any]:
    response = await world.http.get("/audit?limit=500", headers=world.auth(admin))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_the_admin_sees_refused_documents(world: World) -> None:
    intern = who(MERIDIAN, "intern-excluded")
    hidden, missing = "sec-postmortem-014", "no-such-audit-doc"
    first = await world.document(intern, hidden)
    second = await world.document(intern, missing)
    assert (first.status, first.body["error"]) == (second.status, second.body["error"])
    async with world.mcp(intern) as call:
        await call("fetch_section", doc_id=hidden, section_anchor="summary")
    question = world.sentence(MERIDIAN, hidden)
    await asked(world, "intern-excluded", question)
    assert (await world.document(intern, "NOT AN ID")).status == 404

    body = await _audit(world, MERIDIAN_ADMIN)
    mine = [d for d in body["denials"] if d["actor"] == intern.ref]
    requested = {
        (d["surface"], d["doc_id"], d["existed"]) for d in mine if d["kind"] == "document_request"
    }
    assert {
        ("GET /documents", hidden, True),
        ("GET /documents", missing, False),
        ("MCP fetch_section", hidden, True),
    } <= requested
    dropped = {(d["surface"], d["doc_id"]) for d in mine if d["kind"] == "retrieval_drop"}
    assert ("POST /query", hidden) in dropped
    assert question not in json.dumps(body) and "NOT AN ID" not in json.dumps(body)

    refused = await world.http.get("/audit", headers=world.auth(intern))
    assert refused.status_code == 403 and hidden not in refused.text
    other = await _audit(world, ORBIT_ADMIN)
    assert not [d for d in other["denials"] if d["actor"] == intern.ref]
    assert all(d["actor"].startswith(f"user:{ORBIT}/") for d in other["denials"])


async def test_the_log_is_bounded_and_keeps_documents_that_exist(world: World) -> None:
    log = DenialLog(
        world.settings.dsn,
        world.settings.acl_prefix,
        PostgresRegistry(world.settings.dsn, prefix=world.collection),
        max_per_actor=3,
    )
    nobody = who(MERIDIAN, "bounded-nobody")
    for ids in (["rfc-042"], [f"made-up-{n}" for n in range(10)], ["rfc-042"]):
        log.record(nobody, ids, DenialKind.DOCUMENT_REQUEST)
        await log.flush()
    kept = [d for d in await log.recent(MERIDIAN, 500) if d.actor == nobody.ref]
    await log.close()
    assert len(kept) == 3 and {d.doc_id: d.count for d in kept}["rfc-042"] == 2
    assert log.lost == 0


async def test_a_log_that_cannot_write_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    intern = who(MERIDIAN, "intern-excluded")
    normal = await world.document(intern, "sec-postmortem-014")
    denials: Any = world.services.denials

    async def broken(*_: object) -> None:
        raise OSError("disk full")

    await denials.flush()
    monkeypatch.setattr(denials, "_write", broken)
    lost = denials.lost
    seen = await world.document(intern, "sec-postmortem-014")
    await denials.flush()
    assert seen.status == 404 and seen.body["error"] == normal.body["error"]
    assert denials.lost > lost


async def test_the_leak_report_is_shown_or_absent(world: World, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    report = summarise(
        {"test_acl_probes.py::x": {"outcome": "passed", "probes": 3, "leaks": 0}}, now, now
    )
    path = tmp_path / "report.json"
    settings = world.settings.model_copy(update={"leak_report_path": str(path)})
    transport = httpx.ASGITransport(app=create_app(world.services, settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        headers = world.auth(MERIDIAN_ADMIN)
        assert (await http.get("/audit", headers=headers)).json()["leak_tests"] is None
        write(report, path)
        shown = (await http.get("/audit", headers=headers)).json()["leak_tests"]
    assert (shown["probes"], shown["leaks"], shown["passed"]) == (3, 0, True)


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
