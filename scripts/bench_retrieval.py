"""Search latency of the three permission strategies, without reranking.

Needs `make up` and an index in the given collection (`make ingest` builds `kb_chunks`).
Run: uv run python scripts/bench_retrieval.py --collection kb_chunks
The strategies take turns on each query, so drift in machine load hits all three alike.
"""

import argparse
import asyncio
import os
import statistics
import time

import httpx
from qdrant_client import AsyncQdrantClient
from rbac_authz import OpenFGA, Principal
from rbac_corpus import build
from rbac_domain import Split
from rbac_index import DEFAULT_DSN, DEFAULT_QDRANT, FastEmbedEmbedder, PostgresRegistry
from rbac_retrieval import RetrievalConfig, Retriever, Strategy


async def main(collection: str, rounds: int) -> None:
    corpus = build()
    queries = [q for q in corpus.queries if q.split == Split.DEV]
    client = AsyncQdrantClient(url=os.environ.get("QDRANT_URL", DEFAULT_QDRANT), timeout=30)
    registry = PostgresRegistry(os.environ.get("KB_DSN", DEFAULT_DSN), prefix=collection)
    times: dict[Strategy, list[float]] = {s: [] for s in Strategy}
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080",
        headers={"Authorization": "Bearer local-dev-key"},
        timeout=10,
    ) as http:
        fga = await OpenFGA.create(http, "bench-retrieval")
        try:
            await fga.write(corpus.tuples)
            retriever = Retriever(client, collection, FastEmbedEmbedder(), registry, fga, None)
            for round_number in range(rounds + 1):
                for query in queries:
                    user = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
                    for strategy in Strategy:
                        config = RetrievalConfig(strategy=strategy, rerank=False)
                        started = time.perf_counter()
                        await retriever.retrieve(user, query.text, config)
                        if round_number:  # the first round only warms caches
                            times[strategy].append((time.perf_counter() - started) * 1000)
        finally:
            await http.delete(f"/stores/{fga.store_id}")
            await registry.close()
            await client.close()
    for strategy, values in times.items():
        p95 = statistics.quantiles(values, n=20)[-1]
        print(
            f"strategy {strategy.value}: p50 {statistics.median(values):.0f} ms, "
            f"p95 {p95:.0f} ms, {len(values)} searches"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", default="kb_chunks")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    asyncio.run(main(args.collection, args.rounds))
