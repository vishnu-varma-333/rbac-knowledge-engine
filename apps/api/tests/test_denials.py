"""Recording a denial must never block, raise or change anything."""

import time
from collections.abc import Iterable

from rbac_api.denials import DenialKind, DenialLog
from rbac_authz import Principal
from rbac_index import Served

WHO = Principal(tenant_id="alpha", user_id="alice")


class Registry:
    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        return {}

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return {}

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return {}


async def test_an_unreachable_database_and_a_full_queue_only_lose_entries() -> None:
    # Port 9 on loopback: nothing listens.
    log = DenialLog("postgresql://x:y@127.0.0.1:9/none", "t", Registry(), queue_size=2)
    started = time.perf_counter()
    for n in range(5):
        log.record(WHO, [f"doc-{n}"], DenialKind.DOCUMENT_REQUEST)
    assert time.perf_counter() - started < 0.5, "record() must not wait for the database"
    assert log.lost == 3
    await log.flush(timeout_s=10)
    assert log.lost == 5
    await log.close()


async def test_only_valid_ids_are_kept() -> None:
    log = DenialLog("postgresql://x:y@127.0.0.1:9/none", "t", Registry())
    log.record(WHO, ["NOT AN ID", "a question somebody typed?"], DenialKind.DOCUMENT_REQUEST)
    await log.flush()
    assert log.lost == 0
    await log.close()
