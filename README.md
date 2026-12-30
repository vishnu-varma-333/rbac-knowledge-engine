# rbac-knowledge-engine

A multi-tenant knowledge engine over engineering documents (RFCs, runbooks, post-mortems) where OpenFGA authorizes every document before a reranker or LLM can see it.

**Status: Phase 2 of 6.** Built: local services, the authorization model with tenant isolation, a fail-closed OpenFGA client, a leak test gate, a synthetic two-tenant corpus with a labelled query set, a section-aware Markdown parser and a delta indexer. Not built yet: retrieval, API, MCP server, UI, AWS.

```bash
make up                 # OpenFGA, PostgreSQL, Qdrant, Redis
make check              # lint, types, unit tests
make test-integration   # leak gate and indexer against real services
make ingest             # index the sample corpus (downloads two small models once)
```

See [SPEC.md](SPEC.md), [decisions](docs/DECISIONS.md) and [measured results](docs/METRICS.md).
