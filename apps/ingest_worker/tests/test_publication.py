"""Served content is visible only to the folder of the served version, or to nobody.

Run with the real ACL service, on fakes and (integration) on Postgres, OpenFGA and Qdrant.
The invariant is checked after every permission write and after every step or crash.
"""

import asyncio
import random
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql
from rbac_acl import AclInvalid, AclService, PostgresOutbox
from rbac_acl.memory import MemoryFga, MemoryOutbox
from rbac_acl.store import TABLES
from rbac_authz import OpenFGA, Principal, TupleKey
from rbac_authz.client import ListResult
from rbac_domain import DocumentSource, IngestState, Tier
from rbac_index import DEFAULT_DSN
from rbac_ingest import Rejection

ADA = Principal(tenant_id="alpha", user_id="ada")
DOC = "document:alpha/rfc-1"
FOLDER_OF = {"secret": "security", "clean": "handbook"}
"""Each version used here has one section; its name says where that version belongs."""


class CheckedFga:
    """Runs the invariant after every write, and can die around one."""

    deadline_s = 3.0

    def __init__(self, inner: Any, world: Any) -> None:
        self.inner, self.world = inner, world
        self.check: Any = None

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None:
        self.world.faults.hit("before:fga.write")
        await self.inner.write(writes, deletes)
        if self.check:
            await self.check()
        self.world.faults.hit("after:fga.write")

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        result: set[str] = await self.inner.check_many(user, relation, objects)
        return result

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]:
        result: list[TupleKey] = await self.inner.read(obj, relation)
        return result

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        result: ListResult = await self.inner.list_objects(user, relation, object_type)
        return result


class Pipeline:
    def __init__(self, world: Any, fga: CheckedFga, acl: AclService) -> None:
        self.world, self.fga, self.acl = world, fga, acl
        self.indexer = world.make_indexer("p1")
        self.indexer._publication = acl
        fga.check = self.check

    def version(
        self, name: str, *, folder: str | None = None, revision: int = 0, **changes: Any
    ) -> DocumentSource:
        doc: DocumentSource = self.world.doc("rfc-1", name, revision=revision)
        return doc.model_copy(update={"folder_id": folder or FOLDER_OF[name], **changes})

    async def folders(self) -> set[str]:
        tuples = await self.fga.read(DOC, "parent_folder")
        return {t.user.removeprefix("folder:alpha/") for t in tuples}

    async def check(self, belongs: dict[str, str] = FOLDER_OF) -> None:
        served = await self.world.anchors()
        if served:
            (name,) = served
            assert await self.folders() <= {belongs[name]}, f"{name} is shown to another folder"

    async def submit(self, doc: DocumentSource) -> None:
        await self.acl.register_document(ADA, doc)
        await self.check()

    async def upload(self, doc: DocumentSource) -> Any:
        await self.submit(doc)
        result = await self.indexer.ingest(doc)
        await self.check()
        return result


@pytest.fixture
async def pipeline(world: Any) -> AsyncIterator[Pipeline]:
    admin = TupleKey(user=ADA.ref, relation="admin", object="tenant:alpha")
    options: dict[str, Any] = {"backoff_s": 0.0, "backoff_cap_s": 0.0, "settle_s": 0.0}
    if world.collection == "memory":
        fga = CheckedFga(MemoryFga(), world)
        await fga.inner.write([admin])
        yield Pipeline(world, fga, AclService(MemoryOutbox(), fga, **options))
        return
    prefix = f"{world.collection}_acl"
    headers = {"Authorization": "Bearer local-dev-key"}
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080", headers=headers, timeout=5
    ) as http:
        real = await OpenFGA.create(http, world.collection.replace("_", "-"))
        await real.write([admin])
        fga = CheckedFga(real, world)
        acl = AclService(PostgresOutbox(DEFAULT_DSN, prefix), fga, **options)
        try:
            await acl.setup()
            yield Pipeline(world, fga, acl)
        finally:
            await http.delete(f"/stores/{real.store_id}")
            async with await psycopg.AsyncConnection.connect(DEFAULT_DSN, autocommit=True) as conn:
                for table in TABLES.values():
                    await conn.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}").format(
                            sql.Identifier(f"{prefix}_{table}")
                        )
                    )


@pytest.mark.parametrize(("old", "new"), [("secret", "clean"), ("clean", "secret")])
async def test_a_move_hides_until_the_new_version_is_served(
    pipeline: Pipeline, old: str, new: str
) -> None:
    await pipeline.upload(pipeline.version(old))
    assert await pipeline.folders() == {FOLDER_OF[old]}
    await pipeline.submit(pipeline.version(new))
    assert await pipeline.folders() == set(), "nobody, until the worker has the new version"
    assert await pipeline.world.anchors() == [old]
    await pipeline.indexer.ingest(pipeline.version(new))
    await pipeline.check()
    assert await pipeline.folders() == {FOLDER_OF[new]}
    assert await pipeline.world.anchors() == [new]


async def test_a_new_document_is_nobodys_until_indexed(pipeline: Pipeline) -> None:
    await pipeline.submit(pipeline.version("secret"))
    assert await pipeline.folders() == set()
    await pipeline.indexer.ingest(pipeline.version("secret"))
    assert await pipeline.folders() == {"security"}


async def test_a_rejected_new_version_leaves_a_moved_document_hidden(pipeline: Pipeline) -> None:
    await pipeline.upload(pipeline.version("secret"))
    bad = pipeline.version("clean", supersedes_doc_id="rfc-1")
    result = await pipeline.upload(bad)
    assert result.rejected is Rejection.INVALID
    assert await pipeline.folders() == set()
    assert await pipeline.world.anchors() == ["secret"]


@pytest.mark.parametrize(("folder", "visible"), [("security", True), ("handbook", False)])
async def test_a_failed_job_hides_only_a_moved_document(
    pipeline: Pipeline, folder: str, visible: bool
) -> None:
    await pipeline.upload(pipeline.version("secret"))
    changed = pipeline.version("clean", folder=folder)
    belongs = {"secret": "security", "clean": folder}
    pipeline.world.faults.arm("embed", RuntimeError)
    pipeline.fga.check = None
    await pipeline.acl.register_document(ADA, changed)
    assert (await pipeline.indexer.ingest(changed)).error
    await pipeline.check(belongs)
    assert await pipeline.folders() == ({"security"} if visible else set())
    assert not (await pipeline.indexer.ingest(changed)).error  # the retry
    await pipeline.check(belongs)
    assert await pipeline.folders() == {folder}


WRITES = [
    f"{when}:{what}"
    for what in (
        "fga.write",
        "registry.begin",
        "store.upsert",
        "registry.commit",
        "store.delete_points",
    )
    for when in ("before", "after")
]


@pytest.mark.parametrize("submitted", [True, False], ids=["submitted", "worker-only"])
@pytest.mark.parametrize("point", WRITES)
async def test_a_crash_at_any_step_is_safe_and_redelivery_finishes(
    pipeline: Pipeline, point: str, submitted: bool
) -> None:
    """Without the submit step the worker's own withdrawal has to do the removing."""
    await pipeline.upload(pipeline.version("secret"))
    changed = pipeline.version("clean")
    if submitted:
        await pipeline.submit(changed)
    pipeline.world.faults.arm(point)
    with pytest.raises(BaseException, match=point):
        await pipeline.indexer.ingest(changed)
    await pipeline.check()
    await pipeline.acl.drain_once()  # the outbox worker may run before the redelivery
    await pipeline.check()
    assert not (await pipeline.indexer.ingest(changed)).error
    await pipeline.check()
    assert await pipeline.folders() == {"handbook"}
    assert await pipeline.world.anchors() == ["clean"]


@pytest.mark.parametrize(
    "point",
    [p for p in WRITES if "upsert" not in p and "delete_points" not in p]
    + ["before:store.set_metadata", "after:store.set_metadata"],
)
async def test_a_crash_while_only_the_folder_changes(pipeline: Pipeline, point: str) -> None:
    """The same text in a new folder: nothing is re-embedded."""
    await pipeline.upload(pipeline.version("secret"))
    moved = pipeline.version("secret", folder="handbook")
    belongs = {"secret": "handbook"}

    async def at_most_one_folder() -> None:
        assert await pipeline.folders() <= {"security", "handbook"}
        row = await pipeline.world.registry.get("alpha", "rfc-1")
        if "handbook" in await pipeline.folders():
            assert row.meta_hash == moved.content_hash, "granted before the move was committed"

    pipeline.fga.check = at_most_one_folder
    pipeline.world.faults.arm(point)
    with pytest.raises(BaseException, match=point):
        await pipeline.indexer.ingest(moved)
    await at_most_one_folder()
    assert not (await pipeline.indexer.ingest(moved)).error
    await pipeline.check(belongs)
    assert await pipeline.folders() == {"handbook"}


@pytest.mark.parametrize("last", ["secret", "clean"])
@pytest.mark.parametrize("newest_first", [True, False])
async def test_racing_unversioned_uploads(
    pipeline: Pipeline, last: str, newest_first: bool
) -> None:
    """Accepted in one order, queued in another: the queue's order decides, and the folder
    follows the content that won."""
    first = "clean" if last == "secret" else "secret"
    await pipeline.submit(pipeline.version(last))
    await pipeline.submit(pipeline.version(first))  # accepted second, queued first

    async def obsolete() -> bool:
        return False

    jobs = [(pipeline.version(first), obsolete), (pipeline.version(last), None)]
    for doc, guard in reversed(jobs) if newest_first else jobs:
        await pipeline.indexer.ingest(doc, guard)
        await pipeline.check()
    assert await pipeline.world.anchors() == [last]
    assert await pipeline.folders() == {FOLDER_OF[last]}


async def test_concurrent_jobs_for_one_document(pipeline: Pipeline) -> None:
    rng = random.Random(3)

    async def job(name: str) -> None:
        await asyncio.sleep(rng.random() / 100)
        await pipeline.upload(pipeline.version(name))

    await asyncio.gather(*(job(rng.choice(["secret", "clean"])) for _ in range(8)))
    (name,) = await pipeline.world.anchors()
    await pipeline.indexer.ingest(pipeline.version(name))
    assert await pipeline.folders() == {FOLDER_OF[name]}


async def test_a_stale_revision_moves_nothing_and_both_records_agree(pipeline: Pipeline) -> None:
    await pipeline.upload(pipeline.version("secret", revision=3))
    with pytest.raises(AclInvalid):
        await pipeline.submit(pipeline.version("clean", revision=2))
    result = await pipeline.indexer.ingest(pipeline.version("clean", revision=2))
    assert result.rejected is Rejection.STALE
    assert await pipeline.folders() == {"security"}
    # A failed attempt counts for both, too.
    pipeline.fga.check = None
    pipeline.world.faults.arm("embed", RuntimeError)
    await pipeline.indexer.ingest(pipeline.version("clean", revision=5))
    with pytest.raises(AclInvalid):
        await pipeline.acl.register_document(ADA, pipeline.version("clean", revision=4))
    row = await pipeline.world.registry.get("alpha", "rfc-1")
    assert row.revision == 5


async def test_delete_retracts_access(pipeline: Pipeline) -> None:
    await pipeline.upload(pipeline.version("secret"))
    await pipeline.indexer.delete("alpha", "rfc-1")
    assert await pipeline.folders() == set()
    assert await pipeline.world.state() is None
    result = await pipeline.upload(pipeline.version("clean"))
    assert result.outcome is IngestState.INDEXED
    assert await pipeline.folders() == {"handbook"}


async def test_a_restricted_document_for_a_company_folder_is_never_served(
    pipeline: Pipeline,
) -> None:
    everyone = "team:alpha/all"
    await pipeline.fga.inner.write(
        [
            TupleKey(user="tenant:alpha", relation="parent_tenant", object=everyone),
            TupleKey(user=ADA.ref, relation="member", object="tenant:alpha"),
            TupleKey(user=ADA.ref, relation="member", object=everyone),
            TupleKey(user=f"{everyone}#member", relation="viewer", object="folder:alpha/handbook"),
        ]
    )
    bad = pipeline.version("clean").model_copy(update={"tier": Tier.RESTRICTED_SECURITY})
    with pytest.raises(AclInvalid):
        await pipeline.acl.register_document(ADA, bad)

    # A queued message that got past the upload check is stopped by the worker.
    result = await pipeline.indexer.ingest(bad)
    assert result.outcome is IngestState.INGEST_FAILED
    assert result.rejected is Rejection.INVALID
    assert result.error and "restricted document" in result.error
    assert not await pipeline.world.anchors()
    assert not await pipeline.folders()
