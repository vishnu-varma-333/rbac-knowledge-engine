# rbac-knowledge-engine

A multi-tenant knowledge engine over engineering documents (RFCs, runbooks, post-mortems) where OpenFGA authorizes every document before a reranker or LLM can see it.

**Status: Phase 1 of 6.** Built: local services, the authorization model with tenant isolation, a fail-closed OpenFGA client and a leak test gate. Not built yet: ingestion, retrieval, API, MCP server, UI, AWS.

```bash
make up                 # OpenFGA, PostgreSQL, Qdrant, Redis
make check              # lint, types, unit tests
make test-integration   # leak gate against real OpenFGA
```

See [SPEC.md](SPEC.md), [decisions](docs/DECISIONS.md) and [measured results](docs/METRICS.md).
