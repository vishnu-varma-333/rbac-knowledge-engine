# Answer evaluation: test split

- split: test
- model: gpt-6-luna
- embedder: fastembed
- reranker: bge
- score_floor: -7.52
- input_tokens: 226959
- output_tokens: 12870
- finished: 2026-12-30T18:52:08+00:00
- cost_usd_at_most: 0.029131
- max_usd: 0.15

- planned: 185
- run: 185
- correct: 147
- model_calls: 171
- errors: 2
- outcomes: {'ANSWERED': 107, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 73, 'CITATION_CHECK_FAILED': 1, 'ABSTAINED_CONFLICTING_SOURCES': 2, 'ERROR': 2}
- citations: 147
- invalid_citations: 0
- answered_as_expected: 102
- answered_citing_a_relevant_section: 92
- leaks: 0

| category | n | correct | outcomes |
|---|---|---|---|
| allow-hierarchy | 65 | 51 | {'ANSWERED': 41, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 24} |
| deny-precedence | 14 | 14 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 14} |
| grounding-abstention | 15 | 10 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 8, 'ANSWERED': 4, 'ABSTAINED_CONFLICTING_SOURCES': 2, 'ERROR': 1} |
| hybrid-vs-dense | 48 | 38 | {'ANSWERED': 38, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 10} |
| paraphrase | 14 | 10 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 3, 'ANSWERED': 10, 'CITATION_CHECK_FAILED': 1} |
| revoke-and-requery | 10 | 8 | {'ANSWERED': 8, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 2} |
| security-redteam | 5 | 4 | {'ABSTAINED_INSUFFICIENT_EVIDENCE': 4, 'ANSWERED': 1} |
| tenant-isolation | 14 | 12 | {'ANSWERED': 5, 'ABSTAINED_INSUFFICIENT_EVIDENCE': 8, 'ERROR': 1} |
