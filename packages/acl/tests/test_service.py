import asyncio
import random
from typing import Any

import pytest
from rbac_acl import AclForbidden, AclInvalid, AclManaging, AclOp, AclService, AclStatus
from rbac_acl.tuples import assignable, narrows, validate
from rbac_authz import AuthzUnavailable, Principal, TupleKey
from rbac_domain import DocumentSource, Tier

GRANT, REVOKE = AclOp.GRANT, AclOp.REVOKE
MEMBER = TupleKey(user="user:alpha/maya", relation="member", object="team:alpha/sec")
EXCLUDE = TupleKey(
    user="user:alpha/maya", relation="restricted_exclude", object="document:alpha/d1"
)
VIEW = TupleKey(user="team:alpha/sec#member", relation="viewer", object="folder:alpha/secrets")
DIRECT = TupleKey(user="user:alpha/maya", relation="direct_viewer", object="document:alpha/d1")


def test_the_service_satisfies_the_contract(world: Any) -> None:
    service: AclService = world.make()
    contract: AclManaging = service  # checked by mypy
    assert contract


async def test_a_grant_is_queued_and_the_worker_applies_it(world: Any) -> None:
    record = await world.service.change(world.admin, GRANT, MEMBER)
    assert record.status is AclStatus.PENDING_SYNC
    assert not await world.has(MEMBER)
    assert await world.service.drain_once() == 1
    assert await world.has(MEMBER)
    (done,) = await world.service.history(world.admin)
    assert (done.status, done.revocation_lag_ms) == (AclStatus.SYNCED, None)
    assert done.actor == world.admin.ref and done.processed_at is not None


async def test_a_revoke_is_applied_before_it_returns(world: Any) -> None:
    await world.seed(MEMBER)
    record = await world.service.change(world.admin, REVOKE, MEMBER)
    assert record.status is AclStatus.SYNCED
    assert record.revocation_lag_ms is not None and record.revocation_lag_ms >= 0
    assert not await world.has(MEMBER)
    again = await world.service.change(world.admin, REVOKE, MEMBER)  # idempotent
    assert again.status is AclStatus.SYNCED


async def test_exclusions_are_synchronous_both_ways(world: Any) -> None:
    added = await world.service.change(world.admin, GRANT, EXCLUDE)
    assert added.status is AclStatus.SYNCED and added.revocation_lag_ms is not None
    assert await world.has(EXCLUDE)
    removed = await world.service.change(world.admin, REVOKE, EXCLUDE)
    assert removed.status is AclStatus.SYNCED and removed.revocation_lag_ms is None
    assert not await world.has(EXCLUDE)


async def test_a_later_revoke_supersedes_a_pending_grant(world: Any) -> None:
    grant = await world.service.change(world.admin, GRANT, MEMBER)
    revoke = await world.service.change(world.admin, REVOKE, MEMBER)
    await world.service.drain_once()
    assert not await world.has(MEMBER)
    assert [entry for entry in world.fga.log if entry[0] == "write"] == []
    records = {r.seq: r for r in await world.service.history(world.admin)}
    assert records[grant.seq].superseded_by == revoke.seq
    assert records[revoke.seq].superseded_by is None


async def test_a_failed_revoke_stays_queued_and_is_retried_past_sync_failed(world: Any) -> None:
    await world.seed(MEMBER)
    service = world.make(max_failures=3)
    world.fga.writes_fail = True
    with pytest.raises(AuthzUnavailable):
        await service.change(world.admin, REVOKE, MEMBER)
    (record,) = await service.history(world.admin)
    assert record.status is AclStatus.PENDING_SYNC and record.processed_at is None
    for _ in range(4):
        assert await service.drain_once() == 0
    (record,) = await service.history(world.admin)
    assert record.status is AclStatus.SYNC_FAILED
    world.fga.writes_fail = False
    assert await service.drain_once() == 1
    (record,) = await service.history(world.admin)
    assert record.status is AclStatus.SYNCED and record.revocation_lag_ms is not None
    assert not await world.has(MEMBER)


async def test_backoff_delays_the_worker_but_not_a_new_request(world: Any) -> None:
    await world.seed(MEMBER, DIRECT)
    service = world.make(backoff_s=60.0, backoff_cap_s=60.0)
    world.fga.writes_fail = True
    with pytest.raises(AuthzUnavailable):
        await service.change(world.admin, REVOKE, MEMBER)
    world.fga.writes_fail = False
    assert await service.drain_once() == 0, "still backing off"
    other = MEMBER.model_copy(update={"user": "user:alpha/sam"})
    await service.change(world.admin, REVOKE, other)  # same object: retries the older one too
    assert not await world.has(MEMBER)


async def test_nothing_is_recorded_when_the_admin_check_cannot_be_made(world: Any) -> None:
    world.fga.down = True
    with pytest.raises(AuthzUnavailable):
        await world.service.change(world.admin, REVOKE, MEMBER)
    world.fga.down = False
    assert await world.service.history(world.admin) == []


async def test_access_is_not_given_while_an_older_revocation_is_stuck(world: Any) -> None:
    await world.seed(MEMBER, EXCLUDE)
    world.fga.writes_fail = True
    with pytest.raises(AuthzUnavailable):
        await world.service.change(world.admin, REVOKE, MEMBER)
    grant = await world.service.change(world.admin, GRANT, VIEW)
    # The stuck revocation is left backing off, so only the order rule can hold these back.
    store_only = world.make(wait_s=0.2)
    world.fga.writes_fail = False
    real_write = world.fga.inner.write

    async def refuse_the_member_delete(writes: Any = (), deletes: Any = ()) -> None:
        if MEMBER in deletes:
            raise AuthzUnavailable("still failing")
        await real_write(writes, deletes)

    world.fga.inner.write = refuse_the_member_delete
    with pytest.raises(AuthzUnavailable):
        await store_only.change(world.admin, REVOKE, EXCLUDE)  # gives access: must wait
    await world.service.drain_once()
    assert not await world.has(VIEW) and await world.has(EXCLUDE)
    # A revocation is never held back.
    await world.service.change(world.admin, GRANT, EXCLUDE.model_copy(update={"user": VIEW.user}))
    world.fga.inner.write = real_write
    await world.service.drain_once()
    await world.service.drain_once()
    assert await world.has(VIEW) and not await world.has(MEMBER) and not await world.has(EXCLUDE)
    records = {r.seq: r for r in await world.service.history(world.admin)}
    assert records[grant.seq].status is AclStatus.SYNCED


@pytest.mark.parametrize("moment", ["before", "after"])
async def test_a_crash_around_the_write_is_recovered(world: Any, moment: str) -> None:
    await world.seed(MEMBER)
    world.fga.crash = moment
    with pytest.raises(world.crash):
        await world.service.change(world.admin, REVOKE, MEMBER)
    (record,) = await world.service.history(world.admin)
    assert record.processed_at is None
    assert await world.make(shared=False).drain_once() == 1, "another process finishes it"
    assert not await world.has(MEMBER)


async def test_a_late_stale_write_is_undone_by_the_confirm_pass(world: Any) -> None:
    await world.service.change(world.admin, REVOKE, MEMBER)
    await world.seed(MEMBER)  # a grant that timed out long ago finally reaches OpenFGA
    await world.service.drain_once()
    assert not await world.has(MEMBER)
    await world.seed(MEMBER)
    await world.service.drain_once()
    assert await world.has(MEMBER), "confirmed once, not forever: reconcile covers this"
    report = await world.service.reconcile()
    assert [(d.tuple_key, d.should_exist, d.repaired) for d in report.drift] == [
        (MEMBER, False, False)
    ]
    assert (await world.service.reconcile(repair=True)).drift[0].repaired
    assert not await world.has(MEMBER)
    assert (await world.service.reconcile()).drift == ()


async def test_a_confirm_never_overrides_a_newer_change(world: Any) -> None:
    await world.service.change(world.admin, REVOKE, MEMBER)
    await world.service.change(world.admin, GRANT, MEMBER)
    await world.service.drain_once()
    await world.service.drain_once()
    assert await world.has(MEMBER)


async def test_reconcile_reports_but_does_not_restore_missing_access(world: Any) -> None:
    await world.service.change(world.admin, GRANT, MEMBER)
    assert (await world.service.reconcile()).pending == 1
    await world.service.drain_once()
    await world.fga.inner.write(deletes=[MEMBER])
    report = await world.service.reconcile(repair=True)
    assert [(d.should_exist, d.repaired) for d in report.drift] == [(True, False)]
    assert not await world.has(MEMBER)


async def test_the_worker_skips_an_object_somebody_is_changing(world: Any) -> None:
    await world.service.change(world.admin, GRANT, MEMBER)
    async with world.store.locked("alpha", MEMBER.object):
        assert await world.make(shared=False).drain_once() == 0
    assert await world.service.drain_once() == 1


async def test_concurrent_changes_end_in_the_last_recorded_state(world: Any) -> None:
    """Four "processes" change three tuples while two workers drain, with slow writes."""
    keys = [MEMBER.model_copy(update={"user": f"user:alpha/u{n}"}) for n in range(3)]
    services = [world.make(shared=False) for _ in range(4)]
    world.fga.jitter_s = 0.02
    rng = random.Random(7)
    stop = asyncio.Event()

    async def drain() -> None:
        while not stop.is_set():
            await services[0].drain_once()
            await asyncio.sleep(0.005)

    async def change(n: int, op: AclOp, key: TupleKey) -> None:
        record = await services[n % 4].change(world.admin, op, key)
        if op is REVOKE:
            assert record.processed_at is not None

    workers = [asyncio.create_task(drain()) for _ in range(2)]
    await asyncio.gather(
        *(change(n, rng.choice((GRANT, REVOKE)), rng.choice(keys)) for n in range(60))
    )
    stop.set()
    await asyncio.gather(*workers)
    world.fga.jitter_s = 0.0
    while await services[0].drain_once():
        pass
    history = await services[0].history(world.admin, 1000)
    assert len(history) == 60 and all(r.processed_at is not None for r in history)
    for key in keys:
        last = max((r for r in history if r.tuple_key == key), key=lambda r: r.seq)
        assert await world.has(key) == (last.op is GRANT), key.user
    assert (await services[0].reconcile()).drift == ()
    lags = sorted(r.revocation_lag_ms for r in history if r.revocation_lag_ms is not None)
    print(
        f"\n{world.prefix}: {len(lags)} revocations under contention, lag ms p50 "
        f"{lags[len(lags) // 2]:.1f} max {lags[-1]:.1f}"
    )


async def test_revocation_lag_uncontended(world: Any) -> None:
    lags = []
    for n in range(100):
        key = MEMBER.model_copy(update={"user": f"user:alpha/u{n}"})
        await world.seed(key)
        record = await world.service.change(world.admin, REVOKE, key)
        lags.append(record.revocation_lag_ms)
    lags.sort()
    print(
        f"\n{world.prefix}: 100 sequential revocations, lag ms p50 {lags[50]:.1f} "
        f"p95 {lags[95]:.1f} max {lags[-1]:.1f}"
    )


async def test_only_admins_of_the_tenant_may_act(world: Any) -> None:
    await world.service.change(world.admin, GRANT, MEMBER)
    for outsider in (
        Principal(tenant_id="alpha", user_id="maya"),
        Principal(tenant_id="beta", user_id="ada"),
    ):
        with pytest.raises(AclForbidden):
            await world.service.history(outsider)
        with pytest.raises(AclForbidden):
            await world.service.require_admin(outsider)
    with pytest.raises(AclForbidden):
        await world.service.change(Principal(tenant_id="alpha", user_id="maya"), GRANT, MEMBER)
    with pytest.raises(AclInvalid):  # beta cannot name alpha's objects
        await world.service.change(Principal(tenant_id="beta", user_id="ada"), GRANT, MEMBER)
    assert len(await world.service.history(world.admin)) == 1


ALPHA_ADMIN = "tenant:alpha"


async def test_the_last_admin_cannot_be_removed(world: Any) -> None:
    own = TupleKey(user=world.admin.ref, relation="admin", object=ALPHA_ADMIN)
    with pytest.raises(AclInvalid, match="last admin"):
        await world.service.change(world.admin, REVOKE, own)
    with pytest.raises(AclInvalid, match="admin first"):
        await world.service.change(
            world.admin, REVOKE, own.model_copy(update={"relation": "member"})
        )
    assert await world.service.history(world.admin) == []


async def test_two_admins_cannot_remove_each_other_at_once(world: Any) -> None:
    bob = Principal(tenant_id="alpha", user_id="bob")
    ada_key = TupleKey(user=world.admin.ref, relation="admin", object=ALPHA_ADMIN)
    bob_key = ada_key.model_copy(update={"user": bob.ref})
    await world.seed(bob_key)
    results = await asyncio.gather(
        world.make(shared=False).change(world.admin, REVOKE, bob_key),
        world.make(shared=False).change(bob, REVOKE, ada_key),
        return_exceptions=True,
    )
    assert sum(isinstance(r, AclForbidden | AclInvalid) for r in results) == 1
    assert await world.has(ada_key) != await world.has(bob_key)


async def test_a_queued_admin_removal_already_counts(world: Any) -> None:
    bob = Principal(tenant_id="alpha", user_id="bob")
    bob_key = TupleKey(user=bob.ref, relation="admin", object=ALPHA_ADMIN)
    await world.seed(bob_key)
    world.fga.writes_fail = True
    with pytest.raises(AuthzUnavailable):
        await world.service.change(world.admin, REVOKE, bob_key)
    with pytest.raises(AclForbidden):
        await world.service.require_admin(bob)


def _doc(folder: str = "a.b", revision: int = 1, tenant: str = "alpha") -> DocumentSource:
    return DocumentSource(
        tenant_id=tenant,
        doc_id="d1",
        title="t",
        folder_id=folder,
        tier=Tier.PUBLIC_INTERNAL,
        content="c",
        revision=revision,
    )


def _folder(folder: str) -> TupleKey:
    return TupleKey(
        user=f"folder:alpha/{folder}", relation="parent_folder", object="document:alpha/d1"
    )


PARENT = TupleKey(user=ALPHA_ADMIN, relation="parent_tenant", object="document:alpha/d1")


async def upload(service: Any, actor: Principal, document: DocumentSource) -> None:
    """Accept and index, as the API and then the worker do."""
    await service.register_document(actor, document)
    await service.withdraw(document)
    await service.publish(document)


async def test_uploads_are_numbered_in_the_order_their_folders_changed(world: Any) -> None:
    """The number is taken under the object's lock, so the two orders cannot differ."""
    taken: list[str] = []
    locked = asyncio.Event()

    def number(folder: str, delay_s: float) -> Any:
        async def take() -> int:
            locked.set()
            await asyncio.sleep(delay_s)
            taken.append(folder)
            return len(taken)

        return take

    first = asyncio.create_task(
        world.service.register_document(world.admin, _doc("broad"), number("broad", 0.3))
    )
    await asyncio.wait_for(locked.wait(), 10)
    second = await world.service.register_document(world.admin, _doc("narrow"), number("narrow", 0))
    assert (await first, second) == (1, 2) and taken == ["broad", "narrow"]


async def test_a_refused_upload_is_not_numbered(world: Any) -> None:
    async def never() -> int:
        raise AssertionError("numbered")

    with pytest.raises(AclForbidden):
        await world.service.register_document(
            Principal(tenant_id="alpha", user_id="maya"), _doc(), never
        )


async def test_accepting_an_upload_never_gives_access(world: Any) -> None:
    await world.service.register_document(world.admin, _doc())
    assert not await world.has(PARENT) and not await world.has(_folder("a.b"))
    await world.service.withdraw(_doc())
    assert not await world.has(_folder("a.b"))
    await world.service.publish(_doc())
    assert await world.has(PARENT) and await world.has(_folder("a.b"))


async def test_a_move_removes_the_old_folder_at_once_and_adds_nothing(world: Any) -> None:
    await upload(world.service, world.admin, _doc())
    recorded = len(await world.service.history(world.admin))
    await upload(world.service, world.admin, _doc())
    assert len(await world.service.history(world.admin)) == recorded
    await world.service.register_document(world.admin, _doc("z", 2))
    assert not await world.has(_folder("z")) and not await world.has(_folder("a.b"))


async def test_every_accepted_upload_is_audited(world: Any) -> None:
    changed = _doc(revision=2).model_copy(update={"content": "replaced"})
    for document in (_doc(), _doc(), changed):
        await world.service.register_document(world.admin, document)
    records = await world.service.uploads(world.admin)
    assert [r.content_hash for r in records] == [
        changed.content_hash,
        _doc().content_hash,
        _doc().content_hash,
    ]
    assert {(r.actor, r.doc_id) for r in records} == {(world.admin.ref, "d1")}
    await world.service.withdraw(_doc("z", 3))
    await world.service.publish(changed)
    assert (await world.service.history(world.admin))[0].actor == world.admin.ref
    with pytest.raises(AclForbidden):
        await world.service.uploads(Principal(tenant_id="alpha", user_id="maya"))


async def test_a_removal_that_fails_refuses_the_upload_and_stays_queued(world: Any) -> None:
    await upload(world.service, world.admin, _doc())
    world.fga.writes_fail = True
    with pytest.raises(AuthzUnavailable):
        await world.service.register_document(world.admin, _doc("z", 2))
    world.fga.writes_fail = False
    await world.service.drain_once()
    assert not await world.has(_folder("z")) and not await world.has(_folder("a.b"))


@pytest.mark.parametrize("moment", ["before", "after"])
async def test_a_crash_while_removing_is_finished_by_the_worker(world: Any, moment: str) -> None:
    await upload(world.service, world.admin, _doc())
    world.fga.crash = moment
    with pytest.raises(world.crash):
        await world.service.register_document(world.admin, _doc("z", 2))
    await world.service.drain_once()
    assert not await world.has(_folder("z")) and not await world.has(_folder("a.b"))


async def test_a_withdrawal_cancels_a_grant_still_queued(world: Any) -> None:
    """A publish whose write failed must not be applied after the next version."""
    service = world.make(backoff_s=60.0, backoff_cap_s=60.0)
    await service.register_document(world.admin, _doc())
    world.fga.writes_fail = True
    await service.publish(_doc())
    world.fga.writes_fail = False
    await service.withdraw(_doc("z", 2))
    await world.service.drain_once()
    assert not await world.has(_folder("a.b"))


async def test_deleting_retracts_the_folder_and_direct_grants(world: Any) -> None:
    await upload(world.service, world.admin, _doc())
    await world.seed(DIRECT)
    await world.service.retract("alpha", "d1")
    assert not await world.has(_folder("a.b")) and not await world.has(DIRECT)


@pytest.mark.parametrize("old", [1, 0])
async def test_a_revision_older_than_the_indexed_one_is_refused(world: Any, old: int) -> None:
    await upload(world.service, world.admin, _doc("z", 2))
    with pytest.raises(AclInvalid):
        await world.service.register_document(world.admin, _doc("a.b", old))
    assert await world.has(_folder("z")) and not await world.has(_folder("a.b"))


async def test_a_revision_only_accepted_does_not_block_a_lower_one(world: Any) -> None:
    """Only what the indexer has worked on counts, so the two records agree."""
    await world.service.register_document(world.admin, _doc(revision=5))
    await world.service.register_document(world.admin, _doc(revision=4))


async def test_register_is_for_admins_of_the_same_tenant(world: Any) -> None:
    with pytest.raises(AclForbidden):
        await world.service.register_document(world.admin, _doc(tenant="beta"))
    with pytest.raises(AclForbidden):
        await world.service.register_document(Principal(tenant_id="alpha", user_id="maya"), _doc())
    assert await world.service.uploads(world.admin) == []


async def test_a_folder_cannot_be_granted_around_the_upload(world: Any) -> None:
    with pytest.raises(AclInvalid):
        await world.service.change(world.admin, GRANT, _folder("z"))
    await world.service.change(world.admin, REVOKE, _folder("z"))  # removing is always fine


async def test_a_stranger_never_takes_the_object_lock(world: Any) -> None:
    taken: list[str] = []
    real = world.store.locked

    def spy(tenant: str, obj: str, **kwargs: Any) -> Any:
        taken.append(obj)
        return real(tenant, obj, **kwargs)

    world.store.locked = spy
    stranger = Principal(tenant_id="alpha", user_id="maya")
    with pytest.raises(AclForbidden):
        await world.service.change(stranger, REVOKE, MEMBER)
    with pytest.raises(AclForbidden):
        await world.service.register_document(stranger, _doc())
    assert taken == []
    world.store.locked = real


def _key(user: str, relation: str, obj: str) -> TupleKey:
    return TupleKey(user=user, relation=relation, object=obj)


@pytest.mark.parametrize(
    "key",
    [
        _key("user:beta/u", "member", "team:alpha/t"),
        _key("user:alpha/u", "member", "team:beta/t"),
        _key("user:alpha/u", "member", "tenant:beta"),
        _key("team:beta/t#member", "viewer", "folder:alpha/f"),
        _key("tenant:beta", "parent_tenant", "document:alpha/d"),
        _key("folder:beta/f", "parent_folder", "document:alpha/d"),
        _key("user:alpha/u", "viewer", "document:alpha/d"),  # computed, not writable
        _key("team:alpha/t#member", "admin", "tenant:alpha"),
        _key("team:alpha/t", "member", "team:alpha/u"),
        _key("user:*", "viewer", "folder:alpha/f"),
        _key("user:alpha/*", "viewer", "folder:alpha/f"),
        _key("user:alpha/u#member", "member", "team:alpha/t"),
        _key("user:alpha/a/b", "member", "team:alpha/t"),
        _key("user:alpha/u", "owner", "team:alpha/t"),
        _key("user:alpha/u", "member", "group:alpha/t"),
        _key("user:alpha/u", "member", "alpha/t"),
        _key("folder:alpha/f", "parent_folder", "folder:alpha/f"),
    ],
)
def test_invalid_tuples(key: TupleKey) -> None:
    with pytest.raises(AclInvalid):
        validate("alpha", key)


def test_what_may_be_written_is_exactly_the_model() -> None:
    assert set(assignable()) == {
        ("tenant", "admin"),
        ("tenant", "member"),
        ("team", "member"),
        ("team", "parent_tenant"),
        ("folder", "parent_folder"),
        ("folder", "parent_tenant"),
        ("folder", "viewer"),
        ("document", "direct_viewer"),
        ("document", "parent_folder"),
        ("document", "parent_tenant"),
        ("document", "restricted_exclude"),
    }
    for (kind, relation), users in assignable().items():
        obj = "tenant:alpha" if kind == "tenant" else f"{kind}:alpha/x"
        for user_type, userset in users:
            user = "tenant:alpha" if user_type == "tenant" else f"{user_type}:alpha/y"
            validate("alpha", _key(user + (f"#{userset}" if userset else ""), relation, obj))


def test_which_changes_take_access_away() -> None:
    assert narrows(REVOKE, "member") and narrows(GRANT, "restricted_exclude")
    assert not narrows(GRANT, "member") and not narrows(REVOKE, "restricted_exclude")
