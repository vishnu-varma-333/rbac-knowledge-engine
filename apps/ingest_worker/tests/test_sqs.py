"""What is particular to SQS and S3. The consumer's behaviour is in test_queue.py.

The Stubber tests check the requests against the AWS service models shipped with botocore.
Nothing here opens a connection to AWS, and nothing has run against real SQS or S3.
"""

import asyncio
import hashlib
import io
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import boto3
import psycopg
import pytest
from botocore.stub import ANY, Stubber
from psycopg import sql
from rbac_domain import DocumentSource, Tier
from rbac_index import DEFAULT_DSN
from rbac_index.queue import IngestQueue, QueueUnavailable
from rbac_ingest import Delivery, PostgresLedger, SqsIngestQueue
from rbac_ingest.__main__ import ingest_corpus, main

SECRET = "SECRET-BODY-4b1e"
QUEUE_URL = "https://sqs.test/000000000000/ingest"
DEAD_URL = "https://sqs.test/000000000000/ingest-dead"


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


async def receive(world: Any) -> Delivery:
    delivery = await world.queue.read("c", 0)
    assert delivery is not None
    return delivery  # type: ignore[no-any-return]


async def test_the_message_carries_no_document_text(sqs_world: Callable[[float], Any]) -> None:
    world = sqs_world(30)
    contract: IngestQueue = world.queue
    job = await contract.submit(doc(SECRET * 100_000))  # far over any SQS message limit
    (message,) = world.messages
    assert SECRET not in message["body"] and len(message["body"]) < 1024
    delivery = await receive(world)
    assert delivery.fields["job"] == job and delivery.attempts == 1
    restored = DocumentSource.model_validate_json(delivery.fields["document"])
    assert restored == doc(SECRET * 100_000)
    assert world.sqs.requested == [30]


async def test_a_later_submission_wins_in_any_delivery_order(
    sqs_world: Callable[[float], Any],
) -> None:
    world = sqs_world(30)
    await world.queue.submit(doc("old"))
    await world.queue.submit(doc("new"))
    world.messages.reverse()
    newer, older = await receive(world), await receive(world)
    assert await world.queue.is_current(doc("new"), int(newer.fields["seq"]))
    assert not await world.queue.is_current(doc("old"), int(older.fields["seq"]))


async def test_a_later_but_lower_revision_does_not_replace(
    sqs_world: Callable[[float], Any],
) -> None:
    world = sqs_world(30)
    await world.queue.submit(doc("five", 5))
    await world.queue.submit(doc("three", 3))
    assert await world.queue.is_current(doc("five", 5), 1)


@pytest.mark.parametrize("damage", ["gone", "altered", "other document", "foreign key", "junk"])
async def test_a_message_that_does_not_match_its_body_is_unusable(
    sqs_world: Callable[[float], Any], damage: str
) -> None:
    world = sqs_world(30)
    await world.queue.submit(doc(SECRET))
    (key,) = world.s3.objects
    (message,) = world.messages
    envelope = json.loads(message["body"])
    if damage == "gone":
        world.s3.objects.clear()
    elif damage == "altered":
        world.s3.objects[key] += b" "
    elif damage == "other document":
        other = doc(SECRET, doc_id="d2").model_dump_json().encode()
        world.s3.objects[key] = other
        envelope["sha256"] = hashlib.sha256(other).hexdigest()
        message["body"] = json.dumps(envelope)
    elif damage == "foreign key":
        envelope["key"] = "ingest/beta/another-job"
        world.s3.objects[("claims", envelope["key"])] = world.s3.objects[key]
        message["body"] = json.dumps(envelope)
    else:
        message["body"] = "not json"
    delivery = await receive(world)
    assert "document" not in delivery.fields
    await world.queue.dead_letter(delivery, "malformed message")
    assert world.messages == []
    assert world.dead == [{"reason": "malformed message", "attempts": "1", "body": message["body"]}]


async def test_a_storage_outage_leaves_the_message_queued(
    sqs_world: Callable[[float], Any], caplog: pytest.LogCaptureFixture
) -> None:
    from botocore.exceptions import ClientError

    world = sqs_world(0.05)
    await world.queue.submit(doc())
    working = world.s3.get_object

    def denied(**_: Any) -> Any:
        raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")

    world.s3.get_object = denied
    with pytest.raises(ClientError):
        await world.queue.read("c", 0)
    assert len(world.messages) == 1 and world.dead == []
    world.s3.get_object = working
    await asyncio.sleep(0.1)
    assert (await receive(world)).attempts == 2


async def test_a_late_ack_does_not_delete_a_redelivered_message(
    sqs_world: Callable[[float], Any],
) -> None:
    world = sqs_world(0.05)
    await world.queue.submit(doc())
    first = await receive(world)
    await asyncio.sleep(0.1)
    second = await receive(world)
    await world.queue.ack(first)
    assert len(world.messages) == 1
    await world.queue.ack(second)
    assert world.messages == []


async def test_a_slow_store_does_not_reorder_uploads(sqs_world: Callable[[float], Any]) -> None:
    world = sqs_world(30)
    store = world.s3.put_object

    def slow(**arguments: Any) -> None:
        if b"broad" in arguments["Body"]:
            time.sleep(0.2)
        store(**arguments)

    world.s3.put_object = slow
    first = asyncio.create_task(world.queue.submit(doc("broad")))
    await asyncio.sleep(0.05)
    await world.queue.submit(doc("narrow"))
    await first
    current = {}
    for _ in range(2):
        delivery = await receive(world)
        document = DocumentSource.model_validate_json(delivery.fields["document"])
        current[document.content] = await world.queue.is_current(
            document, int(delivery.fields["seq"])
        )
    assert current == {"broad": False, "narrow": True}


# --- The real client, stubbed ---


def clients() -> tuple[Any, Any]:
    fixed = {
        "region_name": "eu-west-1",
        "aws_access_key_id": "testing",
        "aws_secret_access_key": "testing",
    }
    return boto3.client("sqs", **fixed), boto3.client("s3", **fixed)


class OneLedger:
    async def setup(self) -> None:
        pass

    async def register(self, tenant_id: str, doc_id: str, revision: int) -> int:
        return 7

    async def latest(self, tenant_id: str, doc_id: str) -> tuple[int, int] | None:
        return None


def stubbed(sqs: Any, s3: Any) -> SqsIngestQueue:
    return SqsIngestQueue(
        sqs,
        s3,
        OneLedger(),
        queue_url=QUEUE_URL,
        dead_letter_url=DEAD_URL,
        bucket="claims",
        visibility_s=30,
    )


async def test_requests_match_the_aws_api() -> None:
    sqs, s3 = clients()
    body = doc(SECRET).model_dump_json().encode()
    envelope = json.dumps(
        {
            "job": "j1",
            "seq": 7,
            "tenant_id": "alpha",
            "doc_id": "d1",
            "key": "ingest/alpha/j1",
            "sha256": hashlib.sha256(body).hexdigest(),
        }
    )
    on_queue = {"QueueUrl": QUEUE_URL}
    with Stubber(sqs) as queue_stub, Stubber(s3) as bucket_stub:
        bucket_stub.add_response("put_object", {}, {"Bucket": "claims", "Key": ANY, "Body": body})
        queue_stub.add_response("send_message", {}, on_queue | {"MessageBody": ANY})
        queue_stub.add_response(
            "receive_message",
            {
                "Messages": [
                    {
                        "Body": envelope,
                        "ReceiptHandle": "r1",
                        "Attributes": {"ApproximateReceiveCount": "3"},
                    }
                ]
            },
            on_queue
            | {
                "MaxNumberOfMessages": 1,
                "WaitTimeSeconds": 20,
                "VisibilityTimeout": 30,
                "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            },
        )
        bucket_stub.add_response(
            "get_object",
            {"Body": io.BytesIO(body)},
            {"Bucket": "claims", "Key": "ingest/alpha/j1"},
        )
        handle = on_queue | {"ReceiptHandle": "r1"}
        queue_stub.add_response("change_message_visibility", {}, handle | {"VisibilityTimeout": 30})
        queue_stub.add_response(
            "send_message",
            {},
            {
                "QueueUrl": DEAD_URL,
                "MessageBody": envelope,
                "MessageAttributes": {
                    "reason": {"DataType": "String", "StringValue": "why"},
                    "attempts": {"DataType": "Number", "StringValue": "3"},
                },
            },
        )
        queue_stub.add_response("delete_message", {}, handle)
        queue_stub.add_response(
            "get_queue_attributes", {}, on_queue | {"AttributeNames": ["QueueArn"]}
        )

        queue = stubbed(sqs, s3)
        await queue.submit(doc(SECRET))
        delivery = await queue.read("c", 1.0)
        assert delivery is not None and delivery.attempts == 3
        assert delivery.fields["seq"] == "7" and delivery.fields["document"] == body.decode()
        await queue.heartbeat("c", delivery)
        await queue.dead_letter(delivery, "why")
        await queue.ready()
        queue_stub.assert_no_pending_responses()
        bucket_stub.assert_no_pending_responses()


@pytest.mark.parametrize("failing", ["put_object", "send_message"])
async def test_a_failed_submit_is_reported_without_detail(
    failing: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="rbac_ingest")
    sqs, s3 = clients()
    with Stubber(sqs) as queue_stub, Stubber(s3) as bucket_stub:
        if failing == "put_object":
            bucket_stub.add_client_error("put_object", "AccessDenied", "arn:aws:s3:::claims")
        else:
            bucket_stub.add_response("put_object", {})
            queue_stub.add_client_error("send_message", "QueueDoesNotExist", QUEUE_URL)
        with pytest.raises(QueueUnavailable) as raised:
            await stubbed(sqs, s3).submit(doc(SECRET))
    assert "claims" not in str(raised.value) and "sqs.test" not in str(raised.value)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("backend", ["sqs", "kafka"])
def test_the_worker_refuses_an_incomplete_queue_setting(
    backend: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KB_QUEUE_BACKEND", backend)
    for name in ("KB_SQS_QUEUE_URL", "KB_SQS_DLQ_URL", "KB_S3_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.argv", ["rbac_ingest", "worker"])
    with pytest.raises(SystemExit):
        main()
    assert "KB_QUEUE_BACKEND" in capsys.readouterr().err


async def test_the_corpus_loader_sends_the_qdrant_key(monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, Any] = {}

    class Stop(Exception):
        pass

    def client(**arguments: Any) -> Any:
        given.update(arguments)
        raise Stop

    monkeypatch.setenv("KB_QDRANT_API_KEY", "k-123")
    monkeypatch.setattr("rbac_ingest.__main__.AsyncQdrantClient", client)
    with pytest.raises(Stop):
        await ingest_corpus("c", 1, 1600, False)
    assert given["api_key"] == "k-123"


# --- The ledger on real PostgreSQL ---


@pytest.mark.integration
async def test_the_postgres_ledger_keeps_the_latest_submission() -> None:
    prefix = f"test_{uuid.uuid4().hex}"
    ledger = PostgresLedger(DEFAULT_DSN, prefix)
    try:
        await asyncio.gather(ledger.setup(), ledger.setup())
        assert await ledger.latest("alpha", "d1") is None
        first = await ledger.register("alpha", "d1", 3)
        second = await ledger.register("alpha", "d1", 3)
        third = await ledger.register("alpha", "d1", 2)
        await ledger.register("beta", "d1", 9)
        assert first < second < third
        assert await ledger.latest("alpha", "d1") == (second, 3)
        numbers = await asyncio.gather(*(ledger.register("alpha", "d2", 0) for _ in range(20)))
        assert await ledger.latest("alpha", "d2") == (max(numbers), 0)
    finally:
        async with await psycopg.AsyncConnection.connect(DEFAULT_DSN, autocommit=True) as conn:
            for kind, name in (("TABLE", "submissions"), ("SEQUENCE", "submission_seq")):
                await conn.execute(
                    sql.SQL(f"DROP {kind} IF EXISTS {{}}").format(
                        sql.Identifier(f"{prefix}_{name}")
                    )
                )
