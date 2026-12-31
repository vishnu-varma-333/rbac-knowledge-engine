"""The consumer against an in-memory broker, the SQS adapter over fakes and real Redis."""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from rbac_domain import DocumentSource, IngestState, Tier
from rbac_index.queue import IngestQueue
from rbac_ingest import (
    Delivery,
    IngestConsumer,
    IngestResult,
    RedisIngestQueue,
    Rejection,
    SqsIngestQueue,
)
from redis.asyncio import Redis

REDIS_URL = "redis://127.0.0.1:16379"
RETRY = 0.2
SECRET = "SECRET-BODY-9f2c"


class MemoryBroker:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, str]] = {}
        self.pending: dict[str, tuple[str, float, int]] = {}
        self.dead: list[dict[str, str]] = []
        self.latest: dict[tuple[str, str], tuple[int, int]] = {}
        self.seq = 0

    async def reserve(self, document: DocumentSource) -> int:
        self.seq += 1
        key = (document.tenant_id, document.doc_id)
        if key not in self.latest or document.revision >= self.latest[key][1]:
            self.latest[key] = (self.seq, document.revision)
        return self.seq

    async def submit(self, document: DocumentSource, number: int | None = None) -> str:
        if number is None:
            number = await self.reserve(document)
        fields = {"job": uuid.uuid4().hex, "seq": str(number)}
        self.entries[str(number)] = fields | {"document": document.model_dump_json()}
        return fields["job"]

    async def setup(self) -> None:
        pass

    def _take(self, consumer: str, entry: str, count: int) -> Delivery:
        self.pending[entry] = (consumer, time.monotonic(), count)
        return Delivery(entry, self.entries[entry], count)

    async def read(self, consumer: str, block_s: float) -> Delivery | None:
        for entry in self.entries:
            if entry not in self.pending:
                return self._take(consumer, entry, 1)
        await asyncio.sleep(0.01)
        return None

    async def reclaim(self, consumer: str, idle_s: float) -> Delivery | None:
        for entry, (_, since, count) in self.pending.items():
            if time.monotonic() - since >= idle_s:
                return self._take(consumer, entry, count + 1)
        return None

    async def heartbeat(self, consumer: str, delivery: Delivery) -> None:
        self.pending[delivery.entry_id] = (consumer, time.monotonic(), delivery.attempts)

    async def ack(self, delivery: Delivery) -> None:
        self.pending.pop(delivery.entry_id, None)
        self.entries.pop(delivery.entry_id, None)

    async def dead_letter(self, delivery: Delivery, reason: str) -> None:
        self.dead.append(delivery.fields | {"reason": reason, "attempts": str(delivery.attempts)})
        await self.ack(delivery)

    async def is_current(self, document: DocumentSource, seq: int) -> bool:
        latest, revision = self.latest[(document.tenant_id, document.doc_id)]
        return (revision, latest) <= (document.revision, seq)


class FakeIndexer:
    """Applies the indexer's rules that matter to the queue, with scripted failures."""

    def __init__(self) -> None:
        self.served: dict[str, str] = {}
        self.revisions: dict[str, int] = {}
        self.calls = 0
        self.script: list[BaseException | Rejection | str] = []
        self.delay_s = 0.0

    async def ingest(
        self, doc: DocumentSource, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> IngestResult:
        self.calls += 1
        await asyncio.sleep(self.delay_s)

        def result(rejected: Rejection | None = None, error: str | None = None) -> IngestResult:
            state = IngestState.INGEST_FAILED if error or rejected else IngestState.INDEXED
            return IngestResult(doc.tenant_id, doc.doc_id, state, error=error, rejected=rejected)

        if doc.revision < self.revisions.get(doc.doc_id, 0):
            return result(Rejection.STALE, "stale")
        if still_current is not None and not await still_current():
            return result(Rejection.SUPERSEDED, "superseded")
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            if isinstance(step, Rejection):
                return result(step, "rejected")
            return result(error=step)
        self.served[doc.doc_id] = doc.content
        self.revisions[doc.doc_id] = doc.revision
        return result()


class Env:
    def __init__(self, queue: Any, dead: Callable[[], Awaitable[list[dict[str, str]]]]) -> None:
        self.queue = queue
        self.dead = dead
        self.indexer = FakeIndexer()

    def consumer(self, name: str = "c1", **options: Any) -> IngestConsumer:
        defaults: dict[str, Any] = {"retry_after_s": RETRY, "block_s": 0.01, "max_attempts": 3}
        return IngestConsumer(self.queue, self.indexer, name, **(defaults | options))

    async def outstanding(self) -> int:
        if isinstance(self.queue, SqsIngestQueue):
            return len(self.queue._sqs.queues[self.queue._queue_url])
        if isinstance(self.queue, MemoryBroker):
            return len(self.queue.entries)
        return int(await self.queue._redis.xlen(self.queue.stream))


def doc(content: str = "v1", revision: int = 0, doc_id: str = "d1") -> DocumentSource:
    return DocumentSource(
        tenant_id="alpha",
        doc_id=doc_id,
        title="t",
        folder_id="f",
        tier=Tier.PUBLIC_INTERNAL,
        content=content,
        revision=revision,
    )


@pytest.fixture(params=["memory", "sqs", pytest.param("redis", marks=pytest.mark.integration)])
async def env(request: pytest.FixtureRequest) -> AsyncIterator[Env]:
    if request.param == "memory":
        broker = MemoryBroker()

        async def dead() -> list[dict[str, str]]:
            return broker.dead

        yield Env(broker, dead)
        return
    if request.param == "sqs":
        world = request.getfixturevalue("sqs_world")(RETRY)

        async def dead_messages() -> list[dict[str, str]]:
            return world.dead  # type: ignore[no-any-return]

        yield Env(world.queue, dead_messages)
        return
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    queue = RedisIngestQueue(redis, stream=f"test:{uuid.uuid4().hex}")

    async def read_dead() -> list[dict[str, str]]:
        entries: Any = await redis.xrange(queue.dead_stream)
        return [fields for _, fields in entries]

    try:
        await queue.setup()
        await queue.setup()  # idempotent
        yield Env(queue, read_dead)
    finally:
        await redis.delete(*[k async for k in redis.scan_iter(f"{queue.stream}*")] or ["-"])
        await redis.aclose()


async def test_success_is_acknowledged_and_removed(env: Env) -> None:
    contract: IngestQueue = env.queue
    assert await contract.submit(doc())
    assert await env.consumer().step()
    assert env.indexer.served == {"d1": "v1"}
    assert await env.outstanding() == 0
    assert not await env.consumer().step()


async def test_a_failure_is_retried_after_a_pause(env: Env) -> None:
    env.indexer.script = ["write: ConnectionError"]
    await env.queue.submit(doc())
    consumer = env.consumer()
    await consumer.step()
    assert await env.outstanding() == 1
    assert not await consumer.step(), "not before the retry delay"
    await asyncio.sleep(RETRY * 1.5)
    assert await consumer.step()
    assert env.indexer.served == {"d1": "v1"} and await env.outstanding() == 0


@pytest.mark.parametrize("failure", ["write: ConnectionError", RuntimeError("registry down")])
async def test_retries_are_limited_then_dead_lettered(env: Env, failure: Any) -> None:
    env.indexer.script = [failure] * 3
    await env.queue.submit(doc(SECRET))
    for _ in range(3):
        assert await env.consumer().step()
        await asyncio.sleep(RETRY * 1.5)
    (dead,) = await env.dead()
    assert dead["attempts"] == "3" and SECRET not in dead["reason"]
    assert await env.outstanding() == 0 and env.indexer.calls == 3


async def test_an_invalid_document_is_not_retried(env: Env) -> None:
    env.indexer.script = [Rejection.INVALID]
    await env.queue.submit(doc())
    await env.consumer().step()
    assert len(await env.dead()) == 1 and await env.outstanding() == 0


async def test_a_dead_consumers_message_is_reclaimed(env: Env) -> None:
    env.indexer.script = [asyncio.CancelledError()]  # dies between delivery and ack
    await env.queue.submit(doc())
    with pytest.raises(asyncio.CancelledError):
        await env.consumer("dies").step()
    assert not await env.consumer("other").step()
    await asyncio.sleep(RETRY * 1.5)
    assert await env.consumer("other").step()
    assert env.indexer.served == {"d1": "v1"} and await env.outstanding() == 0


async def test_a_message_that_keeps_killing_workers_is_dead_lettered(env: Env) -> None:
    env.indexer.script = [asyncio.CancelledError()] * 3
    await env.queue.submit(doc())
    for n in range(3):
        with pytest.raises(asyncio.CancelledError):
            await env.consumer(f"c{n}").step()
        await asyncio.sleep(RETRY * 1.5)
    await env.consumer("last").step()
    assert env.indexer.calls == 3
    assert [d["reason"] for d in await env.dead()] == ["attempts exhausted"]


async def test_a_slow_job_is_not_taken_over(env: Env) -> None:
    env.indexer.delay_s = RETRY * 3
    await env.queue.submit(doc())
    slow = asyncio.create_task(env.consumer("slow").step())
    await asyncio.sleep(RETRY * 2)
    assert not await env.consumer("thief").step()
    await slow
    assert env.indexer.calls == 1


async def test_a_job_past_its_deadline_is_retried_then_dead_lettered(env: Env) -> None:
    env.indexer.delay_s = 30.0
    await env.queue.submit(doc())
    consumer = env.consumer(job_timeout_s=0.05, max_attempts=2)
    for _ in range(2):
        async with asyncio.timeout(5):
            assert await consumer.step()
        await asyncio.sleep(RETRY * 1.5)
    assert [d["reason"] for d in await env.dead()] == ["TimeoutError"]
    assert env.indexer.served == {} and await env.outstanding() == 0


@pytest.mark.parametrize("revision", [0, 4])
async def test_a_retry_never_overwrites_a_later_submission(env: Env, revision: int) -> None:
    """Also for equal revisions, which the indexer alone cannot order."""
    env.indexer.script = ["embed: TimeoutError"]
    consumer = env.consumer()
    await env.queue.submit(doc("old", revision))
    await consumer.step()
    await env.queue.submit(doc("new", revision))
    await consumer.step()
    await asyncio.sleep(RETRY * 1.5)
    await consumer.step()
    assert env.indexer.served == {"d1": "new"} and await env.outstanding() == 0
    assert await env.dead() == []


async def test_the_number_taken_at_acceptance_decides_not_the_order_of_sending(env: Env) -> None:
    """A slow earlier upload must not beat a later one: its folder may be broader."""
    earlier, later = await env.queue.reserve(doc("broad")), await env.queue.reserve(doc("narrow"))
    await env.queue.submit(doc("narrow"), later)
    await env.queue.submit(doc("broad"), earlier)
    consumer = env.consumer()
    while await consumer.step():
        pass
    assert env.indexer.served == {"d1": "narrow"} and await env.outstanding() == 0


async def test_a_lower_revision_does_not_revive_a_replaced_one(env: Env) -> None:
    for content, revision in (("old", 5), ("fix", 5), ("late", 3)):
        await env.queue.submit(doc(content, revision))
    consumer = env.consumer()
    while await consumer.step():
        pass
    assert env.indexer.served == {"d1": "fix"} and await env.outstanding() == 0


async def test_large_revisions_are_compared_exactly(env: Env) -> None:
    top = 2**62
    await env.queue.submit(doc("higher", top))
    await env.queue.submit(doc("lower", top - 1))
    consumer = env.consumer()
    while await consumer.step():
        pass
    assert env.indexer.served == {"d1": "higher"}


async def test_out_of_order_revisions(env: Env) -> None:
    await env.queue.submit(doc("five", 5))
    await env.queue.submit(doc("three", 3))
    await env.queue.submit(doc("unversioned", 0))
    consumer = env.consumer()
    while await consumer.step():
        pass
    assert env.indexer.served == {"d1": "five"} and await env.outstanding() == 0


async def test_redelivery_after_success_is_harmless(env: Env) -> None:
    await env.queue.submit(doc())
    acked = env.queue.ack
    env.queue.ack = lambda delivery: asyncio.sleep(0)  # dies before the ack
    await env.consumer().step()
    env.queue.ack = acked
    await asyncio.sleep(RETRY * 1.5)
    await env.consumer("c2").step()
    assert env.indexer.served == {"d1": "v1"} and await env.outstanding() == 0


async def test_logs_never_contain_document_content(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="rbac_ingest")
    env.indexer.script = [RuntimeError(SECRET), "write: X"]
    await env.queue.submit(doc(SECRET))
    for _ in range(3):
        await env.consumer().step()
        await asyncio.sleep(RETRY * 1.5)
    assert "d1" in caplog.text and SECRET not in caplog.text


async def test_run_stops(env: Env) -> None:
    await env.queue.submit(doc())
    stop = asyncio.Event()
    task = asyncio.create_task(env.consumer().run(stop))
    async with asyncio.timeout(5):
        while not env.indexer.served:  # noqa: ASYNC110 - the fake has no event
            await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 5)


@pytest.mark.parametrize(
    "env", [pytest.param("redis", marks=pytest.mark.integration)], indirect=True
)
async def test_a_malformed_message_is_dead_lettered_without_leaking(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    await env.queue._redis.xadd(env.queue.stream, {"job": "j", "seq": "1", "document": SECRET})
    await env.consumer().step()
    assert [d["reason"] for d in await env.dead()] == ["malformed message"]
    assert SECRET not in caplog.text
