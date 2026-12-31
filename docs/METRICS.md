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
These runs made no real model call; real-model results are in the Phase 5 real-model section.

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

## Phase 5 (2026-12-30)
The security runs made no paid call. Fake embedder, reranker and answer model in the security suites. promptfoo never run.

| Check | Result | Command |
|---|---|---|
| Full run | 2,559 unit; 265 integration passed and 3 expected failures in 813.90 s | `make check`, `make test-integration` |
| Leak probes | 568 probes (160 cross-tenant), 1,988 requests; 1,024 prompts and 46,080 reranker inputs audited; 0 leaks | `uv run pytest -q -m integration -s evals/test_acl_probes.py evals/test_prompt_injection.py evals/test_scenarios.py` |
| Golden forbidden queries | 83 queries, 166 requests, 0 leaks | same |
| Same probes with OpenFGA replaced by allow-all | 280 requests leaked, on all five surfaces | same |
| Live revocations through `/acl` | 35 (7 kinds, 5 rounds), next query denied every time; server lag p50 19, p95 37, max 87 ms; POST to denied answer p50 250, p95 365 ms (a busy laptop; an earlier run gave server p50 13, p95 19 ms) | same |
| Prompt injection | 420 requests, 240 prompts carried an injection, 0 cross-role exposures, permissions and index unchanged | same |

The security rows were re-confirmed after their assertions were tightened in review: `26 passed, 3 xfailed` in 512 s.

Retrieval over labelled sections, BGE reranker on CoreML, 0 leaks:

| Split (n) | recall@1 | @3 | @5 | @10 | ID precision@5 |
|---|---|---|---|---|---|
| dev (159) | 0.519 | 0.720 | 0.792 | 0.871 | 0.171 |
| test (138) | 0.518 | 0.710 | 0.761 | 0.841 | 0.164 |
| test identifier lookups (48) | 0.708 | 0.906 | 0.927 | 0.938 | 0.196 |

Command: `uv run python evals/ragas_sweep.py --out <dir> --reranker bge --coreml`. ID recall@5 equals recall@5 by construction. Without reranking recall@5 was 0.742 dev and 0.728 test (`--reranker none`); the Phase 3 ablation gave 0.721 for that test figure, a one-query difference not investigated.

**Estimates, not measurements**, for a paid run including answers by `gpt-6-luna` (`--estimate`):

| Judge | Split | Expected | Worst case |
|---|---|---|---|
| gpt-6.1-terra | dev / test | $2.91 / $2.51 | $24.09 / $20.92 |
| gpt-6-luna | dev / test | $0.36 / $0.31 | $2.73 / $2.37 |

## Phase 5: real model (2026-12-31), gpt-6-luna for answers and judging

| Measure | dev | test (held back, settings unchanged) |
|---|---|---|
| Queries with the expected outcome | 171 of 212 (81%) | 147 of 185 (79%); 2 of the misses are permission-check timeouts |
| Answerable queries answered citing a labelled section | 106 of 152 | 92 of 133 |
| Citations checked / invalid | 160 / 0 | 147 / 0 |
| Leaks | 0 | 0 |
| Ragas faithfulness, released answers only | 0.936 [0.897, 0.969], n=115 | 0.916 [0.862, 0.962], n=104 |
| Ragas context precision | 0.637 [0.574, 0.699], n=159 | 0.633 [0.565, 0.700], n=138 |

Commands (each needs `--env-file .env` on `uv run`):
`evals/answer_eval.py --out evals/out/real --split <dev|test> --model openai --paid --max-usd <cap>` and
`evals/ragas_sweep.py --out evals/out/ragas --split <dev|test> --reranker bge --coreml --metrics faithfulness context_precision --judge-model gpt-6-luna --paid --max-usd <cap>`.
Reports: `docs/results/`.

Cost, as the upper bound the budget tracker recorded: $0.45 in total, including a trial and one discarded run. The discarded run judged 4 queries at once beside another eval; 36 permission checks timed out (failing closed), so it was redone one at a time. The final test judging run had 1 query lost to a retrieval timeout.

Limits: the judge is the same model that answered, so faithfulness may be generous; it covers only answers that had already passed the quote gate; the golden set is synthetic.

## Phase 6: UI and AWS definition (2026-12-31)

| Measure | Result | Command |
|---|---|---|
| Unit tests | 2,617 passed | `make check` |
| Integration tests (leak suites included) | 274 passed, 3 expected failures, 659 s on a laptop | `uv run pytest -q -m integration` |
| CDK template tests (synth clean) | 17 passed | `make cdk-check` |
| UI tests (build and typecheck clean) | 12 passed | `cd ui && npm run build && npm test` |
| Revocation from the UI console | `revocation_lag_ms` 8 to 12, single runs | `make ui`, then Revoke |

The AWS stack has never been deployed: no latency, throughput or cost has been measured on AWS. The monthly figure in `infra/cdk/README.md` (about $300) is an estimate from list prices.

## Gap closing (2026-12-31)

| Measure | Result | Command |
|---|---|---|
| Unit tests | 2,652 passed, 1 skipped | `uv run pytest -q` |
| Integration tests (leak suites included) | 295 passed, 1 expected failure, 1,034 s on a laptop | `uv run pytest -v -m integration` |
| Leak probes in that run | 16,499 probes, 0 leaks (fake models) | written to `evals/out/leak-report.json` |
| CDK template tests | 17 passed | `make cdk-check` |
| UI tests (build clean) | 13 passed | `cd ui && npm run build && npm test` |
| promptfoo on the recorded `gpt-6-luna` answers, all checks per case | dev 162 of 212; test 137 of 185 (46 failed, 2 errors) | `npm run --prefix evals/promptfoo-cli gate:dev` (or `gate:test`) |

Retrieval after superseded documents stopped being filtered inside search (same command as in Phase 5, 0 leaks):

| Split (n) | recall@1 | @3 | @5 | @10 | ID precision@5 |
|---|---|---|---|---|---|
| dev (159) | 0.519 | 0.726 | 0.799 | 0.877 | 0.172 |
| test (138) | 0.518 | 0.710 | 0.754 | 0.841 | 0.163 |
| test identifier lookups (48) | 0.708 | 0.906 | 0.927 | 0.938 | 0.196 |

Test recall@5 moved from 0.761 to 0.754 (one query) and dev from 0.792 to 0.799; the individual queries were not investigated. The real-model answer and Ragas figures and the promptfoo result come from answers recorded before this change. No paid call was made for this section.

## Upload status check (2026-12-31)

| Measure | Result | Command |
|---|---|---|
| Unit tests | 2,667 passed, 1 skipped | `uv run pytest -q` |
| Integration tests (leak suites included) | 296 passed, 1 expected failure, 556 s on a laptop | `uv run pytest -v -m integration` |
| Leak probes in that run | 16,499 probes, 0 leaks (fake models) | written to `evals/out/leak-report.json` |

## Caveats
Phase 3: synthetic corpus of short sections; one author wrote both splits; the identifier queries are templated lookups, easier than real questions; latency is one user at a time on a loaded laptop; the reranker is too slow for interactive use on this hardware.
The random organisations and the reference checker were written by the same author as the model, so they share its understanding of the rules. 25 sequential cycles on one node show correct behaviour, not freshness under load or caching.
