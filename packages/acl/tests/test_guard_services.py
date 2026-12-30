"""A revocation that cannot be written must stop reads, on real Postgres and OpenFGA."""

import contextlib
import uuid
from collections.abc import Sequence

import httpx
import psycopg
import pytest
from psycopg import sql
from rbac_acl import AclOp, AclService, PostgresOutbox, RevocationGuard
from rbac_authz import AuthzUnavailable, OpenFGA, Principal, TupleKey
from rbac_index import DEFAULT_DSN

pytestmark = pytest.mark.integration


class FailingWrites(OpenFGA):
    broken = True

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None:
        if self.broken:
            raise AuthzUnavailable("write refused")
        await super().write(writes, deletes)


async def test_reads_fail_closed_until_a_failed_revocation_is_applied() -> None:
    prefix = f"guard_{uuid.uuid4().hex[:10]}"
    admin = Principal(tenant_id="acme", user_id="ada")
    reader = Principal(tenant_id="acme", user_id="bo")
    grant = TupleKey(user=reader.ref, relation="direct_viewer", object="document:acme/d1")
    headers = {"Authorization": "Bearer local-dev-key"}
    async with httpx.AsyncClient(base_url="http://127.0.0.1:18080", headers=headers) as http:
        plain = await OpenFGA.create(http, "guard-test")
        await plain.write(
            [
                TupleKey(user=admin.ref, relation="admin", object="tenant:acme"),
                TupleKey(user=reader.ref, relation="member", object="tenant:acme"),
                TupleKey(user="tenant:acme", relation="parent_tenant", object="document:acme/d1"),
                grant,
            ]
        )
        outbox = PostgresOutbox(DEFAULT_DSN, prefix)
        flaky = FailingWrites(http, plain.store_id, plain.model_id)
        service = AclService(outbox, flaky)
        reads = RevocationGuard(outbox, http, plain.store_id, plain.model_id)
        try:
            await service.setup()
            assert await reads.viewable_documents(reader, ["d1"]) == {"d1"}
            with pytest.raises(AuthzUnavailable):
                await service.change(admin, AclOp.REVOKE, grant)
            # OpenFGA still says yes, so the guard must say nothing.
            assert await plain.viewable_documents(reader, ["d1"]) == {"d1"}
            with pytest.raises(AuthzUnavailable):
                await reads.viewable_documents(reader, ["d1"])

            flaky.broken = False
            await service.change(admin, AclOp.REVOKE, grant)
            assert await reads.viewable_documents(reader, ["d1"]) == set()
        finally:
            await outbox.close()
            await http.delete(f"/stores/{plain.store_id}")
            with contextlib.suppress(Exception):
                async with await psycopg.AsyncConnection.connect(
                    DEFAULT_DSN, autocommit=True
                ) as conn:
                    rows = await conn.execute(
                        "SELECT tablename FROM pg_tables WHERE tablename LIKE %s", (f"{prefix}%",)
                    )
                    for (table,) in await rows.fetchall():
                        await conn.execute(
                            sql.SQL("DROP TABLE {} CASCADE").format(sql.Identifier(table))
                        )
