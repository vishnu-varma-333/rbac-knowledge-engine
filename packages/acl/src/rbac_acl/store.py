"""The outbox and audit log in Postgres, and the lock that orders changes to one object."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from typing import Any, LiteralString, Protocol

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from rbac_authz import AuthzUnavailable, TupleKey
from rbac_domain import DocumentSource

from rbac_acl.tuples import narrows
from rbac_acl.types import AclOp, AclRecord, AclStatus, UploadRecord

Change = tuple[AclOp, TupleKey]
TABLES = {
    "outbox": "outbox",
    "audit": "audit",
    "documents": "doc_revisions",
    "uploads": "uploads",
    "migrations": "outbox_migrations",
}


@dataclass(frozen=True)
class Row:
    record: AclRecord
    narrowing: bool
    attempts: int
    due: bool
    """Its backoff has passed."""


class ObjectSession(Protocol):
    """Exclusive use of one object's changes, in this and every other process."""

    async def append(
        self,
        actor: str,
        changes: Sequence[Change],
        revision: tuple[str, int] | None = None,
        upload: DocumentSource | None = None,
    ) -> list[Row]:
        """Commit audit and outbox rows (and a document revision or upload record) together.

        Unapplied rows for the same tuples are marked superseded in the same commit, so
        they can never be applied afterwards.
        """

    async def pending(self) -> list[Row]:
        """This object's unapplied rows, oldest first."""

    async def get(self, seq: int) -> Row: ...

    async def blocked(self, seq: int) -> bool:
        """Whether an older narrowing change anywhere in the tenant is still unapplied."""

    async def applied(self, seq: int, confirm_after_s: float) -> Row:
        """Mark applied. A narrowing row records its lag and asks to be confirmed."""

    async def failed(self, seq: int, error: str, max_failures: int, delay_s: float) -> None: ...

    async def to_confirm(self) -> list[Row]:
        """This object's applied rows whose second write is due."""

    async def confirm_later(self, seq: int, delay_s: float | None) -> None:
        """None: nothing left to confirm."""

    async def is_latest(self, seq: int) -> bool:
        """Whether no newer row exists for the same tuple."""

    async def revision(self, doc_id: str) -> int | None: ...

    async def uploader(self, doc_id: str, content_hash: str) -> str | None:
        """Who last uploaded this content of the document."""


class OutboxStore(Protocol):
    async def setup(self) -> None: ...

    def locked(
        self, tenant_id: str, object_ref: str, *, wait: bool = True
    ) -> AbstractAsyncContextManager[ObjectSession | None]:
        """None only when wait is False and somebody else holds the object."""

    async def revoke_pending(self, tenant_id: str, key: TupleKey) -> bool: ...

    async def history(self, tenant_id: str, limit: int) -> list[AclRecord]: ...

    async def due(self) -> list[tuple[str, str]]:
        """(tenant, object) with work for the worker, revocations first."""

    async def latest(self) -> list[Row]:
        """The newest row of every tuple ever changed."""

    async def uploads(self, tenant_id: str, limit: int) -> list[UploadRecord]:
        """Newest first."""

    async def latest_upload(self, tenant_id: str, doc_id: str) -> UploadRecord | None: ...


_SELECT: LiteralString = (
    "SELECT o.*, a.actor, o.next_attempt_at <= clock_timestamp() AS due"
    " FROM {outbox} AS o JOIN {audit} AS a USING (event_id) "
)


def _row(data: dict[str, Any]) -> Row:
    processed: datetime | None = data["processed_at"]
    record = AclRecord(
        seq=data["seq"],
        event_id=str(data["event_id"]),
        tenant_id=data["tenant_id"],
        actor=data["actor"],
        op=AclOp(data["tuple_op"]),
        tuple_key=TupleKey(
            user=data["user_ref"], relation=data["relation"], object=data["object_ref"]
        ),
        status=AclStatus(data["status"]),
        created_at=data["created_at"],
        processed_at=processed,
        revocation_lag_ms=data["revocation_lag_ms"],
        superseded_by=data["superseded_by"],
    )
    return Row(record, data["narrowing"], data["attempts"], data["due"])


class PostgresOutbox:
    """One connection per operation; a dead process releases its advisory locks."""

    def __init__(
        self, dsn: str, prefix: str = "acl", lock_timeout_s: int = 30, max_changes: int = 20
    ) -> None:
        self._dsn = dsn
        # Each change holds a connection while it waits and writes; a burst must queue
        # here rather than exhaust the server.
        self._slots = asyncio.Semaphore(max_changes)
        self._prefix = prefix
        self._lock_timeout_s = lock_timeout_s
        # Not "_documents"/"_migrations": the index uses those, and may share the prefix.
        self._names = {key: sql.Identifier(f"{prefix}_{table}") for key, table in TABLES.items()}
        # For stuck_revocation() only, which runs on every read. Opened on first use.
        self._reads = AsyncConnectionPool(
            dsn, min_size=1, max_size=8, timeout=5, open=False, kwargs={"autocommit": True}
        )

    def _sql(self, query: LiteralString) -> sql.Composed:
        return sql.SQL(query).format(**self._names)

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)

    async def _query(self, query: LiteralString, params: tuple[object, ...] = ()) -> list[Any]:
        async with (
            await self._connect() as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(self._sql(query), params)
            return await cursor.fetchall()

    async def setup(self) -> None:
        """Create the database if missing and apply migrations not yet applied."""
        await self._create_database()
        folder = resources.files("rbac_acl").joinpath("migrations")
        files = sorted(
            (f for f in folder.iterdir() if f.name.endswith(".sql")), key=lambda f: f.name
        )
        async with await self._connect() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{self._prefix}|acl-migrate",),
            )
            await conn.execute(
                self._sql("CREATE TABLE IF NOT EXISTS {migrations} (name text PRIMARY KEY)")
            )
            cursor = await conn.execute(self._sql("SELECT name FROM {migrations}"))
            applied = {row[0] for row in await cursor.fetchall()}
            for file in files:
                if file.name not in applied:
                    script: Any = file.read_text(encoding="utf-8")
                    await conn.execute(self._sql(script))
                    await conn.execute(
                        self._sql("INSERT INTO {migrations} VALUES (%s)"), (file.name,)
                    )

    async def _create_database(self) -> None:
        name = str(conninfo_to_dict(self._dsn)["dbname"])
        maintenance = make_conninfo(self._dsn, dbname="postgres")
        async with await psycopg.AsyncConnection.connect(maintenance, autocommit=True) as conn:
            cursor = await conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if await cursor.fetchone():
                return
            # Another process may create it first.
            with suppress(psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation):
                await conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))

    @asynccontextmanager
    async def locked(
        self, tenant_id: str, object_ref: str, *, wait: bool = True
    ) -> AsyncIterator["_Session | None"]:
        key = f"{self._prefix}|acl|{tenant_id}|{object_ref}"
        async with self._slots, await self._connect() as conn:
            if wait:
                await conn.execute(
                    "SELECT set_config('lock_timeout', %s, false)", (f"{self._lock_timeout_s}s",)
                )
                try:
                    await conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
                except psycopg.errors.LockNotAvailable as error:
                    raise AuthzUnavailable("timed out waiting to change this object") from error
            else:
                cursor = await conn.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (key,)
                )
                got = await cursor.fetchone()
                if got is None or not got[0]:
                    yield None
                    return
            # Closing the connection releases the lock.
            yield _Session(conn, self._sql, tenant_id, object_ref)

    async def revoke_pending(self, tenant_id: str, key: TupleKey) -> bool:
        return bool(
            await self._query(
                "SELECT 1 FROM {outbox} WHERE tenant_id = %s AND object_ref = %s"
                " AND relation = %s AND user_ref = %s AND tuple_op = 'REVOKE'"
                " AND processed_at IS NULL LIMIT 1",
                (tenant_id, key.object, key.relation, key.user),
            )
        )

    async def stuck_revocation(self, tenant_id: str, grace_s: float = 5.0) -> bool:
        """A change taking access away that failed, or is older than a healthy apply takes."""
        await self._reads.open()
        async with self._reads.connection() as conn:
            cursor = await conn.execute(
                self._sql(
                    "SELECT 1 FROM {outbox} WHERE tenant_id = %s AND narrowing"
                    " AND processed_at IS NULL AND (attempts > 0 OR created_at <"
                    " clock_timestamp() - make_interval(secs => %s)) LIMIT 1"
                ),
                (tenant_id, grace_s),
            )
            return await cursor.fetchone() is not None

    async def close(self) -> None:
        await self._reads.close()

    async def history(self, tenant_id: str, limit: int) -> list[AclRecord]:
        rows = await self._query(
            _SELECT + "WHERE o.tenant_id = %s ORDER BY o.seq DESC LIMIT %s", (tenant_id, limit)
        )
        return [_row(r).record for r in rows]

    async def uploads(self, tenant_id: str, limit: int) -> list[UploadRecord]:
        rows = await self._query(
            "SELECT tenant_id, actor, doc_id, content_hash, revision, folder_id, created_at"
            " FROM {uploads} WHERE tenant_id = %s ORDER BY id DESC LIMIT %s",
            (tenant_id, limit),
        )
        return [UploadRecord.model_validate(r) for r in rows]

    async def latest_upload(self, tenant_id: str, doc_id: str) -> UploadRecord | None:
        rows = await self._query(
            "SELECT tenant_id, actor, doc_id, content_hash, revision, folder_id, created_at"
            " FROM {uploads} WHERE tenant_id = %s AND doc_id = %s ORDER BY id DESC LIMIT 1",
            (tenant_id, doc_id),
        )
        return UploadRecord.model_validate(rows[0]) if rows else None

    async def due(self) -> list[tuple[str, str]]:
        rows = await self._query(
            "SELECT tenant_id, object_ref FROM {outbox}"
            " WHERE (processed_at IS NULL AND next_attempt_at <= clock_timestamp())"
            " OR confirm_at <= clock_timestamp()"
            " GROUP BY tenant_id, object_ref"
            " ORDER BY bool_or(narrowing AND processed_at IS NULL) DESC, min(seq)"
        )
        return [(r["tenant_id"], r["object_ref"]) for r in rows]

    async def latest(self) -> list[Row]:
        rows = await self._query(
            "SELECT DISTINCT ON (o.tenant_id, o.object_ref, o.relation, o.user_ref)"
            " o.*, a.actor, true AS due FROM {outbox} AS o JOIN {audit} AS a USING (event_id)"
            " ORDER BY o.tenant_id, o.object_ref, o.relation, o.user_ref, o.seq DESC"
        )
        return [_row(r) for r in rows]


class _Session:
    def __init__(self, conn: psycopg.AsyncConnection, compose: Any, tenant: str, obj: str) -> None:
        self._conn = conn
        self._sql = compose
        self._key = (tenant, obj)

    async def _execute(self, query: LiteralString, params: tuple[object, ...]) -> list[Any]:
        async with self._conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(self._sql(query), params)
            return await cursor.fetchall() if cursor.description else []

    async def append(
        self,
        actor: str,
        changes: Sequence[Change],
        revision: tuple[str, int] | None = None,
        upload: DocumentSource | None = None,
    ) -> list[Row]:
        tenant, obj = self._key
        seqs: list[int] = []
        async with self._conn.transaction():
            for op, key in changes:
                if key.object != obj:
                    raise ValueError("the change is for an object that is not locked")
                event = uuid.uuid4()
                values = (tenant, op.value, key.user, key.relation, key.object)
                await self._execute(
                    "INSERT INTO {audit} (event_id, tenant_id, actor, tuple_op, user_ref,"
                    " relation, object_ref) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (event, tenant, actor, *values[1:]),
                )
                inserted = await self._execute(
                    "INSERT INTO {outbox} (event_id, tenant_id, tuple_op, user_ref, relation,"
                    " object_ref, narrowing) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING seq",
                    (event, *values, narrows(op, key.relation)),
                )
                seq: int = inserted[0]["seq"]
                await self._execute(
                    "UPDATE {outbox} SET status = 'SYNCED', processed_at = clock_timestamp(),"
                    " superseded_by = %s WHERE tenant_id = %s AND object_ref = %s"
                    " AND relation = %s AND user_ref = %s AND seq < %s AND processed_at IS NULL",
                    (seq, tenant, obj, key.relation, key.user, seq),
                )
                seqs.append(seq)
            if upload:
                await self._execute(
                    "INSERT INTO {uploads} (tenant_id, doc_id, actor, content_hash, revision,"
                    " folder_id) VALUES (%s, %s, %s, %s, %s, %s)",
                    (
                        tenant,
                        upload.doc_id,
                        actor,
                        upload.content_hash,
                        upload.revision,
                        upload.folder_id,
                    ),
                )
            if revision:
                await self._execute(
                    "INSERT INTO {documents} AS d VALUES (%s, %s, %s)"
                    " ON CONFLICT (tenant_id, doc_id) DO UPDATE"
                    " SET revision = greatest(d.revision, excluded.revision)",
                    (tenant, *revision),
                )
        return [await self.get(seq) for seq in seqs]

    async def _select(self, where: LiteralString, params: tuple[object, ...]) -> list[Row]:
        return [_row(r) for r in await self._execute(_SELECT + where, params)]

    async def pending(self) -> list[Row]:
        return await self._select(
            "WHERE o.tenant_id = %s AND o.object_ref = %s AND o.processed_at IS NULL"
            " ORDER BY o.seq",
            self._key,
        )

    async def get(self, seq: int) -> Row:
        return (await self._select("WHERE o.seq = %s AND o.tenant_id = %s", (seq, self._key[0])))[0]

    async def blocked(self, seq: int) -> bool:
        return bool(
            await self._execute(
                "SELECT 1 FROM {outbox} WHERE tenant_id = %s AND seq < %s AND narrowing"
                " AND processed_at IS NULL LIMIT 1",
                (self._key[0], seq),
            )
        )

    async def applied(self, seq: int, confirm_after_s: float) -> Row:
        await self._execute(
            "UPDATE {outbox} SET status = 'SYNCED', last_error = NULL,"
            " attempts = attempts + 1, processed_at = clock_timestamp(),"
            " revocation_lag_ms = CASE WHEN narrowing THEN"
            " extract(epoch FROM clock_timestamp() - created_at) * 1000 END,"
            " confirm_at = CASE WHEN narrowing THEN"
            " clock_timestamp() + make_interval(secs => %s) END WHERE seq = %s",
            (confirm_after_s, seq),
        )
        return await self.get(seq)

    async def failed(self, seq: int, error: str, max_failures: int, delay_s: float) -> None:
        await self._execute(
            "UPDATE {outbox} SET attempts = attempts + 1, last_error = %s,"
            " status = CASE WHEN attempts + 1 >= %s THEN 'SYNC_FAILED' ELSE 'PENDING_SYNC' END,"
            " next_attempt_at = clock_timestamp() + make_interval(secs => %s) WHERE seq = %s",
            (error, max_failures, delay_s, seq),
        )

    async def to_confirm(self) -> list[Row]:
        return await self._select(
            "WHERE o.tenant_id = %s AND o.object_ref = %s AND o.confirm_at <= clock_timestamp()"
            " ORDER BY o.seq",
            self._key,
        )

    async def confirm_later(self, seq: int, delay_s: float | None) -> None:
        await self._execute(
            "UPDATE {outbox} SET confirm_at = clock_timestamp() + make_interval(secs => %s)"
            " WHERE seq = %s",
            (delay_s, seq),
        )

    async def is_latest(self, seq: int) -> bool:
        return not await self._execute(
            "SELECT 1 FROM {outbox} AS a JOIN {outbox} AS b ON b.tenant_id = a.tenant_id"
            " AND b.object_ref = a.object_ref AND b.relation = a.relation"
            " AND b.user_ref = a.user_ref AND b.seq > a.seq WHERE a.seq = %s LIMIT 1",
            (seq,),
        )

    async def revision(self, doc_id: str) -> int | None:
        rows = await self._execute(
            "SELECT revision FROM {documents} WHERE tenant_id = %s AND doc_id = %s",
            (self._key[0], doc_id),
        )
        return rows[0]["revision"] if rows else None

    async def uploader(self, doc_id: str, content_hash: str) -> str | None:
        rows = await self._execute(
            "SELECT actor FROM {uploads} WHERE tenant_id = %s AND doc_id = %s"
            " AND content_hash = %s ORDER BY id DESC LIMIT 1",
            (self._key[0], doc_id, content_hash),
        )
        return rows[0]["actor"] if rows else None
