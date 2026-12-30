"""`python -m rbac_ingest corpus`: index the synthetic corpus into the local services."""

import argparse
import asyncio
import logging
import os
import sys
import time
from collections import Counter

from qdrant_client import AsyncQdrantClient

from rbac_ingest.embed import FastEmbedEmbedder
from rbac_ingest.indexer import Indexer
from rbac_ingest.registry import PostgresRegistry
from rbac_ingest.store import QdrantStore

DEFAULT_DSN = "postgresql://kb:kb_local@127.0.0.1:15432/kb"  # local throwaway credentials
DEFAULT_QDRANT = "http://127.0.0.1:16333"


async def ingest_corpus(collection: str, concurrency: int, max_chars: int, reconcile: bool) -> int:
    from rbac_corpus import build
    from rbac_parsing import PARSER_VERSION, chunk_document

    documents = build().documents
    client = AsyncQdrantClient(url=os.environ.get("QDRANT_URL", DEFAULT_QDRANT), timeout=30)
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


def main() -> int:
    parser = argparse.ArgumentParser(prog="rbac_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus", help="index the synthetic corpus")
    corpus.add_argument("--collection", default="kb_chunks")
    corpus.add_argument("--concurrency", type=int, default=4)
    corpus.add_argument("--max-chars", type=int, default=1600)
    corpus.add_argument(
        "--reconcile", action="store_true", help="afterwards, delete points that are not served"
    )
    args = parser.parse_args()
    if args.concurrency < 1 or args.max_chars < 1:
        parser.error("--concurrency and --max-chars must be at least 1")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    return asyncio.run(
        ingest_corpus(args.collection, args.concurrency, args.max_chars, args.reconcile)
    )


if __name__ == "__main__":
    sys.exit(main())
