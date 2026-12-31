# rbac-knowledge-engine

A multi-tenant knowledge engine over engineering documents (RFCs, runbooks, post-mortems) where OpenFGA authorizes every document before a reranker or LLM can see it.

**Status: all 6 phases built.** The authorization model with tenant isolation, a fail-closed OpenFGA client, leak test gates, a synthetic two-tenant corpus, delta indexing, permission-checked hybrid retrieval with reranking, a grounding gate, an HTTP API, a read-only MCP server, permission changes through a transactional outbox, queued ingestion (Redis Streams or SQS), adversarial leak and prompt-injection suites, a Ragas evaluation, a React demo UI and an AWS CDK stack. **The AWS stack has never been deployed**, and the demo video has not been recorded. On a real model (`gpt-6-luna`), the held-back test split gave 147 of 185 expected outcomes, 0 invalid citations, 0 leaks and Ragas faithfulness 0.916 (judged by the same model, synthetic corpus; see `docs/METRICS.md`).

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

## Demo UI

```bash
make up && make ingest
make ui                 # http://127.0.0.1:5173, free fake answer model
```

Local development identities only: there is no sign-in. Script for a 2-minute revocation demo: [ui/DEMO.md](ui/DEMO.md).

## AWS

```bash
make cdk-check          # synth and template tests, no AWS account needed
```

Defined, never deployed. Running it would cost roughly $300 a month (estimate). Details and gaps: [infra/cdk/README.md](infra/cdk/README.md).

## Not done from the design

Conflicting sources are caught only if the model reports them; the trace shows no allow/deny decisions, on purpose; Qdrant runs on EC2 rather than Fargate; no command onboards an empty tenant store; AWS was never deployed; Langfuse tracing has not been tried against a real server; CI does not run promptfoo; the sensitivity rule is checked at upload and publication, not on later grants.

## Superseded documents, audit and tracing

- A newer document replaces an older one only for readers who may see the newer one; they get a note saying so.
- `GET /documents/{doc_id}/status` tells tenant admins whether an upload is waiting, indexed or failed.
- `/audit` shows tenant admins denied requests (best effort) and the result of the last leak-test run.
- Tracing to Langfuse is optional and off by default: ids, scores and timings, never text.
- `npm ci --prefix evals/promptfoo-cli && npm run --prefix evals/promptfoo-cli gate:dev` checks a recorded answer report without calling a model.

## Security tests

`make test-integration` includes access probes through the API and MCP server, live revocation and prompt injection with an obedient fake model (slow: the whole run took about 17 minutes on a laptop). Not met from the design, and kept as an expected failure: conflicting sources are caught only if the model reports them.

```bash
uv run python evals/ragas_sweep.py --out evals/out   # free retrieval metrics; judged metrics need --paid --max-usd
```

## Retrieval quality

Held-back queries, synthetic corpus. Right section in the top 5:

| | dense only | hybrid + reranker |
|---|---|---|
| Exact-identifier lookups (48) | 69% | 93% |
| All answerable queries (138) | 65% | 76% |

Conditions and limits: [measured results](docs/METRICS.md).

See [SPEC.md](SPEC.md), [decisions](docs/DECISIONS.md) and [measured results](docs/METRICS.md).
