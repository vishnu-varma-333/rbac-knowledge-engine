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
| Golden set (Phase 2; 397 after Phase 3 added identifier lookups) | 326 labelled queries (176 dev, 150 test), 12 users, 379 permission tuples | `rbac_corpus.build()` |
| First indexing, local embeddings on CPU | 57.8 to 80.0 s over 3 runs | `uv run python -m rbac_ingest corpus --collection <new>` |
| Unchanged re-run | 125 skipped, 0 re-embedded, 1.15 to 1.97 s over 3 runs | same command again |
| Permission burst, 1,500 checks, new store | 5 of 5 succeeded, 0.87 to 1.36 s | `uv run python scripts/bench_authz_burst.py` |
| Same burst with only one of the two settings | cap only (default pool): failed closed cold in 5 of 5 trials. Larger pool only (no cap): failed closed cold in the 1 trial run | same script with one setting removed from `docker-compose.yml` |
| Tests | 2,132 unit (about 2,000 are seeded random parser cases), 66 integration | `make check`, `make test-integration` |

## Phase 3 (2026-12-30)
Held-back test split: 185 queries, 138 with a known answer section, run once after settings were frozen. Full reports in `docs/results/`.

| Right section in the top 5 | dense | keyword | hybrid | dense+rerank | hybrid+rerank |
|---|---|---|---|---|---|
| Identifier lookups (48) | 0.688 | 0.833 | 0.833 | 0.812 | 0.927 |
| All answerable (138) | 0.645 | 0.630 | 0.721 | 0.707 | 0.761 |
| Mean reciprocal rank, all (138) | 0.527 | 0.507 | 0.576 | 0.594 | 0.642 |

Hybrid+rerank over dense, paired by query (95% bootstrap interval): identifiers +0.240 [0.125, 0.365]; all +0.116 [0.036, 0.199].
Command: `uv run python evals/ablation.py --collection <new> --out <dir> --split test --coreml --only dense sparse hybrid dense+rerank hybrid+rerank`

| Other checks | Result | Command |
|---|---|---|
| Unauthorized chunks returned or shown to the reranker | 0 in both runs | same as above (dev and test) |
| Leak gate | 0 leaks in 1,494 golden and 1,296 user-by-query searches across all strategies and modes; detects leaks when enforcement is switched off | `make test-integration` |
| Search latency without reranking, p50 / p95 | A 36 / 49 ms, B 48 / 66 ms, C 38 / 54 ms (636 searches each) | `uv run python scripts/bench_retrieval.py` after `make ingest` |
| Reranking time, BGE, 30 candidates, CoreML | p50 2.3 s | test-split report |

First dev run, before the query set was fixed (ADR-021): on the old identifier category dense and hybrid+rerank both scored 0.667 recall@5.

## Phase 4 (2026-12-30)
No real model call has been made: nothing here measures answer quality.

| Check | Result | Command |
|---|---|---|
| Tests on the final tree | 2,524 unit, 239 integration, all passing | `make check`, `make test-integration` |
| Authorization model matches its source | passes | `make model-check` |
| OpenFGA container stopped, through the API (fake answer model) | 200 before, 503 `AUTHZ_UNAVAILABLE` while stopped, 200 after | `scripts/fail_closed_demo.sh` |

**Estimates, not measurements** (token counts as characters/4, no reranker, 500 output tokens per call assumed; list price of `gpt-6-luna` checked 2026-12-30):

| Split | Calls (upper bound) | Expected | Worst case | Command |
|---|---|---|---|---|
| dev | 211 | $0.085 | $0.24 | `uv run python scripts/estimate_answer_cost.py` |
| test | 185 | $0.074 | $0.21 | same |

### ACL outbox
Lag is from the outbox row's commit to OpenFGA accepting the write. It leaves out the admin check and any wait for the object's lock, so it is not request latency. Local laptop, busy with other test runs, 3 runs.

| Measure | Result | Command |
|---|---|---|
| Revocation lag, 100 sequential revocations | p50 13 to 28 ms, p95 34 to 64 ms, max 92 ms | `uv run pytest -q -m integration -s packages/acl -k "lag_uncontended or concurrent_changes"` |
| Revocation lag, 31 revocations among 60 concurrent changes to 3 tuples, slow writes injected (up to 20 ms) | p50 32 to 59 ms, max 152 ms | same command |

## Caveats
Phase 3: synthetic corpus of short sections; one author wrote both splits; the identifier queries are templated lookups, easier than real questions; latency is one user at a time on a loaded laptop; the reranker is too slow for interactive use on this hardware.
The random organisations and the reference checker were written by the same author as the model, so they share its understanding of the rules. 25 sequential cycles on one node show correct behaviour, not freshness under load or caching.
