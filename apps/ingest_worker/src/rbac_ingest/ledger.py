"""Which submission of a document wins, for queues that cannot say so themselves.

Redis keeps this beside its stream (see queue.py). SQS has no such store, so it lives in
PostgreSQL: a number from one sequence per submission, and per document the highest
(revision, number).
"""

from importlib import resources
from typing import LiteralString, Protocol

import psycopg
from psycopg import sql


class SubmissionLedger(Protocol):
    async def setup(self) -> None: ...

    async def register(self, tenant_id: str, doc_id: str, revision: int) -> int:
        """Number a new submission; remember it unless a higher revision is already held."""

    async def latest(self, tenant_id: str, doc_id: str) -> tuple[int, int] | None:
        """(number, revision) of the winning submission, if one was registered."""


class PostgresLedger:
    """One connection per call: a submission or a job makes one or two."""

    def __init__(self, dsn: str, prefix: str) -> None:
        """The database must exist; Registry.setup() creates it."""
        self._dsn = dsn
        self._prefix = prefix
        self._table = sql.Identifier(f"{prefix}_submissions")
        self._sequence = sql.Identifier(f"{prefix}_submission_seq")

    def _query(self, query: LiteralString) -> sql.Composed:
        return sql.SQL(query).format(t=self._table, s=self._sequence)

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._dsn, autocommit=True, connect_timeout=5)

    async def setup(self) -> None:
        script = resources.files("rbac_ingest").joinpath("submissions.sql").read_text("utf-8")
        async with await self._connect() as conn, conn.transaction():
            # Every process runs this at start-up; CREATE IF NOT EXISTS alone can collide.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{self._prefix}|submissions",),
            )
            for statement in script.split(";"):
                if statement.strip():
                    await conn.execute(sql.SQL(statement).format(t=self._table, s=self._sequence))

    async def register(self, tenant_id: str, doc_id: str, revision: int) -> int:
        async with await self._connect() as conn:
            cursor = await conn.execute(
                self._query("SELECT nextval(format('%%I', %s::text)::regclass)"),
                (f"{self._prefix}_submission_seq",),
            )
            row = await cursor.fetchone()
            assert row is not None  # noqa: S101 - nextval returns a row
            seq = int(row[0])
            # A concurrent submission may have taken a later number and written first.
            await conn.execute(
                self._query(
                    "INSERT INTO {t} AS l (tenant_id, doc_id, seq, revision)"
                    " VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, doc_id) DO UPDATE"
                    " SET seq = excluded.seq, revision = excluded.revision"
                    " WHERE (excluded.revision, excluded.seq) > (l.revision, l.seq)"
                ),
                (tenant_id, doc_id, seq, revision),
            )
        return seq

    async def latest(self, tenant_id: str, doc_id: str) -> tuple[int, int] | None:
        async with await self._connect() as conn:
            cursor = await conn.execute(
                self._query("SELECT seq, revision FROM {t} WHERE tenant_id = %s AND doc_id = %s"),
                (tenant_id, doc_id),
            )
            row = await cursor.fetchone()
        return None if row is None else (int(row[0]), int(row[1]))
