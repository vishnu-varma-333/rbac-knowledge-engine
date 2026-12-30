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

## ADR-007: LlamaIndex Workflows, not LangGraph (planned, Phase 3)
The query path is a mostly fixed pipeline with security gates. LangGraph is already shown in another project.

## ADR-008: Folder pre-filter as a third retrieval strategy (planned, Phase 3)
`ListObjects` is capped (1,000 results, 3 s by default) and the server does not say when it stops.

## ADR-009: No answer cache; traces carry ids only (planned)
Both would be ways around authorization.

## ADR-010: Langfuse is an optional profile (planned)
Its recommended single-machine size is 16 GiB.

## ADR-011: Templated corpus (planned, Phase 2)
Free, reproducible and with known correct answers.
