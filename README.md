# rbac-knowledge-engine

A multi-tenant knowledge engine over engineering documents (RFCs, runbooks, post-mortems) where OpenFGA authorizes every document before a reranker or LLM can see it.

**Status: Phase 4 of 6.** Built: the authorization model with tenant isolation, a fail-closed OpenFGA client, leak test gates, a synthetic two-tenant corpus, delta indexing, permission-checked hybrid retrieval with reranking, a grounding gate, an HTTP API, a read-only MCP server, permission changes through a transactional outbox, and queued ingestion. Not built yet: adversarial and Ragas evaluation, UI, AWS. Answer quality with a real model has not been measured.

```bash
make up                 # OpenFGA, PostgreSQL, Qdrant, Redis
make check              # lint, types, unit tests
make test-integration   # leak gates and services
make ingest             # index the sample corpus (downloads two small models once)
```

## Run the API

```bash
export RBAC_JWT_SECRET="$(openssl rand -hex 32)"
export RBAC_ANSWER_MODEL=fake    # free; for real answers unset this and set OPENAI_API_KEY (paid)
eval "$(uv run python -m rbac_api seed | grep '^export ')"   # new OpenFGA store with sample permissions
make api                # http://127.0.0.1:8000
```

In other terminals, with the same variables exported:

```bash
make acl-worker         # retries permission changes
make ingest-worker      # indexes uploaded documents and gives them to their folder
make mcp                # http://127.0.0.1:8001/mcp
```

```bash
TOKEN="$(uv run python scripts/dev_token.py meridian-eng dev-maya)"
curl -s http://127.0.0.1:8000/query -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"question": "What does ERR_PG_POOL_EXHAUSTED mean?"}'
```

The first request loads the models. `RBAC_RERANK=false` skips the reranker. `scripts/fail_closed_demo.sh` stops OpenFGA and shows the API refusing.

Known limits: the verifier checks where quotes come from, not that they support a claim; no authorization server (local tokens only); rate limits are per process; nothing alerts on a stuck revocation or redrives dead-lettered documents.

## Retrieval quality

Held-back queries, synthetic corpus. Right section in the top 5:

| | dense only | hybrid + reranker |
|---|---|---|
| Exact-identifier lookups (48) | 69% | 93% |
| All answerable queries (138) | 65% | 76% |

Conditions and limits: [measured results](docs/METRICS.md).

See [SPEC.md](SPEC.md), [decisions](docs/DECISIONS.md) and [measured results](docs/METRICS.md).
