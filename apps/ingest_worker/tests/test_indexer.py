import asyncio
import itertools
import re
import time
from typing import Any

import pytest
from rbac_domain import Chunk, IngestState, Tier
from rbac_ingest import FakeEmbedder, IngestRejected, Rejection
from rbac_ingest.indexer import without_bare_headings

PAYLOAD_KEYS = {
    "tenant_id",
    "doc_id",
    "chunk_id",
    "section_anchor",
    "heading_path",
    "folder_id",
    "sensitivity_tier",
    "status",
    "index_key",
    "content_hash",
    "title",
    "text",
    "start_line",
    "end_line",
    "start_char",
    "start_byte",
    "end_byte",
    "end_char",
}


async def test_indexes_with_only_structural_payload(world: Any) -> None:
    doc = world.doc()
    result = await world.indexer.ingest(doc)
    assert (result.outcome, result.chunk_count) == (IngestState.INDEXED, 2)
    assert await world.state() is IngestState.INDEXED
    points = await world.points("rfc-1")
    assert len(points) == 2
    for point in points:
        # Exact set: no user, team or ACL field can creep in.
        assert set(point.payload) == PAYLOAD_KEYS
        payload = point.payload
        assert payload["text"] == doc.content[payload["start_char"] : payload["end_char"]]
        span = doc.content.encode()[payload["start_byte"] : payload["end_byte"]]
        assert span == payload["text"].encode()
        assert payload["content_hash"] == doc.content_hash
        assert set(point.vector) == {"dense", "sparse"}
    # Headings are embedded with the text; the stored text stays the exact source slice.
    assert sorted(world.embedder.texts)[0].startswith("design\ndesign\nbody of design")


async def test_unchanged_document_costs_nothing(world: Any) -> None:
    """Phase 2 exit gate."""
    docs = [world.doc("a"), world.doc("b", supersedes="a")]
    await world.indexer.ingest_many(docs)
    parsed, embedded, writes = world.parser.calls, world.embedder.calls, len(world.faults.log)
    results = await world.indexer.ingest_many(docs)
    assert [r.outcome for r in results] == [IngestState.SKIPPED_UNCHANGED] * 2
    assert (world.parser.calls, world.embedder.calls) == (parsed, embedded)
    assert world.faults.log[writes:] == []
    assert await world.state("a") is IngestState.SUPERSEDED


class OtherEmbedder(FakeEmbedder):
    id = "fake:other"


async def test_parser_chunk_size_or_embedder_change_reindexes(world: Any) -> None:
    await world.indexer.ingest(world.doc())
    for indexer in (
        world.make_indexer("p2"),
        world.make_indexer("p1", max_chars=800),
        world.make_indexer("p1", OtherEmbedder()),
    ):
        assert (await indexer.ingest(world.doc())).outcome is IngestState.INDEXED


async def test_switch_over_is_atomic(world: Any) -> None:
    old = world.doc("rfc-1", "intro", "design", "secret")
    await world.indexer.ingest(old)
    changed = world.doc("rfc-1", "intro", "new")

    world.faults.arm("after:store.upsert")
    with pytest.raises(BaseException, match=r"after:store\.upsert"):
        await world.indexer.ingest(changed)
    # Both versions are in the index; only the old one is servable.
    assert len(await world.points("rfc-1")) == 5
    assert await world.anchors() == ["design", "intro", "secret"]

    world.faults.arm("after:registry.commit")
    with pytest.raises(BaseException, match=r"after:registry\.commit"):
        await world.indexer.ingest(changed)
    # Nothing was deleted yet, and the removed text is already unservable.
    assert len(await world.points("rfc-1")) == 5
    assert await world.anchors() == ["intro", "new"]


async def test_failed_cleanup_never_serves_removed_text(world: Any) -> None:
    await world.indexer.ingest(world.doc("rfc-1", "secret"))
    world.faults.arm("before:store.delete_points", RuntimeError)
    result = await world.indexer.ingest(world.doc("rfc-1", "clean"))
    assert (result.outcome, result.warning) == (IngestState.INDEXED, "cleanup: RuntimeError")
    assert await world.anchors() == ["clean"]
    assert len(await world.points("rfc-1")) == 2
    assert await world.indexer.reconcile() == 1
    assert len(await world.points("rfc-1")) == 1
    assert await world.anchors() == ["clean"]


@pytest.mark.parametrize("point", ["after:store.upsert", "before:store.upsert"])
async def test_reconcile_collects_unfinished_and_failed_writes(world: Any, point: str) -> None:
    await world.indexer.ingest(world.doc())
    world.faults.arm(point, RuntimeError)
    await world.indexer.ingest(world.doc("rfc-1", "new"))
    world.faults.arm("after:store.upsert")
    with pytest.raises(BaseException, match="upsert"):
        await world.indexer.ingest(world.doc("never-served", "half"))
    assert await world.indexer.reconcile() > 0
    assert await world.points("never-served") == []
    assert len(await world.points("rfc-1")) == 2
    assert await world.anchors() == ["design", "intro"]


async def test_document_emptied_of_chunks_stops_serving_old_text(world: Any) -> None:
    await world.indexer.ingest(world.doc("rfc-1", "secret"))
    embedded = world.embedder.calls
    empty = world.doc().model_copy(update={"content": "\n\n"})
    result = await world.indexer.ingest(empty)
    assert (result.outcome, result.chunk_count, result.error) == (IngestState.INDEXED, 0, None)
    assert world.embedder.calls == embedded
    assert await world.served() == []
    assert await world.points("rfc-1") == []
    assert (await world.indexer.ingest(empty)).outcome is IngestState.SKIPPED_UNCHANGED


async def test_metadata_change_updates_payload_without_embedding(world: Any) -> None:
    for tenant in ("alpha", "beta"):
        await world.indexer.ingest(world.doc("old", tenant=tenant))
        await world.indexer.ingest(world.doc("rfc-1", tenant=tenant))
    before = {p.id for p in await world.points("rfc-1")}
    other_tenant = await world.points(tenant="beta")
    parsed, embedded = world.parser.calls, world.embedder.calls
    changed = world.doc(supersedes="old").model_copy(
        update={"title": "Renamed", "folder_id": "security", "tier": Tier.RESTRICTED_SECURITY}
    )
    assert (await world.indexer.ingest(changed)).outcome is IngestState.INDEXED
    assert (world.parser.calls, world.embedder.calls) == (parsed, embedded)
    points = await world.served()
    assert {p.id for p in points} == before
    for point in points:
        assert point.payload["title"] == "Renamed"
        assert point.payload["folder_id"] == "security"
        assert point.payload["sensitivity_tier"] == "RESTRICTED_SECURITY"
        assert point.payload["content_hash"] == changed.content_hash
    assert await world.statuses("old") == {"SUPERSEDED"}
    assert await world.points(tenant="beta") == other_tenant
    assert (await world.indexer.ingest(changed)).outcome is IngestState.SKIPPED_UNCHANGED


async def test_crash_during_metadata_change_is_redone_either_way(world: Any) -> None:
    original = world.doc()
    await world.indexer.ingest(original)
    moved = original.model_copy(update={"tier": Tier.RESTRICTED_SECURITY})
    world.faults.arm("after:store.set_metadata")
    with pytest.raises(BaseException, match="set_metadata"):
        await world.indexer.ingest(moved)
    assert await world.state() is IngestState.PENDING_INGEST
    assert await world.anchors() == ["design", "intro"]
    # Going back to the original must rewrite the payload, not skip.
    assert (await world.indexer.ingest(original)).outcome is IngestState.INDEXED
    assert {p.payload["sensitivity_tier"] for p in await world.served()} == {"TEAM_CONFIDENTIAL"}


async def test_older_revision_is_rejected_without_damage(world: Any) -> None:
    await world.indexer.ingest(world.doc("rfc-1", "two", revision=2))
    result = await world.indexer.ingest(world.doc("rfc-1", "one", revision=1))
    assert result.error == "check: IngestRejected: stale revision 1 < 2"
    assert await world.anchors() == ["two"]
    assert await world.state() is IngestState.INDEXED
    with pytest.raises(IngestRejected, match="stale delete"):
        await world.indexer.delete("alpha", "rfc-1", revision=1)
    assert await world.anchors() == ["two"]


async def test_failed_revision_still_blocks_older_ones(world: Any) -> None:
    await world.indexer.ingest(world.doc("rfc-1", "one", revision=1))
    world.faults.arm("embed", RuntimeError)
    await world.indexer.ingest(world.doc("rfc-1", "three", revision=3))
    assert await world.state() is IngestState.INGEST_FAILED
    result = await world.indexer.ingest(world.doc("rfc-1", "two", revision=2))
    assert result.outcome is IngestState.INGEST_FAILED
    assert await world.anchors() == ["one"]


async def test_tombstone_blocks_resurrection(world: Any) -> None:
    await world.indexer.ingest(world.doc(revision=2))
    await world.indexer.delete("alpha", "rfc-1")
    for revision in (0, 1, 2):
        result = await world.indexer.ingest(world.doc(revision=revision))
        assert result.outcome is IngestState.INGEST_FAILED
    assert await world.points("rfc-1") == []
    assert (await world.indexer.ingest(world.doc(revision=3))).outcome is IngestState.INDEXED
    assert await world.anchors() == ["design", "intro"]

    # A delete can arrive before the document it deletes.
    await world.indexer.delete("alpha", "late", revision=5)
    result = await world.indexer.ingest(world.doc("late", revision=4))
    assert result.outcome is IngestState.INGEST_FAILED
    # Unversioned documents can be re-created.
    await world.indexer.ingest(world.doc("plain"))
    await world.indexer.delete("alpha", "plain")
    assert (await world.indexer.ingest(world.doc("plain"))).outcome is IngestState.INDEXED


@pytest.mark.parametrize("point", ["embed", "after:registry.begin"])
async def test_interrupted_recreation_can_be_retried(world: Any, point: str) -> None:
    await world.indexer.ingest(world.doc(revision=2))
    await world.indexer.delete("alpha", "rfc-1")
    world.faults.arm(point, RuntimeError)
    assert (await world.indexer.ingest(world.doc(revision=3))).error
    assert await world.served() == []
    assert (await world.indexer.ingest(world.doc(revision=3))).outcome is IngestState.INDEXED


@pytest.mark.parametrize("new_first", [False, True])
async def test_supersede_in_either_order_without_embedding(world: Any, new_first: bool) -> None:
    old, new = world.doc("old"), world.doc("new", supersedes="old")
    for doc in (new, old) if new_first else (old, new):
        await world.indexer.ingest(doc)
    assert world.embedder.calls == 2  # one per document, none for the status change
    assert await world.state("old") is IngestState.SUPERSEDED
    assert await world.statuses("old") == {"SUPERSEDED"}
    assert await world.statuses("new") == {"ACTIVE"}

    # Dropping the declaration restores the old document, without embedding anything.
    await world.indexer.ingest(world.doc("new"))
    assert world.embedder.calls == 2
    assert await world.state("old") is IngestState.INDEXED
    assert await world.statuses("old") == {"ACTIVE"}


@pytest.mark.parametrize("length", [2, 3])
async def test_supersede_cycle_is_rejected(world: Any, length: int) -> None:
    names = ["a", "b", "c"][:length]
    await world.indexer.ingest(world.doc(names[0]))
    for older, newer in itertools.pairwise(names):
        await world.indexer.ingest(world.doc(newer, supersedes=older))
    result = await world.indexer.ingest(world.doc(names[0], "x", supersedes=names[-1]))
    assert result.error == f"write: IngestRejected: supersede cycle through {names[-1]}"
    assert await world.anchors(names[0]) == ["design", "intro"]
    assert await world.statuses(names[-1]) == {"ACTIVE"}


async def test_superseded_document_still_supersedes_after_deletion(world: Any) -> None:
    for doc in (world.doc("a"), world.doc("b", supersedes="a"), world.doc("c", supersedes="b")):
        await world.indexer.ingest(doc)
    await world.indexer.delete("alpha", "b")
    assert await world.state("a") is IngestState.SUPERSEDED
    assert await world.statuses("a") == {"SUPERSEDED"}
    # With c gone too, nothing live is above a.
    await world.indexer.delete("alpha", "c")
    assert await world.state("a") is IngestState.INDEXED
    assert await world.statuses("a") == {"ACTIVE"}


async def test_delete(world: Any) -> None:
    await world.indexer.ingest_many([world.doc("old"), world.doc("new", supersedes="old")])
    await world.indexer.delete("alpha", "new")
    await world.indexer.delete("alpha", "new")  # idempotent
    assert await world.points("new") == []
    assert await world.served("new") == []
    assert await world.state("new") is None
    assert await world.state("old") is IngestState.INDEXED
    assert await world.statuses("old") == {"ACTIVE"}


async def test_supersede_never_crosses_tenants(world: Any) -> None:
    """No later ingest of the other tenant repairs anything, so a leak stays visible."""
    ix = world.indexer
    await ix.ingest(world.doc("old", tenant="beta"))
    assert await world.registry.servable("alpha", ["old"]) == {}
    await ix.ingest(world.doc("old"))
    await ix.ingest(world.doc("new", supersedes="old"))
    assert await world.state("old", "beta") is IngestState.INDEXED
    assert {p.payload["status"] for p in await world.points("old", "beta")} == {"ACTIVE"}

    # beta's edges must not supersede alpha documents, directly or down a chain.
    await ix.ingest(world.doc("new", tenant="beta", supersedes="mid"))
    await ix.ingest(world.doc("mid"))
    assert await world.state("mid") is IngestState.INDEXED
    assert await world.statuses("mid") == {"ACTIVE"}
    await ix.ingest(world.doc("x", supersedes="y"))
    await ix.delete("alpha", "x")
    await ix.ingest(world.doc("top", tenant="beta", supersedes="x"))
    await ix.ingest(world.doc("y"))
    assert await world.state("y") is IngestState.INDEXED
    # ...nor make an alpha declaration look like a cycle.
    result = await ix.ingest(world.doc("mid", supersedes="new2"))
    assert result.outcome is IngestState.INDEXED
    await ix.ingest(world.doc("p", tenant="beta", supersedes="q"))
    assert (await ix.ingest(world.doc("q", supersedes="p"))).outcome is IngestState.INDEXED


async def test_same_ids_in_two_tenants_never_mix(world: Any) -> None:
    for tenant in ("alpha", "beta"):
        await world.indexer.ingest(world.doc("rfc-1", tenant=tenant))
        await world.indexer.ingest(world.doc("rfc-2", tenant=tenant))
    before = await world.points(tenant="beta")
    await world.indexer.ingest(world.doc("rfc-2", "changed", supersedes="rfc-1"))
    await world.indexer.delete("alpha", "rfc-2")
    await world.indexer.ingest(world.doc("rfc-1", "changed"))
    await world.indexer.reconcile()
    after = await world.points(tenant="beta")
    assert sorted(before, key=lambda p: p.id) == sorted(after, key=lambda p: p.id)
    assert await world.state("rfc-1", "beta") is IngestState.INDEXED
    served = await world.registry.servable("beta", ["rfc-1", "rfc-2"])
    assert {doc_id: entry.index_key for doc_id, entry in served.items()} == {
        d: world.indexer.index_key(world.doc(d, tenant="beta")) for d in ("rfc-1", "rfc-2")
    }


@pytest.mark.parametrize("point", ["parse", "embed", "before:store.upsert", "after:store.upsert"])
async def test_failure_is_recorded_and_retry_works(world: Any, point: str) -> None:
    await world.indexer.ingest(world.doc())
    changed = world.doc("rfc-1", "intro", "new")
    world.faults.arm(point, RuntimeError)
    result = await world.indexer.ingest(changed)
    assert result.outcome is IngestState.INGEST_FAILED
    row = await world.registry.get("alpha", "rfc-1")
    assert row.state is IngestState.INGEST_FAILED
    assert row.error.endswith("RuntimeError")  # no exception text, which may echo content
    assert await world.anchors() == ["design", "intro"]  # previous version keeps serving
    assert (await world.indexer.ingest(changed)).outcome is IngestState.INDEXED
    assert await world.anchors() == ["intro", "new"]


async def test_reverting_after_a_failed_embed_restores_without_work(world: Any) -> None:
    await world.indexer.ingest(world.doc())
    world.faults.arm("embed", RuntimeError)
    await world.indexer.ingest(world.doc("rfc-1", "new"))
    calls = world.parser.calls
    assert (await world.indexer.ingest(world.doc())).outcome is IngestState.SKIPPED_UNCHANGED
    assert world.parser.calls == calls
    assert await world.state() is IngestState.INDEXED


async def test_self_supersede_is_rejected(world: Any) -> None:
    result = await world.indexer.ingest(world.doc("self", supersedes="self"))
    assert result.error == "parse: IngestRejected: document supersedes itself"
    assert await world.points("self") == []


CRASH_POINTS = [
    f"{side}:{operation}"
    for side in ("before", "after")
    for operation in (
        "registry.begin",
        "store.upsert",
        "registry.commit",
        "store.delete_points",
        "store.set_status",
        "registry.synced",
    )
]


async def assert_converged(world: Any) -> None:
    assert await world.anchors("new") == ["x", "y"]
    assert len(await world.points("new")) == 2
    assert await world.state("new") is IngestState.INDEXED
    assert await world.state("old") is IngestState.INDEXED
    assert await world.statuses("old") == {"ACTIVE"}
    assert await world.state("other") is IngestState.SUPERSEDED
    assert await world.statuses("other") == {"SUPERSEDED"}


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_crash_at_any_step(world: Any, point: str) -> None:
    await world.indexer.ingest_many([world.doc("old"), world.doc("other")])
    await world.indexer.ingest(world.doc("new", "a", "b", supersedes="old"))
    second = world.doc("new", "x", "y", supersedes="other")

    world.faults.arm(point)
    with pytest.raises(BaseException, match=re.escape(point)):
        await world.indexer.ingest(second)
    # Exactly one complete version is servable: never none, never a mixture.
    assert await world.anchors("new") in (["a", "b"], ["x", "y"])
    row = await world.registry.get("alpha", "new")
    if row.state is IngestState.INDEXED and row.served_key == world.indexer.index_key(second):
        assert await world.anchors("new") == ["x", "y"]

    await world.indexer.ingest(second)
    await world.indexer.reconcile()
    await assert_converged(world)


@pytest.mark.parametrize("point", ["after:store.upsert", "after:registry.commit"])
async def test_crash_then_a_different_version(world: Any, point: str) -> None:
    await world.indexer.ingest_many([world.doc("old"), world.doc("other"), world.doc("new")])
    world.faults.arm(point)
    with pytest.raises(BaseException, match=re.escape(point)):
        await world.indexer.ingest(world.doc("new", "a", supersedes="old"))
    await world.indexer.ingest(world.doc("new", "x", "y", supersedes="other"))
    await assert_converged(world)


@pytest.mark.parametrize("repair", ["new", "old", "reconcile"])
async def test_status_lost_in_a_crash_is_reconciled(world: Any, repair: str) -> None:
    old, new = world.doc("old"), world.doc("new", supersedes="old")
    await world.indexer.ingest(old)
    world.faults.arm("after:registry.commit")
    with pytest.raises(BaseException, match="commit"):
        await world.indexer.ingest(new)
    assert await world.statuses("old") == {"ACTIVE"}
    if repair == "reconcile":
        await world.indexer.reconcile()
    else:
        result = await world.indexer.ingest(new if repair == "new" else old)
        assert result.outcome is IngestState.SKIPPED_UNCHANGED
    assert await world.statuses("old") == {"SUPERSEDED"}


async def test_abandoned_target_is_repaired_by_the_writer(world: Any) -> None:
    """After the crash the registry no longer links the two; only pending_status does."""
    await world.indexer.ingest_many([world.doc("old"), world.doc("new", supersedes="old")])
    world.faults.arm("after:registry.commit")
    with pytest.raises(BaseException, match="commit"):
        await world.indexer.ingest(world.doc("new"))
    assert await world.statuses("old") == {"SUPERSEDED"}
    await world.indexer.ingest(world.doc("new"))
    assert await world.statuses("old") == {"ACTIVE"}


@pytest.mark.parametrize(
    "point",
    ["after:registry.tombstone", "after:store.delete_points", "before:registry.synced"],
)
async def test_crash_during_delete(world: Any, point: str) -> None:
    await world.indexer.ingest_many([world.doc("old"), world.doc("new", supersedes="old")])
    world.faults.arm(point)
    with pytest.raises(BaseException, match=re.escape(point)):
        await world.indexer.delete("alpha", "new")
    assert await world.served("new") == []
    await world.indexer.delete("alpha", "new")
    assert await world.points("new") == []
    assert await world.statuses("old") == {"ACTIVE"}


async def test_concurrent_ingest_of_one_document(world: Any) -> None:
    same = await asyncio.gather(*(world.indexer.ingest(world.doc()) for _ in range(6)))
    assert sorted(r.outcome for r in same) == ["INDEXED"] + ["SKIPPED_UNCHANGED"] * 5
    assert world.embedder.calls == 1

    versions = [world.doc("rfc-1", f"v{i}a", f"v{i}b") for i in range(6)]
    await asyncio.gather(*(world.indexer.ingest(d) for d in versions))
    row = await world.registry.get("alpha", "rfc-1")
    winner = next(d for d in versions if world.indexer.index_key(d) == row.served_key)
    points = await world.points("rfc-1")
    assert len(points) == 2
    assert {p.payload["content_hash"] for p in points} == {winner.content_hash}


@pytest.mark.parametrize("same", ["tenant", "document"])
async def test_lock_excludes_a_second_writer(world: Any, same: str) -> None:
    held, release = asyncio.Event(), asyncio.Event()
    other = "a" if same == "document" else "b"

    async def hold(doc_id: str, entered: asyncio.Event, leave: asyncio.Event) -> None:
        async with world.registry.document("alpha", doc_id) as session:
            if same == "tenant":
                async with session.tenant_lock():
                    entered.set()
                    await leave.wait()
            else:
                entered.set()
                await leave.wait()

    second_in = asyncio.Event()
    first = asyncio.create_task(hold("a", held, release))
    await asyncio.wait_for(held.wait(), timeout=10)
    second = asyncio.create_task(hold(other, second_in, release))
    done, _ = await asyncio.wait([asyncio.create_task(second_in.wait())], timeout=0.5)
    assert not done
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=5)


async def test_concurrent_cycle_cannot_slip_past_the_check(world: Any) -> None:
    """Pause one writer between its cycle check and its commit; the other must wait."""
    await world.indexer.ingest_many([world.doc("a"), world.doc("b")])
    paused, resume = asyncio.Event(), asyncio.Event()
    upsert = world.store.upsert

    async def pause_first(*args: Any) -> None:
        world.store.upsert = upsert
        paused.set()
        await resume.wait()
        await upsert(*args)

    world.store.upsert = pause_first
    first = asyncio.create_task(world.indexer.ingest(world.doc("a", "v2", supersedes="b")))
    await asyncio.wait_for(paused.wait(), timeout=10)
    second = asyncio.create_task(world.indexer.ingest(world.doc("b", "v2", supersedes="a")))
    done, _ = await asyncio.wait([second], timeout=1.0)
    assert not done
    resume.set()
    assert (await first).outcome is IngestState.INDEXED
    assert (await second).error == "write: IngestRejected: supersede cycle through a"


async def test_recreated_collection_is_refilled(world: Any) -> None:
    await world.indexer.ingest(world.doc())
    await world.client.delete_collection(world.collection)
    await world.indexer.setup()
    assert await world.registry.servable("alpha", ["rfc-1"]) == {}
    assert await world.state() is IngestState.PENDING_INGEST
    assert (await world.indexer.ingest(world.doc())).outcome is IngestState.INDEXED
    assert len(await world.served()) == 2


def test_a_bare_heading_is_not_indexed_when_its_sections_carry_it() -> None:
    def chunk(text: str, *path: str) -> Chunk:
        return Chunk(
            chunk_id=text,
            tenant_id="t",
            doc_id="d",
            section_anchor="a",
            heading_path=path,
            ordinal=0,
            text=text,
            start_char=0,
            end_char=len(text),
            start_line=1,
            end_line=1,
            start_byte=0,
            end_byte=len(text),
        )

    title, section = chunk("# Title", "Title"), chunk("## Why\nbecause", "Title", "Why")
    lonely = chunk("## Empty", "Title", "Empty")
    assert without_bare_headings([title, section, lonely]) == [section, lonely]


async def test_the_superseded_flag_is_right_in_every_row_state(world: Any) -> None:
    async def flag(doc_id: str = "old") -> bool:
        row = await world.registry.get("alpha", doc_id)
        assert row is not None
        return bool(row.superseded)

    ix = world.indexer
    await ix.ingest(world.doc("new", supersedes="old"))
    # The superseded document arrives afterwards: a failure first, then the real thing.
    world.faults.arm("parse", RuntimeError)
    await ix.ingest(world.doc("old"))
    assert await flag()
    await ix.ingest(world.doc("old"))
    assert await flag()
    assert (await world.registry.servable("alpha", ["old"]))["old"].superseded

    # A failed edit keeps the old version served, still superseded.
    world.faults.arm("embed", RuntimeError)
    await ix.ingest(world.doc("old", "changed"))
    assert await flag()

    # Superseding a document whose own write is unfinished.
    await ix.delete("alpha", "new")
    assert not await flag()
    world.faults.arm("after:store.upsert", RuntimeError)
    await ix.ingest(world.doc("old", "again"))
    await ix.ingest(world.doc("newer", supersedes="old"))
    assert await world.state("old") is IngestState.INGEST_FAILED
    assert (await world.registry.servable("alpha", ["old"]))["old"].superseded

    await ix.delete("alpha", "old")
    assert await flag()
    await ix.delete("alpha", "newer")
    assert not await flag()


async def test_the_registry_is_right_when_payload_statuses_are_not(world: Any) -> None:
    await world.indexer.ingest(world.doc("old"))
    world.faults.arm("before:store.set_status", ConnectionError)
    result = await world.indexer.ingest(world.doc("new", supersedes="old"))
    assert result.warning
    assert await world.statuses("old") == {"ACTIVE"}
    assert (await world.registry.servable("alpha", ["old"]))["old"].superseded


async def test_a_submission_known_to_be_old_changes_nothing(world: Any) -> None:
    async def obsolete() -> bool:
        return False

    await world.indexer.ingest(world.doc("rfc-1", "intro"))
    result = await world.indexer.ingest(world.doc("rfc-1", "changed"), obsolete)
    assert result.rejected is Rejection.SUPERSEDED
    assert await world.anchors() == ["intro"]
    assert await world.state() is IngestState.INDEXED


def test_dropping_bare_headings_is_linear() -> None:
    """Sixty-four thousand headings took over nine seconds when this was quadratic."""
    chunks = [
        Chunk(
            chunk_id=str(n),
            tenant_id="alpha",
            doc_id="d",
            section_anchor=f"a-{n}",
            heading_path=("a",),
            ordinal=n,
            text="# a",
            start_char=0,
            end_char=3,
            start_line=1,
            end_line=1,
            start_byte=0,
            end_byte=3,
        )
        for n in range(64_000)
    ]
    started = time.perf_counter()
    assert len(without_bare_headings(chunks)) == len(chunks)
    assert time.perf_counter() - started < 1.0


async def test_a_document_with_too_many_chunks_is_rejected(world: Any) -> None:
    world.indexer._max_chunks = 3
    result = await world.indexer.ingest(world.doc("big", "a", "b", "c", "d"))
    assert result.rejected is Rejection.INVALID and "more than 3 chunks" in (result.error or "")
    assert await world.points("big") == []
