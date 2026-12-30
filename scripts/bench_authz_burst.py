"""Every corpus user checked against every document at once, on a new store (cold) and again.

Needs `make up`. Run: uv run python scripts/bench_authz_burst.py
"""

import asyncio
import time

import httpx
from rbac_authz import AuthzUnavailable, OpenFGA
from rbac_corpus import build


async def main() -> None:
    corpus = build()
    documents = [f"document:{d.tenant_id}/{d.doc_id}" for d in corpus.documents]
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080",
        headers={"Authorization": "Bearer local-dev-key"},
        timeout=60,
    ) as http:
        fga = await OpenFGA.create(http, "bench")
        await fga.write(corpus.tuples)
        for label in ("cold", "warm"):
            started = time.perf_counter()
            try:
                await asyncio.gather(
                    *(fga.check_many(u.ref, "viewer", documents) for u in corpus.users)
                )
                result = "ok"
            except AuthzUnavailable as error:
                result = f"FAILED CLOSED ({error})"
            took = time.perf_counter() - started
            checks = len(corpus.users) * len(documents)
            print(f"{label}: {result}, {checks} checks in {took:.2f} s")


if __name__ == "__main__":
    asyncio.run(main())
