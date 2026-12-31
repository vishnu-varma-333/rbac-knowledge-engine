"""The denied-access log: who asked for what and was refused, for the tenant's admins.

What counts as a denial: OpenFGA answered "no" for a document id, either because the caller
asked for that document (GET /documents, MCP fetch_section) or because it was a candidate that
retrieval dropped. OpenFGA says the same about a document that does not exist, so `existed`
records separately whether the tenant had a served document with that id when the entry was
written. Not recorded: ids that are not valid ids (nothing typed by a caller beyond an id
pattern is stored), requests refused because permissions could not be decided, documents a
narrowed search (strategy A or C) never looked at, and successors checked for supersession.

Recording is after the decision and cannot change it. record() only puts on a bounded queue;
a background task writes. When the queue is full or the database fails, entries are lost and
that is logged: this is a diagnostic record, not a guaranteed audit trail.

Entries are aggregated per (tenant, caller, kind, surface, document), with a count and first
and last time, kept for a limited time and capped per caller and per tenant. When a cap is
reached, ids that did not exist go first, then the oldest.
"""

import asyncio
import logging
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from typing import LiteralString, Protocol

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict
from rbac_authz import Principal
from rbac_authz.refs import check_id
from rbac_retrieval import Servable

from rbac_api import logs

MAX_IDS_PER_EVENT = 200
BATCH = 100
_surface: ContextVar[str] = ContextVar("rbac_surface", default="unknown")


class DenialKind(StrEnum):
    DOCUMENT_REQUEST = "document_request"
    """The caller asked for this document by id."""
    RETRIEVAL_DROP = "retrieval_drop"
    """It matched a search and was removed before reranking, the model or the response."""


@contextmanager
def surface(name: str) -> Iterator[None]:
    """Names the endpoint or tool that denials inside this block are recorded under."""
    token = _surface.set(name)
    try:
        yield
    finally:
        _surface.reset(token)


class Denial(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    actor: str
    doc_id: str
    kind: DenialKind
    surface: str
    existed: bool
    """Whether the tenant had a served document with this id when last recorded."""
    count: int
    first_at: datetime
    last_at: datetime


class DenialReading(Protocol):
    async def recent(self, tenant_id: str, limit: int) -> list[Denial]:
        """This tenant's entries, latest first. The caller checks that the reader is an admin."""


class _Event(BaseModel):
    tenant_id: str
    actor: str
    kind: DenialKind
    surface: str
    doc_ids: tuple[str, ...]
    at: datetime


def _valid(doc_id: str) -> bool:
    try:
        check_id(doc_id)
    except ValueError:
        return False
    return True


class DenialLog:
    def __init__(
        self,
        dsn: str,
        prefix: str,
        registry: Servable,
        *,
        retention_days: int = 30,
        max_per_actor: int = 500,
        max_per_tenant: int = 10_000,
        queue_size: int = 1000,
    ) -> None:
        self._dsn = dsn
        self._prefix = prefix
        self._table = sql.Identifier(f"{prefix}_denials")
        self._registry = registry
        self._retention_days = retention_days
        self._max_per_actor = max_per_actor
        self._max_per_tenant = max_per_tenant
        self._queue: asyncio.Queue[_Event] = asyncio.Queue(queue_size)
        self._writer: asyncio.Task[None] | None = None
        self.lost = 0
        """Events this process could not keep."""

    def _sql(self, query: LiteralString) -> sql.Composed:
        return sql.SQL(query).format(t=self._table)

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._dsn, autocommit=True, connect_timeout=5)

    async def setup(self) -> None:
        """After the registry's setup, which creates the database."""
        async with await self._connect() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{self._prefix}|denials-migrate",),
            )
            await conn.execute(
                self._sql(
                    "CREATE TABLE IF NOT EXISTS {t} ("
                    " tenant_id text NOT NULL, actor text NOT NULL, kind text NOT NULL,"
                    " surface text NOT NULL, doc_id text NOT NULL, existed boolean NOT NULL,"
                    " count bigint NOT NULL, first_at timestamptz NOT NULL,"
                    " last_at timestamptz NOT NULL,"
                    " PRIMARY KEY (tenant_id, actor, kind, surface, doc_id))"
                )
            )

    def record(self, principal: Principal, doc_ids: Collection[str], kind: DenialKind) -> None:
        """Never blocks and never raises."""
        try:
            ids = tuple(d for d in sorted(doc_ids) if _valid(d))[:MAX_IDS_PER_EVENT]
            if not ids:
                return
            if self._writer is None or self._writer.done():
                self._writer = asyncio.get_running_loop().create_task(self._write_forever())
            self._queue.put_nowait(
                _Event(
                    tenant_id=principal.tenant_id,
                    actor=principal.ref,
                    kind=kind,
                    surface=_surface.get(),
                    doc_ids=ids,
                    at=datetime.now(UTC),
                )
            )
        except Exception as error:
            self._lose(1, error)

    def _lose(self, events: int, error: Exception) -> None:
        self.lost += events
        logs.event("denials_lost", logging.ERROR, error_type=type(error).__name__, total=self.lost)

    async def _write_forever(self) -> None:
        while True:
            events = [await self._queue.get()]
            while len(events) < BATCH and not self._queue.empty():
                events.append(self._queue.get_nowait())
            try:
                async with asyncio.timeout(10):
                    await self._write(events)
            except Exception as error:
                self._lose(len(events), error)
            finally:
                for _ in events:
                    self._queue.task_done()

    async def _write(self, events: list[_Event]) -> None:
        wanted: dict[str, set[str]] = {}
        for event in events:
            wanted.setdefault(event.tenant_id, set()).update(event.doc_ids)
        existing = {
            tenant: set(await self._registry.servable(tenant, ids))
            for tenant, ids in wanted.items()
        }
        rows = [
            (
                e.tenant_id,
                e.actor,
                e.kind.value,
                e.surface,
                doc_id,
                doc_id in existing[e.tenant_id],
                e.at,
                e.at,
            )
            for e in events
            for doc_id in e.doc_ids
        ]
        async with await self._connect() as conn, conn.transaction():
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    self._sql(
                        "INSERT INTO {t} AS d (tenant_id, actor, kind, surface, doc_id,"
                        " existed, count, first_at, last_at)"
                        " VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s)"
                        " ON CONFLICT (tenant_id, actor, kind, surface, doc_id) DO UPDATE SET"
                        " count = d.count + 1, existed = excluded.existed,"
                        " last_at = greatest(d.last_at, excluded.last_at)"
                    ),
                    # One order in every process, so that two writers cannot deadlock.
                    sorted(rows),
                )
            for tenant, actor, kind in sorted({(r[0], r[1], r[2]) for r in rows}):
                await self._prune(conn, tenant, actor, kind)

    async def _prune(
        self, conn: psycopg.AsyncConnection, tenant: str, actor: str, kind: str
    ) -> None:
        await conn.execute(
            self._sql(
                "DELETE FROM {t} WHERE tenant_id = %s"
                " AND last_at < now() - make_interval(days => %s)"
            ),
            (tenant, self._retention_days),
        )
        # Per caller and kind, so that routine drops cannot push out direct requests.
        await conn.execute(
            self._sql(
                "DELETE FROM {t} WHERE ctid IN (SELECT ctid FROM {t} WHERE tenant_id = %s"
                " AND actor = %s AND kind = %s ORDER BY existed DESC, last_at DESC OFFSET %s)"
            ),
            (tenant, actor, kind, self._max_per_actor),
        )
        await conn.execute(
            self._sql(
                "DELETE FROM {t} WHERE ctid IN (SELECT ctid FROM {t} WHERE tenant_id = %s"
                " ORDER BY existed DESC, last_at DESC OFFSET %s)"
            ),
            (tenant, self._max_per_tenant),
        )

    async def flush(self, timeout_s: float = 2.0) -> None:
        """Wait, briefly, for what this process has queued to be written."""
        if self._writer is None or self._writer.done():
            return
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                await self._queue.join()

    async def recent(self, tenant_id: str, limit: int) -> list[Denial]:
        await self.flush()
        async with (
            await self._connect() as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(
                self._sql(
                    "SELECT actor, doc_id, kind, surface, existed, count, first_at, last_at"
                    " FROM {t} WHERE tenant_id = %s"
                    " AND last_at >= now() - make_interval(days => %s)"
                    " ORDER BY last_at DESC, actor, doc_id LIMIT %s"
                ),
                (tenant_id, self._retention_days, limit),
            )
            return [Denial.model_validate(row) for row in await cursor.fetchall()]

    async def close(self) -> None:
        await self.flush()
        if self._writer is not None:
            self._writer.cancel()
            with suppress(asyncio.CancelledError):
                await self._writer
