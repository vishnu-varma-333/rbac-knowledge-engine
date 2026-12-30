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

## Caveats
The random organisations and the reference checker were written by the same author as the model, so they share its understanding of the rules. 25 sequential cycles on one node show correct behaviour, not freshness under load or caching.
