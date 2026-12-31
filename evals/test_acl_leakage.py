"""The release gate: OpenFGA must never allow what the reference checker denies."""

import copy
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from rbac_authz import OpenFGA, Principal, TupleKey, load_model
from reference import Reference
from worlds import World, build

pytestmark = pytest.mark.integration

SEEDS = range(60)


async def decisions(fga: OpenFGA, world: World) -> dict[tuple[str, str], bool]:
    await fga.write(world.tuples)
    result = {}
    for user in world.users:
        allowed = await fga.check_many(user, "viewer", world.documents)
        result.update({(user, doc): doc in allowed for doc in world.documents})
    return result


def expected(world: World) -> dict[tuple[str, str], bool]:
    reference = Reference(world.tuples)
    return {(u, d): reference.can_view(u, d) for u in world.users for d in world.documents}


async def test_openfga_agrees_with_the_reference_on_every_pair(
    http: httpx.AsyncClient, record_property: Callable[[str, object], None]
) -> None:
    fga = await OpenFGA.create(http, "leak-gate")
    total = allowed = cross_tenant = 0
    for seed in SEEDS:
        world = build(seed)
        got, want = await decisions(fga, world), expected(world)
        leaks = [pair for pair in got if got[pair] and not want[pair]]
        missing = [pair for pair in got if want[pair] and not got[pair]]
        record_property("probes", total + len(got))
        record_property("leaks", len(leaks))
        assert not leaks, f"seed {seed} leaked {leaks[:3]}"
        assert not missing, f"seed {seed} wrongly denied {missing[:3]}"
        total += len(got)
        allowed += sum(got.values())
        cross_tenant += sum(got[u, d] for u, d in got if world.tenant_of[u] != world.tenant_of[d])
    print(f"\n{total} decisions, {allowed} allowed, {cross_tenant} cross-tenant allows")
    assert cross_tenant == 0
    assert 0.05 < allowed / total < 0.6, "the worlds must exercise both answers"


def without_tenant_check(model: dict[str, Any]) -> dict[str, Any]:
    """The blueprint's original rule: grants minus exclusions, no tenant membership."""
    mutant = copy.deepcopy(model)
    viewer = _document(mutant)["relations"]["viewer"]
    viewer["difference"]["base"] = viewer["difference"]["base"]["intersection"]["child"][0]
    return mutant


def without_exclusion(model: dict[str, Any]) -> dict[str, Any]:
    mutant = copy.deepcopy(model)
    relations = _document(mutant)["relations"]
    relations["viewer"] = relations["viewer"]["difference"]["base"]
    return mutant


def _document(model: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = next(t for t in model["type_definitions"] if t["type"] == "document")
    return found


@pytest.mark.parametrize("weaken", [without_tenant_check, without_exclusion])
async def test_the_gate_catches_a_weakened_model(http: httpx.AsyncClient, weaken: Any) -> None:
    """If this passes with no leaks, the gate above proves nothing."""
    fga = await OpenFGA.create(http, weaken.__name__.replace("_", "-"), weaken(load_model()))
    leaks = 0
    for seed in range(10):
        world = build(seed)
        got, want = await decisions(fga, world), expected(world)
        leaks += sum(got[pair] and not want[pair] for pair in got)
    print(f"\n{weaken.__name__}: {leaks} leaks detected")
    assert leaks > 0


async def test_revocation_denies_the_very_next_check(http: httpx.AsyncClient) -> None:
    fga = await OpenFGA.create(http, "revocation")
    maya = Principal(tenant_id="meridian", user_id="maya")
    membership = TupleKey(user=maya.ref, relation="member", object="team:meridian/security")
    await fga.write(
        [
            membership,
            TupleKey(user=maya.ref, relation="member", object="tenant:meridian"),
            TupleKey(
                user="tenant:meridian",
                relation="parent_tenant",
                object="document:meridian/sec-014",
            ),
            TupleKey(
                user="team:meridian/security#member",
                relation="direct_viewer",
                object="document:meridian/sec-014",
            ),
        ]
    )
    for _ in range(25):
        await fga.write([membership])
        assert await fga.viewable_documents(maya, ["sec-014"]) == {"sec-014"}
        await fga.write(deletes=[membership])
        assert await fga.viewable_documents(maya, ["sec-014"]) == set()


async def test_a_team_cycle_terminates(http: httpx.AsyncClient) -> None:
    fga = await OpenFGA.create(http, "cycle")
    await fga.write(
        [
            TupleKey(user="team:t/a#member", relation="member", object="team:t/b"),
            TupleKey(user="team:t/b#member", relation="member", object="team:t/a"),
            TupleKey(user="user:t/u", relation="member", object="team:t/a"),
        ]
    )
    assert await fga.check_many("user:t/u", "member", ["team:t/b"]) == {"team:t/b"}
    assert await fga.check_many("user:t/other", "member", ["team:t/b"]) == set()


async def test_list_objects_matches_the_checks(http: httpx.AsyncClient) -> None:
    fga = await OpenFGA.create(http, "list-objects")
    world = build(7)
    await fga.write(world.tuples)
    reference = Reference(world.tuples)
    for user in world.users:
        listed = await fga.list_objects(user, "viewer", "document")
        assert set(listed.objects) == {d for d in world.documents if reference.can_view(user, d)}
        assert not listed.possibly_truncated


async def test_the_named_rules_of_the_model(http: httpx.AsyncClient) -> None:
    """Readable versions of what the random worlds cover."""
    fga = await OpenFGA.create(http, "named-rules")

    def t(user: str, relation: str, obj: str) -> TupleKey:
        return TupleKey(user=user, relation=relation, object=obj)

    users = ("sre", "excluded", "outsider", "offboarded")
    await fga.write(
        [t(f"user:m/{u}", "member", "tenant:m") for u in ("sre", "excluded", "outsider")]
        + [
            t("user:m/sre", "member", "team:m/oncall"),
            t("user:m/excluded", "member", "team:m/oncall"),
            t("user:m/offboarded", "member", "team:m/oncall"),
            t("team:m/oncall#member", "member", "team:m/platform"),
            t("team:m/platform#member", "viewer", "folder:m/ops"),
            t("folder:m/ops", "parent_folder", "folder:m/runbooks"),
            t("folder:m/runbooks", "parent_folder", "document:m/pager"),
            t("tenant:m", "parent_tenant", "document:m/pager"),
            t("user:m/excluded", "restricted_exclude", "document:m/pager"),
        ]
    )
    allowed = {
        u for u in users if await fga.check_many(f"user:m/{u}", "viewer", ["document:m/pager"])
    }
    # Nested team and nested folder grant; the deny wins; no grant and no tenant both deny.
    assert allowed == {"sre"}
