"""In-memory stand-ins for the outbox and OpenFGA, for tests. Never used by a server.

MemoryFga answers only for tuples written directly: it does not evaluate the model.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from rbac_authz import TupleKey
from rbac_authz.client import ListResult
from rbac_domain import DocumentSource

from rbac_acl.store import Change, Row
from rbac_acl.tuples import narrows
from rbac_acl.types import AclOp, AclRecord, AclStatus, UploadRecord


class MemoryFga:
    deadline_s = 3.0

    def __init__(self) -> None:
        self.tuples: set[TupleKey] = set()

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None:
        self.tuples -= set(deletes)
        self.tuples |= set(writes)

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        return {
            o for o in objects if TupleKey(user=user, relation=relation, object=o) in self.tuples
        }

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]:
        return [t for t in self.tuples if t.object == obj and relation in (None, t.relation)]

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        found = tuple(
            t.object
            for t in self.tuples
            if (t.user, t.relation) == (user, relation) and t.object.startswith(f"{object_type}:")
        )
        return ListResult(objects=found, possibly_truncated=False)


@dataclass
class _Stored:
    record: AclRecord
    narrowing: bool
    attempts: int
    next_at: datetime
    confirm_at: datetime | None = None

    def row(self) -> Row:
        return Row(self.record, self.narrowing, self.attempts, self.next_at <= datetime.now(UTC))

    def update(self, **changes: Any) -> None:
        self.record = self.record.model_copy(update=changes)


class MemoryOutbox:
    def __init__(self) -> None:
        self.rows: dict[int, _Stored] = {}
        self.revisions: dict[tuple[str, str], int] = {}
        self.locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.accepted: list[UploadRecord] = []

    async def setup(self) -> None:
        pass

    @asynccontextmanager
    async def locked(
        self, tenant_id: str, object_ref: str, *, wait: bool = True
    ) -> AsyncIterator["MemorySession | None"]:
        lock = self.locks.setdefault((tenant_id, object_ref), asyncio.Lock())
        if not wait and lock.locked():
            yield None
            return
        async with lock:
            yield MemorySession(self, tenant_id, object_ref)

    async def revoke_pending(self, tenant_id: str, key: TupleKey) -> bool:
        return any(
            s.record.tenant_id == tenant_id
            and s.record.tuple_key == key
            and s.record.op is AclOp.REVOKE
            and s.record.processed_at is None
            for s in self.rows.values()
        )

    async def history(self, tenant_id: str, limit: int) -> list[AclRecord]:
        mine = [s.record for s in self.rows.values() if s.record.tenant_id == tenant_id]
        return sorted(mine, key=lambda r: -r.seq)[:limit]

    async def due(self) -> list[tuple[str, str]]:
        now = datetime.now(UTC)
        found = [
            s
            for s in self.rows.values()
            if (s.record.processed_at is None and s.next_at <= now)
            or (s.confirm_at is not None and s.confirm_at <= now)
        ]
        found.sort(
            key=lambda s: (not (s.narrowing and s.record.processed_at is None), s.record.seq)
        )
        return list(dict.fromkeys((s.record.tenant_id, s.record.tuple_key.object) for s in found))

    async def uploads(self, tenant_id: str, limit: int) -> list[UploadRecord]:
        return [r for r in reversed(self.accepted) if r.tenant_id == tenant_id][:limit]

    async def latest_upload(self, tenant_id: str, doc_id: str) -> UploadRecord | None:
        found = (
            r for r in reversed(self.accepted) if (r.tenant_id, r.doc_id) == (tenant_id, doc_id)
        )
        return next(found, None)

    async def latest(self) -> list[Row]:
        newest: dict[tuple[str, TupleKey], _Stored] = {}
        for stored in sorted(self.rows.values(), key=lambda s: s.record.seq):
            newest[(stored.record.tenant_id, stored.record.tuple_key)] = stored
        return [s.row() for s in newest.values()]


class MemorySession:
    def __init__(self, outbox: MemoryOutbox, tenant: str, obj: str) -> None:
        self.outbox, self.tenant, self.obj = outbox, tenant, obj

    def _mine(self) -> list[_Stored]:
        return [
            s
            for s in self.outbox.rows.values()
            if s.record.tenant_id == self.tenant and s.record.tuple_key.object == self.obj
        ]

    async def append(
        self,
        actor: str,
        changes: Sequence[Change],
        revision: tuple[str, int] | None = None,
        upload: DocumentSource | None = None,
    ) -> list[Row]:
        seqs = []
        for op, key in changes:
            if key.object != self.obj:
                raise ValueError("the change is for an object that is not locked")
            seq = len(self.outbox.rows) + 1
            now = datetime.now(UTC)
            for old in self._mine():
                if old.record.tuple_key == key and old.record.processed_at is None:
                    old.update(status=AclStatus.SYNCED, processed_at=now, superseded_by=seq)
            record = AclRecord(
                seq=seq,
                event_id=str(uuid.uuid4()),
                tenant_id=self.tenant,
                actor=actor,
                op=op,
                tuple_key=key,
                status=AclStatus.PENDING_SYNC,
                created_at=now,
            )
            self.outbox.rows[seq] = _Stored(record, narrows(op, key.relation), 0, now)
            seqs.append(seq)
        if upload:
            self.outbox.accepted.append(
                UploadRecord(
                    tenant_id=self.tenant,
                    actor=actor,
                    doc_id=upload.doc_id,
                    content_hash=upload.content_hash,
                    revision=upload.revision,
                    folder_id=upload.folder_id,
                    created_at=datetime.now(UTC),
                )
            )
        if revision:
            doc_id, number = revision
            old_number = self.outbox.revisions.get((self.tenant, doc_id), 0)
            self.outbox.revisions[(self.tenant, doc_id)] = max(old_number, number)
        return [self.outbox.rows[seq].row() for seq in seqs]

    async def pending(self) -> list[Row]:
        mine = sorted(self._mine(), key=lambda s: s.record.seq)
        return [s.row() for s in mine if s.record.processed_at is None]

    async def get(self, seq: int) -> Row:
        return self.outbox.rows[seq].row()

    async def blocked(self, seq: int) -> bool:
        return any(
            s.record.tenant_id == self.tenant
            and s.record.seq < seq
            and s.narrowing
            and s.record.processed_at is None
            for s in self.outbox.rows.values()
        )

    async def applied(self, seq: int, confirm_after_s: float) -> Row:
        stored = self.outbox.rows[seq]
        now = datetime.now(UTC)
        lag = (now - stored.record.created_at).total_seconds() * 1000
        stored.attempts += 1
        stored.update(
            status=AclStatus.SYNCED,
            processed_at=now,
            revocation_lag_ms=lag if stored.narrowing else None,
        )
        if stored.narrowing:
            stored.confirm_at = now + timedelta(seconds=confirm_after_s)
        return stored.row()

    async def failed(self, seq: int, error: str, max_failures: int, delay_s: float) -> None:
        stored = self.outbox.rows[seq]
        stored.attempts += 1
        if stored.attempts >= max_failures:
            stored.update(status=AclStatus.SYNC_FAILED)
        stored.next_at = datetime.now(UTC) + timedelta(seconds=delay_s)

    async def to_confirm(self) -> list[Row]:
        now = datetime.now(UTC)
        return [s.row() for s in self._mine() if s.confirm_at and s.confirm_at <= now]

    async def confirm_later(self, seq: int, delay_s: float | None) -> None:
        self.outbox.rows[seq].confirm_at = (
            None if delay_s is None else datetime.now(UTC) + timedelta(seconds=delay_s)
        )

    async def is_latest(self, seq: int) -> bool:
        key = self.outbox.rows[seq].record.tuple_key
        return not any(s.record.tuple_key == key and s.record.seq > seq for s in self._mine())

    async def revision(self, doc_id: str) -> int | None:
        return self.outbox.revisions.get((self.tenant, doc_id))

    async def uploader(self, doc_id: str, content_hash: str) -> str | None:
        wanted = (self.tenant, doc_id, content_hash)
        for record in reversed(self.outbox.accepted):
            if (record.tenant_id, record.doc_id, record.content_hash) == wanted:
                return record.actor
        return None
