"""Ingestion through Redis Streams: at-least-once delivery, retries and a dead-letter stream.

- A message is acknowledged (and deleted) only after the indexer has committed.
- A failed message stays pending; any consumer reclaims it once it has been idle for
  retry_after_s. That also recovers the messages of a consumer that died.
- A job is abandoned after job_timeout_s. A parser or model thread it started cannot be
  stopped and runs on, which the document size and chunk limits bound.
- After max_attempts deliveries, or at once if retrying cannot help, it moves to the
  dead-letter stream. Deliveries are counted by Redis, so crashing the worker counts too.
- Revisions cannot order unversioned (revision 0) documents, and a retry runs after newer
  messages. So each submission gets a sequence number when it is accepted, and the queue
  remembers the highest (revision, number) accepted per document. Any lower message is
  dropped; the indexer asks this under the document's lock. A submission that was numbered
  and then failed to be sent still counts, so it has to be uploaded again.

Messages carry the document. Nothing here logs more than ids and exception type names.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol

from rbac_domain import DocumentSource
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from rbac_ingest.indexer import IngestResult, Rejection

log = logging.getLogger("rbac_ingest")

DEFAULT_REDIS = "redis://127.0.0.1:16379"
DEFAULT_STREAM = "kb:ingest"
DEFAULT_GROUP = "indexers"

# Numbering and remembering the latest happen as one step. Revisions are compared as digit
# strings, since Lua numbers are not exact above 2^53.
_RESERVE = """
local n = redis.call('INCR', KEYS[1])
local held = redis.call('HGET', KEYS[2], ARGV[1])
if held then
  local revision = string.match(held, ':(%d+)$')
  if #revision > #ARGV[2] or (#revision == #ARGV[2] and revision > ARGV[2]) then
    return n
  end
end
redis.call('HSET', KEYS[2], ARGV[1], n .. ':' .. ARGV[2])
return n
"""


@dataclass(frozen=True)
class Delivery:
    entry_id: str
    fields: dict[str, str]
    attempts: int
    """Times Redis has handed this entry to a consumer, this one included."""


class Broker(Protocol):
    async def setup(self) -> None: ...

    async def read(self, consumer: str, block_s: float) -> Delivery | None:
        """A message nobody has had yet."""

    async def reclaim(self, consumer: str, idle_s: float) -> Delivery | None:
        """A delivered, unacknowledged message that has been left for idle_s."""

    async def heartbeat(self, consumer: str, delivery: Delivery) -> None:
        """Say the message is still being worked on."""

    async def ack(self, delivery: Delivery) -> None: ...

    async def dead_letter(self, delivery: Delivery, reason: str) -> None: ...

    async def is_current(self, document: DocumentSource, seq: int) -> bool:
        """False if a later submission makes this one obsolete."""


class RedisIngestQueue:
    """Implements rbac_index.queue.IngestQueue and the consumer's Broker.

    The client must be created with decode_responses=True.
    """

    def __init__(
        self, redis: Redis, stream: str = DEFAULT_STREAM, group: str = DEFAULT_GROUP
    ) -> None:
        self._redis: Any = redis
        self.stream = stream
        self.group = group
        self.dead_stream = f"{stream}:dead"
        self._seq_key = f"{stream}:seq"
        self._latest_key = f"{stream}:latest"

    async def reserve(self, document: DocumentSource) -> int:
        return int(
            await self._redis.eval(
                _RESERVE,
                2,
                self._seq_key,
                self._latest_key,
                f"{document.tenant_id}/{document.doc_id}",
                document.revision,
            )
        )

    async def submit(self, document: DocumentSource, number: int | None = None) -> str:
        if number is None:
            number = await self.reserve(document)
        job = uuid.uuid4().hex
        await self._redis.xadd(
            self.stream,
            {"job": job, "seq": str(number), "document": document.model_dump_json()},
        )
        return job

    async def setup(self) -> None:
        try:
            await self._redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    async def read(self, consumer: str, block_s: float) -> Delivery | None:
        try:
            answer = await self._redis.xreadgroup(
                self.group,
                consumer,
                {self.stream: ">"},
                count=1,
                block=max(1, int(block_s * 1000)),
            )
        except ResponseError as error:
            if "NOGROUP" not in str(error):
                raise
            await self.setup()  # the stream was removed
            return None
        if not answer:
            return None
        # One stream, one entry. RESP3 and RESP2 nest it differently.
        entries = answer[self.stream][0] if isinstance(answer, dict) else answer[0][1]
        return await self._delivery(*entries[0])

    async def reclaim(self, consumer: str, idle_s: float) -> Delivery | None:
        cursor = "0-0"
        while True:
            answer = await self._redis.xautoclaim(
                self.stream, self.group, consumer, int(idle_s * 1000), start_id=cursor, count=1
            )
            cursor, entries = answer[0], answer[1]
            for entry_id, fields in entries:
                if fields:
                    return await self._delivery(entry_id, fields)
            if cursor == "0-0":
                return None

    async def _delivery(self, entry_id: str, fields: dict[str, str]) -> Delivery:
        pending = await self._redis.xpending_range(
            self.stream, self.group, min=entry_id, max=entry_id, count=1
        )
        attempts = int(pending[0]["times_delivered"]) if pending else 1
        return Delivery(entry_id, fields, attempts)

    async def heartbeat(self, consumer: str, delivery: Delivery) -> None:
        # JUSTID resets the idle time without counting a delivery.
        await self._redis.xclaim(
            self.stream, self.group, consumer, 0, [delivery.entry_id], justid=True
        )

    async def ack(self, delivery: Delivery) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.xack(self.stream, self.group, delivery.entry_id)
            pipe.xdel(self.stream, delivery.entry_id)
            await pipe.execute()

    async def dead_letter(self, delivery: Delivery, reason: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.xadd(
                self.dead_stream,
                {**delivery.fields, "reason": reason, "attempts": str(delivery.attempts)},
            )
            pipe.xack(self.stream, self.group, delivery.entry_id)
            pipe.xdel(self.stream, delivery.entry_id)
            await pipe.execute()

    async def is_current(self, document: DocumentSource, seq: int) -> bool:
        latest = await self._redis.hget(self._latest_key, f"{document.tenant_id}/{document.doc_id}")
        if latest is None:
            return True
        latest_seq, _, revision = latest.partition(":")
        return (int(revision), int(latest_seq)) <= (document.revision, seq)


class Ingests(Protocol):
    """The part of Indexer used here."""

    async def ingest(
        self, doc: DocumentSource, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> IngestResult: ...


class IngestConsumer:
    """Takes one message at a time; run several for concurrency."""

    def __init__(
        self,
        broker: Broker,
        indexer: Ingests,
        name: str,
        *,
        max_attempts: int = 5,
        retry_after_s: float = 30.0,
        block_s: float = 1.0,
        job_timeout_s: float = 300.0,
    ) -> None:
        self._job_timeout_s = job_timeout_s
        self._broker = broker
        self._indexer = indexer
        self.name = name
        self._max_attempts = max_attempts
        self._retry_after_s = retry_after_s
        self._block_s = block_s

    async def step(self) -> bool:
        """Handle at most one message. Returns whether there was one."""
        delivery = await self._broker.reclaim(self.name, self._retry_after_s)
        if delivery is None:
            delivery = await self._broker.read(self.name, self._block_s)
        if delivery is None:
            return False
        await self._handle(delivery)
        return True

    async def run(self, stop: asyncio.Event) -> None:
        """Until stopped. The message in hand is finished first."""
        await self._broker.setup()
        failures = 0
        while not stop.is_set():
            try:
                await self.step()
                failures = 0
            except Exception as error:
                failures += 1
                log.error("consumer %s: %s", self.name, type(error).__name__)
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), min(0.5 * 2.0 ** min(failures, 10), 30.0))

    async def _handle(self, delivery: Delivery) -> None:
        job = delivery.fields.get("job", "?")
        if delivery.attempts > self._max_attempts:
            # Earlier attempts never got as far as deciding, e.g. the process died.
            await self._give_up(delivery, job, "attempts exhausted")
            return
        try:
            document = DocumentSource.model_validate_json(delivery.fields["document"])
            seq = int(delivery.fields["seq"])
        except (KeyError, ValueError):
            # The error text would repeat the input.
            await self._give_up(delivery, job, "malformed message")
            return
        ids = f"{document.tenant_id}/{document.doc_id}"
        try:
            async with self._beating(delivery), asyncio.timeout(self._job_timeout_s):
                result = await self._indexer.ingest(
                    document, lambda: self._broker.is_current(document, seq)
                )
        except Exception as error:
            await self._retry(delivery, job, ids, type(error).__name__)
            return
        if result.rejected in (Rejection.STALE, Rejection.SUPERSEDED):
            log.info("job %s %s dropped: %s", job, ids, result.rejected.value)
            await self._broker.ack(delivery)
        elif result.rejected is Rejection.INVALID:
            await self._give_up(delivery, job, result.error or "rejected")
        elif result.error:
            await self._retry(delivery, job, ids, result.error)
        else:
            log.info("job %s %s %s", job, ids, result.outcome.value)
            await self._broker.ack(delivery)

    async def _retry(self, delivery: Delivery, job: str, ids: str, reason: str) -> None:
        if delivery.attempts >= self._max_attempts:
            await self._give_up(delivery, job, reason)
            return
        log.warning("job %s %s attempt %s failed: %s", job, ids, delivery.attempts, reason)

    async def _give_up(self, delivery: Delivery, job: str, reason: str) -> None:
        log.error("job %s dead-lettered after %s: %s", job, delivery.attempts, reason)
        await self._broker.dead_letter(delivery, reason)

    @asynccontextmanager
    async def _beating(self, delivery: Delivery) -> AsyncIterator[None]:
        """Keep a long job from being reclaimed while it runs."""

        async def beat() -> None:
            while True:
                await asyncio.sleep(self._retry_after_s / 3)
                try:
                    await self._broker.heartbeat(self.name, delivery)
                except Exception as error:
                    log.warning("heartbeat failed: %s", type(error).__name__)

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
