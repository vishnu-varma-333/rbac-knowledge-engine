# rbac-knowledge-engine: specification

A multi-tenant knowledge engine over engineering documents in which OpenFGA authorizes every document before the reranker or LLM sees it.

## Invariants
1. Authorization is enforced by OpenFGA, never by prompts.
2. Authorization errors return no protected content and an explicit error.
3. Permission changes never re-embed. Revocations take effect before they are acknowledged.
4. Claims cite an authorized (doc_id, section_anchor, chunk_id) with an exact quote; otherwise abstain.
5. No cross-principal caching.

## Stack
Python 3.12, uv, FastAPI, Pydantic v2 · OpenFGA on PostgreSQL 16 · Qdrant (dense + BM25 sparse, RRF, per-tenant IDF) · LlamaIndex Workflows · Redis Streams locally, SQS in the cloud · Markdown-it section-tree parsing · BGE reranker · OpenAI for answers, local embeddings · pytest, Ragas, Promptfoo · Langfuse (optional profile) · AWS CDK · React, Vite, Tailwind

## Retrieval strategies (to be benchmarked)
A. `ListObjects` then filter (bounded: 1,000 results / 3 s by default) · B. tenant-scoped candidates then `BatchCheck` (default) · C. filter by permitted folders, then `BatchCheck`.

## Outbox
`acl_outbox(seq BIGSERIAL, event_id UUID, tenant_id, tuple_op, user_ref, relation, object_ref, status, attempts, last_error, created_at, processed_at)`, applied in `seq` order per object, with reconciliation against OpenFGA.

## Phases
| Phase | Scope | Exit gate |
|---|---|---|
| 1 | Local services, authorization model, fail-closed client, reference checker | Model and leak tests pass against real OpenFGA |
| 2 | Templated corpus (120+ docs, 2 tenants), section parser, delta indexer | Unchanged documents are not re-embedded |
| 3 | Hybrid retrieval, strategies A/B/C, reranker | Ablation report on a held-out query set |
| 4 | Grounding gate, API, ACL sync, MCP server | Fail-closed test with OpenFGA stopped |
| 5 | Adversarial leak and injection suites, Ragas | 0 unauthorized chunks; immediate denial after revocation |
| 6 | React console, AWS CDK | `cdk synth` clean; demo recording |

Zero leaks is a hard requirement. Quality and latency targets are set after a first baseline.
