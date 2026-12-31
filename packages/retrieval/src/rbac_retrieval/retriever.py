"""Permission-checked retrieval as a LlamaIndex Workflow.

    plan -> search -> authorize -> rank
              ^___________|  (refill)

The order is the security property: a candidate is dropped unless the registry serves that
version and OpenFGA allows the document (and, by default, it is not superseded for this caller),
and only what is left reaches the reranker or the caller. All are asked again about whatever is
returned,
and about every candidate before reranking if refills took more than one round. A change that
lands after that last check is not seen. Any error ends the run with an exception, so there are
no partial results.

Events carry one mutable _Run. It holds document text, so it deliberately has no repr.

Superseded is decided per caller: a document is superseded for them only if OpenFGA lets them
view a served document that replaces it. To anyone else it is a current document like any
other, so that nothing about it hints at a successor. The search therefore cannot filter on
the payload status; superseded candidates are dropped after the check and replaced by a refill.

The stats count denied documents, so they are for operators: showing them to the caller would
reveal that restricted documents matched.
"""

import asyncio
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from typing import Protocol

from pydantic import ConfigDict
from qdrant_client import AsyncQdrantClient, models
from rbac_authz import AuthzUnavailable, OpenFGA, Principal
from rbac_index import Embedder, Embedding, Served
from workflows import Workflow, step
from workflows.errors import WorkflowTimeoutError
from workflows.events import Event, StartEvent, StopEvent

from rbac_retrieval.search import any_of, candidate_filter, search
from rbac_retrieval.types import (
    Reranker,
    RetrievalConfig,
    RetrievalError,
    RetrievalResult,
    RetrievalStats,
    RetrievalTimeout,
    RetrievedChunk,
    Strategy,
    SupersededNote,
)

LIST_DEADLINE_S = 2.5
"""OpenFGA ends ListObjects after 3 s by default and returns what it has without saying so.
An answer that took this long is treated as incomplete. Keep it below the server's deadline."""

MAX_NOTES = 10
"""A long chain of versions is cut to the nearest ones."""

OnDenied = Callable[[Principal, Collection[str]], None]
"""Told which documents OpenFGA refused during a call. Must not block or raise."""

_TIMINGS = ("embed", "scope", "search", "registry", "authz", "rerank", "total")


class Servable(Protocol):
    """The reader's half of rbac_index.Registry; see Registry.servable for the contract."""

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]: ...

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]: ...

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]: ...


def _all(successors: dict[str, tuple[str, ...]]) -> set[str]:
    return {doc_id for found in successors.values() for doc_id in found}


def _superseded(successors: dict[str, tuple[str, ...]], viewable: Collection[str]) -> set[str]:
    """For the caller who may view exactly `viewable` of the successors."""
    return {d for d, found in successors.items() if any(s in viewable for s in found)}


class _Run:
    """The state of one retrieve() call."""

    def __init__(self, principal: Principal, query: str, config: RetrievalConfig) -> None:
        self.principal = principal
        self.query = query
        self.config = config
        self.embedding: Embedding | None = None
        self.scope: models.Condition | None = None
        self.fell_back = False
        self.page: list[models.ScoredPoint] = []
        self.seen: list[models.ExtendedPointId] = []
        self.accepted: list[tuple[str, RetrievedChunk]] = []
        """(index_key, chunk) of what has passed both checks."""
        self.allowed: set[str] = set()
        self.denied: set[str] = set()
        self.retired: set[str] = set()
        """Documents dropped as superseded."""
        self.stale = 0
        self.rounds = 0
        self.exhausted = False
        self.started = time.perf_counter()
        self.timings = dict.fromkeys(_TIMINGS, 0.0)

    @contextmanager
    def timed(self, stage: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.timings[stage] += (time.perf_counter() - started) * 1000


class _RunEvent(Event):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    run: _Run


class _Search(_RunEvent):
    pass


class _Authorize(_RunEvent):
    pass


class _Rank(_RunEvent):
    pass


class Retriever:
    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        embedder: Embedder,
        registry: Servable,
        authz: OpenFGA,
        reranker: Reranker | None = None,
        *,
        list_deadline_s: float = LIST_DEADLINE_S,
        timeout_s: float = 60.0,
        on_denied: OnDenied | None = None,
    ) -> None:
        self._client = client
        self._collection = collection
        self._embedder = embedder
        self._registry = registry
        self._authz = authz
        self._reranker = reranker
        self._list_deadline_s = list_deadline_s
        self._on_denied = on_denied
        self._workflow = _RetrievalWorkflow(self, timeout=timeout_s)

    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        """Raises rbac_authz.AuthzUnavailable rather than returning unchecked content.

        Raises RetrievalError (RetrievalTimeout) for other failures that could quote text.
        Cancelling the call cancels the run; a reranker already in its thread finishes there.
        """
        if config.rerank and self._reranker is None:
            raise ValueError("config.rerank is set but this Retriever has no reranker")
        run = _Run(principal, query, config)
        handler = self._workflow.run(run=run)

        async def finished() -> RetrievalResult:
            result: RetrievalResult = await handler
            return result

        # Shielded: cancelling the await alone would leave the run going.
        waiter = asyncio.ensure_future(finished())
        try:
            return await asyncio.shield(waiter)
        except asyncio.CancelledError:
            await handler.cancel_run()
            with suppress(Exception):
                await waiter
            raise
        except WorkflowTimeoutError:
            pass
        finally:
            # Here and not in a step: the caller's context is what the observer may read.
            # Also after a failure, for what had been refused by then.
            self._report(principal, run.denied)
        raise RetrievalTimeout("retrieval timed out")

    def _report(self, principal: Principal, denied: Collection[str]) -> None:
        if denied and self._on_denied:
            self._on_denied(principal, tuple(sorted(denied)))

    async def unchanged(
        self,
        principal: Principal,
        chunks: Sequence[RetrievedChunk],
        *,
        include_superseded: bool = False,
        also: Collection[str] = (),
    ) -> bool:
        """Whether every chunk may still be used: viewable now, from the served version and
        (by default) not superseded for this caller. Documents in `also` must be viewable too.

        For a caller that held on to retrieved chunks, such as while a model wrote an answer.
        Raises rbac_authz.AuthzUnavailable when permission cannot be decided.
        """
        if not chunks:
            return True
        if any(chunk.tenant_id != principal.tenant_id for chunk in chunks):
            return False
        doc_ids = {chunk.doc_id for chunk in chunks}
        served = await self._registry.servable(principal.tenant_id, doc_ids)
        for chunk in chunks:
            entry = served.get(chunk.doc_id)
            if entry is None or entry.index_key != chunk.index_key:
                return False
        successors: dict[str, tuple[str, ...]] = {}
        flagged = {d for d in doc_ids if served[d].superseded}
        if flagged and not include_superseded:
            successors = await self._registry.successors(principal.tenant_id, flagged)
        # Permission last, so that it is the freshest answer.
        needed = doc_ids | set(also)
        allowed = await self._authz.viewable_documents(principal, sorted(needed | _all(successors)))
        self._report(principal, needed - allowed)
        return needed <= allowed and not _superseded(successors, allowed)

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        """What these documents replaced, of what the caller may view. A note needs both the
        old and the new document viewable now.

        Raises rbac_authz.AuthzUnavailable when permission cannot be decided, and
        RetrievalError when a title cannot be read.
        """
        tenant_id = principal.tenant_id
        if not doc_ids:
            return ()
        older = await self._registry.predecessors(tenant_id, set(doc_ids))
        pairs = [
            (distance, old, new)
            for new, found in older.items()
            for distance, old in enumerate(found)
        ]
        if not pairs:
            return ()
        asked = sorted({old for _, old, _ in pairs} | {new for _, _, new in pairs})
        # Checked before anything is read about an older document, so one the caller may not
        # view costs no lookup and cannot fail the request.
        allowed = await self._authz.viewable_documents(principal, asked)
        visible = {old for _, old, new in pairs if old in allowed and new in allowed}
        if not visible:
            return ()
        served = await self._registry.servable(tenant_id, visible)
        titles = await self._titles(tenant_id, {d: e.index_key for d, e in served.items()})
        # A title is shown only if its version is still the served one, and permission is
        # asked again last, so that it is the freshest answer.
        now = await self._registry.servable(tenant_id, set(titles))
        allowed = await self._authz.viewable_documents(principal, asked)
        notes: dict[str, SupersededNote] = {}
        for _, old, new in sorted(pairs):
            current = old in now and old in served and now[old].index_key == served[old].index_key
            if current and old in titles and old in allowed and new in allowed and old not in notes:
                notes[old] = SupersededNote(doc_id=old, title=titles[old], replaced_by=new)
        return tuple(notes.values())[:MAX_NOTES]

    async def _titles(self, tenant_id: str, keys: dict[str, str]) -> dict[str, str]:
        """{doc_id: title} of the served version of each."""
        titles: dict[str, str] = {}
        failure = None
        for doc_id, index_key in keys.items():
            wanted = {"tenant_id": tenant_id, "doc_id": doc_id, "index_key": index_key}
            try:
                records, _ = await self._client.scroll(
                    self._collection,
                    scroll_filter=models.Filter(
                        must=[
                            models.FieldCondition(key=k, match=models.MatchValue(value=v))
                            for k, v in wanted.items()
                        ]
                    ),
                    limit=1,
                    with_vectors=False,
                )
            except Exception as error:
                failure = type(error).__name__
                break
            for record in records:
                title = (record.payload or {}).get("title")
                if isinstance(title, str):
                    titles[doc_id] = title
        if failure:
            raise RetrievalError(f"reading titles failed: {failure}")
        return titles

    async def _plan(self, run: _Run) -> bool:
        """Embed the query and resolve the strategy's scope. False: nothing can be viewable."""
        with run.timed("embed"):
            run.embedding = await asyncio.to_thread(self._embedder.embed_query, run.query)
        with run.timed("scope"):
            if run.config.strategy is Strategy.LIST_OBJECTS:
                return await self._scope_to_documents(run)
            if run.config.strategy is Strategy.FOLDER:
                return await self._scope_to_folders(run)
        return True

    async def _scope_to_documents(self, run: _Run) -> bool:
        documents = await self._listed(run.principal, "viewer", "document")
        if documents is None:
            run.fell_back = True
            return True
        if not documents:
            return False
        run.scope = any_of("doc_id", documents)
        return True

    async def _scope_to_folders(self, run: _Run) -> bool:
        """Viewable folders OR documents granted directly.

        This trusts the payload folder_id to narrow, never to authorize. It misses a document
        whose OpenFGA parent_folder differs from that field (a move not yet re-indexed, or a
        second parent folder), even though a check on it would allow it.
        """
        folders, direct = await asyncio.gather(
            self._listed(run.principal, "viewer", "folder"),
            self._listed(run.principal, "direct_viewer", "document"),
        )
        if folders is None or direct is None:
            run.fell_back = True
            return True
        either: list[models.Condition] = [
            any_of(key, ids) for key, ids in (("folder_id", folders), ("doc_id", direct)) if ids
        ]
        if not either:
            return False
        run.scope = models.Filter(should=either)
        return True

    async def _listed(
        self, principal: Principal, relation: str, object_type: str
    ) -> set[str] | None:
        """Ids in the caller's tenant, or None if the list may be incomplete."""
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self._authz.deadline_s + 1):
                listed = await self._authz.list_objects(principal.ref, relation, object_type)
        except TimeoutError as error:
            raise AuthzUnavailable("list-objects deadline exceeded") from error
        if listed.possibly_truncated or time.perf_counter() - started >= self._list_deadline_s:
            return None
        prefix = f"{object_type}:{principal.tenant_id}/"
        return {o.removeprefix(prefix) for o in listed.objects if o.startswith(prefix)}

    async def _search(self, run: _Run) -> None:
        assert run.embedding is not None  # noqa: S101 - set by plan
        tenant_id = run.principal.tenant_id
        excluded = run.denied | run.retired
        query_filter = candidate_filter(tenant_id, run.config, run.scope, run.seen, excluded)
        failure = None
        with run.timed("search"):
            try:
                run.page = await search(
                    self._client,
                    self._collection,
                    run.embedding,
                    tenant_id,
                    run.config,
                    query_filter,
                )
            except Exception as error:
                # A client error can quote the response, and with it point payloads.
                failure = type(error).__name__
        if failure:
            raise RetrievalError(f"search failed: {failure}")
        run.rounds += 1
        run.exhausted = len(run.page) < run.config.candidates
        run.seen.extend(point.id for point in run.page)

    async def _authorize(self, run: _Run) -> bool:
        """Keep the page's served and allowed chunks. True: search again."""
        page, run.page = run.page, []
        tenant_id = run.principal.tenant_id
        candidates = [(point.payload or {}, point.score) for point in page]
        # Ids repeat between tenants, so the check below would pass for another tenant's text.
        if any(payload.get("tenant_id") != tenant_id for payload, _ in candidates):
            raise RuntimeError("search returned a point outside the caller's tenant")

        served = await self._served(run, {p["doc_id"] for p, _ in candidates})
        current = []
        for point, (payload, score) in zip(page, candidates, strict=True):
            entry = served.get(payload["doc_id"])
            if entry is None or entry.index_key != payload["index_key"]:
                run.stale += 1
            else:
                current.append((point.id, payload, score, entry))

        doc_ids = {p["doc_id"] for _, p, _, _ in current}
        successors = await self._successors(run, served, doc_ids - run.denied)
        unknown = doc_ids - run.allowed - run.denied
        # One check for both, so that a hidden successor costs no extra round trip.
        allowed: set[str] = set()
        if unknown or successors:
            allowed = await self._viewable(run, unknown | _all(successors))
            run.allowed |= allowed & unknown
            run.denied |= unknown - allowed
        replaced = _superseded(successors, allowed)

        for point_id, payload, score, entry in current:
            doc_id = payload["doc_id"]
            if doc_id not in run.allowed:
                continue
            if doc_id in replaced and not run.config.include_superseded:
                run.stale += 1
                run.retired.add(doc_id)
                continue
            chunk = _chunk(point_id, payload, score, entry, doc_id in replaced)
            run.accepted.append((entry.index_key, chunk))
        del run.accepted[run.config.candidates :]
        return (
            len(run.accepted) < run.config.candidates
            and not run.exhausted
            and run.rounds <= run.config.max_refills
        )

    async def _served(self, run: _Run, doc_ids: set[str]) -> dict[str, Served]:
        if not doc_ids:
            return {}
        with run.timed("registry"):
            return await self._registry.servable(run.principal.tenant_id, doc_ids)

    async def _successors(
        self, run: _Run, served: dict[str, Served], doc_ids: set[str]
    ) -> dict[str, tuple[str, ...]]:
        flagged = {d for d in doc_ids if d in served and served[d].superseded}
        if not flagged:
            return {}
        with run.timed("registry"):
            return await self._registry.successors(run.principal.tenant_id, flagged)

    async def _viewable(self, run: _Run, doc_ids: set[str]) -> set[str]:
        with run.timed("authz"):
            return await self._authz.viewable_documents(run.principal, sorted(doc_ids)) & doc_ids

    async def _recheck(
        self, run: _Run, chunks: list[tuple[str, RetrievedChunk]]
    ) -> list[tuple[str, RetrievedChunk]]:
        """Drop what has been revoked, deleted, edited or superseded since it was accepted."""
        doc_ids = {chunk.doc_id for _, chunk in chunks}
        if not doc_ids:
            return []
        served = await self._served(run, doc_ids)
        successors = await self._successors(run, served, doc_ids)
        # Permission last, so that it is the freshest answer.
        allowed = await self._viewable(run, doc_ids | _all(successors))
        run.denied |= doc_ids - allowed
        run.allowed -= doc_ids - allowed
        replaced = _superseded(successors, allowed)
        kept = []
        for index_key, chunk in chunks:
            if chunk.doc_id not in allowed:
                continue
            entry = served.get(chunk.doc_id)
            superseded = chunk.doc_id in replaced
            if (
                entry is None
                or entry.index_key != index_key
                or (superseded and not run.config.include_superseded)
            ):
                run.stale += 1
                continue
            kept.append((index_key, chunk.model_copy(update={"superseded": superseded})))
        return kept

    async def _rerank(
        self, run: _Run, chunks: list[tuple[str, RetrievedChunk]]
    ) -> list[tuple[str, RetrievedChunk]]:
        reranker = self._reranker
        assert reranker is not None  # noqa: S101 - checked by retrieve
        texts = ["\n".join([" > ".join(c.heading_path), c.text]) for _, c in chunks]
        scores: list[float] = []
        failure = None
        with run.timed("rerank"):
            try:
                raw = await asyncio.to_thread(reranker.score, run.query, texts)
                scores = [float(score) for score in raw]
                if len(scores) != len(texts):
                    failure = f"{len(scores)} scores for {len(texts)} texts"
            except Exception as error:
                # The message of a model error can quote its input.
                failure = type(error).__name__
        if failure:
            ids = ", ".join(chunk.chunk_id for _, chunk in chunks)
            raise RetrievalError(f"reranker {reranker.id} failed ({failure}) on chunks {ids}")
        ranked = sorted(zip(chunks, scores, strict=True), key=lambda pair: pair[1], reverse=True)
        return [(key, chunk.model_copy(update={"score": s})) for (key, chunk), s in ranked]

    async def _rank(self, run: _Run) -> RetrievalResult:
        starved = run.rounds > 0 and not run.exhausted and len(run.accepted) < run.config.candidates
        chunks = run.accepted
        if run.config.rerank and chunks:
            # Refills take long enough for the first round's answers to be out of date.
            if run.rounds > 1:
                chunks = await self._recheck(run, chunks)
            if chunks:
                chunks = await self._rerank(run, chunks)
        chunks = await self._recheck(run, chunks[: run.config.top_k])

        run.timings["total"] = (time.perf_counter() - run.started) * 1000
        stats = RetrievalStats(
            candidates_seen=len(run.seen),
            documents_checked=len(run.allowed | run.denied),
            documents_denied=len(run.denied),
            stale_dropped=run.stale,
            refills=max(run.rounds - 1, 0),
            starved=starved,
            fell_back=run.fell_back,
            timings_ms=run.timings,
        )
        return RetrievalResult(chunks=tuple(chunk for _, chunk in chunks), stats=stats)


def _chunk(
    point_id: models.ExtendedPointId,
    payload: models.Payload,
    score: float,
    entry: Served,
    superseded: bool,
) -> RetrievedChunk:
    computed = {"score": score, "superseded": superseded}
    chunk = None
    with suppress(KeyError, ValueError):
        chunk = RetrievedChunk.model_validate(
            computed
            | {
                name: payload[name]
                for name, field in RetrievedChunk.model_fields.items()
                if name not in computed and (name in payload or field.is_required())
            }
        )
    if chunk is None:
        raise RetrievalError(f"point {point_id} has a malformed payload")
    return chunk


class _RetrievalWorkflow(Workflow):
    def __init__(self, retriever: Retriever, *, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self._retriever = retriever

    @step
    async def plan(self, event: StartEvent) -> _Search | _Rank:
        run: _Run = event.run
        return _Search(run=run) if await self._retriever._plan(run) else _Rank(run=run)

    @step
    async def search(self, event: _Search) -> _Authorize:
        await self._retriever._search(event.run)
        return _Authorize(run=event.run)

    @step
    async def authorize(self, event: _Authorize) -> _Search | _Rank:
        again = await self._retriever._authorize(event.run)
        return _Search(run=event.run) if again else _Rank(run=event.run)

    @step
    async def rank(self, event: _Rank) -> StopEvent:
        return StopEvent(result=await self._retriever._rank(event.run))
