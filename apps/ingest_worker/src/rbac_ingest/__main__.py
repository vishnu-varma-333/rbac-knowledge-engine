"""`python -m rbac_ingest corpus` indexes the synthetic corpus into the local services;
`python -m rbac_ingest worker` consumes the ingestion queue: the Redis stream, or SQS with
KB_QUEUE_BACKEND=sqs (then KB_SQS_QUEUE_URL, KB_SQS_DLQ_URL and KB_S3_BUCKET are required).

The worker reads the same environment as the API: KB_COLLECTION, KB_INGEST_STREAM,
KB_ACL_PREFIX, KB_DSN, KB_REDIS_URL, QDRANT_URL, KB_QDRANT_API_KEY and the KB_OPENFGA_* settings."""

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
import time
import uuid
from collections import Counter

from qdrant_client import AsyncQdrantClient
from rbac_index import DEFAULT_COLLECTION, DEFAULT_DSN, DEFAULT_QDRANT
from rbac_index.embed import FastEmbedEmbedder
from rbac_index.registry import PostgresRegistry
from rbac_index.store import QdrantStore
from redis.asyncio import Redis

from rbac_ingest.indexer import Indexer, Publication
from rbac_ingest.queue import (
    DEFAULT_REDIS,
    DEFAULT_STREAM,
    Broker,
    IngestConsumer,
    RedisIngestQueue,
)


def qdrant_client() -> AsyncQdrantClient:
    return AsyncQdrantClient(
        url=os.environ.get("QDRANT_URL", DEFAULT_QDRANT),
        api_key=os.environ.get("KB_QDRANT_API_KEY") or None,
        timeout=30,
    )


async def ingest_corpus(collection: str, concurrency: int, max_chars: int, reconcile: bool) -> int:
    from rbac_corpus import build
    from rbac_parsing import PARSER_VERSION, chunk_document

    documents = build().documents
    client = qdrant_client()
    try:
        indexer = Indexer(
            # The table name follows the collection, so fingerprints always describe it.
            PostgresRegistry(os.environ.get("KB_DSN", DEFAULT_DSN), prefix=collection),
            QdrantStore(client, collection),
            FastEmbedEmbedder(),
            chunk_document,
            PARSER_VERSION,
            max_chars,
        )
        await indexer.setup()
        started = time.perf_counter()
        results = await indexer.ingest_many(documents, concurrency)
        seconds = time.perf_counter() - started
        removed = await indexer.reconcile() if reconcile else None
    finally:
        await client.close()

    counts = Counter(r.outcome.value for r in results)
    print(f"documents: {len(results)}")
    for outcome, count in sorted(counts.items()):
        print(f"  {outcome}: {count}")
    print(f"chunks: {sum(r.chunk_count for r in results)}")
    print(f"seconds: {seconds:.2f}")
    if removed is not None:
        print(f"unserved points removed: {removed}")
    for r in results:
        if r.warning:
            print(f"WARNING {r.tenant_id}/{r.doc_id} {r.warning}", file=sys.stderr)
    failed = [r for r in results if r.error]
    for r in failed:
        print(f"FAILED {r.tenant_id}/{r.doc_id} {r.error}", file=sys.stderr)
    return 1 if failed else 0


async def work(args: argparse.Namespace) -> int:
    # Permissions follow each version the worker publishes.
    from rbac_acl.worker import service_from_env

    client = qdrant_client()
    redis = Redis.from_url(os.environ.get("KB_REDIS_URL", DEFAULT_REDIS), decode_responses=True)
    try:
        async with service_from_env(args.acl_prefix) as acl:
            await consume(args, client, redis, acl)
    finally:
        await redis.aclose()
        await client.close()
    return 0


async def consume(
    args: argparse.Namespace, client: AsyncQdrantClient, redis: Redis, publication: Publication
) -> None:
    from rbac_parsing import PARSER_VERSION, chunk_document

    indexer = Indexer(
        PostgresRegistry(os.environ.get("KB_DSN", DEFAULT_DSN), prefix=args.collection),
        QdrantStore(client, args.collection),
        FastEmbedEmbedder(),
        chunk_document,
        PARSER_VERSION,
        args.max_chars,
        publication=publication,
    )
    await indexer.setup()
    queue: Broker
    if os.environ.get("KB_QUEUE_BACKEND", "redis") == "sqs":
        queue = sqs_queue(args)
    else:
        queue = RedisIngestQueue(redis, args.stream)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    process = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    consumers = [
        IngestConsumer(
            queue,
            indexer,
            f"{process}-{n}",
            max_attempts=args.max_attempts,
            retry_after_s=args.retry_after,
        )
        for n in range(args.concurrency)
    ]
    await asyncio.gather(*(consumer.run(stop) for consumer in consumers))


def sqs_queue(args: argparse.Namespace) -> Broker:
    import boto3

    from rbac_ingest.ledger import PostgresLedger
    from rbac_ingest.sqs import SqsIngestQueue, client_config

    return SqsIngestQueue(
        boto3.client("sqs", config=client_config()),
        boto3.client("s3", config=client_config()),
        PostgresLedger(os.environ.get("KB_DSN", DEFAULT_DSN), prefix=args.collection),
        queue_url=os.environ["KB_SQS_QUEUE_URL"],
        dead_letter_url=os.environ["KB_SQS_DLQ_URL"],
        bucket=os.environ["KB_S3_BUCKET"],
        visibility_s=args.retry_after,
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="rbac_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus", help="index the synthetic corpus")
    collection = os.environ.get("KB_COLLECTION") or DEFAULT_COLLECTION
    corpus.add_argument("--collection", default=collection)
    corpus.add_argument("--concurrency", type=int, default=4)
    corpus.add_argument("--max-chars", type=int, default=1600)
    corpus.add_argument(
        "--reconcile", action="store_true", help="afterwards, delete points that are not served"
    )
    worker = commands.add_parser("worker", help="index documents from the queue")
    worker.add_argument("--collection", default=collection)
    worker.add_argument("--stream", default=os.environ.get("KB_INGEST_STREAM") or DEFAULT_STREAM)
    worker.add_argument("--acl-prefix", default=os.environ.get("KB_ACL_PREFIX") or "acl")
    worker.add_argument("--concurrency", type=int, default=2)
    worker.add_argument("--max-chars", type=int, default=1600)
    worker.add_argument("--max-attempts", type=int, default=5)
    worker.add_argument(
        "--retry-after", type=float, default=30.0, help="seconds before a message is retried"
    )
    args = parser.parse_args()
    if args.concurrency < 1 or args.max_chars < 1:
        parser.error("--concurrency and --max-chars must be at least 1")
    if args.command == "worker":
        if args.max_attempts < 1 or args.retry_after <= 0:
            parser.error("--max-attempts and --retry-after must be positive")
        backend = os.environ.get("KB_QUEUE_BACKEND", "redis")
        if backend not in ("redis", "sqs"):
            parser.error("KB_QUEUE_BACKEND must be redis or sqs")
        needed = ("KB_SQS_QUEUE_URL", "KB_SQS_DLQ_URL", "KB_S3_BUCKET")
        if backend == "sqs" and not all(os.environ.get(name) for name in needed):
            parser.error(f"KB_QUEUE_BACKEND=sqs needs {', '.join(needed)}")
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        return asyncio.run(work(args))
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    return asyncio.run(
        ingest_corpus(args.collection, args.concurrency, args.max_chars, args.reconcile)
    )


if __name__ == "__main__":
    sys.exit(main())
