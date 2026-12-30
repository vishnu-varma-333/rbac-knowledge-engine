# Measured results

Only numbers that were actually measured, each with its command. Apple M2, local Docker, OpenFGA 1.23.1.

## Phase 1 (2026-12-30)
| Check | Result | Command |
|---|---|---|
| Permission decisions compared with an independent reference (60 random organisations) | 11,520 (1,718 allow), 0 disagreements, 0 cross-tenant allows | `make test-integration` |
| Leaks detected when the tenant check is removed (10 worlds) | 146 | same |
| Leaks detected when exclusions are removed (10 worlds) | 17 | same |
| Grant/revoke cycles where the next check denied | 25 / 25 | same |
| OpenFGA container stopped | request raises, no documents returned | manual script, not yet a test |
| Unit tests | 21 passed | `make check` |

Not measured yet: latency, retrieval quality, revocation lag through an API, anything at scale.

## Phase 2 (2026-12-30)
| Check | Result | Command |
|---|---|---|
| Corpus | 125 documents (87 + 38), median 1,850 characters, 1,246 chunks, largest 2,085 characters | `uv run python -m rbac_ingest corpus` and a count over `rbac_corpus.build()` |
| Golden set | 326 labelled queries (176 dev, 150 test), 12 users, 379 permission tuples | `rbac_corpus.build()` |
| First indexing, local embeddings on CPU | 57.8 to 80.0 s over 3 runs | `uv run python -m rbac_ingest corpus --collection <new>` |
| Unchanged re-run | 125 skipped, 0 re-embedded, 1.15 to 1.97 s over 3 runs | same command again |
| Permission burst, 1,500 checks, new store | 5 of 5 succeeded, 0.87 to 1.36 s | `uv run python scripts/bench_authz_burst.py` |
| Same burst with only one of the two settings | cap only (default pool): failed closed cold in 5 of 5 trials. Larger pool only (no cap): failed closed cold in the 1 trial run | same script with one setting removed from `docker-compose.yml` |
| Tests | 2,132 unit (about 2,000 are seeded random parser cases), 66 integration | `make check`, `make test-integration` |

## Caveats
The random organisations and the reference checker were written by the same author as the model, so they share its understanding of the rules. 25 sequential cycles on one node show correct behaviour, not freshness under load or caching.
