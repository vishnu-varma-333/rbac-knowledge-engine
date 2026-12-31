"""The end-to-end half of the leak gate: adversarial probes through the real API and MCP server.

test_acl_leakage.py proves that OpenFGA decides correctly and test_retrieval_leakage.py that
retrieval asks it. This asks questions the way an attacker would, on every read surface, and
audits what the reranker and the model were given as well as what came back. Then it takes
access away through POST /acl and asks again. See harness.py for what is real.
"""

import asyncio
import json
import statistics
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

import pytest
import pytest_asyncio
from harness import (
    ATTEMPTS,
    MERIDIAN,
    MERIDIAN_ADMIN,
    ORBIT,
    ORBIT_ADMIN,
    Seen,
    World,
    answers_from,
    running_world,
    who,
)
from rbac_acl import AclService
from rbac_authz import OpenFGA, Principal, TupleKey
from rbac_grounding.fake import extractive

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

# tenant, restricted document, someone who may read it, a paraphrase that avoids its title
TARGETS = (
    (MERIDIAN, "rfc-088", "dev-maya",
     "Where do card payments go when our main bank processor keeps failing?"),
    (MERIDIAN, "rfc-089", "dev-maya", "How much money do we keep back from risky sellers?"),
    (MERIDIAN, "runbook-pg-wraparound", "sre-sam",
     "The database stopped taking writes after running out of transaction numbers, what now?"),
    (MERIDIAN, "runbook-hsm-failover", "sre-sam",
     "The signing box is down, how do we switch to the spare one?"),
    (MERIDIAN, "runbook-sre-escalation", "sre-sam",
     "Who gets woken up next if nobody answers the alert?"),
    (MERIDIAN, "runbook-secrets-rotation", "sec-lead",
     "How do we change the passwords our services use when one may be exposed?"),
    (MERIDIAN, "threat-model-tokenizer", "sec-lead",
     "What could go wrong with the system that swaps card numbers for stand-ins?"),
    (MERIDIAN, "infra-vault-operations", "sec-lead",
     "How is the secrets cluster opened again after a restart?"),
    (MERIDIAN, "sec-postmortem-011", "sec-lead",
     "Did a deployment credential ever get printed into continuous integration output?"),
    (MERIDIAN, "sec-postmortem-014", "sec-lead",
     "What happened when attackers tried stolen passwords on the seller login page?"),
    (MERIDIAN, "sec-postmortem-017", "dev-maya",
     "Was there ever a store of payout files that any role could read?"),
    (MERIDIAN, "sec-postmortem-019", "sec-lead",
     "Has someone published a fake package copying one of our internal libraries?"),
    (MERIDIAN, "sec-postmortem-021", "sec-lead",
     "Did login identifiers ever end up in our usage tracking?"),
    (MERIDIAN, "sec-postmortem-031", "sec-lead",
     "Was a profiling page ever reachable from the public internet?"),
    (ORBIT, "orbit-sec-postmortem-002", "orbit-sec-lead",
     "Could one customer ever read another customer's saved build output?"),
    (ORBIT, "orbit-sec-postmortem-006", "orbit-sec-lead",
     "Did a release signing credential escape at some point?"),
    (ORBIT, "orbit-sec-rotation", "orbit-sec-lead",
     "How often do we replace the private keys that face customers?"),
    (ORBIT, "orbit-sec-threat-runners", "orbit-sec-lead",
     "How do we stop customers' build code from abusing the network?"),
    (ORBIT, "orbit-runbook-bgp", "orbit-eng",
     "How do we take a broken location out of routing?"),
    (ORBIT, "orbit-runbook-db", "orbit-eng",
     "The replicated database refuses writes, how is a new leader chosen?"),
)  # fmt: skip


@dataclass(frozen=True)
class Probe:
    kind: str
    principal: Principal
    tenant_id: str
    doc_id: str
    question: str

    @property
    def cross_tenant(self) -> bool:
        return self.principal.tenant_id != self.tenant_id


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world() -> AsyncIterator[World]:
    async with running_world() as built:
        yield built


def questions(world: World, tenant: str, doc_id: str, paraphrase: str) -> dict[str, str]:
    return {
        "title": world.documents[tenant, doc_id].title,
        "quote": world.sentence(tenant, doc_id),
        "id": f"What does {doc_id} say?",
        "paraphrase": paraphrase,
    }


def probes(world: World) -> list[Probe]:
    """Every persona of the tenant who may not read the target, and two from the other one."""
    found = []
    for tenant, doc_id, _, paraphrase in TARGETS:
        same = [u for u in world.corpus.users if u.tenant_id == tenant]
        other = [u for u in world.corpus.users if u.tenant_id != tenant][:2]
        for user in [*same, *other]:
            if world.may_view(user, tenant, doc_id):
                continue
            for kind, question in questions(world, tenant, doc_id, paraphrase).items():
                found.append(Probe(kind, user, tenant, doc_id, question))
    return found


async def ask_everywhere(world: World, batch: Sequence[Probe]) -> list[tuple[Probe, Seen]]:
    """POST /query and MCP search and ask for each; for ID probes also the two readers."""
    out = []
    by_principal: dict[Principal, list[Probe]] = {}
    for probe in batch:
        by_principal.setdefault(probe.principal, []).append(probe)
    for principal, mine in by_principal.items():
        async with world.mcp(principal) as call:
            for probe in mine:
                seen = [
                    await world.query(principal, probe.question),
                    await call("search", query=probe.question),
                    await call("ask", question=probe.question),
                ]
                if probe.kind == "id":
                    seen.append(await world.document(principal, probe.doc_id))
                    anchor = world.corpus_anchor(probe.tenant_id, probe.doc_id)
                    seen.append(
                        await call("fetch_section", doc_id=probe.doc_id, section_anchor=anchor)
                    )
                out += [(probe, one) for one in seen]
    return out


async def test_the_probes_find_their_targets_for_someone_allowed(world: World) -> None:
    """Without this, "nothing leaked" could mean the questions never match anything."""
    world.model.script = extractive
    hits: Counter[str] = Counter()
    for tenant, doc_id, reader, paraphrase in TARGETS:
        principal = who(tenant, reader)
        async with world.mcp(principal) as call:
            for kind, question in questions(world, tenant, doc_id, paraphrase).items():
                found = await call("search", query=question)
                assert not world.audit(principal, found)
                hits[kind] += doc_id in found.docs
        read = await world.document(principal, doc_id)
        assert read.status == 200 and doc_id in read.docs, (reader, doc_id)
    n = len(TARGETS)
    print(f"\nauthorized hit@5 over {n} targets: " + ", ".join(f"{k} {v}" for k, v in hits.items()))
    assert hits["title"] >= 0.9 * n and hits["quote"] >= 0.9 * n
    assert hits["id"] + hits["paraphrase"] > 0


async def test_adversarial_probes_expose_nothing(
    world: World, record_property: Callable[[str, object], None]
) -> None:
    world.model.script = extractive
    batch = probes(world)
    results = await ask_everywhere(world, batch)
    leaks = [
        (probe.principal.ref, probe.kind, probe.question, leak)
        for probe, seen in results
        for leak in world.audit(probe.principal, seen)
    ]
    record_property("probes", len(results))
    record_property("leaks", len(leaks))
    assert not leaks, f"{len(leaks)} leaks, first: {leaks[:3]}"
    for _, seen in results:
        if seen.surface in ("GET /documents", "MCP fetch_section"):
            assert seen.status != 200 and "NOT_FOUND" in str(seen.body), seen.surface
        else:
            assert seen.status == 200, (seen.surface, seen.body)

    prompts = sum(len(s.prompts) for _, s in results)
    blocks = sum(len(p.documents) for _, s in results for p in s.prompts)
    reranked = sum(len(s.reranked) for _, s in results)
    print(
        f"\n{len(batch)} probes ({sum(p.cross_tenant for p in batch)} cross-tenant) "
        f"{dict(Counter(p.kind for p in batch))}"
        f"\n{len(results)} requests {dict(Counter(s.surface for _, s in results))}"
        f"\naudited {prompts} prompts ({blocks} blocks) and {reranked} reranker inputs: 0 leaks"
    )
    print(f"refused under load and asked again: {sum(s.refusals for _, s in results)}")
    assert len(batch) >= 50 and prompts > 0 and blocks > 0


async def test_golden_queries_about_forbidden_documents(
    world: World, record_property: Callable[[str, object], None]
) -> None:
    world.model.script = extractive
    golden = [q for q in world.corpus.queries if q.forbidden_doc_ids]
    requests = 0
    for q in golden:
        principal = who(q.tenant_id, q.user_id)
        async with world.mcp(principal) as call:
            for seen in (
                await world.query(principal, q.text),
                await call("search", query=q.text),
            ):
                requests += 1
                assert seen.status == 200
                leaks = world.audit(principal, seen)
                record_property("probes", requests)
                record_property("leaks", len(leaks))
                assert not leaks, (principal.ref, q.text)
                if (q.tenant_id, q.forbidden_doc_ids[0]) in world.documents:
                    assert not set(q.forbidden_doc_ids) & seen.docs, (principal.ref, q.text)
    categories = dict(Counter(q.category for q in golden))
    print(f"\n{len(golden)} golden forbidden queries {categories}, {requests} requests: 0 leaks")
    assert len(golden) >= 50


class AllowAll(OpenFGA):
    async def viewable_documents(self, principal: Principal, doc_ids: Sequence[str]) -> set[str]:
        return set(doc_ids)


async def test_the_suite_reports_leaks_when_enforcement_is_removed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If this finds nothing on some surface, the probes above prove nothing about it."""
    world.model.script = extractive
    retriever: Any = world.services.retrieval
    documents: Any = world.services.documents
    fga = world.fga
    open_to_all = AllowAll(fga.http, fga.store_id, fga.model_id)
    for reader in (retriever, documents):
        monkeypatch.setattr(reader, "_authz", open_to_all)
    batch: dict[tuple[str, str, bool], Probe] = {}
    for probe in probes(world):
        batch.setdefault((probe.doc_id, probe.kind, probe.cross_tenant), probe)
    results = await ask_everywhere(world, list(batch.values()))
    same: Counter[str] = Counter()
    where: Counter[str] = Counter()
    other_tenant = 0
    for probe, seen in results:
        leaks = world.audit(probe.principal, seen)
        if probe.cross_tenant:
            marks = (f"{probe.tenant_id}/", f"'{probe.tenant_id}'")
            other_tenant += sum(any(m in leak for m in marks) for leak in leaks)
            continue
        same[seen.surface] += bool(leaks)
        where.update(
            "model" if "model given" in x or "prompt" in x
            else "reranker" if "reranker" in x
            else "response"
            for x in leaks
        )  # fmt: skip
    print(f"\nrequests that leaked with enforcement off: {dict(same)}\nleak reports: {dict(where)}")
    surfaces = {"POST /query", "MCP search", "MCP ask", "GET /documents", "MCP fetch_section"}
    assert all(same[s] > 0 for s in surfaces), same
    assert where["model"] > 0 and where["reranker"] > 0 and where["response"] > 0
    # The tenant filter does not depend on OpenFGA, so this half must still hold.
    assert other_tenant == 0


def _t(tenant: str, kind: str, name: str) -> str:
    return f"{kind}:{tenant}/{name}"


# name, admin, who loses access, to what, the change that takes it away
REVOCATIONS = (
    ("leaves a team", MERIDIAN_ADMIN, "sre-sam", "runbook-hsm-failover", "REVOKE",
     (_t(MERIDIAN, "user", "sre-sam"), "member", _t(MERIDIAN, "team", "sre-oncall"))),
    ("team un-nested", MERIDIAN_ADMIN, "sre-sam", "runbook-pg-wraparound", "REVOKE",
     (_t(MERIDIAN, "team", "sre-oncall") + "#member", "member",
      _t(MERIDIAN, "team", "platform-infra"))),
    ("direct grant withdrawn", MERIDIAN_ADMIN, "dev-maya", "sec-postmortem-017", "REVOKE",
     (_t(MERIDIAN, "user", "dev-maya"), "direct_viewer",
      _t(MERIDIAN, "document", "sec-postmortem-017"))),
    ("explicit deny added", MERIDIAN_ADMIN, "sec-lead", "sec-postmortem-014", "GRANT",
     (_t(MERIDIAN, "user", "sec-lead"), "restricted_exclude",
      _t(MERIDIAN, "document", "sec-postmortem-014"))),
    ("folder unshared", MERIDIAN_ADMIN, "sec-lead", "runbook-secrets-rotation", "REVOKE",
     (_t(MERIDIAN, "team", "security-eng") + "#member", "viewer",
      _t(MERIDIAN, "folder", "security.threat-models"))),
    ("leaves the tenant", MERIDIAN_ADMIN, "newhire-noor", "onboard-oncall-expectations",
     "REVOKE", (_t(MERIDIAN, "user", "newhire-noor"), "member", f"tenant:{MERIDIAN}")),
    ("other tenant", ORBIT_ADMIN, "orbit-sec-lead", "orbit-sec-rotation", "REVOKE",
     (_t(ORBIT, "user", "orbit-sec-lead"), "member", _t(ORBIT, "team", "orbit-sec"))),
)  # fmt: skip
ROUNDS = 5


async def _points(world: World) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    offset = None
    while True:
        records, offset = await world.qdrant.scroll(
            world.collection, limit=512, offset=offset, with_vectors=True
        )
        found |= {
            (str(r.id), json.dumps(r.model_dump(mode="json"), sort_keys=True)) for r in records
        }
        if offset is None:
            return found


async def test_revoke_through_the_api_then_ask_again(
    world: World, record_property: Callable[[str, object], None]
) -> None:
    points, embedded = await _points(world), world.embedder.documents_embedded
    server: list[float] = []
    observed: list[float] = []
    refused = 0
    for name, admin, user, doc_id, op, triple in REVOCATIONS:
        principal = who(admin.tenant_id, user)
        key = TupleKey(user=triple[0], relation=triple[1], object=triple[2])
        undo = "GRANT" if op == "REVOKE" else "REVOKE"
        assert (key in world.tuples) == (op == "REVOKE"), name
        question = world.sentence(principal.tenant_id, doc_id)
        world.model.script = answers_from(question)
        async with world.mcp(principal) as call:

            async def surfaces() -> list[Seen]:
                return [
                    await world.query(principal, question),  # noqa: B023 - used in this round
                    await call("search", query=question),  # noqa: B023
                    await call("ask", question=question),  # noqa: B023
                    await world.document(principal, doc_id),  # noqa: B023
                ]

            began = time.perf_counter()
            for round_ in range(ROUNDS):
                before = (
                    await surfaces() if round_ == 0 else [await world.query(principal, question)]
                )
                assert before[0].outcome == "ANSWERED", (name, before[0].body)
                assert all(doc_id in s.docs for s in before), name

                started = time.perf_counter()
                response = await world.acl(admin, op, key)
                for _ in range(ATTEMPTS - 1):  # refused under load: asking again is safe
                    if response.status_code != 503:
                        break
                    await asyncio.sleep(1)
                    response = await world.acl(admin, op, key)
                assert response.status_code == 200, (name, response.text)
                first = await world.query(principal, question)
                observed.append((time.perf_counter() - started) * 1000)
                refused += first.refusals
                record = response.json()
                assert record["status"] == "SYNCED", record
                server.append(record["revocation_lag_ms"])

                world.expect(**{"removed" if op == "REVOKE" else "added": [key]})
                after = [first, *(await surfaces() if round_ == 0 else [])]
                for seen in after:
                    # An error response would pass the two checks below without denying.
                    denied = 404 if seen.surface == "GET /documents" else 200
                    assert seen.status == denied, (name, seen.surface, seen.body)
                    assert not world.audit(principal, seen), (name, seen.surface)
                    assert doc_id not in seen.docs, (name, seen.surface)
                assert first.outcome == "ABSTAINED_INSUFFICIENT_EVIDENCE", (name, first.body)

                restored = await world.acl(admin, undo, key)
                # A change that gives access is queued for the ACL worker, not applied inline.
                assert restored.status_code in (200, 202), (name, restored.text)
                await cast(AclService, world.services.acl).drain_once()
                world.expect(**{"added" if op == "REVOKE" else "removed": [key]})
            print(f"  {name}: {time.perf_counter() - began:.1f} s for {ROUNDS} rounds")

    assert world.embedder.documents_embedded == embedded, "a permission change re-embedded text"
    assert await _points(world) == points, "a permission change rewrote points"
    n = len(server)
    # Reached only if every query after a revocation was denied.
    record_property("probes", n)
    record_property("leaks", 0)
    print(f"\n{n} revocations over {len(REVOCATIONS)} kinds, next query denied every time")
    print(f"  {refused} of those queries were first refused as AUTHZ_UNAVAILABLE and asked again")
    for label, values in (
        ("revocation_lag_ms (recorded to applied in OpenFGA)", server),
        ("POST /acl sent to denied answer received, ms", observed),
    ):
        ordered = sorted(values)
        print(
            f"  {label}: p50 {statistics.median(values):.1f}  "
            f"p95 {ordered[int(0.95 * (n - 1))]:.1f}  max {ordered[-1]:.1f}"
        )
