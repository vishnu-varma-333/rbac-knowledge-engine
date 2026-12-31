"""Every scenario runs twice: in memory (unit) and on real Postgres + OpenFGA (integration)."""

import asyncio
import random
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql
from rbac_acl import AclService, PostgresOutbox
from rbac_acl.memory import MemoryFga, MemoryOutbox
from rbac_acl.store import TABLES
from rbac_authz import AuthzUnavailable, OpenFGA, Principal, TupleKey
from rbac_authz.client import ListResult

DSN = "postgresql://kb:kb_local@127.0.0.1:15432/kb"
FGA_URL = "http://127.0.0.1:18080"
HEADERS = {"Authorization": "Bearer local-dev-key"}


class Crash(BaseException):
    """A process death: not an Exception, so nothing records it."""


class FaultyFga:
    """Wraps the fake or the real client with outages, crashes, delay and a write log."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.deadline_s = 3.0
        self.down = False
        self.writes_fail = False
        self.crash: str | None = None
        """"before" or "after" the next write."""
        self.jitter_s = 0.0
        self.log: list[tuple[str, str]] = []
        self.rng = random.Random(1)

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None:
        crash, self.crash = self.crash, None
        if crash == "before":
            raise Crash
        if self.down or self.writes_fail:
            raise AuthzUnavailable("down")
        if self.jitter_s:
            await asyncio.sleep(self.rng.random() * self.jitter_s)
        await self.inner.write(writes, deletes)
        self.log += [("delete", f"{t.user} {t.relation} {t.object}") for t in deletes]
        self.log += [("write", f"{t.user} {t.relation} {t.object}") for t in writes]
        if crash == "after":
            raise Crash

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        if self.down:
            raise AuthzUnavailable("down")
        result: set[str] = await self.inner.check_many(user, relation, objects)
        return result

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]:
        if self.down:
            raise AuthzUnavailable("down")
        result: list[TupleKey] = await self.inner.read(obj, relation)
        return result

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        result: ListResult = await self.inner.list_objects(user, relation, object_type)
        return result


ADA = Principal(tenant_id="alpha", user_id="ada")


def tup(user: str, relation: str, obj: str) -> TupleKey:
    return TupleKey(user=user, relation=relation, object=obj)


class World:
    admin = ADA
    crash = Crash

    def __init__(self, fga: FaultyFga, make_store: Any, prefix: str) -> None:
        self.fga = fga
        self._make_store = make_store
        self.prefix = prefix
        self.store = make_store()
        self.service = self.make()

    def make(self, *, shared: bool = True, **options: Any) -> AclService:
        """Another process: its own store object (and so its own connections)."""
        store = self.store if shared else self._make_store()
        defaults: dict[str, Any] = {"backoff_s": 0.0, "backoff_cap_s": 0.0, "settle_s": 0.0}
        return AclService(store, self.fga, **(defaults | options))

    async def has(self, key: TupleKey) -> bool:
        return key in set(await self.fga.inner.read(key.object, key.relation))

    async def seed(self, *keys: TupleKey) -> None:
        await self.fga.inner.write(keys)


@pytest.fixture(params=["memory", pytest.param("services", marks=pytest.mark.integration)])
async def world(request: pytest.FixtureRequest) -> AsyncIterator[World]:
    admin = tup(ADA.ref, "admin", "tenant:alpha")
    if request.param == "memory":
        outbox = MemoryOutbox()
        built = World(FaultyFga(MemoryFga()), lambda: outbox, "memory")
        await built.seed(admin)
        yield built
        return
    prefix = f"test_{uuid.uuid4().hex[:12]}"
    async with httpx.AsyncClient(base_url=FGA_URL, headers=HEADERS, timeout=5) as http:
        fga = await OpenFGA.create(http, prefix.replace("_", "-"))
        built = World(FaultyFga(fga), lambda: PostgresOutbox(DSN, prefix), prefix)
        try:
            await built.store.setup()
            await built.seed(admin)
            yield built
        finally:
            with suppress(httpx.HTTPError):
                await http.delete(f"/stores/{fga.store_id}")
            async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as conn:
                for name in TABLES.values():
                    await conn.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}").format(
                            sql.Identifier(f"{prefix}_{name}")
                        )
                    )
