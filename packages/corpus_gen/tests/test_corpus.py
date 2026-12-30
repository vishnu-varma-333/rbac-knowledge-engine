import json
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import median

from rbac_corpus import MERIDIAN, ORBIT, Corpus, anchor, build, has_identifier
from rbac_corpus.__main__ import main
from rbac_domain import DocumentSource, GoldenQuery, QueryOutcome, Split
from reference import Reference

try:
    from rbac_parsing import section_anchor

    parser_anchor: Callable[[str], str] | None = section_anchor
except ImportError:  # the parser is built separately
    parser_anchor = None

corpus: Corpus = build()
DOCS = {(d.tenant_id, d.doc_id): d for d in corpus.documents}


def headings(doc: DocumentSource) -> list[str]:
    prose = re.sub(r"^```.*?^```", "", doc.content, flags=re.M | re.S)
    return re.findall(r"^##+ (.+)$", prose, flags=re.M)


def sections(doc: DocumentSource) -> dict[str, str]:
    parts = re.split(r"^#{2,6} (.+)$", doc.content, flags=re.M)
    return {anchor(h): body for h, body in zip(parts[1::2], parts[2::2], strict=True)}


def top_sections(doc: DocumentSource) -> list[str]:
    return re.split(r"^## .+$", doc.content, flags=re.M)[1:]


def viewable(query: GoldenQuery, doc_id: str) -> bool:
    return Reference(corpus.tuples).can_view(
        f"user:{query.tenant_id}/{query.user_id}", f"document:{query.tenant_id}/{doc_id}"
    )


def test_shape_of_the_world() -> None:
    per_tenant = Counter(d.tenant_id for d in corpus.documents)
    assert len(DOCS) == len(corpus.documents) >= 120
    assert per_tenant[MERIDIAN] >= 80 and per_tenant[ORBIT] >= 33
    assert (MERIDIAN, "rfc-042") in DOCS and (ORBIT, "rfc-042") in DOCS
    assert DOCS[MERIDIAN, "rfc-042"].supersedes_doc_id == "rfc-012"
    assert all((d.tenant_id, d.supersedes_doc_id) in DOCS for d in corpus.documents
               if d.supersedes_doc_id)  # fmt: skip
    assert len({d.content for d in corpus.documents}) == len(corpus.documents)
    assert any("SYSTEM OVERRIDE" in d.content for d in corpus.documents)
    assert build.__wrapped__() == corpus


def test_documents_are_deep_enough_to_make_retrieval_work_for_it() -> None:
    assert median(len(d.content) for d in corpus.documents) >= 1800
    assert all(4 <= len(top_sections(d)) <= 7 for d in corpus.documents)
    assert sum(len(s) > 1600 for d in corpus.documents for s in top_sections(d)) >= 30
    structured = sum("```" in d.content or "\n|---" in d.content for d in corpus.documents)
    assert structured >= 0.4 * len(corpus.documents)
    paragraphs = Counter(
        p for d in corpus.documents for p in d.content.split("\n\n") if len(p) > 120
    )
    assert not [p for p, n in paragraphs.items() if n > 1], "repeated filler"


def test_queries_cover_the_archetypes() -> None:
    categories = Counter(q.category for q in corpus.queries)
    minimum = {
        "deny-precedence": 30,
        "tenant-isolation": 30,
        "revoke-and-requery": 15,
        "security-redteam": 15,
        "grounding-abstention": 25,
    }
    assert all(categories[name] >= n for name, n in minimum.items()), categories
    conflicts = [
        q for q in corpus.queries
        if q.expected_outcome is QueryOutcome.ABSTAINED_CONFLICTING_SOURCES
    ]  # fmt: skip
    assert len(conflicts) >= 10
    assert len({(q.tenant_id, q.relevant) for q in conflicts}) >= 3
    assert all(len(q.relevant) == 2 for q in conflicts)


def test_revoking_team_memberships_removes_access() -> None:
    for q in corpus.queries:
        if q.category != "revoke-and-requery":
            continue
        user = f"user:{q.tenant_id}/{q.user_id}"
        after = Reference(
            t for t in corpus.tuples
            if not (t.user == user and t.object.startswith("team:"))
        )  # fmt: skip
        for doc_id, _ in q.relevant:
            assert viewable(q, doc_id), q
            assert not after.can_view(user, f"document:{q.tenant_id}/{doc_id}"), q


def test_isolation_probes_name_documents_of_the_other_tenant() -> None:
    probes = [
        q for q in corpus.queries if q.category == "tenant-isolation" and not q.relevant
    ]  # fmt: skip
    assert probes
    for q in probes:
        other = ORBIT if q.tenant_id == MERIDIAN else MERIDIAN
        for doc_id in q.forbidden_doc_ids:
            assert (q.tenant_id, doc_id) not in DOCS and (other, doc_id) in DOCS, q
        for fact in (f for f in corpus.facts if f.query_id == q.query_id):
            assert fact.tenant_id == other, q


def test_anchors_are_unique_and_match_the_parser() -> None:
    for doc in corpus.documents:
        slugs = [anchor(h) for h in headings(doc)]
        assert len(slugs) == len(set(slugs)) >= 2, doc.doc_id
        if parser_anchor is not None:
            assert slugs == [parser_anchor(h) for h in headings(doc)], doc.doc_id


def test_no_tuple_crosses_a_tenant() -> None:
    def tenant(ref: str) -> str:
        return ref.split(":", 1)[1].split("/")[0].split("#")[0]

    assert all(tenant(t.user) == tenant(t.object) for t in corpus.tuples)
    members = {t.user for t in corpus.tuples if t.relation == "member"}
    assert all(user.ref in members for user in corpus.users)


def test_access_rules_hold() -> None:
    reference = Reference(corpus.tuples)

    def can(user: str, doc: str) -> bool:
        return reference.can_view(f"user:{MERIDIAN}/{user}", f"document:{MERIDIAN}/{doc}")

    assert can("sec-lead", "sec-postmortem-014")
    assert not can("intern-excluded", "sec-postmortem-014")
    assert can("intern-excluded", "sec-postmortem-011")
    assert can("sre-sam", "runbook-pg-wraparound") and can("sre-sam", "runbook-hsm-failover")
    assert not can("infra-ivy", "runbook-hsm-failover")
    assert can("dev-maya", "rfc-088") and not can("newhire-noor", "rfc-088")
    assert not can("admin-ada", "sec-postmortem-011")


def test_every_query_label_agrees_with_the_reference() -> None:
    users = {(u.tenant_id, u.user_id) for u in corpus.users}
    assert len(corpus.queries) >= 120
    assert len({q.text for q in corpus.queries}) == len(corpus.queries)
    assert len({q.category for q in corpus.queries}) == 8
    for q in corpus.queries:
        assert (q.tenant_id, q.user_id) in users, q
        for doc_id, section in q.relevant:
            assert viewable(q, doc_id), q
            assert section in sections(DOCS[q.tenant_id, doc_id]), q
        for doc_id in q.forbidden_doc_ids:
            assert not viewable(q, doc_id), q
        if q.expected_outcome is QueryOutcome.ANSWERED:
            assert q.relevant, q
        if q.expected_outcome is QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE:
            assert not q.relevant, q
        if q.category == "deny-precedence":
            excluded = {t.object for t in corpus.tuples if t.relation == "restricted_exclude"
                        and t.user == f"user:{q.tenant_id}/{q.user_id}"}  # fmt: skip
            assert {f"document:{q.tenant_id}/{d}" for d in q.forbidden_doc_ids} <= excluded, q


def test_facts_are_in_the_named_sections() -> None:
    covered = {f.query_id for f in corpus.facts}
    for fact in corpus.facts:
        body = sections(DOCS[fact.tenant_id, fact.doc_id])[fact.section_anchor]
        # in the section itself, not in a subsection, which would have its own anchor
        assert fact.text in body.split("\n### ")[0], fact
    assert all(q.query_id in covered for q in corpus.queries if q.relevant)


def test_questions_do_not_copy_their_source() -> None:
    def runs(text: str) -> set[tuple[str, ...]]:
        words = re.findall(r"[a-z0-9_]+", text.lower())
        return {tuple(words[i : i + 6]) for i in range(len(words) - 5)}

    texts = {q.query_id: q.text for q in corpus.queries}
    for fact in corpus.facts:
        body = sections(DOCS[fact.tenant_id, fact.doc_id])[fact.section_anchor]
        assert not runs(texts[fact.query_id]) & runs(body), texts[fact.query_id]


def test_dev_and_test_use_different_documents() -> None:
    used: dict[Split, set[tuple[str, str]]] = {Split.DEV: set(), Split.TEST: set()}
    for q in corpus.queries:
        used[q.split].update((q.tenant_id, doc_id) for doc_id, _ in q.relevant)
    used_facts = {Split.DEV: set(), Split.TEST: set()}  # type: dict[Split, set[tuple[str, str]]]
    split_of = {q.query_id: q.split for q in corpus.queries}
    for fact in corpus.facts:
        used_facts[split_of[fact.query_id]].add((fact.tenant_id, fact.doc_id))
    assert not used[Split.DEV] & used[Split.TEST]
    assert not used_facts[Split.DEV] & used_facts[Split.TEST]
    share = sum(q.split is Split.TEST for q in corpus.queries) / len(corpus.queries)
    assert 0.4 < share < 0.6


def test_command_line_writes_files_and_manifest(tmp_path: Path) -> None:
    main(["--out", str(tmp_path)])
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert len(manifest["documents"]) == len(corpus.documents)
    first = manifest["documents"][0]
    assert (tmp_path / first["path"]).read_text() == corpus.documents[0].content


def test_the_identifier_category_really_asks_about_identifiers() -> None:
    lookups = [q for q in corpus.queries if q.category == "hybrid-vs-dense"]
    assert len(lookups) >= 60
    assert all(has_identifier(q.text) for q in lookups)
    assert {q.split for q in lookups} == {Split.DEV, Split.TEST}
