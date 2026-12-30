# rbac-knowledge-engine

A multi-tenant knowledge engine over engineering documents (RFCs, runbooks, post-mortems) where OpenFGA authorizes every document before a reranker or LLM can see it.

**Status: Phase 3 of 6.** Built: local services, the authorization model with tenant isolation, a fail-closed OpenFGA client, a leak test gate, a synthetic two-tenant corpus with a labelled query set, a section-aware Markdown parser, a delta indexer, and permission-checked hybrid retrieval with reranking. Not built yet: answer generation and grounding, API, MCP server, UI, AWS.

```bash
make up                 # OpenFGA, PostgreSQL, Qdrant, Redis
make check              # lint, types, unit tests
make test-integration   # leak gate and indexer against real services
make ingest             # index the sample corpus (downloads two small models once)
```

## Retrieval quality

Held-back queries, synthetic corpus. Right section in the top 5:

| | dense only | hybrid + reranker |
|---|---|---|
| Exact-identifier lookups (48) | 69% | 93% |
| All answerable queries (138) | 65% | 76% |

Conditions and limits: [measured results](docs/METRICS.md).

See [SPEC.md](SPEC.md), [decisions](docs/DECISIONS.md) and [measured results](docs/METRICS.md).
