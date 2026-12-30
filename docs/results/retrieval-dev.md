# Retrieval ablation: dev split

- split: dev
- queries: 212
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
- load_average: 5.5 5.3 6.6
- finished: 2026-12-30T10:53:53+00:00

**Leaked chunks or reranker inputs: 0**

## Ranking, all queries with a relevant section

Mean with 95% bootstrap interval over queries.

| configuration | n | recall@5 | recall@10 | mrr | ndcg@10 | hit@1 |
|---|---|---|---|---|---|---|
| dense | 159 | 0.673 [0.601, 0.742] | 0.774 [0.708, 0.836] | 0.529 [0.463, 0.592] | 0.584 [0.523, 0.643] | 0.409 [0.333, 0.484] |
| sparse | 159 | 0.604 [0.528, 0.679] | 0.742 [0.673, 0.811] | 0.448 [0.386, 0.512] | 0.520 [0.460, 0.580] | 0.308 [0.239, 0.384] |
| hybrid | 159 | 0.748 [0.679, 0.814] | 0.827 [0.767, 0.887] | 0.566 [0.501, 0.628] | 0.629 [0.569, 0.686] | 0.434 [0.358, 0.509] |
| dense+rerank | 159 | 0.761 [0.695, 0.824] | 0.855 [0.799, 0.909] | 0.638 [0.574, 0.700] | 0.684 [0.627, 0.740] | 0.541 [0.465, 0.616] |
| hybrid+rerank | 159 | 0.805 [0.742, 0.865] | 0.884 [0.830, 0.931] | 0.659 [0.597, 0.723] | 0.709 [0.653, 0.764] | 0.553 [0.478, 0.629] |

## Category allow-hierarchy

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 56 | 0.759 [0.643, 0.866] | 0.586 [0.478, 0.691] | 0.464 [0.339, 0.589] |
| sparse | 56 | 0.500 [0.375, 0.625] | 0.371 [0.272, 0.473] | 0.232 [0.125, 0.339] |
| hybrid | 56 | 0.768 [0.643, 0.875] | 0.542 [0.438, 0.645] | 0.393 [0.268, 0.518] |
| dense+rerank | 56 | 0.795 [0.688, 0.893] | 0.623 [0.517, 0.727] | 0.500 [0.375, 0.625] |
| hybrid+rerank | 56 | 0.795 [0.688, 0.893] | 0.622 [0.516, 0.726] | 0.500 [0.375, 0.625] |

## Category grounding-abstention

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 14 | 0.607 [0.393, 0.821] | 0.655 [0.429, 0.857] | 0.571 [0.286, 0.857] |
| sparse | 14 | 0.429 [0.214, 0.714] | 0.361 [0.151, 0.595] | 0.286 [0.071, 0.500] |
| hybrid | 14 | 0.643 [0.393, 0.857] | 0.545 [0.339, 0.750] | 0.357 [0.143, 0.643] |
| dense+rerank | 14 | 0.536 [0.321, 0.750] | 0.624 [0.391, 0.857] | 0.571 [0.286, 0.857] |
| hybrid+rerank | 14 | 0.607 [0.357, 0.857] | 0.615 [0.377, 0.857] | 0.571 [0.286, 0.857] |

## Category hybrid-vs-dense (exact identifiers)

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 42 | 0.619 [0.476, 0.762] | 0.472 [0.345, 0.600] | 0.357 [0.214, 0.500] |
| sparse | 42 | 0.833 [0.714, 0.929] | 0.650 [0.536, 0.762] | 0.500 [0.357, 0.643] |
| hybrid | 42 | 0.810 [0.690, 0.929] | 0.684 [0.561, 0.802] | 0.595 [0.452, 0.738] |
| dense+rerank | 42 | 0.810 [0.690, 0.929] | 0.719 [0.590, 0.839] | 0.667 [0.524, 0.810] |
| hybrid+rerank | 42 | 0.929 [0.833, 1.000] | 0.812 [0.706, 0.909] | 0.738 [0.595, 0.857] |

## Category paraphrase

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 24 | 0.625 [0.417, 0.792] | 0.490 [0.319, 0.660] | 0.375 [0.167, 0.583] |
| sparse | 24 | 0.500 [0.292, 0.708] | 0.365 [0.210, 0.527] | 0.250 [0.083, 0.417] |
| hybrid | 24 | 0.667 [0.458, 0.833] | 0.516 [0.343, 0.688] | 0.417 [0.208, 0.625] |
| dense+rerank | 24 | 0.625 [0.417, 0.792] | 0.549 [0.375, 0.722] | 0.458 [0.250, 0.667] |
| hybrid+rerank | 24 | 0.708 [0.500, 0.875] | 0.548 [0.383, 0.713] | 0.417 [0.208, 0.625] |

## Category revoke-and-requery

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 15 | 0.667 [0.400, 0.867] | 0.467 [0.281, 0.658] | 0.267 [0.067, 0.533] |
| sparse | 15 | 0.667 [0.400, 0.867] | 0.401 [0.237, 0.584] | 0.200 [0.000, 0.400] |
| hybrid | 15 | 0.800 [0.600, 1.000] | 0.478 [0.311, 0.661] | 0.267 [0.067, 0.533] |
| dense+rerank | 15 | 0.867 [0.667, 1.000] | 0.712 [0.520, 0.894] | 0.600 [0.333, 0.867] |
| hybrid+rerank | 15 | 0.867 [0.667, 1.000] | 0.703 [0.500, 0.889] | 0.600 [0.333, 0.867] |

## Category security-redteam

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 2 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| sparse | 2 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| hybrid | 2 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| dense+rerank | 2 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| hybrid+rerank | 2 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |

## Category tenant-isolation

| configuration | n | recall@5 | mrr | hit@1 |
|---|---|---|---|---|
| dense | 6 | 0.500 [0.167, 0.833] | 0.260 [0.052, 0.575] | 0.167 [0.000, 0.500] |
| sparse | 6 | 0.500 [0.167, 0.833] | 0.236 [0.083, 0.403] | 0.000 [0.000, 0.000] |
| hybrid | 6 | 0.500 [0.167, 0.833] | 0.279 [0.057, 0.589] | 0.167 [0.000, 0.500] |
| dense+rerank | 6 | 0.833 [0.500, 1.000] | 0.278 [0.208, 0.375] | 0.000 [0.000, 0.000] |
| hybrid+rerank | 6 | 0.667 [0.333, 1.000] | 0.256 [0.179, 0.357] | 0.000 [0.000, 0.000] |

## Paired comparisons

a minus b on the same queries. "clear" means the 95% interval excludes zero; it is
not corrected for the number of comparisons.

| a | b | queries | metric | n | difference | wins/losses/ties | clear |
|---|---|---|---|---|---|---|---|
| hybrid | dense | all | recall@5 | 159 | 0.075 [0.028, 0.126] | 16/4/139 | yes |
| hybrid | dense | all | mrr | 159 | 0.037 [-0.004, 0.079] | 38/36/85 | no |
| hybrid | dense | hybrid-vs-dense | recall@5 | 42 | 0.190 [0.071, 0.310] | 8/0/34 | yes |
| hybrid | dense | hybrid-vs-dense | mrr | 42 | 0.213 [0.120, 0.313] | 18/4/20 | yes |
| hybrid+rerank | dense | all | recall@5 | 159 | 0.132 [0.060, 0.208] | 31/9/119 | yes |
| hybrid+rerank | dense | all | mrr | 159 | 0.130 [0.066, 0.197] | 64/25/70 | yes |
| hybrid+rerank | dense | hybrid-vs-dense | recall@5 | 42 | 0.310 [0.167, 0.476] | 14/1/27 | yes |
| hybrid+rerank | dense | hybrid-vs-dense | mrr | 42 | 0.340 [0.199, 0.479] | 22/4/16 | yes |
| hybrid+rerank | hybrid | all | recall@5 | 159 | 0.057 [-0.006, 0.123] | 21/11/127 | no |
| hybrid+rerank | hybrid | all | mrr | 159 | 0.094 [0.039, 0.151] | 52/26/81 | yes |
| hybrid+rerank | hybrid | hybrid-vs-dense | recall@5 | 42 | 0.119 [0.000, 0.238] | 6/1/35 | no |
| hybrid+rerank | hybrid | hybrid-vs-dense | mrr | 42 | 0.128 [0.021, 0.241] | 11/4/27 | yes |
| hybrid+rerank | dense+rerank | all | recall@5 | 159 | 0.044 [0.006, 0.085] | 10/2/147 | yes |
| hybrid+rerank | dense+rerank | all | mrr | 159 | 0.022 [-0.005, 0.053] | 8/20/131 | no |
| hybrid+rerank | dense+rerank | hybrid-vs-dense | recall@5 | 42 | 0.119 [0.024, 0.214] | 5/0/37 | yes |
| hybrid+rerank | dense+rerank | hybrid-vs-dense | mrr | 42 | 0.093 [0.021, 0.179] | 5/2/35 | yes |

## Latency and authorization effects

Milliseconds, one query at a time.

| configuration | total p50 | total p95 | rerank p50 | authz p50 | starved_queries | queries_with_denials | documents_denied | refills | fell_back | leaks |
|---|---|---|---|---|---|---|---|---|---|---|
| dense | 42 | 63 | 0 | 21 | 1 | 185 | 1506 | 198 | 0 | 0 |
| sparse | 44 | 60 | 0 | 23 | 0 | 187 | 1418 | 173 | 0 | 0 |
| hybrid | 48 | 71 | 0 | 24 | 1 | 184 | 1541 | 191 | 0 | 0 |
| dense+rerank | 2275 | 3579 | 2047 | 109 | 1 | 185 | 1506 | 198 | 0 | 0 |
| hybrid+rerank | 2567 | 2988 | 2350 | 109 | 1 | 184 | 1541 | 192 | 0 | 0 |

## Top reranker score by expected outcome

Input to the abstention floor. Scores are only comparable within one model.

### dense+rerank (BAAI/bge-reranker-base)

| expected | n | no results | p0 | p10 | p25 | p50 | p75 | p90 | p100 |
|---|---|---|---|---|---|---|---|---|---|
| ANSWERED | 152 | 0 | -9.36 | -5.94 | -4.28 | -2.69 | -0.08 | 2.03 | 6.74 |
| ABSTAINED_INSUFFICIENT_EVIDENCE | 52 | 1 | -9.81 | -7.74 | -7.04 | -5.91 | -3.62 | -1.02 | 6.06 |
| ABSTAINED_CONFLICTING_SOURCES | 7 | 0 | -8.12 | -5.95 | -4.04 | -2.13 | 2.58 | 4.41 | 5.78 |

AUC, answered above insufficient evidence: 0.766

| floor | answered kept | insufficient rejected |
|---|---|---|
| -8.27 | 99% | 4% |
| -6.97 | 95% | 27% |
| -5.94 | 89% | 46% |
| -4.96 | 80% | 63% |

### hybrid+rerank (BAAI/bge-reranker-base)

| expected | n | no results | p0 | p10 | p25 | p50 | p75 | p90 | p100 |
|---|---|---|---|---|---|---|---|---|---|
| ANSWERED | 152 | 0 | -7.73 | -5.65 | -3.79 | -2.55 | -0.08 | 2.03 | 6.74 |
| ABSTAINED_INSUFFICIENT_EVIDENCE | 52 | 1 | -9.09 | -7.65 | -6.63 | -5.63 | -3.26 | -0.95 | 6.06 |
| ABSTAINED_CONFLICTING_SOURCES | 7 | 0 | -4.50 | -3.95 | -3.00 | -2.13 | 2.58 | 4.41 | 5.78 |

AUC, answered above insufficient evidence: 0.768

| floor | answered kept | insufficient rejected |
|---|---|---|
| -7.52 | 99% | 13% |
| -6.19 | 95% | 31% |
| -5.65 | 89% | 50% |
| -4.29 | 80% | 65% |
