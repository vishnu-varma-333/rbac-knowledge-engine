# Retrieval ablation: test split

- split: test
- queries: 185
- partial: False
- documents: 125
- chunks: 1128
- embedder: fastembed:BAAI/bge-small-en-v1.5+Qdrant/bm25@avg_len=40
- rerankers: fastembed:BAAI/bge-reranker-base
- rerank_device: CoreML
- top_k: 10
- candidates: 30
- max_chars: 1600
- collection: ablation
- machine: Darwin arm64, 8 cpus
- load_average: 7.2 6.4 6.4
- finished: 2026-12-30T11:09:22+00:00

**Leaked chunks or reranker inputs: 0**

## Ranking, all queries with a relevant section

Mean with 95% bootstrap interval over queries.

| configuration | n | recall@5 | recall@10 | mrr | ndcg@10 | hit@1 |
|---|---|---|---|---|---|---|
| dense | 138 | 0.645 [0.565, 0.725] | 0.739 [0.667, 0.812] | 0.527 [0.454, 0.598] | 0.576 [0.506, 0.643] | 0.420 [0.333, 0.500] |
| sparse | 138 | 0.630 [0.551, 0.707] | 0.736 [0.663, 0.804] | 0.507 [0.438, 0.578] | 0.560 [0.493, 0.627] | 0.391 [0.312, 0.471] |
| hybrid | 138 | 0.721 [0.649, 0.793] | 0.783 [0.714, 0.848] | 0.576 [0.506, 0.647] | 0.624 [0.559, 0.691] | 0.471 [0.391, 0.551] |
| dense+rerank | 138 | 0.707 [0.630, 0.779] | 0.797 [0.732, 0.862] | 0.594 [0.524, 0.665] | 0.641 [0.576, 0.706] | 0.493 [0.413, 0.580] |
| hybrid+rerank | 138 | 0.761 [0.692, 0.826] | 0.841 [0.779, 0.899] | 0.642 [0.575, 0.710] | 0.687 [0.625, 0.749] | 0.536 [0.457, 0.623] |

## Category allow-hierarchy

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 55 | 0.618 [0.491, 0.745] | 0.496 [0.386, 0.611] | 0.382 [0.255, 0.509] |
| sparse | 55 | 0.509 [0.382, 0.636] | 0.329 [0.238, 0.427] | 0.182 [0.091, 0.291] |
| hybrid | 55 | 0.673 [0.545, 0.800] | 0.460 [0.354, 0.568] | 0.327 [0.200, 0.455] |
| dense+rerank | 55 | 0.655 [0.527, 0.782] | 0.483 [0.379, 0.592] | 0.345 [0.218, 0.473] |
| hybrid+rerank | 55 | 0.673 [0.545, 0.800] | 0.510 [0.403, 0.620] | 0.382 [0.255, 0.509] |

## Category grounding-abstention

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 7 | 0.714 [0.429, 0.929] | 0.714 [0.429, 0.929] | 0.571 [0.143, 0.857] |
| sparse | 7 | 0.429 [0.143, 0.714] | 0.350 [0.064, 0.664] | 0.286 [0.000, 0.571] |
| hybrid | 7 | 0.643 [0.357, 0.857] | 0.619 [0.357, 0.857] | 0.429 [0.143, 0.857] |
| dense+rerank | 7 | 0.643 [0.357, 0.857] | 0.648 [0.333, 0.905] | 0.571 [0.143, 0.857] |
| hybrid+rerank | 7 | 0.643 [0.357, 0.857] | 0.636 [0.307, 0.893] | 0.571 [0.143, 0.857] |

## Category hybrid-vs-dense (exact identifiers)

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 48 | 0.688 [0.562, 0.812] | 0.567 [0.446, 0.689] | 0.458 [0.312, 0.604] |
| sparse | 48 | 0.833 [0.729, 0.938] | 0.733 [0.622, 0.833] | 0.625 [0.479, 0.751] |
| hybrid | 48 | 0.833 [0.729, 0.938] | 0.741 [0.628, 0.847] | 0.667 [0.542, 0.792] |
| dense+rerank | 48 | 0.812 [0.688, 0.917] | 0.742 [0.628, 0.846] | 0.667 [0.521, 0.792] |
| hybrid+rerank | 48 | 0.927 [0.844, 0.990] | 0.830 [0.745, 0.909] | 0.729 [0.604, 0.854] |

## Category paraphrase

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 14 | 0.714 [0.500, 0.929] | 0.545 [0.324, 0.757] | 0.429 [0.214, 0.714] |
| sparse | 14 | 0.500 [0.214, 0.786] | 0.491 [0.257, 0.729] | 0.429 [0.214, 0.714] |
| hybrid | 14 | 0.714 [0.500, 0.929] | 0.530 [0.310, 0.750] | 0.429 [0.214, 0.714] |
| dense+rerank | 14 | 0.643 [0.429, 0.857] | 0.522 [0.302, 0.750] | 0.429 [0.214, 0.714] |
| hybrid+rerank | 14 | 0.714 [0.500, 0.929] | 0.595 [0.375, 0.810] | 0.500 [0.214, 0.786] |

## Category revoke-and-requery

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 10 | 0.500 [0.200, 0.800] | 0.353 [0.100, 0.633] | 0.300 [0.000, 0.600] |
| sparse | 10 | 0.700 [0.400, 1.000] | 0.525 [0.275, 0.775] | 0.400 [0.100, 0.700] |
| hybrid | 10 | 0.600 [0.300, 0.900] | 0.482 [0.219, 0.750] | 0.400 [0.100, 0.700] |
| dense+rerank | 10 | 0.700 [0.400, 1.000] | 0.596 [0.325, 0.850] | 0.500 [0.200, 0.800] |
| hybrid+rerank | 10 | 0.600 [0.300, 0.900] | 0.560 [0.270, 0.850] | 0.500 [0.200, 0.800] |

## Category tenant-isolation

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 4 | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] |
| sparse | 4 | 0.500 [0.000, 1.000] | 0.542 [0.083, 1.000] | 0.500 [0.000, 1.000] |
| hybrid | 4 | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] |
| dense+rerank | 4 | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] | 0.500 [0.000, 1.000] |
| hybrid+rerank | 4 | 0.750 [0.250, 1.000] | 0.583 [0.167, 1.000] | 0.500 [0.000, 1.000] |

## Paired comparisons

a minus b on the same queries. "clear" means the 95% interval excludes zero; it is
not corrected for the number of comparisons.

| a | b | queries | metric | n | difference | wins/losses/ties | clear |
|---|---|---|---|---|---|---|---|
| hybrid | dense | all | recall@5 | 138 | 0.076 [0.025, 0.130] | 13/3/122 | yes |
| hybrid | dense | all | mrr | 138 | 0.049 [0.010, 0.091] | 31/25/82 | yes |
| hybrid | dense | hybrid-vs-dense | recall@5 | 48 | 0.146 [0.062, 0.250] | 7/0/41 | yes |
| hybrid | dense | hybrid-vs-dense | mrr | 48 | 0.174 [0.103, 0.249] | 18/1/29 | yes |
| hybrid+rerank | dense | all | recall@5 | 138 | 0.116 [0.036, 0.199] | 26/10/102 | yes |
| hybrid+rerank | dense | all | mrr | 138 | 0.115 [0.049, 0.184] | 46/25/67 | yes |
| hybrid+rerank | dense | hybrid-vs-dense | recall@5 | 48 | 0.240 [0.125, 0.365] | 12/0/36 | yes |
| hybrid+rerank | dense | hybrid-vs-dense | mrr | 48 | 0.263 [0.162, 0.369] | 22/1/25 | yes |
| hybrid+rerank | hybrid | all | recall@5 | 138 | 0.040 [-0.033, 0.112] | 16/10/112 | no |
| hybrid+rerank | hybrid | all | mrr | 138 | 0.066 [0.010, 0.124] | 36/25/77 | yes |
| hybrid+rerank | hybrid | hybrid-vs-dense | recall@5 | 48 | 0.094 [0.021, 0.177] | 5/0/43 | yes |
| hybrid+rerank | hybrid | hybrid-vs-dense | mrr | 48 | 0.089 [0.008, 0.175] | 13/4/31 | yes |
| hybrid+rerank | dense+rerank | all | recall@5 | 138 | 0.054 [0.004, 0.109] | 11/3/124 | yes |
| hybrid+rerank | dense+rerank | all | mrr | 138 | 0.048 [0.014, 0.087] | 13/13/112 | yes |
| hybrid+rerank | dense+rerank | hybrid-vs-dense | recall@5 | 48 | 0.115 [0.031, 0.208] | 6/0/42 | yes |
| hybrid+rerank | dense+rerank | hybrid-vs-dense | mrr | 48 | 0.088 [0.021, 0.167] | 6/1/41 | yes |

## Latency and authorization effects

Milliseconds, one query at a time.

| configuration | total p50 | total p95 | rerank p50 | authz p50 | starved_queries | queries_with_denials | documents_denied | refills | fell_back | leaks |
|---|---|---|---|---|---|---|---|---|---|---|
| dense | 44 | 73 | 0 | 23 | 0 | 164 | 1258 | 168 | 0 | 0 |
| sparse | 46 | 68 | 0 | 24 | 0 | 157 | 1125 | 132 | 0 | 0 |
| hybrid | 45 | 62 | 0 | 23 | 0 | 167 | 1300 | 169 | 0 | 0 |
| dense+rerank | 2188 | 2835 | 2033 | 91 | 0 | 164 | 1258 | 168 | 0 | 0 |
| hybrid+rerank | 2479 | 2986 | 2275 | 103 | 0 | 168 | 1302 | 170 | 0 | 0 |

## Top reranker score by expected outcome

Input to the abstention floor. Scores are only comparable within one model.

### dense+rerank (BAAI/bge-reranker-base)

| expected | n | no results | p0 | p10 | p25 | p50 | p75 | p90 | p100 |
|---|---|---|---|---|---|---|---|---|---|
| ANSWERED | 133 | 0 | -9.96 | -5.87 | -4.24 | -2.05 | -0.36 | 1.67 | 6.07 |
| ABSTAINED_INSUFFICIENT_EVIDENCE | 47 | 0 | -9.71 | -8.34 | -7.49 | -5.96 | -4.16 | -2.94 | 0.23 |
| ABSTAINED_CONFLICTING_SOURCES | 5 | 0 | -2.93 | -2.49 | -1.82 | -0.09 | 2.04 | 2.78 | 3.27 |

AUC, answered above insufficient evidence: 0.815

| floor | answered kept | insufficient rejected |
|---|---|---|
| -9.70 | 98% | 2% |
| -7.20 | 95% | 30% |
| -5.87 | 89% | 51% |
| -4.66 | 80% | 62% |

### hybrid+rerank (BAAI/bge-reranker-base)

| expected | n | no results | p0 | p10 | p25 | p50 | p75 | p90 | p100 |
|---|---|---|---|---|---|---|---|---|---|
| ANSWERED | 133 | 0 | -8.88 | -5.81 | -3.91 | -2.02 | -0.17 | 1.89 | 6.07 |
| ABSTAINED_INSUFFICIENT_EVIDENCE | 47 | 0 | -9.71 | -8.09 | -6.55 | -5.77 | -3.89 | -2.94 | 0.23 |
| ABSTAINED_CONFLICTING_SOURCES | 5 | 0 | -2.93 | -2.49 | -1.82 | -0.09 | 2.04 | 2.78 | 3.27 |

AUC, answered above insufficient evidence: 0.822

| floor | answered kept | insufficient rejected |
|---|---|---|
| -7.54 | 98% | 21% |
| -6.64 | 95% | 23% |
| -5.81 | 89% | 49% |
| -4.36 | 80% | 64% |
