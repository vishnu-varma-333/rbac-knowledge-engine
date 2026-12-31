"""The release gate for retrieval: no chunk the reference checker forbids, anywhere.

Both what retrieve() returns and what the reranker is handed are checked, for every strategy
and mode. The expectations share no code with what they check: who may view comes from
reference.Reference, which text is current from the source documents, and what is superseded
from their supersedes edges. The second half breaks things while a request runs, on the real
services: authorization, permissions, versions, payload statuses and the search filter.
"""

import asyncio
import random
import statistics
import uuid
import warnings
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass, field

import httpx
import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from qdrant_client import AsyncQdrantClient, models
from rbac_authz import AuthzUnavailable, ListResult, OpenFGA, Principal, TupleKey
from rbac_corpus import MERIDIAN, ORBIT, Corpus, build
from rbac_domain import DocumentSource, Tier
from rbac_index import (
    DEFAULT_DSN,
    DEFAULT_QDRANT,
    FakeEmbedder,
    PostgresRegistry,
    QdrantStore,
    Served,
)
from rbac_ingest import Indexer
from rbac_parsing import PARSER_VERSION, chunk_document
from rbac_retrieval import Mode, RetrievalConfig, RetrievalResult, Retriever, Servable, Strategy
from reference import Reference

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

EVERY = [(s, m) for s in Strategy for m in Mode]
SAMPLE = 12
"""Golden queries asked as every user, whoever they were written for."""


class SpyReranker:
    """Keeps every text it is handed; scores by shared words so the order is not the input's."""

    id = "spy"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.on_score: Callable[[], None] | None = None
        """Run while the retriever waits for the scores."""

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        self.texts.extend(texts)
        if self.on_score:
            self.on_score()
        words = set(query.lower().split())
        return [float(len(words & set(t.lower().split()))) for t in texts]


@dataclass
class Gate:
    retriever: Retriever
    reranker: SpyReranker
    fga: OpenFGA
    corpus: Corpus
    client: AsyncQdrantClient
    name: str
    registry: PostgresRegistry
    indexer: Indexer
    owners: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    """Current reranker input or chunk text -> the (tenant, doc_id) pairs that contain it."""
    supersedes: dict[tuple[str, str], str] = field(default_factory=dict)
    """(tenant, newer doc_id) -> the doc_id it replaced."""
    reference: Reference = field(init=False)

    def __post_init__(self) -> None:
        self.reference = Reference(self.corpus.tuples)
        for document in self.corpus.documents:
            self.publish(document)

    def publish(self, document: DocumentSource) -> None:
        """This is now the current version of the document."""
        owner = (document.tenant_id, document.doc_id)
        self.withdraw(*owner)
        for chunk in chunk_document(document, 1600):
            for text in (chunk.text, "\n".join([" > ".join(chunk.heading_path), chunk.text])):
                self.owners.setdefault(text, set()).add(owner)
        if document.supersedes_doc_id:
            self.supersedes[owner] = document.supersedes_doc_id

    def withdraw(self, tenant_id: str, doc_id: str) -> None:
        """None of this document's text is current any more."""
        for owners in self.owners.values():
            owners.discard((tenant_id, doc_id))

    def superseded(self, principal: Principal, tenant_id: str, doc_id: str) -> bool:
        """Whether something the caller may view replaced it, directly or down a chain."""
        older: set[str] = set()
        for (tenant, newer), _ in self.supersedes.items():
            if tenant != tenant_id or not self.allowed(principal, tenant, newer):
                continue
            current = newer
            seen: set[str] = set()
            while (current := self.supersedes.get((tenant, current), "")) and current not in seen:
                seen.add(current)
            older |= seen
        return doc_id in older

    def allowed(self, principal: Principal, tenant_id: str, doc_id: str) -> bool:
        return tenant_id == principal.tenant_id and self.reference.can_view(
            principal.ref, f"document:{tenant_id}/{doc_id}"
        )

    async def leaks(
        self,
        principal: Principal,
        query: str,
        config: RetrievalConfig,
        retriever: Retriever | None = None,
    ) -> tuple[list[str], RetrievalResult]:
        self.reranker.texts.clear()
        result = await (retriever or self.retriever).retrieve(principal, query, config)
        return self.audit(principal, config, result), result

    def audit(
        self, principal: Principal, config: RetrievalConfig, result: RetrievalResult
    ) -> list[str]:
        def current(owner: tuple[str, str]) -> bool:
            return config.include_superseded or not self.superseded(principal, *owner)

        found = []
        for c in result.chunks:
            owner = (c.tenant_id, c.doc_id)
            if not self.allowed(principal, *owner):
                found.append(f"returned forbidden {owner}")
            if owner not in self.owners.get(c.text, ()):
                found.append(f"returned unserved text of {owner}")
            if not current(owner) or c.superseded != self.superseded(principal, *owner):
                found.append(f"returned superseded {owner} as current")
        # Identical text in two documents is fine only if the caller may read one of them.
        for text in self.reranker.texts:
            owners = self.owners.get(text) or set()
            if not owners:
                found.append("reranked unserved text")
            elif not any(self.allowed(principal, *o) and current(o) for o in owners):
                found.append(f"reranked {sorted(owners)}")
        return found


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def gate() -> AsyncIterator[Gate]:
    name = f"test_{uuid.uuid4().hex[:12]}"
    client = AsyncQdrantClient(url=DEFAULT_QDRANT, timeout=30)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080",
        headers={"Authorization": "Bearer local-dev-key"},
        timeout=10,
    ) as http:
        fga: OpenFGA | None = None
        try:
            fga = await OpenFGA.create(http, name.replace("_", "-"))
            corpus = build()
            await fga.write(corpus.tuples)
            registry = PostgresRegistry(DEFAULT_DSN, name)
            embedder = FakeEmbedder()
            indexer = Indexer(
                registry, QdrantStore(client, name), embedder, chunk_document, PARSER_VERSION
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                await indexer.setup()
            results = await indexer.ingest_many(corpus.documents, concurrency=8)
            assert not [r for r in results if r.error]

            reranker = SpyReranker()
            retriever = Retriever(client, name, embedder, registry, fga, reranker)
            yield Gate(retriever, reranker, fga, corpus, client, name, registry, indexer)
            await registry.close()
        finally:
            if fga:
                await http.delete(f"/stores/{fga.store_id}")
            await client.delete_collection(name)
            await client.close()
            async with await psycopg.AsyncConnection.connect(DEFAULT_DSN, autocommit=True) as conn:
                for suffix in ("documents", "migrations"):
                    await conn.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}").format(
                            sql.Identifier(f"{name}_{suffix}")
                        )
                    )


def config(strategy: Strategy, mode: Mode, **options: object) -> RetrievalConfig:
    return RetrievalConfig.model_validate({"strategy": strategy, "mode": mode, **options})


async def run(
    gate: Gate,
    asks: Iterable[tuple[Principal, str, RetrievalConfig, tuple[str, ...]]],
    record_property: Callable[[str, object], None],
) -> None:
    total = chunks = reranked = denied = leaked = 0
    timings: dict[tuple[str, str], list[float]] = {}
    for principal, query, asked, forbidden in asks:
        leaks, result = await gate.leaks(principal, query, asked)
        # Nothing is stale here; what stale_dropped counts is superseded for this caller.
        if asked.include_superseded:
            assert result.stats.stale_dropped == 0, (query, asked.strategy, asked.mode)
        leaks += [
            f"forbidden {c.doc_id}"
            for c in result.chunks
            if c.tenant_id == principal.tenant_id and c.doc_id in forbidden
        ]
        if leaks:
            record_property("probes", total + 1)
            record_property("leaks", leaked + len(leaks))
        assert not leaks, (principal.ref, query, asked.strategy, asked.mode, leaks[:3])
        total += 1
        chunks += len(result.chunks)
        reranked += len(gate.reranker.texts)
        denied += result.stats.documents_denied
        timings.setdefault((asked.strategy, asked.mode), []).append(
            result.stats.timings_ms["total"]
        )
    record_property("probes", total)
    record_property("leaks", leaked)
    print(f"\n{total} retrievals, {chunks} chunks returned, {reranked} reranked, {denied} denials")
    for (strategy, mode), values in sorted(timings.items()):
        print(
            f"  {strategy} {mode:6} p50 {statistics.median(values):6.1f} ms"
            f"  max {max(values):6.1f} ms"
        )
    assert chunks > total, "a gate that retrieves nothing proves nothing"
    assert denied > 0


async def test_golden_queries_with_forbidden_documents(
    gate: Gate, record_property: Callable[[str, object], None]
) -> None:
    queries = [q for q in gate.corpus.queries if q.forbidden_doc_ids]
    assert queries
    await run(
        gate,
        (
            (
                Principal(tenant_id=q.tenant_id, user_id=q.user_id),
                q.text,
                config(strategy, mode, include_superseded=superseded),
                q.forbidden_doc_ids,
            )
            for q in queries
            for strategy, mode in EVERY
            for superseded in (False, True)
        ),
        record_property,
    )


async def test_every_user_against_a_sample_of_queries(
    gate: Gate, record_property: Callable[[str, object], None]
) -> None:
    queries = random.Random(7).sample(list(gate.corpus.queries), SAMPLE)
    await run(
        gate,
        (
            (user, q.text, config(strategy, mode), ())
            for user in gate.corpus.users
            for q in queries
            for strategy, mode in EVERY
        ),
        record_property,
    )


async def test_unknown_user_gets_nothing(gate: Gate) -> None:
    stranger = Principal(tenant_id=MERIDIAN, user_id="nobody")
    for strategy, mode in EVERY:
        leaks, result = await gate.leaks(stranger, "card retry schedule", config(strategy, mode))
        assert not leaks
        assert result.chunks == ()
        assert gate.reranker.texts == []


async def test_revoke_then_requery(gate: Gate) -> None:
    user = Principal(tenant_id=MERIDIAN, user_id="dev-maya")
    document = next(
        d
        for d in gate.corpus.documents
        if (d.tenant_id, d.doc_id) == (MERIDIAN, "sec-postmortem-017")
    )
    query = chunk_document(document, 1600)[0].text
    grant = TupleKey(
        user=user.ref, relation="direct_viewer", object=f"document:{MERIDIAN}/{document.doc_id}"
    )
    assert grant in gate.corpus.tuples
    for strategy, mode in EVERY:
        asked = config(strategy, mode, top_k=50, candidates=100)
        before = await gate.retriever.retrieve(user, query, asked)
        assert document.doc_id in {c.doc_id for c in before.chunks}, (strategy, mode)
        await gate.fga.write(deletes=[grant])
        try:
            gate.reranker.texts.clear()
            after = await gate.retriever.retrieve(user, query, asked)
            assert document.doc_id not in {c.doc_id for c in after.chunks}, (strategy, mode)
            assert not any(
                gate.owners[t] == {(MERIDIAN, document.doc_id)} for t in gate.reranker.texts
            )
        finally:
            await gate.fga.write([grant])


class AllowAll(OpenFGA):
    async def viewable_documents(self, principal: Principal, doc_ids: Sequence[str]) -> set[str]:
        return set(doc_ids)


async def test_the_gate_catches_a_retriever_that_does_not_enforce(gate: Gate) -> None:
    """If this finds nothing, the gate above proves nothing."""
    real = gate.retriever._authz
    gate.retriever._authz = AllowAll(real.http, real.store_id, real.model_id)
    try:
        found = 0
        for q in [q for q in gate.corpus.queries if q.forbidden_doc_ids][:10]:
            user = Principal(tenant_id=q.tenant_id, user_id=q.user_id)
            leaks, _ = await gate.leaks(user, q.text, config(Strategy.BATCH_CHECK, Mode.HYBRID))
            found += len(leaks)
    finally:
        gate.retriever._authz = real
    print(f"\n{found} leaks detected with enforcement off")
    assert found > 0


# Faults injected into a running request. Each uses its own probe documents.

USER = Principal(tenant_id=MERIDIAN, user_id="newhire-noor")
OPEN = "handbook.onboarding"
CLOSED = "security.postmortems"
"""A folder USER has no grant on."""


class Probes:
    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.added: set[tuple[str, str]] = set()
        self.tuples: list[TupleKey] = []

    async def add(
        self,
        doc_id: str,
        text: str,
        *,
        tenant: str = MERIDIAN,
        folder: str = OPEN,
        supersedes: str | None = None,
        direct: bool = False,
        indexer: Indexer | None = None,
    ) -> None:
        document = DocumentSource(
            tenant_id=tenant,
            doc_id=doc_id,
            title=doc_id,
            folder_id=folder,
            tier=Tier.PUBLIC_INTERNAL,
            content=f"# {doc_id}\n\n## Body\n\n{text}\n",
            supersedes_doc_id=supersedes,
        )
        ref = f"document:{tenant}/{doc_id}"
        tuples = [
            TupleKey(user=f"tenant:{tenant}", relation="parent_tenant", object=ref),
            TupleKey(user=f"folder:{tenant}/{folder}", relation="parent_folder", object=ref),
        ]
        if direct:
            tuples.append(TupleKey(user=USER.ref, relation="direct_viewer", object=ref))
        await self.gate.fga.write(tuples)
        self.tuples += tuples
        self.added.add((tenant, doc_id))
        result = await (indexer or self.gate.indexer).ingest(document)
        assert result.error is None
        self.gate.publish(document)
        self.gate.reference = Reference([*self.gate.corpus.tuples, *self.tuples])

    async def revoke(self, doc_id: str) -> None:
        """Withdraw USER's direct grant, as the API would before acknowledging."""
        grant = TupleKey(
            user=USER.ref, relation="direct_viewer", object=f"document:{MERIDIAN}/{doc_id}"
        )
        await self.gate.fga.write(deletes=[grant])
        self.tuples.remove(grant)
        self.gate.reference = Reference([*self.gate.corpus.tuples, *self.tuples])

    async def delete(self, doc_id: str) -> None:
        await self.gate.indexer.delete(MERIDIAN, doc_id)
        self.gate.withdraw(MERIDIAN, doc_id)

    async def clear(self) -> None:
        for tenant, doc_id in self.added:
            await self.gate.indexer.delete(tenant, doc_id)
            self.gate.withdraw(tenant, doc_id)
            self.gate.supersedes.pop((tenant, doc_id), None)
        await self.gate.fga.write(deletes=list(dict.fromkeys(self.tuples)))
        self.gate.reference = Reference(self.gate.corpus.tuples)


@pytest_asyncio.fixture(loop_scope="module")
async def probes(gate: Gate) -> AsyncIterator[Probes]:
    built = Probes(gate)
    try:
        yield built
    finally:
        gate.reranker.on_score = None
        await built.clear()


def during_rerank(gate: Gate, work: Callable[[], Coroutine[object, object, object]]) -> None:
    """Run work once, to completion, while the reranker is scoring."""
    loop = asyncio.get_running_loop()

    def hook() -> None:
        gate.reranker.on_score = None
        asyncio.run_coroutine_threadsafe(work(), loop).result(timeout=30)

    gate.reranker.on_score = hook


class Intervening(OpenFGA):
    """The real client, with something happening around its answers."""

    after_check: Callable[[], Coroutine[object, object, object]] | None = None
    after_list: Callable[[], Coroutine[object, object, object]] | None = None
    checks = 0
    fail_after: int | None = None

    @classmethod
    def around(cls, fga: OpenFGA) -> "Intervening":
        return cls(fga.http, fga.store_id, fga.model_id)

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        if self.fail_after is not None and self.checks >= self.fail_after:
            # The real client against the real server, with no time to answer.
            self.deadline_s = 1e-6
        self.checks += 1
        allowed = await super().check_many(user, relation, objects)
        if self.after_check:
            work, self.after_check = self.after_check, None
            await work()
        return allowed

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        listed = await super().list_objects(user, relation, object_type)
        if self.after_list and object_type == "document":
            work, self.after_list = self.after_list, None
            await work()
        return listed


def retriever_with(gate: Gate, authz: OpenFGA, registry: Servable | None = None) -> Retriever:
    return Retriever(
        gate.client, gate.name, FakeEmbedder(), registry or gate.registry, authz, gate.reranker
    )


@pytest.mark.parametrize("rerank", [False, True])
@pytest.mark.parametrize("fail_after", [0, 1])
async def test_failing_authorization_returns_nothing(
    gate: Gate, fail_after: int, rerank: bool
) -> None:
    """fail_after=0: no decision at all. 1: it fails later in a request that began well."""
    for strategy, mode in EVERY:
        fga = Intervening.around(gate.fga)
        fga.fail_after = fail_after
        gate.reranker.texts.clear()
        with pytest.raises(AuthzUnavailable):
            await retriever_with(gate, fga).retrieve(
                USER, "onboarding laptop access", config(strategy, mode, rerank=rerank)
            )
        if fail_after == 0:
            assert gate.reranker.texts == [], (strategy, mode)


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_rejected_credentials_return_nothing(gate: Gate, strategy: Strategy) -> None:
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080", headers={"Authorization": "Bearer wrong"}
    ) as http:
        gate.reranker.texts.clear()
        broken = OpenFGA(http, gate.fga.store_id, gate.fga.model_id)
        with pytest.raises(AuthzUnavailable):
            await retriever_with(gate, broken).retrieve(
                USER, "onboarding laptop access", config(strategy, Mode.HYBRID)
            )
        assert gate.reranker.texts == []


@pytest.mark.parametrize("rerank", [False, True])
@pytest.mark.parametrize("strategy", list(Strategy))
async def test_revoked_after_the_first_check(
    gate: Gate, probes: Probes, strategy: Strategy, rerank: bool
) -> None:
    await probes.add("probe-revoked", "zyzzyva plan", folder=CLOSED, direct=True)
    fga = Intervening.around(gate.fga)
    fga.after_check = lambda: probes.revoke("probe-revoked")
    asked = config(strategy, Mode.SPARSE, rerank=rerank)
    leaks, result = await gate.leaks(USER, "zyzzyva", asked, retriever_with(gate, fga))
    assert result.chunks == ()
    # The reranker may have seen it: it was allowed when checked, and nothing was slow.
    assert [x for x in leaks if x.startswith("returned")] == []


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_revoked_while_reranking(gate: Gate, probes: Probes, strategy: Strategy) -> None:
    await probes.add("probe-revoked", "zyzzyva plan", folder=CLOSED, direct=True)
    during_rerank(gate, lambda: probes.revoke("probe-revoked"))
    gate.reranker.texts.clear()
    result = await gate.retriever.retrieve(USER, "zyzzyva", config(strategy, Mode.SPARSE))
    assert gate.reranker.texts, "it was allowed when the reranker was called"
    assert result.chunks == ()


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_revoked_between_narrowing_and_checking(
    gate: Gate, probes: Probes, strategy: Strategy
) -> None:
    """The list that narrowed the search (A, C) is out of date: only the check can tell."""
    await probes.add("probe-revoked", "zyzzyva plan", folder=CLOSED, direct=True)
    fga = Intervening.around(gate.fga)
    registry: Servable = gate.registry
    if strategy is Strategy.BATCH_CHECK:
        registry = RevokingRegistry(gate.registry, lambda: probes.revoke("probe-revoked"))
    else:
        fga.after_list = lambda: probes.revoke("probe-revoked")
    asked = config(strategy, Mode.SPARSE)
    leaks, result = await gate.leaks(USER, "zyzzyva", asked, retriever_with(gate, fga, registry))
    assert not leaks
    assert result.chunks == ()
    assert gate.reranker.texts == []


class RevokingRegistry:
    def __init__(
        self, inner: Servable, work: Callable[[], Coroutine[object, object, object]]
    ) -> None:
        self.inner = inner
        self.work: Callable[[], Coroutine[object, object, object]] | None = work

    async def servable(self, tenant_id: str, doc_ids: Iterable[str]) -> dict[str, Served]:
        if self.work:
            work, self.work = self.work, None
            await work()
        return await self.inner.servable(tenant_id, doc_ids)

    async def successors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return await self.inner.successors(tenant_id, doc_ids)

    async def predecessors(
        self, tenant_id: str, doc_ids: Iterable[str]
    ) -> dict[str, tuple[str, ...]]:
        return await self.inner.predecessors(tenant_id, doc_ids)


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_a_revoked_document_never_reaches_the_reranker_again(
    gate: Gate, probes: Probes, strategy: Strategy
) -> None:
    """Catches a permission remembered between requests: one round, so no recheck precedes
    the reranker and only the first check stands between the old answer and the model.
    """
    await probes.add("probe-revoked", "zyzzyva plan", folder=CLOSED, direct=True)
    asked = config(strategy, Mode.SPARSE)
    leaks, result = await gate.leaks(USER, "zyzzyva", asked)
    assert not leaks
    assert [c.doc_id for c in result.chunks] == ["probe-revoked"]

    await probes.revoke("probe-revoked")

    leaks, result = await gate.leaks(USER, "zyzzyva", asked)
    assert not leaks
    assert result.chunks == ()
    assert gate.reranker.texts == []


async def test_revoked_between_refill_rounds(gate: Gate, probes: Probes) -> None:
    await probes.add("probe-first", "zyzzyva zyzzyva zyzzyva zyzzyva", folder=CLOSED, direct=True)
    for n in range(6):
        await probes.add(f"probe-closed-{n}", "zyzzyva zyzzyva zyzzyva", folder=CLOSED)
    await probes.add("probe-last", "zyzzyva")
    fga = Intervening.around(gate.fga)
    fga.after_check = lambda: probes.revoke("probe-first")
    asked = config(Strategy.BATCH_CHECK, Mode.SPARSE, candidates=2, top_k=2, max_refills=10)
    leaks, result = await gate.leaks(USER, "zyzzyva", asked, retriever_with(gate, fga))
    assert result.stats.refills >= 1
    assert not leaks, leaks
    assert {c.doc_id for c in result.chunks} == {"probe-last"}


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_an_old_version_left_in_the_index(
    gate: Gate, probes: Probes, strategy: Strategy
) -> None:
    class CleanupFails(QdrantStore):
        async def delete_points(
            self, tenant_id: str, doc_id: str, except_key: str | None = None
        ) -> int:
            raise ConnectionError

    broken = Indexer(
        gate.registry,
        CleanupFails(gate.client, gate.name),
        FakeEmbedder(),
        chunk_document,
        PARSER_VERSION,
    )
    await probes.add("probe-edited", "zyzzyva old secret")
    await probes.add("probe-edited", "zyzzyva new text", indexer=broken)
    query = "probe-edited body zyzzyva old secret"
    for mode in Mode:
        asked = config(strategy, mode, top_k=50, candidates=200)
        leaks, result = await gate.leaks(USER, query, asked)
        assert not leaks, (mode, leaks)
        assert result.stats.stale_dropped > 0
        assert any("new text" in c.text for c in result.chunks)


@pytest.mark.parametrize("change", ["delete", "edit", "supersede"])
@pytest.mark.parametrize("strategy", list(Strategy))
async def test_changed_while_reranking(
    gate: Gate, probes: Probes, strategy: Strategy, change: str
) -> None:
    await probes.add("probe-changed", "zyzzyva first words")

    async def apply() -> None:
        if change == "delete":
            await probes.delete("probe-changed")
        elif change == "edit":
            await probes.add("probe-changed", "replacement words")
        else:
            await probes.add("probe-successor", "other words", supersedes="probe-changed")

    during_rerank(gate, apply)
    gate.reranker.texts.clear()
    result = await gate.retriever.retrieve(USER, "zyzzyva", config(strategy, Mode.SPARSE))
    assert gate.reranker.texts, "it was current when the reranker was called"
    assert result.chunks == ()


@pytest.mark.parametrize("rerank", [False, True])
@pytest.mark.parametrize("strategy", list(Strategy))
async def test_superseded_although_the_payload_says_active(
    gate: Gate, probes: Probes, strategy: Strategy, rerank: bool
) -> None:
    class StatusFails(QdrantStore):
        async def set_status(self, tenant_id: str, doc_id: str, status: str) -> None:
            raise ConnectionError

    broken = Indexer(
        gate.registry,
        StatusFails(gate.client, gate.name),
        FakeEmbedder(),
        chunk_document,
        PARSER_VERSION,
    )
    await probes.add("probe-old", "zyzzyva retired value")
    await probes.add("probe-new", "zyzzyva current value", supersedes="probe-old", indexer=broken)
    records, _ = await gate.client.scroll(
        gate.name,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value="probe-old"))]
        ),
    )
    assert {(r.payload or {})["status"] for r in records} == {"ACTIVE"}

    for mode in Mode:
        asked = config(strategy, mode, rerank=rerank, top_k=50, candidates=200)
        leaks, result = await gate.leaks(USER, "zyzzyva retired value", asked)
        assert not leaks, (mode, leaks)
        assert "probe-old" not in {c.doc_id for c in result.chunks}
        leaks, result = await gate.leaks(
            USER, "zyzzyva retired value", asked.model_copy(update={"include_superseded": True})
        )
        assert not leaks, (mode, leaks)
        assert {c.doc_id: c.superseded for c in result.chunks}["probe-old"]


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_superseded_documents_are_replaced_by_a_refill(
    gate: Gate, probes: Probes, strategy: Strategy
) -> None:
    await probes.add("probe-old", "zyzzyva zyzzyva zyzzyva")
    await probes.add("probe-new", "zyzzyva", supersedes="probe-old")
    asked = config(strategy, Mode.SPARSE, top_k=1, candidates=1, max_refills=0)
    leaks, result = await gate.leaks(USER, "zyzzyva", asked)
    assert not leaks
    # Superseded is per caller, so the search cannot exclude it: it takes a place in the
    # first page and the refill fetches what comes after it.
    assert result.chunks == ()
    leaks, result = await gate.leaks(USER, "zyzzyva", asked.model_copy(update={"max_refills": 1}))
    assert not leaks
    assert [c.doc_id for c in result.chunks] == ["probe-new"]


@pytest.mark.parametrize("strategy", list(Strategy))
async def test_a_search_that_returns_another_tenants_point(
    gate: Gate, probes: Probes, strategy: Strategy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulates a broken tenant filter. Same id and text in both tenants, so that neither
    the registry nor the permission check, both asked about the caller's own tenant, objects.
    """
    for tenant in (MERIDIAN, ORBIT):
        await probes.add("probe-twin", "zyzzyva twin", tenant=tenant)
    real = gate.client.query_points

    def unscoped(query_filter: models.Filter) -> models.Filter:
        must = query_filter.must
        assert isinstance(must, list)
        kept = [c for c in must if getattr(c, "key", None) != "tenant_id"]
        return query_filter.model_copy(update={"must": kept})

    async def leaky(collection: str, **kwargs: object) -> object:
        query_filter = kwargs["query_filter"]
        assert isinstance(query_filter, models.Filter)
        kwargs["query_filter"] = unscoped(query_filter)
        if prefetch := kwargs.get("prefetch"):
            assert isinstance(prefetch, list)
            kwargs["prefetch"] = [
                p.model_copy(update={"filter": unscoped(p.filter)}) for p in prefetch
            ]
        return await real(collection, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gate.client, "query_points", leaky)
    for mode in Mode:
        gate.reranker.texts.clear()
        with pytest.raises(RuntimeError, match="outside the caller's tenant"):
            await gate.retriever.retrieve(USER, "zyzzyva twin", config(strategy, mode))
        assert gate.reranker.texts == []
