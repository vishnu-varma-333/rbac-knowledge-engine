"""Permission changes: record in the outbox, then apply to OpenFGA.

Rules, which together make a crash at any step safe:

- A change is committed (audit and outbox rows) before OpenFGA hears of it. Writes to
  OpenFGA are idempotent, so an unmarked row is simply applied again.
- All work on one object happens under its lock, so its changes apply in seq order.
- A newer change to the same tuple supersedes an unapplied older one, which is then never
  applied. An old grant cannot undo a newer revoke.
- A change that gives access is not applied while an older change that takes access away,
  anywhere in the tenant, is still unapplied. Revocations are never held back.
- A write that timed out, or whose process died, may still reach OpenFGA late, after a
  newer revocation. Each revocation is therefore written a second time after a settle
  period. A write delayed longer than that is found by reconcile().

A document's content and its folder change together. Only the ingest worker gives a
document to a folder, under the index's per-document lock: withdraw (remove other folders),
commit the new version, publish. So served content is only ever visible to the folder of
that version, or to nobody. An upload that fails or is dead-lettered leaves a moved
document unreadable until it is uploaded again.

There is always at least one tenant admin: removing the last one is refused, since only an
admin could appoint another. An admin cannot be removed from the tenant either (admin
implies member, so the removal would change nothing): revoke admin first.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from rbac_authz import AuthzUnavailable, Principal, TupleKey, document_ref
from rbac_authz.client import ListResult
from rbac_domain import DocumentSource, Tier

from rbac_acl.policy import visible_to_whole_tenant
from rbac_acl.store import Change, ObjectSession, OutboxStore, Row
from rbac_acl.tuples import narrows, validate
from rbac_acl.types import (
    AclForbidden,
    AclInvalid,
    AclOp,
    AclRecord,
    TierViolation,
    UploadRecord,
)

log = logging.getLogger("rbac_acl")

MAX_HISTORY = 1000
SYSTEM_ACTOR = "system:ingest"


def _folder_tuple(document: DocumentSource) -> TupleKey:
    return TupleKey(
        user=f"folder:{document.tenant_id}/{document.folder_id}",
        relation="parent_folder",
        object=document_ref(document.tenant_id, document.doc_id),
    )


class AclFga(Protocol):
    """The part of rbac_authz.OpenFGA used here."""

    deadline_s: float

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None: ...

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]: ...

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]: ...

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        """Used only for the sensitivity tier rule."""


class Drift(BaseModel):
    """OpenFGA disagrees with the newest applied change to a tuple."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    seq: int
    tuple_key: TupleKey
    should_exist: bool
    repaired: bool = False


class Report(BaseModel):
    model_config = ConfigDict(frozen=True)

    checked: int
    pending: int
    drift: tuple[Drift, ...]


class AclService:
    """Implements rbac_acl.types.AclManaging."""

    def __init__(
        self,
        store: OutboxStore,
        fga: AclFga,
        *,
        max_failures: int = 5,
        backoff_s: float = 0.5,
        backoff_cap_s: float = 10.0,
        settle_s: float = 10.0,
        wait_s: float = 5.0,
    ) -> None:
        self._store = store
        self._fga = fga
        self._max_failures = max_failures
        self._backoff_s = backoff_s
        self._backoff_cap_s = backoff_cap_s
        self._settle_s = settle_s
        self._wait_s = wait_s

    async def setup(self) -> None:
        await self._store.setup()

    async def require_admin(self, actor: Principal) -> None:
        tenant = f"tenant:{actor.tenant_id}"
        if not await self._fga.check_many(actor.ref, "admin", [tenant]):
            raise AclForbidden("not permitted")
        # A removal that OpenFGA has not taken yet still counts.
        key = TupleKey(user=actor.ref, relation="admin", object=tenant)
        if await self._store.revoke_pending(actor.tenant_id, key):
            raise AclForbidden("not permitted")

    async def history(self, actor: Principal, limit: int = 100) -> Sequence[AclRecord]:
        await self.require_admin(actor)
        return await self._store.history(actor.tenant_id, max(0, min(limit, MAX_HISTORY)))

    async def change(self, actor: Principal, op: AclOp, tuple_key: TupleKey) -> AclRecord:
        validate(actor.tenant_id, tuple_key)
        if (
            op is AclOp.GRANT
            and tuple_key.relation == "parent_folder"
            and tuple_key.object.startswith("document:")
        ):
            # It would show the served version to an audience that version was not filed for.
            raise AclInvalid("a document's folder is set by uploading it")
        # Every REVOKE is applied before returning, as is anything else that takes access away.
        synchronous = op is AclOp.REVOKE or narrows(op, tuple_key.relation)
        # Before the lock too: a stranger must not be able to make admins wait.
        await self.require_admin(actor)
        async with self._locked(actor.tenant_id, tuple_key.object) as session:
            await self.require_admin(actor)
            if op is AclOp.REVOKE:
                await self._keep_an_admin(session, actor.tenant_id, tuple_key)
            (row,) = await session.append(actor.ref, [(op, tuple_key)])
            if not synchronous:
                return row.record
            failed = await self._apply(session, required={row.record.seq})
            row = await session.get(row.record.seq)
        if row.record.processed_at is None and row.record.seq not in failed:
            row = await self._wait_for_turn(actor.tenant_id, row)
        if row.record.processed_at is None:
            raise AuthzUnavailable("the change is queued but not yet applied")
        return row.record

    async def register_document(
        self,
        actor: Principal,
        document: DocumentSource,
        number: Callable[[], Awaitable[int]] | None = None,
    ) -> int | None:
        """An upload is accepted. Tenant admins only. Never gives access.

        Any folder other than the new one is removed, so a move takes effect now and the
        document stays unreadable until the new version is served (see publish). Raises
        AuthzUnavailable if that removal could not be applied yet; it stays queued.

        number (IngestQueue.reserve) is called under the same lock, after the removal, and
        its result returned: so of two uploads, the one whose folder change came last also
        has the newer content.
        """
        tenant = actor.tenant_id
        if document.tenant_id != tenant:
            raise AclForbidden("not permitted")
        ref = document_ref(tenant, document.doc_id)
        await self.require_admin(actor)
        async with self._locked(tenant, ref) as session:
            await self.require_admin(actor)
            stored = await session.revision(document.doc_id)
            if stored is not None and document.revision < stored:
                raise AclInvalid("a newer revision of this document is already being served")
            # Before anything changes: a refused upload leaves the document as it was.
            if await self._too_wide(document):
                raise TierViolation("restricted document in a folder the whole tenant can view")
            await self._place(
                session, ref, actor.ref, keep=_folder_tuple(document), upload=document
            )
            return await number() if number else None

    async def withdraw(self, document: DocumentSource) -> None:
        """For the ingest worker only, under the index's document lock, before this version
        replaces the served one: remove every folder that is not this version's.

        Raises TierViolation, changing nothing, if the version may not go into its folder."""
        ref = document_ref(document.tenant_id, document.doc_id)
        async with self._locked(document.tenant_id, ref) as session:
            if await self._too_wide(document):
                raise TierViolation("restricted document in a folder the whole tenant can view")
            await self._place(
                session,
                ref,
                await self._worker_actor(session, document),
                keep=_folder_tuple(document),
                revision=(document.doc_id, document.revision),
            )

    async def publish(self, document: DocumentSource) -> None:
        """For the ingest worker only, under the same lock, once this version is served:
        give it to its folder. A grant held back by an older revocation stays queued."""
        tenant = document.tenant_id
        ref = document_ref(tenant, document.doc_id)
        parent_tenant = TupleKey(user=f"tenant:{tenant}", relation="parent_tenant", object=ref)
        folder = _folder_tuple(document)
        async with self._locked(tenant, ref) as session:
            actor = await self._worker_actor(session, document)
            # Permissions may have changed since withdraw. The new content is already
            # committed, so it is left without a folder or a direct grant.
            if await self._too_wide(document):
                await self._place(session, ref, actor, relations=("parent_folder", "direct_viewer"))
                raise TierViolation("restricted document in a folder the whole tenant can view")
            await self._place(session, ref, actor, keep=folder, add=(parent_tenant, folder))

    async def retract(self, tenant_id: str, doc_id: str) -> None:
        """For the deletion of a document: remove its folder and direct grants."""
        ref = document_ref(tenant_id, doc_id)
        async with self._locked(tenant_id, ref) as session:
            await self._place(
                session, ref, SYSTEM_ACTOR, relations=("parent_folder", "direct_viewer")
            )

    async def uploads(self, actor: Principal, limit: int = 100) -> Sequence[UploadRecord]:
        """This tenant's accepted uploads, newest first. Tenant admins only."""
        await self.require_admin(actor)
        return await self._store.uploads(actor.tenant_id, max(0, min(limit, MAX_HISTORY)))

    async def upload(self, actor: Principal, doc_id: str) -> UploadRecord | None:
        """The newest accepted upload of this document in the tenant. Tenant admins only."""
        await self.require_admin(actor)
        return await self._store.latest_upload(actor.tenant_id, doc_id)

    async def _too_wide(self, document: DocumentSource) -> bool:
        """The tier rule, see rbac_acl.policy. TEAM_CONFIDENTIAL is not restricted by it."""
        if document.tier is not Tier.RESTRICTED_SECURITY:
            return False
        wide = await visible_to_whole_tenant(self._fga, document)
        if wide:
            log.warning("tier rule refused %s/%s", document.tenant_id, document.doc_id)
        return wide

    async def _worker_actor(self, session: ObjectSession, document: DocumentSource) -> str:
        found = await session.uploader(document.doc_id, document.content_hash)
        return found or SYSTEM_ACTOR

    async def _place(
        self,
        session: ObjectSession,
        ref: str,
        actor: str,
        *,
        keep: TupleKey | None = None,
        add: Sequence[TupleKey] = (),
        relations: Collection[str] = ("parent_folder",),
        revision: tuple[str, int] | None = None,
        upload: DocumentSource | None = None,
    ) -> None:
        """Remove the document's tuples of these relations except `keep`, then write `add`.

        Raises AuthzUnavailable if a removal is not applied.
        """
        current = set(await self._fga.read(ref))
        queued = {row.record.tuple_key: row.record.op for row in await session.pending()}
        held = current | {key for key, op in queued.items() if op is AclOp.GRANT}
        changes: list[Change] = [
            (AclOp.REVOKE, key)
            for key in sorted(held, key=lambda k: (k.relation, k.user))
            if key.relation in relations and key != keep
        ]
        changes += [(AclOp.GRANT, key) for key in add if key not in current or key in queued]
        rows = await session.append(actor, changes, revision=revision, upload=upload)
        await self._apply(session, required={row.record.seq for row in rows})
        if any(
            row.narrowing and row.record.tuple_key.relation in relations
            for row in await session.pending()
        ):
            raise AuthzUnavailable("the previous permissions are not yet removed; queued")

    async def drain_once(self) -> int:
        """One pass of the worker over everything that is due. Returns how many were applied."""
        applied = 0
        for tenant, obj in await self._store.due():
            async with self._store.locked(tenant, obj, wait=False) as session:
                if session is None:
                    continue
                before = {row.record.seq for row in await session.pending()}
                await self._apply(session, required=set(), worker=True)
                applied += len(before - {row.record.seq for row in await session.pending()})
                await self._confirm(session)
        return applied

    async def reconcile(self, repair: bool = False) -> Report:
        """Compare the outbox's net effect with OpenFGA, for the tuples the outbox has touched.

        repair only ever takes access away; missing access is reported for a person to judge,
        since something else may have removed it on purpose.
        """
        latest = await self._store.latest()
        pending = sum(row.record.processed_at is None for row in latest)
        by_object: dict[tuple[str, str], list[Row]] = {}
        for row in latest:
            if row.record.processed_at is None:
                continue
            by_object.setdefault((row.record.tenant_id, row.record.tuple_key.object), []).append(
                row
            )
        drift: list[Drift] = []
        for (tenant, obj), rows in by_object.items():
            async with self._locked(tenant, obj) as session:
                actual = set(await self._fga.read(obj))
                for row in rows:
                    key = row.record.tuple_key
                    should = row.record.op is AclOp.GRANT
                    # Changed again since it was listed: the newer row is not ours to judge.
                    if (key in actual) == should or not await session.is_latest(row.record.seq):
                        continue
                    fix = repair and row.narrowing
                    if fix:
                        await self._write(row)
                    drift.append(
                        Drift(
                            tenant_id=tenant,
                            seq=row.record.seq,
                            tuple_key=key,
                            should_exist=should,
                            repaired=fix,
                        )
                    )
        return Report(checked=len(latest) - pending, pending=pending, drift=tuple(drift))

    @asynccontextmanager
    async def _locked(self, tenant_id: str, obj: str) -> AsyncIterator[ObjectSession]:
        async with self._store.locked(tenant_id, obj) as session:
            if session is None:
                raise AuthzUnavailable("could not lock the object")
            yield session

    async def _keep_an_admin(self, session: ObjectSession, tenant_id: str, key: TupleKey) -> None:
        tenant = f"tenant:{tenant_id}"
        if key.object != tenant or key.relation not in ("admin", "member"):
            return
        admins = {t.user for t in await self._fga.read(tenant, "admin")}
        queued = [
            r.record for r in await session.pending() if r.record.tuple_key.relation == "admin"
        ]
        leaving = {r.tuple_key.user for r in queued if r.op is AclOp.REVOKE}
        if key.relation == "member":
            joining = {r.tuple_key.user for r in queued if r.op is AclOp.GRANT}
            if key.user in (admins - leaving) | joining:
                raise AclInvalid("an admin stays a member; revoke admin first")
        elif admins - leaving == {key.user}:
            raise AclInvalid("the tenant's last admin cannot be removed")

    async def _write(self, row: Row) -> None:
        key = row.record.tuple_key
        async with asyncio.timeout(self._fga.deadline_s):
            if row.record.op is AclOp.GRANT:
                await self._fga.write(writes=[key])
            else:
                await self._fga.write(deletes=[key])

    async def _apply(
        self, session: ObjectSession, required: Collection[int], *, worker: bool = False
    ) -> set[int]:
        """Apply this object's rows in order. Returns the ones whose write failed.

        Inside a request, revocations are tried whether or not their backoff has passed.
        """
        failed: set[int] = set()
        for row in await session.pending():
            seq = row.record.seq
            wanted = seq in required or row.due or (row.narrowing and not worker)
            if not wanted or (not row.narrowing and await session.blocked(seq)):
                continue
            try:
                await self._write(row)
            except Exception as error:
                delay = min(self._backoff_s * 2.0 ** min(row.attempts, 30), self._backoff_cap_s)
                await session.failed(seq, type(error).__name__, self._max_failures, delay)
                log.warning("apply failed seq=%s %s", seq, type(error).__name__)
                failed.add(seq)
                continue
            done = await session.applied(seq, self._settle_s)
            if done.record.revocation_lag_ms is not None:
                log.info(
                    "applied seq=%s revocation_lag_ms=%.1f", seq, done.record.revocation_lag_ms
                )
        return failed

    async def _wait_for_turn(self, tenant_id: str, row: Row) -> Row:
        """A REVOKE that gives access (of an exclusion) waits for older revocations."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait_s
        while row.record.processed_at is None and loop.time() < deadline:
            await asyncio.sleep(0.05)
            async with self._locked(tenant_id, row.record.tuple_key.object) as session:
                failed = await self._apply(session, required={row.record.seq})
                row = await session.get(row.record.seq)
            if row.record.seq in failed:
                break
        return row

    async def _confirm(self, session: ObjectSession) -> None:
        for row in await session.to_confirm():
            seq = row.record.seq
            if not await session.is_latest(seq):
                await session.confirm_later(seq, None)
                continue
            try:
                await self._write(row)
            except Exception as error:
                log.warning("confirm failed seq=%s %s", seq, type(error).__name__)
                await session.confirm_later(seq, self._backoff_cap_s)
            else:
                await session.confirm_later(seq, None)
