"""Document registry in Postgres: what is served, ingestion state and the locks around them."""

from collections.abc import AsyncIterator, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from importlib import resources
from typing import LiteralString, Protocol

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool
from rbac_domain import IngestState


@dataclass(frozen=True)
class DocumentRow:
    tenant_id: str
    doc_id: str
    state: IngestState | None
    deleted: bool
    served_key: str | None
    meta_hash: str | None
    revision: int
    chunk_count: int
    supersedes_doc_id: str | None
    pending_status: list[str]
    error: str | None
    created_at: datetime
    updated_at: datetime
    indexed_at: datetime | None
    superseded: bool = False


@dataclass(frozen=True)
class Served:
    """What a reader may use of one document."""

    index_key: str
    superseded: bool
    """Decided here, not by the point payload, which can lag behind a commit."""


class DocumentSession(Protocol):
    """Exclusive access to one document's row; holds its lock until closed."""

    async def get(self) -> DocumentRow | None: ...

    def tenant_lock(self) -> AbstractAsyncContextManager[None]:
        """Serialises index writes and supersede bookkeeping within the tenant.

        Every method below that reads or writes other documents needs it.
        """

    async def is_superseded(self, doc_id: str) -> bool:
        """Whether a live document supersedes it, directly or through superseded ones."""

    async def chain(self, roots: Iterable[str]) -> set[str]:
        """The roots and everything they supersede, directly or indirectly."""

    async def begin(self, revision: int) -> None:
        """Commit, before the index is touched, that the write is unfinished.

        What is served does not change.
        """

    async def commit(
        self,
        *,
        served_key: str,
        meta_hash: str,
        chunk_count: int,
        revision: int,
        supersedes: str | None,
        affected: Iterable[str],
    ) -> None:
        """The switch-over: atomically serve this key and record the new supersede edge."""

    async def tombstone(self, revision: int, affected: Iterable[str]) -> None:
        """Atomically stop serving the document and remember that it was deleted."""

    async def refresh(self, doc_ids: Iterable[str]) -> dict[str, bool]:
        """Bring the superseded flag and INDEXED/SUPERSEDED states up to date.

        Returns whether each is superseded.
        """

    async def synced(self) -> None:
        """The payloads of everything in pending_status now match the registry."""

    async def restore(self, revision: int) -> None: ...

    async def fail(self, error: str, revision: int) -> None:
        """Record a failed write. What is served does not change."""


class Registry(Protocol):
    async def setup(self) -> None: ...

    async def reset_index(self) -> None:
        """Forget what is indexed, because the index it described is gone."""

    async def get(self, tenant_id: str, doc_id: str) -> DocumentRow | None: ...

    async def keys(self) -> list[tuple[str, str]]:
        """(tenant_id, doc_id) of every row, tombstones included."""

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        """{doc_id: Served} for the documents of this tenant that may be served.

        Contract for every reader of the index: a point is only part of the knowledge base
        if its payload index_key equals the index_key returned here for its doc_id. Drop
        all others, including every point of a doc_id that is absent from the result, and
        treat a document as superseded when this says so, whatever its payload says. Call
        it after fetching candidates. The index also holds points that are not yet or no
        longer current, and their text must never be reranked, quoted or returned.
        """

    def document(
        self, tenant_id: str, doc_id: str
    ) -> AbstractAsyncContextManager[DocumentSession]: ...


class PostgresRegistry:
    """One connection per open document; a dead process releases its advisory locks."""

    def __init__(self, dsn: str, prefix: str) -> None:
        self._dsn = dsn
        self._prefix = prefix
        self._table = sql.Identifier(f"{prefix}_documents")
        self._migrations = sql.Identifier(f"{prefix}_migrations")
        # For servable() only, which runs on every search. Opened on first use.
        self._reads = AsyncConnectionPool(
            dsn, min_size=1, max_size=8, timeout=5, open=False, kwargs={"autocommit": True}
        )

    async def close(self) -> None:
        await self._reads.close()

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)

    async def setup(self) -> None:
        """Create the database if missing and apply migrations not yet applied."""
        await self._create_database()
        folder = resources.files("rbac_index").joinpath("migrations")
        files = sorted(
            (f for f in folder.iterdir() if f.name.endswith(".sql")), key=lambda f: f.name
        )
        async with await self._connect() as conn, conn.transaction():
            await _lock(conn, f"{self._prefix}|migrate", xact=True)
            await conn.execute(
                sql.SQL("CREATE TABLE IF NOT EXISTS {} (name text PRIMARY KEY)").format(
                    self._migrations
                )
            )
            cursor = await conn.execute(sql.SQL("SELECT name FROM {}").format(self._migrations))
            applied = {row[0] for row in await cursor.fetchall()}
            for file in files:
                if file.name in applied:
                    continue
                script = file.read_text(encoding="utf-8")
                await conn.execute(sql.SQL(script).format(table=self._table))
                await conn.execute(
                    sql.SQL("INSERT INTO {} VALUES (%s)").format(self._migrations), (file.name,)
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

    async def reset_index(self) -> None:
        async with await self._connect() as conn:
            await conn.execute(
                sql.SQL(
                    "UPDATE {} SET served_key = NULL, meta_hash = NULL, updated_at = now(),"
                    " state = CASE WHEN state IN ('INDEXED', 'SUPERSEDED')"
                    " THEN 'PENDING_INGEST' ELSE state END"
                ).format(self._table)
            )

    async def get(self, tenant_id: str, doc_id: str) -> DocumentRow | None:
        async with await self._connect() as conn:
            return await _get(conn, self._table, tenant_id, doc_id)

    async def keys(self) -> list[tuple[str, str]]:
        async with await self._connect() as conn:
            cursor = await conn.execute(
                sql.SQL("SELECT tenant_id, doc_id FROM {} ORDER BY 1, 2").format(self._table)
            )
            return [(row[0], row[1]) for row in await cursor.fetchall()]

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        await self._reads.open()
        async with self._reads.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(
                    "SELECT doc_id, served_key, superseded FROM {} WHERE tenant_id = %s"
                    " AND doc_id = ANY(%s) AND served_key IS NOT NULL"
                ).format(self._table),
                (tenant_id, list(doc_ids)),
            )
            return {row[0]: Served(row[1], row[2]) for row in await cursor.fetchall()}

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        """{doc_id: the servable documents that supersede it, directly or indirectly}.

        Newest first (furthest along the chain). The walk passes through documents that are
        deleted or not servable. Says nothing about who may see any of them: whether a
        document is superseded for a caller is the reader's decision, after a permission
        check on these.
        """
        # UNION discards repeats, so this ends even on a graph with a cycle.
        rows = await self._related(
            "WITH RECURSIVE above(origin, doc_id) AS ("
            " SELECT supersedes_doc_id, doc_id FROM {t}"
            " WHERE tenant_id = %(tenant)s AND supersedes_doc_id = ANY(%(ids)s)"
            " UNION SELECT a.origin, d.doc_id FROM {t} AS d"
            " JOIN above AS a ON d.supersedes_doc_id = a.doc_id WHERE d.tenant_id = %(tenant)s)"
            " SELECT a.origin, a.doc_id, d.supersedes_doc_id, d.served_key IS NOT NULL"
            " FROM above AS a JOIN {t} AS d"
            " ON d.tenant_id = %(tenant)s AND d.doc_id = a.doc_id",
            tenant_id,
            doc_ids,
        )
        found: dict[str, tuple[str, ...]] = {}
        for origin, members in rows.items():
            newer: dict[str, list[str]] = {}
            for doc_id, (older, _) in members.items():
                newer.setdefault(older, []).append(doc_id)
            distance = {origin: 0}
            frontier = [origin]
            while frontier:
                following = []
                for current in frontier:
                    for doc_id in newer.get(current, ()):
                        if doc_id not in distance:
                            distance[doc_id] = distance[current] + 1
                            following.append(doc_id)
                frontier = following
            live = [d for d, (_, served) in members.items() if served and d != origin]
            if live:
                found[origin] = tuple(sorted(live, key=lambda d: (-distance.get(d, 0), d)))
        return found

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        """{doc_id: the servable documents it supersedes, directly or indirectly}, nearest
        first. The same caveats as successors()."""
        rows = await self._related(
            "WITH RECURSIVE below(origin, doc_id) AS ("
            " SELECT doc_id, supersedes_doc_id FROM {t} WHERE tenant_id = %(tenant)s"
            " AND doc_id = ANY(%(ids)s) AND supersedes_doc_id IS NOT NULL"
            " UNION SELECT b.origin, d.supersedes_doc_id FROM below AS b JOIN {t} AS d"
            " ON d.doc_id = b.doc_id WHERE d.tenant_id = %(tenant)s"
            " AND d.supersedes_doc_id IS NOT NULL)"
            " SELECT b.origin, b.doc_id, d.supersedes_doc_id, d.served_key IS NOT NULL"
            " FROM below AS b JOIN {t} AS d"
            " ON d.tenant_id = %(tenant)s AND d.doc_id = b.doc_id",
            tenant_id,
            doc_ids,
        )
        # What each origin itself supersedes: where its chain starts.
        direct = await self._supersedes(tenant_id, list(rows))
        found: dict[str, tuple[str, ...]] = {}
        for origin, members in rows.items():
            chain: list[str] = []
            seen = {origin}
            current = direct.get(origin)
            while current is not None and current in members and current not in seen:
                seen.add(current)
                older, served = members[current]
                if served:
                    chain.append(current)
                current = older
            if chain:
                found[origin] = tuple(chain)
        return found

    async def _related(
        self, query: LiteralString, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, dict[str, tuple[str, bool]]]:
        """{origin: {doc_id: (what it supersedes, whether it is servable)}}."""
        ids = list(doc_ids)
        if not ids:
            return {}
        await self._reads.open()
        async with self._reads.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(query).format(t=self._table), {"tenant": tenant_id, "ids": ids}
            )
            found: dict[str, dict[str, tuple[str, bool]]] = {}
            for origin, doc_id, older, served in await cursor.fetchall():
                found.setdefault(origin, {})[doc_id] = (older, served)
            return found

    async def _supersedes(self, tenant_id: str, doc_ids: list[str]) -> dict[str, str]:
        if not doc_ids:
            return {}
        await self._reads.open()
        async with self._reads.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(
                    "SELECT doc_id, supersedes_doc_id FROM {} WHERE tenant_id = %s"
                    " AND doc_id = ANY(%s) AND supersedes_doc_id IS NOT NULL"
                ).format(self._table),
                (tenant_id, doc_ids),
            )
            return {row[0]: row[1] for row in await cursor.fetchall()}

    @asynccontextmanager
    async def document(self, tenant_id: str, doc_id: str) -> AsyncIterator["_PostgresSession"]:
        async with await self._connect() as conn:
            # Ids cannot contain "|". Lock order is document, then tenant.
            await _lock(conn, f"{self._prefix}|doc|{tenant_id}|{doc_id}")
            yield _PostgresSession(conn, self._table, self._prefix, tenant_id, doc_id)


async def _lock(conn: psycopg.AsyncConnection, key: str, *, xact: bool = False) -> None:
    function = "pg_advisory_xact_lock" if xact else "pg_advisory_lock"
    await conn.execute(
        sql.SQL("SELECT {}(hashtextextended(%s, 0))").format(sql.Identifier(function)), (key,)
    )


async def _get(
    conn: psycopg.AsyncConnection, table: sql.Identifier, tenant_id: str, doc_id: str
) -> DocumentRow | None:
    async with conn.cursor(row_factory=class_row(DocumentRow)) as cursor:
        await cursor.execute(
            sql.SQL("SELECT * FROM {} WHERE tenant_id = %s AND doc_id = %s").format(table),
            (tenant_id, doc_id),
        )
        row = await cursor.fetchone()
    if row is None or row.state is None:
        return row
    return replace(row, state=IngestState(row.state))


class _PostgresSession:
    def __init__(
        self,
        conn: psycopg.AsyncConnection,
        table: sql.Identifier,
        prefix: str,
        tenant_id: str,
        doc_id: str,
    ) -> None:
        self._conn = conn
        self._table = table
        self._prefix = prefix
        self._key = (tenant_id, doc_id)

    async def _execute(
        self, query: LiteralString, params: tuple[object, ...]
    ) -> psycopg.AsyncCursor:
        return await self._conn.execute(sql.SQL(query).format(t=self._table), params)

    async def get(self) -> DocumentRow | None:
        return await _get(self._conn, self._table, *self._key)

    @asynccontextmanager
    async def tenant_lock(self) -> AsyncIterator[None]:
        key = f"{self._prefix}|tenant|{self._key[0]}"
        await _lock(self._conn, key)
        try:
            yield
        finally:
            if not self._conn.broken:
                await self._conn.execute(
                    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,)
                )

    async def is_superseded(self, doc_id: str) -> bool:
        # UNION discards repeats, so this ends even on a graph with a cycle.
        tenant_id = self._key[0]
        cursor = await self._execute(
            "WITH RECURSIVE above(doc_id, deleted) AS ("
            " SELECT doc_id, deleted FROM {t} WHERE tenant_id = %s AND supersedes_doc_id = %s"
            " UNION SELECT d.doc_id, d.deleted FROM {t} AS d"
            " JOIN above AS a ON d.supersedes_doc_id = a.doc_id WHERE d.tenant_id = %s)"
            " SELECT 1 FROM above WHERE NOT deleted LIMIT 1",
            (tenant_id, doc_id, tenant_id),
        )
        return await cursor.fetchone() is not None

    async def chain(self, roots: Iterable[str]) -> set[str]:
        cursor = await self._execute(
            "WITH RECURSIVE below(doc_id) AS ("
            " SELECT unnest(%s::text[])"
            " UNION SELECT d.supersedes_doc_id FROM {t} AS d"
            " JOIN below AS b ON d.doc_id = b.doc_id"
            " WHERE d.tenant_id = %s AND d.supersedes_doc_id IS NOT NULL)"
            " SELECT doc_id FROM below",
            (list(roots), self._key[0]),
        )
        return {row[0] for row in await cursor.fetchall()}

    async def begin(self, revision: int) -> None:
        await self._execute(
            "INSERT INTO {t} AS d (tenant_id, doc_id, state, revision)"
            " VALUES (%s, %s, 'PENDING_INGEST', %s)"
            " ON CONFLICT (tenant_id, doc_id) DO UPDATE SET state = 'PENDING_INGEST',"
            " meta_hash = NULL, error = NULL, updated_at = now(),"
            " revision = CASE WHEN d.deleted THEN d.revision"
            " ELSE greatest(d.revision, excluded.revision) END",
            (*self._key, revision),
        )
        await self.refresh([self._key[1]])

    async def commit(
        self,
        *,
        served_key: str,
        meta_hash: str,
        chunk_count: int,
        revision: int,
        supersedes: str | None,
        affected: Iterable[str],
    ) -> None:
        async with self._conn.transaction():
            await self._execute(
                "UPDATE {t} SET state = 'INDEXED', deleted = false, served_key = %s,"
                " meta_hash = %s, chunk_count = %s, revision = greatest(revision, %s),"
                " supersedes_doc_id = %s, error = NULL, updated_at = now(), indexed_at = now()"
                " WHERE tenant_id = %s AND doc_id = %s",
                (served_key, meta_hash, chunk_count, revision, supersedes, *self._key),
            )
            await self._add_pending_status(affected)
            await self.refresh({self._key[1], *await self.chain(affected)})

    async def tombstone(self, revision: int, affected: Iterable[str]) -> None:
        async with self._conn.transaction():
            await self._execute(
                "INSERT INTO {t} AS d (tenant_id, doc_id, deleted, revision)"
                " VALUES (%s, %s, true, %s)"
                " ON CONFLICT (tenant_id, doc_id) DO UPDATE SET deleted = true, state = NULL,"
                " served_key = NULL, meta_hash = NULL, chunk_count = 0, error = NULL,"
                " updated_at = now(), revision = greatest(d.revision, excluded.revision)",
                (*self._key, revision),
            )
            await self._add_pending_status(affected)
            await self.refresh({self._key[1], *await self.chain(affected)})

    async def _add_pending_status(self, doc_ids: Iterable[str]) -> None:
        await self._execute(
            "UPDATE {t} SET pending_status = ARRAY("
            "SELECT DISTINCT unnest(pending_status || %s::text[]))"
            " WHERE tenant_id = %s AND doc_id = %s",
            (list(doc_ids), *self._key),
        )

    async def refresh(self, doc_ids: Iterable[str]) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for doc_id in sorted(set(doc_ids)):
            flags[doc_id] = await self.is_superseded(doc_id)
            state = IngestState.SUPERSEDED if flags[doc_id] else IngestState.INDEXED
            await self._execute(
                "UPDATE {t} SET superseded = %s, updated_at = now() WHERE tenant_id = %s"
                " AND doc_id = %s AND superseded <> %s",
                (flags[doc_id], self._key[0], doc_id, flags[doc_id]),
            )
            # A document that is pending, failed or deleted keeps that state.
            await self._execute(
                "UPDATE {t} SET state = %s, updated_at = now() WHERE tenant_id = %s"
                " AND doc_id = %s AND state IN ('INDEXED', 'SUPERSEDED') AND state <> %s",
                (state, self._key[0], doc_id, state),
            )
        return flags

    async def synced(self) -> None:
        await self._execute(
            "UPDATE {t} SET pending_status = ARRAY[]::text[] WHERE tenant_id = %s AND doc_id = %s",
            self._key,
        )

    async def restore(self, revision: int) -> None:
        await self._execute(
            "UPDATE {t} SET state = 'INDEXED', error = NULL, updated_at = now(),"
            " revision = greatest(revision, %s) WHERE tenant_id = %s AND doc_id = %s",
            (revision, *self._key),
        )
        await self.refresh([self._key[1]])

    async def fail(self, error: str, revision: int) -> None:
        async with self.tenant_lock():
            await self._execute(
                "INSERT INTO {t} AS d (tenant_id, doc_id, state, error, revision)"
                " VALUES (%s, %s, 'INGEST_FAILED', %s, %s)"
                " ON CONFLICT (tenant_id, doc_id) DO UPDATE SET state = 'INGEST_FAILED',"
                " error = excluded.error, updated_at = now(),"
                " revision = CASE WHEN d.deleted THEN d.revision"
                " ELSE greatest(d.revision, excluded.revision) END",
                (*self._key, error, revision),
            )
            await self.refresh([self._key[1]])
