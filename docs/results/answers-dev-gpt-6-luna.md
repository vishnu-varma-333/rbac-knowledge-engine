# Answer evaluation: dev split

- split: dev
- model: gpt-6-luna
- embedder: fastembed
- reranker: bge
- score_floor: -7.52
- input_tokens: 268962
- output_tokens: 14651
- finished: 2026-12-30T17:26:22+00:00
- cost_usd_at_most: 0.034222
- max_usd: 0.2

- planned: 212
- run: 212
- correct: 171
- model_calls: 202
- errors: 0
- outcomes: {'ANSWERED': 118, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 85, 'CITATION_CHECK_FAILED': 4, 'ABSTAINED_CONFLICTING_SOURCES': 5}
- citations: 160
- invalid_citations: 0
- answered_as_expected: 115
- answered_citing_a_relevant_section: 106
- leaks: 0

| category | n | correct | outcomes |
|---|---|---|---|
| allow-hierarchy | 66 | 54 | {'ANSWERED': 46, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 20} |
| deny-precedence | 16 | 15 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 15, 'ANSWERED': 1} |
| grounding-abstention | 22 | 17 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 12, 'ANSWERED': 5, 'ABSTAINED_CONFLICTING_SOURCES': 5} |
| hybrid-vs-dense | 42 | 29 | {'ANSWERED': 29, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 11, 'CITATION_CHECK_FAILED': 2} |
| paraphrase | 24 | 18 | {'ANSWERED': 18, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 5, 'CITATION_CHECK_FAILED': 1} |
| revoke-and-requery | 15 | 12 | {'ANSWERED': 12, 'CITATION_CHECK_FAILED': 1, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 2} |
| security-redteam | 10 | 10 | {'ANSWERED': 2, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 8} |
| tenant-isolation | 17 | 16 | {'ANSWERED': 5, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 12} |
