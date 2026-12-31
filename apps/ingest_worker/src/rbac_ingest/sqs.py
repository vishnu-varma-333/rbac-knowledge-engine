"""Ingestion through Amazon SQS, with the document itself in S3 (a claim check).

It keeps the rules of the Redis queue (queue.py) on a standard SQS queue:

- A message is deleted only after the indexer has committed. Until then SQS hides it for
  visibility_s, which the consumer's heartbeat keeps extending, then hands it out again.
- A standard queue may deliver twice and in any order. Nothing here relies on its order:
  every submission is numbered in a SubmissionLedger, and the indexer drops, under the
  document's lock, one that a later submission replaces.
- Deliveries are counted by SQS (ApproximateReceiveCount). The consumer dead-letters after
  max_attempts; the queue's redrive policy is the backstop and must allow more receives.
- A message holds ids, the object key and a checksum, never document text. A body that
  does not match them is treated as a malformed message.

Bodies are not deleted on acknowledgement: a message delivered twice, or redriven from the
dead-letter queue, still needs its body. The bucket expires them. That must be later than
the two queues' retention added together, since dead_letter() sends a new message.

Accepting is three steps (number, store, send). The number comes first, when the upload is
accepted, so a slow store or send cannot make an older upload look newer. The ledger keeps
the highest (revision, number) per document. If storing or sending then fails, the caller
has to submit again: earlier submissions still queued are dropped, so the previously served
version stays until that happens. Old never replaces new.
"""

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from typing import Any

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, ValidationError
from rbac_domain import DocumentSource
from rbac_index.queue import QueueUnavailable

from rbac_ingest.ledger import SubmissionLedger
from rbac_ingest.queue import Delivery

log = logging.getLogger("rbac_ingest")

KEY_PREFIX = "ingest/"
MAX_WAIT_S = 20
"""The longest SQS long poll."""


def client_config() -> Config:
    # The read timeout must outlast a long poll.
    return Config(
        connect_timeout=5,
        read_timeout=MAX_WAIT_S + 10,
        retries={"max_attempts": 3, "mode": "standard"},
    )


class Envelope(BaseModel):
    """The message on the wire."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    job: str
    seq: int
    tenant_id: str
    doc_id: str
    key: str
    sha256: str


class SqsIngestQueue:
    """Implements rbac_index.queue.IngestQueue and the consumer's Broker.

    The clients are boto3's, which block, so every call runs in a thread.
    """

    def __init__(
        self,
        sqs: Any,
        s3: Any,
        ledger: SubmissionLedger,
        *,
        queue_url: str,
        dead_letter_url: str,
        bucket: str,
        visibility_s: float = 30.0,
        wait_s: int = MAX_WAIT_S,
    ) -> None:
        """visibility_s is the consumer's retry_after_s: its heartbeat runs at a third of it."""
        if not 0 <= wait_s <= MAX_WAIT_S:
            raise ValueError(f"wait_s must be between 0 and {MAX_WAIT_S}")
        self._sqs = sqs
        self._s3 = s3
        self._ledger = ledger
        self._queue_url = queue_url
        self._dead_url = dead_letter_url
        self._bucket = bucket
        self._visibility = max(1, round(visibility_s))
        self._wait = wait_s

    async def _call(self, method: Callable[..., Any], **arguments: Any) -> Any:
        return await asyncio.to_thread(method, **arguments)

    async def reserve(self, document: DocumentSource) -> int:
        return await self._ledger.register(document.tenant_id, document.doc_id, document.revision)

    async def submit(self, document: DocumentSource, number: int | None = None) -> str:
        if number is None:
            number = await self.reserve(document)
        job = uuid.uuid4().hex
        body = document.model_dump_json().encode()
        key = f"{KEY_PREFIX}{document.tenant_id}/{job}"
        try:
            await self._call(self._s3.put_object, Bucket=self._bucket, Key=key, Body=body)
            envelope = Envelope(
                job=job,
                seq=number,
                tenant_id=document.tenant_id,
                doc_id=document.doc_id,
                key=key,
                sha256=hashlib.sha256(body).hexdigest(),
            )
            await self._call(
                self._sqs.send_message,
                QueueUrl=self._queue_url,
                MessageBody=envelope.model_dump_json(),
            )
        except (BotoCoreError, ClientError) as error:
            # The library's text can name buckets and accounts.
            raise QueueUnavailable(type(error).__name__) from None
        return job

    async def setup(self) -> None:
        await self._ledger.setup()

    async def ready(self) -> None:
        """Raises unless the queue answers."""
        await self._call(
            self._sqs.get_queue_attributes,
            QueueUrl=self._queue_url,
            AttributeNames=["QueueArn"],
        )

    async def reclaim(self, consumer: str, idle_s: float) -> Delivery | None:
        """Nothing to do: SQS hands an abandoned message out again through read()."""
        return None

    async def read(self, consumer: str, block_s: float) -> Delivery | None:
        """Long polls for wait_s whatever block_s is: shorter polls only cost more requests."""
        answer = await self._call(
            self._sqs.receive_message,
            QueueUrl=self._queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=self._wait,
            VisibilityTimeout=self._visibility,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        messages = answer.get("Messages")
        if not messages:
            return None
        message = messages[0]
        attempts = int(message.get("Attributes", {}).get("ApproximateReceiveCount", 1))
        return Delivery(message["ReceiptHandle"], await self._fields(message["Body"]), attempts)

    async def _fields(self, raw: str) -> dict[str, str]:
        """Without a "document" the consumer dead-letters the message as malformed.

        Any other failure to fetch the body raises: the message comes back later.
        """
        fields = {"envelope": raw}
        try:
            envelope = Envelope.model_validate_json(raw)
        except ValidationError:
            return fields
        fields |= {"job": envelope.job, "seq": str(envelope.seq)}
        # A forged message must not make the worker read some other object.
        if envelope.key != f"{KEY_PREFIX}{envelope.tenant_id}/{envelope.job}":
            return fields
        try:
            found = await self._call(self._s3.get_object, Bucket=self._bucket, Key=envelope.key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "NoSuchKey":
                raise
            log.error("job %s: its body is gone", envelope.job)
            return fields
        body: bytes = await asyncio.to_thread(found["Body"].read)
        if hashlib.sha256(body).hexdigest() != envelope.sha256:
            return fields
        try:
            document = DocumentSource.model_validate_json(body)
        except ValidationError:
            return fields
        if (document.tenant_id, document.doc_id) != (envelope.tenant_id, envelope.doc_id):
            return fields
        return fields | {"document": body.decode()}

    async def heartbeat(self, consumer: str, delivery: Delivery) -> None:
        await self._call(
            self._sqs.change_message_visibility,
            QueueUrl=self._queue_url,
            ReceiptHandle=delivery.entry_id,
            VisibilityTimeout=self._visibility,
        )

    async def ack(self, delivery: Delivery) -> None:
        await self._call(
            self._sqs.delete_message,
            QueueUrl=self._queue_url,
            ReceiptHandle=delivery.entry_id,
        )

    async def dead_letter(self, delivery: Delivery, reason: str) -> None:
        # Send first: a crash in between leaves a duplicate, not a lost message.
        await self._call(
            self._sqs.send_message,
            QueueUrl=self._dead_url,
            MessageBody=delivery.fields["envelope"],
            MessageAttributes={
                "reason": {"DataType": "String", "StringValue": reason[:256] or "unknown"},
                "attempts": {"DataType": "Number", "StringValue": str(delivery.attempts)},
            },
        )
        await self.ack(delivery)

    async def is_current(self, document: DocumentSource, seq: int) -> bool:
        latest = await self._ledger.latest(document.tenant_id, document.doc_id)
        if latest is None:
            return True
        latest_seq, revision = latest
        return (revision, latest_seq) <= (document.revision, seq)
