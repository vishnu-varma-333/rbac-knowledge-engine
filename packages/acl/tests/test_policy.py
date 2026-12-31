"""The sensitivity tier rule, on the seeded corpus's own permissions.

Runs in memory and (integration) on real OpenFGA, where the corpus verdicts are also compared
with what OpenFGA itself lets each team member view.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from typing import Any

import httpx
import pytest
from rbac_acl import AclService
from rbac_acl.memory import MemoryFga, MemoryOutbox
from rbac_acl.policy import visible_to_whole_tenant
from rbac_acl.types import AclInvalid, TierViolation
from rbac_authz import OpenFGA, Principal, TupleKey
from rbac_corpus import build
from rbac_domain import DocumentSource, Tier

FGA_URL = "http://127.0.0.1:18080"
HEADERS = {"Authorization": "Bearer local-dev-key"}
MERIDIAN, ORBIT = "meridian-eng", "orbit-labs"
ADA = Principal(tenant_id=MERIDIAN, user_id="admin-ada")


@pytest.fixture(params=["memory", pytest.param("services", marks=pytest.mark.integration)])
async def fga(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    if request.param == "memory":
        memory = MemoryFga()
        await memory.write(build().tuples)
        yield memory
        return
    async with httpx.AsyncClient(base_url=FGA_URL, headers=HEADERS, timeout=10) as http:
        real = await OpenFGA.create(http, f"tier-{uuid.uuid4().hex[:12]}")
        try:
            await real.write(build().tuples)
            yield real
        finally:
            with suppress(httpx.HTTPError):
                await http.delete(f"/stores/{real.store_id}")


def restricted(folder: str, tenant: str = MERIDIAN, **changes: Any) -> DocumentSource:
    document = DocumentSource(
        tenant_id=tenant,
        doc_id="new-secret",
        title="t",
        folder_id=folder,
        tier=Tier.RESTRICTED_SECURITY,
        content="c",
    )
    return document.model_copy(update=changes)


def tup(user: str, relation: str, obj: str) -> TupleKey:
    return TupleKey(user=user, relation=relation, object=obj)


async def test_every_restricted_document_of_the_corpus_passes(fga: Any) -> None:
    documents = [d for d in build().documents if d.tier is Tier.RESTRICTED_SECURITY]
    assert {d.tenant_id for d in documents} == {MERIDIAN, ORBIT}
    for document in documents:
        assert not await visible_to_whole_tenant(fga, document), document.doc_id


async def test_folders_read_by_the_whole_company_are_refused(fga: Any) -> None:
    for tenant, folder in (
        (MERIDIAN, "handbook.onboarding"),
        (MERIDIAN, "architecture.rfcs"),
        (MERIDIAN, "infra.guides"),
        (ORBIT, "handbook.onboarding"),
        (ORBIT, "operations.runbooks"),
    ):
        assert await visible_to_whole_tenant(fga, restricted(folder, tenant)), folder
    for folder in ("security.threat-models", "security.postmortems", "operations.runbooks"):
        assert not await visible_to_whole_tenant(fga, restricted(folder)), folder
    assert not await visible_to_whole_tenant(fga, restricted("nobody.reads.this"))


async def test_a_wide_grant_on_a_parent_folder_or_the_document_counts(fga: Any) -> None:
    everyone = f"team:{MERIDIAN}/eng-all#member"
    child = f"folder:{MERIDIAN}/architecture.rfcs.sealed"
    await fga.write([tup(f"folder:{MERIDIAN}/architecture.rfcs", "parent_folder", child)])
    assert await visible_to_whole_tenant(fga, restricted("architecture.rfcs.sealed"))

    ref = f"document:{MERIDIAN}/new-secret"
    await fga.write([tup(everyone, "direct_viewer", ref)])
    assert await visible_to_whole_tenant(fga, restricted("security.threat-models"))


async def test_leaving_the_tenant_but_not_a_team_does_not_disarm_the_rule(fga: Any) -> None:
    stale = f"user:{MERIDIAN}/gone"
    await fga.write([tup(stale, "member", f"team:{MERIDIAN}/core-payments")])
    # "gone" is in eng-all through the nested team, so also put them in a team outside it.
    await fga.write(
        [
            tup(f"tenant:{MERIDIAN}", "parent_tenant", f"team:{MERIDIAN}/alumni"),
            tup(stale, "member", f"team:{MERIDIAN}/alumni"),
        ]
    )
    assert await visible_to_whole_tenant(fga, restricted("architecture.rfcs"))


async def test_grants_with_no_known_member_are_refused(fga: Any) -> None:
    await fga.write([tup("user:empty/x", "viewer", "folder:empty/f")])
    assert await visible_to_whole_tenant(fga, restricted("f", "empty"))


async def test_cyclic_teams_end(fga: Any) -> None:
    a, b = f"team:{MERIDIAN}/loop-a", f"team:{MERIDIAN}/loop-b"
    await fga.write([tup(f"{b}#member", "member", a), tup(f"{a}#member", "member", b)])
    await fga.write([tup(f"{a}#member", "viewer", f"folder:{MERIDIAN}/loop")])
    assert not await visible_to_whole_tenant(fga, restricted("loop"))


async def test_upload_and_publication_refuse_and_change_nothing(fga: Any) -> None:
    outbox = MemoryOutbox()
    service = AclService(outbox, fga, settle_s=0.0)
    bad = restricted("architecture.rfcs")
    numbered: list[int] = []

    async def number() -> int:
        numbered.append(1)
        return 1

    with pytest.raises(TierViolation):
        await service.register_document(ADA, bad, number)
    for step in (service.withdraw, service.publish):
        with pytest.raises(AclInvalid):
            await step(bad)
    assert not numbered and not outbox.accepted
    assert not await _folders(fga, bad)

    # TEAM_CONFIDENTIAL is not restricted, and restricted is fine in a security folder.
    for document in (
        restricted("architecture.rfcs", tier=Tier.TEAM_CONFIDENTIAL),
        restricted("security.threat-models"),
    ):
        await service.register_document(ADA, document)
        await service.withdraw(document)
        await service.publish(document)
        assert await _folders(fga, document) == [f"folder:{MERIDIAN}/{document.folder_id}"]


async def test_a_folder_widened_before_publication_is_taken_away(fga: Any) -> None:
    service = AclService(MemoryOutbox(), fga, settle_s=0.0)
    document = restricted("security.threat-models")
    await service.publish(document)
    everyone = f"team:{MERIDIAN}/eng-all#member"
    folder = f"folder:{MERIDIAN}/security.threat-models"
    await fga.write([tup(everyone, "viewer", folder)])
    with pytest.raises(TierViolation):
        await service.publish(document)
    assert not await _folders(fga, document)


async def test_a_direct_grant_to_everyone_is_taken_away_at_publication(fga: Any) -> None:
    service = AclService(MemoryOutbox(), fga, settle_s=0.0)
    document = restricted("security.threat-models")
    await service.publish(document)
    ref = f"document:{MERIDIAN}/new-secret"
    await fga.write([tup(f"team:{MERIDIAN}/eng-all#member", "direct_viewer", ref)])
    with pytest.raises(TierViolation):
        await service.publish(document)
    assert not await fga.read(ref, "direct_viewer")
    assert not await _folders(fga, document)


async def _folders(fga: Any, document: DocumentSource) -> Sequence[str]:
    ref = f"document:{document.tenant_id}/{document.doc_id}"
    return [t.user for t in await fga.read(ref, "parent_folder")]


async def test_the_rule_agrees_with_what_openfga_lets_people_view(fga: Any) -> None:
    """For every corpus folder: refused exactly when every team member passes a real check."""
    if not isinstance(fga, OpenFGA):
        pytest.skip("MemoryFga does not evaluate the model")
    corpus = build()
    for tenant in (MERIDIAN, ORBIT):
        folders = sorted({d.folder_id for d in corpus.documents if d.tenant_id == tenant})
        people = [
            u.ref
            for u in corpus.users
            if u.tenant_id == tenant and u.user_id != "admin-ada"  # in no team
        ]
        refs = [f"folder:{tenant}/{f}" for f in folders]
        seen = [await fga.check_many(person, "viewer", refs) for person in people]
        for folder, ref in zip(folders, refs, strict=True):
            truth = all(ref in allowed for allowed in seen)
            assert await visible_to_whole_tenant(fga, restricted(folder, tenant)) is truth, ref
