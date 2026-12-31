"""The retriever against fakes: an in-memory Qdrant and a scripted authorizer."""

import asyncio
import threading
import traceback
import warnings
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from qdrant_client import AsyncQdrantClient, models
from rbac_authz import AuthzUnavailable, ListResult, OpenFGA, Principal
from rbac_domain import Chunk, DocumentSource, Tier
from rbac_index import ACTIVE, SUPERSEDED, FakeEmbedder, QdrantStore, Served
from rbac_retrieval import (
    Mode,
    RetrievalConfig,
    RetrievalError,
    RetrievalResult,
    RetrievalTimeout,
    RetrievedChunk,
    Retriever,
    Strategy,
)

ALICE = Principal(tenant_id="alpha", user_id="alice")
EVERY = [(s, m) for s in Strategy for m in Mode]


class FakeAuthz(OpenFGA):
    """What OpenFGA would answer, set directly. `fail` names the calls that raise."""

    def __init__(self, documents: Iterable[str] = ()) -> None:
        super().__init__(httpx.AsyncClient(), "store", "model")
        self.viewable = {f"document:alpha/{d}" for d in documents}
        self.folders = {"folder:alpha/eng"}
        self.direct: set[str] = set()
        self.fail: set[str] = set()
        self.truncated = False
        self.delay = 0.0
        self.checks: list[list[str]] = []
        self.fail_after_checks: int | None = None

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        failing = self.fail_after_checks is not None and len(self.checks) >= self.fail_after_checks
        self.checks.append(list(objects))
        if "check" in self.fail or failing:
            raise AuthzUnavailable("down")
        return self.viewable & set(objects) if user == ALICE.ref else set()

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        if "list" in self.fail:
            raise AuthzUnavailable("down")
        await asyncio.sleep(self.delay)
        if object_type == "folder":
            objects = self.folders
        else:
            objects = self.direct if relation == "direct_viewer" else self.viewable
        return ListResult(objects=tuple(objects), possibly_truncated=self.truncated)


class FakeRegistry:
    def __init__(self) -> None:
        self.served: dict[tuple[str, str], str] = {}
        self.replaces: dict[str, str] = {}
        """old -> the one document that replaced it."""

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        return {
            d: Served(self.served[tenant_id, d], d in self.replaces)
            for d in doc_ids
            if (tenant_id, d) in self.served
        }

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return {d: found for d in doc_ids if (found := self._walk(d, self.replaces))}

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        older = {new: old for old, new in self.replaces.items()}
        return {d: found for d in doc_ids if (found := self._walk(d, older))}

    @staticmethod
    def _walk(doc_id: str, edges: dict[str, str]) -> tuple[str, ...]:
        found: list[str] = []
        while doc_id in edges:
            doc_id = edges[doc_id]
            found.append(doc_id)
        return tuple(found)


class SpyReranker:
    """Scores by the number after "rank=" in the text."""

    id = "spy"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.threads: set[int] = set()
        self.on_score: Any = None

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        self.texts.extend(texts)
        self.threads.add(threading.get_ident())
        if self.on_score:
            self.on_score()
        return [float(t.split("rank=")[1].split()[0]) for t in texts]


class World:
    def __init__(self) -> None:
        self.client = AsyncQdrantClient(":memory:")
        self.store = QdrantStore(self.client, "kb")
        self.embedder = FakeEmbedder()
        self.registry = FakeRegistry()
        self.authz = FakeAuthz()
        self.reranker = SpyReranker()

    async def add(
        self,
        doc_id: str,
        text: str = "retry policy",
        *,
        tenant: str = "alpha",
        folder: str = "eng",
        key: str = "k1",
        serve: bool = True,
        status: str = ACTIVE,
        rank: int = 0,
        parts: int = 1,
    ) -> None:
        doc = DocumentSource(
            tenant_id=tenant,
            doc_id=doc_id,
            title=doc_id,
            folder_id=folder,
            tier=Tier.PUBLIC_INTERNAL,
            content=text,
        )
        chunks = [
            Chunk(
                chunk_id=f"{doc_id}-{n}",
                tenant_id=tenant,
                doc_id=doc_id,
                section_anchor=f"s{n}",
                heading_path=(doc_id,),
                ordinal=n,
                text=f"{text} rank={rank} owner={tenant}/{doc_id} {key}",
                start_char=0,
                end_char=1,
                start_line=1,
                end_line=1,
                start_byte=0,
                end_byte=1,
            )
            for n in range(parts)
        ]
        embeddings = self.embedder.embed_documents([text] * parts)
        await self.store.upsert(doc, key, chunks, embeddings, status)
        if serve:
            self.registry.served[tenant, doc_id] = key
        if status == SUPERSEDED:
            # By a document that is not in the index, so that only the old one is in play.
            self.registry.replaces[doc_id] = "successor"
            self.allow("successor")

    def allow(self, *doc_ids: str) -> None:
        self.authz.viewable.update(f"document:alpha/{d}" for d in doc_ids)

    def retriever(self, **options: Any) -> Retriever:
        return Retriever(
            self.client, "kb", self.embedder, self.registry, self.authz, self.reranker, **options
        )

    async def ask(
        self, query: str = "retry policy", retriever: Retriever | None = None, **config: Any
    ) -> RetrievalResult:
        return await (retriever or self.retriever()).retrieve(
            ALICE, query, RetrievalConfig(**config)
        )


def docs(result: RetrievalResult) -> set[str]:
    return {c.doc_id for c in result.chunks}


@pytest.fixture
async def world() -> AsyncIterator[World]:
    built = World()
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Payload indexes have no effect")
        await built.store.ensure(built.embedder.dim)
    yield built
    await built.client.close()


@pytest.mark.parametrize(("strategy", "mode"), EVERY)
async def test_only_the_callers_allowed_served_chunks(
    world: World, strategy: Strategy, mode: Mode
) -> None:
    await world.add("open")
    await world.add("secret")
    await world.add("open", tenant="beta")  # same id, other tenant
    await world.add("unserved", serve=False)
    await world.add("edited", key="old")
    await world.add("edited", key="new")
    world.allow("open", "unserved", "edited")

    result = await world.ask(strategy=strategy, mode=mode)

    assert docs(result) == {"open", "edited"}
    assert {c.tenant_id for c in result.chunks} == {"alpha"}
    assert all("k1" in c.text or "new" in c.text for c in result.chunks)
    assert all("owner=alpha/" in t for t in world.reranker.texts)
    assert not any("secret" in t or " old" in t for t in world.reranker.texts)


async def test_superseded_only_on_request(world: World) -> None:
    await world.add("current")
    await world.add("retired", status=SUPERSEDED)
    world.allow("current", "retired")
    assert docs(await world.ask()) == {"current"}
    assert docs(await world.ask(include_superseded=True)) == {"current", "retired"}


@pytest.mark.parametrize(("strategy", "mode"), EVERY)
async def test_every_query_and_prefetch_is_scoped_to_the_tenant(
    world: World, strategy: Strategy, mode: Mode, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.add("open")
    world.allow("open")
    calls: list[dict[str, Any]] = []
    real = world.client.query_points

    async def spy(collection: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return await real(collection, **kwargs)

    monkeypatch.setattr(world.client, "query_points", spy)
    await world.ask(strategy=strategy, mode=mode)

    tenant = models.FieldCondition(key="tenant_id", match=models.MatchValue(value="alpha"))
    assert calls
    for call in calls:
        prefetch = call.get("prefetch") or []
        assert len(prefetch) == (2 if mode is Mode.HYBRID else 0)
        for query_filter in [call["query_filter"], *(p.filter for p in prefetch)]:
            must = {c.model_dump_json() for c in query_filter.must}
            assert tenant.model_dump_json() in must
            # Superseded is decided per caller, so the search must not filter on it.
            assert not any('"status"' in c for c in must)
        sparse = [call] if mode is Mode.SPARSE else []
        params = [c["search_params"] for c in sparse] + [p.params for p in prefetch[1:]]
        assert all(p.idf.corpus.must == [tenant] for p in params)


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_authorization_failure_returns_nothing(world: World, strategy: Strategy) -> None:
    await world.add("open")
    world.allow("open")
    world.authz.fail = {"check"}
    with pytest.raises(AuthzUnavailable):
        await world.ask(strategy=strategy)
    assert world.reranker.texts == []


@pytest.mark.parametrize("strategy", [Strategy.LIST_OBJECTS, Strategy.FOLDER])
async def test_list_failure_is_not_replaced_by_an_unscoped_search(
    world: World, strategy: Strategy
) -> None:
    await world.add("open")
    world.allow("open")
    world.authz.fail = {"list"}
    with pytest.raises(AuthzUnavailable):
        await world.ask(strategy=strategy)
    assert world.authz.checks == []
    assert world.reranker.texts == []


async def test_failure_during_a_refill_gives_no_partial_results(world: World) -> None:
    for n in range(8):
        await world.add(f"d{n}", text=f"retry policy w{n}")
    world.allow("d0", "d7")
    world.authz.fail_after_checks = 1
    with pytest.raises(AuthzUnavailable):
        await world.ask(candidates=2, top_k=2, max_refills=10, mode=Mode.DENSE)
    assert len(world.authz.checks) == 2
    assert world.reranker.texts == []


async def test_failure_of_the_recheck_after_reranking(world: World) -> None:
    await world.add("open")
    world.allow("open")
    world.reranker.on_score = lambda: world.authz.fail.add("check")
    with pytest.raises(AuthzUnavailable):
        await world.ask()


async def test_revocation_while_reranking_is_honoured(world: World) -> None:
    await world.add("kept", rank=1)
    await world.add("revoked", rank=2)
    world.allow("kept", "revoked")
    world.reranker.on_score = lambda: world.authz.viewable.discard("document:alpha/revoked")
    result = await world.ask()
    assert docs(result) == {"kept"}
    assert result.stats.documents_denied == 1


@pytest.mark.parametrize("mode", list(Mode))
async def test_refill_replaces_denied_candidates_and_reports_starvation(
    world: World, mode: Mode
) -> None:
    # The denied documents match best, so they fill the first page.
    for n in range(6):
        await world.add(f"denied{n}", text="retry retry policy policy")
    for n in range(3):
        await world.add(f"open{n}", text=f"retry policy and several other unrelated words {n}")
    world.allow("open0", "open1", "open2")

    starved = await world.ask(mode=mode, candidates=3, top_k=3, max_refills=0)
    assert starved.chunks == ()
    assert starved.stats.starved
    assert starved.stats.refills == 0

    world.authz.checks.clear()
    refilled = await world.ask(mode=mode, candidates=3, top_k=3, max_refills=5)
    assert docs(refilled) == {"open0", "open1", "open2"}
    assert not refilled.stats.starved
    assert refilled.stats.refills >= 1
    assert refilled.stats.documents_denied == 6
    # The last two calls are the rechecks before and after reranking.
    checked = [ref for batch in world.authz.checks[:-2] for ref in batch]
    assert len(checked) == len(set(checked)), "a document was checked twice in one request"


async def test_stale_points_are_refilled_past_without_being_seen_twice(world: World) -> None:
    await world.add("doc", key="old", parts=4)
    await world.add("doc", text="retry policy plus other words", key="new")
    world.allow("doc")
    result = await world.ask(candidates=2, top_k=2, max_refills=10)
    assert [c.text.split()[-1] for c in result.chunks] == ["new"]
    assert result.stats.stale_dropped == 4
    assert result.stats.candidates_seen == 5
    assert not result.stats.starved


async def test_exhausting_a_small_index_is_not_starvation(world: World) -> None:
    await world.add("open")
    world.allow("open")
    result = await world.ask(candidates=30)
    assert not result.stats.starved
    assert result.stats.refills == 0


async def test_list_objects_narrows_the_search(world: World) -> None:
    await world.add("open")
    await world.add("secret")
    world.allow("open")
    result = await world.ask(strategy=Strategy.LIST_OBJECTS)
    assert result.stats.candidates_seen == 1
    assert not result.stats.fell_back


@pytest.mark.parametrize("strategy", [Strategy.LIST_OBJECTS, Strategy.FOLDER])
@pytest.mark.parametrize("cause", ["truncated", "slow"])
async def test_a_possibly_incomplete_list_falls_back(
    world: World, strategy: Strategy, cause: str
) -> None:
    await world.add("listed")
    await world.add("unlisted", folder="elsewhere")
    world.allow("listed", "unlisted")

    async def partial(user: str, relation: str, object_type: str) -> ListResult:
        await asyncio.sleep(0.05 if cause == "slow" else 0)
        return ListResult(
            objects=("document:alpha/listed",) if object_type == "document" else (),
            possibly_truncated=cause == "truncated",
        )

    world.authz.list_objects = partial  # type: ignore[method-assign]
    retriever = world.retriever(list_deadline_s=0.04 if cause == "slow" else 2.5)
    result = await world.ask(retriever=retriever, strategy=strategy)
    assert docs(result) == {"listed", "unlisted"}
    assert result.stats.fell_back


@pytest.mark.parametrize("strategy", [Strategy.LIST_OBJECTS, Strategy.FOLDER])
async def test_nothing_viewable_searches_nothing(world: World, strategy: Strategy) -> None:
    await world.add("secret")
    world.authz.folders = set()
    result = await world.ask(strategy=strategy)
    assert result.chunks == ()
    assert result.stats.candidates_seen == 0
    assert not result.stats.starved


async def test_folder_strategy_scope(world: World) -> None:
    await world.add("in-folder")
    await world.add("granted", folder="private")
    await world.add("excluded")
    # Viewable through a parent folder that the payload does not name: C's blind spot.
    await world.add("moved", folder="private")
    world.allow("in-folder", "granted", "moved")
    world.authz.direct = {"document:alpha/granted"}

    narrowed = await world.ask(strategy=Strategy.FOLDER)
    assert docs(narrowed) == {"in-folder", "granted"}
    assert narrowed.stats.documents_denied == 1  # "excluded" passed the folder filter
    assert docs(await world.ask(strategy=Strategy.BATCH_CHECK)) == {"in-folder", "granted", "moved"}


async def test_reranker_orders_cuts_and_runs_off_the_event_loop(world: World) -> None:
    for n in range(4):
        await world.add(f"d{n}", rank=n)
        world.allow(f"d{n}")
    result = await world.ask(top_k=2)
    assert [(c.doc_id, c.score) for c in result.chunks] == [("d3", 3.0), ("d2", 2.0)]
    assert len(world.reranker.texts) == 4
    assert threading.get_ident() not in world.reranker.threads
    assert set(result.stats.timings_ms) == {
        "embed",
        "scope",
        "search",
        "registry",
        "authz",
        "rerank",
        "total",
    }


async def test_no_rerank_keeps_search_order_and_skips_the_reranker(world: World) -> None:
    await world.add("exact")
    await world.add("loose", text="retry policy among many other words entirely")
    world.allow("exact", "loose")
    result = await world.ask(rerank=False, mode=Mode.DENSE, top_k=1)
    assert docs(result) == {"exact"}
    assert world.reranker.texts == []


async def test_rerank_without_a_reranker_is_an_error(world: World) -> None:
    retriever = Retriever(world.client, "kb", world.embedder, world.registry, world.authz)
    with pytest.raises(ValueError, match="no reranker"):
        await world.ask(retriever=retriever)


async def test_concurrent_requests_do_not_share_state(world: World) -> None:
    await world.add("open")
    world.allow("open")
    retriever = world.retriever()
    results = await asyncio.gather(*(world.ask(retriever=retriever) for _ in range(10)))
    assert all(docs(r) == {"open"} and r.stats.candidates_seen == 1 for r in results)


@pytest.mark.parametrize("query", ["", "!!!"])
async def test_a_query_without_words(world: World, query: str) -> None:
    await world.add("open")
    world.allow("open")
    assert docs(await world.ask(query, mode=Mode.SPARSE)) == set()


async def _revoke_after_first_check(world: World, doc_id: str) -> None:
    real = world.authz.check_many

    async def check(user: str, relation: str, objects: Sequence[str]) -> set[str]:
        allowed = await real(user, relation, objects)
        world.authz.viewable.discard(f"document:alpha/{doc_id}")
        return allowed

    world.authz.check_many = check  # type: ignore[method-assign]


@pytest.mark.parametrize("rerank", [False, True])
async def test_revocation_between_refill_rounds(world: World, rerank: bool) -> None:
    await world.add("early", text="retry retry policy policy", rank=1)
    for n in range(6):
        await world.add(f"denied{n}", text="retry policy x y")
    await world.add("late", text="retry policy a b c d e f g h", rank=2)
    world.allow("early", "late")
    await _revoke_after_first_check(world, "early")

    result = await world.ask(mode=Mode.DENSE, candidates=2, top_k=2, max_refills=10, rerank=rerank)

    assert result.stats.refills >= 1
    assert docs(result) == {"late"}
    assert not any("alpha/early" in t for t in world.reranker.texts)


async def test_revocation_without_reranking(world: World) -> None:
    await world.add("open")
    world.allow("open")
    await _revoke_after_first_check(world, "open")
    result = await world.ask(rerank=False)
    assert result.chunks == ()


@pytest.mark.parametrize("change", ["delete", "edit", "supersede"])
async def test_change_during_reranking(world: World, change: str) -> None:
    await world.add("doc")
    world.allow("doc")

    def apply() -> None:
        if change == "delete":
            del world.registry.served["alpha", "doc"]
        elif change == "edit":
            world.registry.served["alpha", "doc"] = "k2"
        else:
            world.registry.replaces["doc"] = "successor"
            world.allow("successor")

    world.reranker.on_score = apply
    result = await world.ask()
    assert result.chunks == ()
    assert result.stats.stale_dropped == 1


@pytest.mark.parametrize("rerank", [False, True])
async def test_the_registry_decides_what_is_superseded(world: World, rerank: bool) -> None:
    await world.add("old")  # payload still says ACTIVE
    await world.add("new")
    world.allow("old", "new")
    world.registry.replaces["old"] = "new"

    result = await world.ask(rerank=rerank)
    assert docs(result) == {"new"}
    assert not any("alpha/old" in t for t in world.reranker.texts)

    everything = await world.ask(rerank=rerank, include_superseded=True)
    assert {c.doc_id: c.superseded for c in everything.chunks} == {"old": True, "new": False}


@pytest.mark.parametrize("during", ["search", "rerank"])
async def test_cancelling_the_call_cancels_the_run(world: World, during: str) -> None:
    await world.add("open")
    world.allow("open")
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def hold() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait(5)

    if during == "rerank":
        world.reranker.on_score = hold
    else:

        async def stuck(tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
            started.set()
            await asyncio.sleep(5)
            return {}

        world.registry.servable = stuck  # type: ignore[method-assign]
    task = asyncio.create_task(world.ask())
    await started.wait()
    checks = len(world.authz.checks)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0.2)
    assert len(world.authz.checks) == checks, "the run went on after cancellation"


async def test_a_timeout_is_typed_and_ends_the_run(world: World) -> None:
    await world.add("open")
    world.allow("open")
    cancelled = asyncio.Event()

    async def stuck(tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    world.registry.servable = stuck  # type: ignore[method-assign]
    with pytest.raises(RetrievalTimeout):
        await world.ask(retriever=world.retriever(timeout_s=0.2))
    await asyncio.wait_for(cancelled.wait(), 1)


SECRET = "TOPSECRET"


@pytest.mark.parametrize(
    "payload",
    [{"heading_path": SECRET}, {"start_line": SECRET}, {"title": [SECRET]}],
    ids=["heading", "line", "title"],
)
async def test_a_malformed_point_does_not_quote_text(
    world: World, payload: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    await world.add("open", text=SECRET)
    world.allow("open")
    records, _ = await world.client.scroll("kb")
    await world.client.set_payload("kb", payload=payload, points=[records[0].id])

    with pytest.raises(RetrievalError) as raised:
        await world.ask(rerank=False)

    assert SECRET not in "".join(traceback.format_exception(raised.value))
    assert SECRET not in caplog.text


@pytest.mark.parametrize("failure", ["raises", "count", "type"])
async def test_a_reranker_failure_does_not_quote_text(
    world: World, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    await world.add("open", text=SECRET)
    world.allow("open")

    def score(query: str, texts: Sequence[str]) -> list[Any]:
        if failure == "raises":
            raise RuntimeError(f"bad input: {texts[0]}")
        return [] if failure == "count" else [texts[0]]

    world.reranker.score = score  # type: ignore[method-assign]
    with pytest.raises(RetrievalError, match="open-0") as raised:
        await world.ask()

    assert SECRET not in "".join(traceback.format_exception(raised.value))
    assert SECRET not in caplog.text


async def test_results_have_no_text_in_their_repr(world: World) -> None:
    await world.add("open", text=SECRET)
    world.allow("open")
    result = await world.ask()
    assert SECRET in result.chunks[0].text
    assert SECRET not in repr(result)
    with pytest.raises(ValidationError) as raised:
        RetrievedChunk.model_validate(result.chunks[0].model_dump() | {"start_line": SECRET})
    assert SECRET not in str(raised.value)


def test_fewer_candidates_than_top_k_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least top_k"):
        RetrievalConfig(top_k=10, candidates=9)
    assert RetrievalConfig(top_k=10, candidates=10).candidates == 10


async def test_unchanged_notices_every_kind_of_change(world: World) -> None:
    await world.add("open")
    world.allow("open")
    retriever = world.retriever()
    chunks = (await world.ask(retriever=retriever)).chunks
    assert chunks and await retriever.unchanged(ALICE, chunks)

    world.registry.replaces["open"] = "successor"
    assert await retriever.unchanged(ALICE, chunks), "the successor is not viewable"
    world.allow("successor")
    assert not await retriever.unchanged(ALICE, chunks)
    assert await retriever.unchanged(ALICE, chunks, include_superseded=True)
    world.registry.replaces.clear()

    world.registry.served["alpha", "open"] = "k2"
    assert not await retriever.unchanged(ALICE, chunks)
    del world.registry.served["alpha", "open"]
    assert not await retriever.unchanged(ALICE, chunks)
    world.registry.served["alpha", "open"] = "k1"

    stranger = Principal(tenant_id="beta", user_id="alice")
    assert not await retriever.unchanged(stranger, chunks)
    unversioned = [chunks[0].model_copy(update={"index_key": None})]
    assert not await retriever.unchanged(ALICE, unversioned)

    world.authz.viewable.clear()
    assert not await retriever.unchanged(ALICE, chunks)
    world.authz.fail.add("check")
    with pytest.raises(AuthzUnavailable):
        await retriever.unchanged(ALICE, chunks)


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_superseded_is_decided_per_caller(world: World, strategy: Strategy) -> None:
    await world.add("old")
    await world.add("new")
    world.allow("old")
    world.registry.replaces["old"] = "new"
    retriever = world.retriever()

    # The successor is not viewable: the old document is like any other current one.
    hidden = await world.ask(retriever=retriever, strategy=strategy)
    assert [(c.doc_id, c.superseded) for c in hidden.chunks] == [("old", False)]
    assert hidden.stats.stale_dropped == 0
    assert await retriever.replaced(ALICE, ["old"]) == ()

    world.allow("new")
    seen = await world.ask(retriever=retriever, strategy=strategy)
    assert docs(seen) == {"new"}
    (note,) = await retriever.replaced(ALICE, ["new"])
    assert (note.doc_id, note.replaced_by, note.title) == ("old", "new", "old")


async def test_a_chain_passes_through_a_document_the_caller_may_not_view(world: World) -> None:
    for doc_id in ("first", "second", "third"):
        await world.add(doc_id)
    world.allow("first", "third")
    world.registry.replaces.update(first="second", second="third")
    retriever = world.retriever()

    assert docs(await world.ask(retriever=retriever)) == {"third"}
    (note,) = await retriever.replaced(ALICE, ["third"])
    assert (note.doc_id, note.replaced_by) == ("first", "third")


async def test_a_note_needs_both_documents_to_be_viewable(world: World) -> None:
    await world.add("old")
    await world.add("new")
    world.registry.replaces["old"] = "new"
    for allowed in ("old", "new"):
        world.authz.viewable.clear()
        world.allow(allowed)
        assert await world.retriever().replaced(ALICE, ["new"]) == ()
    world.authz.fail.add("check")
    with pytest.raises(AuthzUnavailable):
        await world.retriever().replaced(ALICE, ["new"])


async def test_refused_documents_are_reported_and_nothing_else(world: World) -> None:
    await world.add("open")
    await world.add("secret")
    await world.add("old")
    await world.add("new")  # a successor the caller may not view is not a drop
    world.allow("open", "old")
    world.registry.replaces["old"] = "new"
    world.authz.viewable.discard("document:alpha/new")
    reported: list[tuple[Principal, tuple[str, ...]]] = []
    retriever = world.retriever(
        on_denied=lambda who, ids: reported.append((who, tuple(ids))),
    )
    result = await world.ask(retriever=retriever, strategy=Strategy.BATCH_CHECK)
    assert docs(result) == {"open", "old"}
    # "new" matched the search too, so it was a candidate and was refused as one.
    assert reported == [(ALICE, ("new", "secret"))]
    reported.clear()
    assert await retriever.unchanged(ALICE, result.chunks) and reported == []
    world.authz.viewable.discard("document:alpha/open")
    assert not await retriever.unchanged(ALICE, result.chunks)
    assert reported == [(ALICE, ("open",))]
