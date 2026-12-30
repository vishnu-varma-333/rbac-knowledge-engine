# Decisions

## ADR-001: Tenant membership is part of the viewer rule
The original model defined `parent_tenant` but never used it, so one wrong grant could cross tenants. `viewer` is now `((direct_viewer or viewer from parent_folder) and member from parent_tenant) but not restricted_exclude`. The leak gate shows the original rule leaking.

## ADR-002: `direct_viewer` is separate from `viewer`
Direct grants are listable on their own, which the folder pre-filter strategy (Phase 3) needs.

## ADR-003: A small httpx client instead of the OpenFGA SDK
Fail-closed behaviour is the point of the project, so timeouts, the absence of retries and the handling of malformed answers are explicit in one file. Cost: we track API changes ourselves.

## ADR-004: Every check uses HIGHER_CONSISTENCY
Simpler to reason about than switching by tier. Caching is off by default, so this costs nothing today; revisit with measurements if caching is enabled.

## ADR-005: Object ids are namespaced by tenant and validated
`document:{tenant}/{doc}`; ids cannot contain `/`, `:` or `#`, so application code cannot name another tenant's object.

## ADR-006: Revocations are synchronous (planned, Phase 4)
Applied to OpenFGA before the API acknowledges; the outbox gives durability and ordering by sequence number. OpenFGA has no consistency tokens that we found, so the original "consistency token" wording is dropped.

## ADR-007: LlamaIndex Workflows, not LangGraph (built, Phase 3)
The query path is a mostly fixed pipeline with security gates. LangGraph is already shown in another project.

## ADR-008: Folder pre-filter as a third retrieval strategy (built, Phase 3)
`ListObjects` is capped (1,000 results, 3 s by default) and the server does not say when it stops.

## ADR-009: No answer cache; traces carry ids only (planned)
Both would be ways around authorization.

## ADR-010: Langfuse is an optional profile (planned)
Its recommended single-machine size is 16 GiB.

## ADR-011: Hand-written, rule-assembled corpus (Phase 2)
Text is written by hand and assembled by fixed rules; no LLM calls at build time. Free, reproducible, and every golden label can be checked in a test. Cost: it is synthetic, more uniform than real documentation, and the same author wrote both query splits.

## ADR-012: Re-indexing switches versions with one database commit
Point ids include an index key (content, parser version, embedder, chunk size). New points are written first and are not servable; one PostgreSQL commit moves `served_key`; old points are deleted afterwards. Rejected: replacing points in place, which left old and new text live after a failed write, so removed text could still be served. **Contract for retrieval:** drop any candidate whose `index_key` differs from `Registry.servable()`, and check again before returning an answer.

## ADR-013: Metadata-only changes never re-embed
A folder, tier, title or supersede change updates the payload only. Payload folder and tier are filters and labels, never authorization.

## ADR-014: Ordering and supersession rules
A `revision` lower than the stored one is rejected and deletes leave tombstones. Revision 0 means unversioned and cannot be ordered. Supersede cycles are rejected; a document stays superseded through a deleted middle of a chain.

## ADR-015: OpenFGA connection pool 80 and 10 concurrent checks per batch
With the defaults, BatchCheck on cold data hit the 3 s deadline (failing closed). A larger pool alone or a concurrency cap alone did not fix a 12-user burst; both together did. See METRICS. Pool starvation is inferred from these experiments, not traced inside OpenFGA. The values suit this laptop stack and need load testing before production.

## ADR-016: Phase 2 gate is run from the ingest worker
The blueprint names `pytest packages/parsing`; the re-embedding gate is a property of the indexer, so its test lives in `apps/ingest_worker`.

## ADR-017: Ingestion is direct calls for now
Redis Streams and dead-letter handling are deferred to the API phase, when something produces events.

## ADR-018: The registry is authoritative, and results are checked twice
Served version and superseded state come from PostgreSQL, not the Qdrant payload, which can lag. Permissions and versions are re-checked before returning, and all candidates again before reranking when refills ran. Cost: extra OpenFGA and database round trips per search. Limit: a change after the last check is not seen.

## ADR-019: Title-only chunks are not indexed
A chunk that is just a heading already carried by its child sections has no content and takes a result slot.

## ADR-020: BM25 average length 40, not the library's 256
Section chunks average about 30 words. Chosen by comparing two values on the dev split only. It should track the corpus; recompute it for a different one.

## ADR-021: The query set was changed after the first ablation
The first run showed no lift on the `hybrid-vs-dense` category. Most of its queries contained no identifier, and some labelled sections never mentioned the identifier asked about. Those are now `paraphrase`, and identifier lookups are generated mechanically from every document, not hand-picked. This was done after seeing a dev result, which is why both runs are recorded in METRICS. The test split had not been run.

## ADR-022: Rejected retrieval changes
Appending a document's identifiers to every chunk lowered identifier recall@5 from 0.81 to 0.57 on dev. Weighting sparse results higher for identifier queries changed little. Neither was adopted.

## ADR-023: BGE reranker base, hybrid, strategy B as defaults
Best ranking of the measured configurations. MiniLM is several times faster and ranked lower on dev. BGE costs about 2.3 s per query on an M2 with CoreML, which is too slow for interactive use; a GPU, fewer candidates or a smaller model are the options. Strategy B is the default because it does not depend on listing every permitted document.

