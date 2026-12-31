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

## ADR-006: Revocations are synchronous (built, Phase 4; see ADR-024)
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
Redis Streams and dead-letter handling are deferred to the API phase, when something produces events. Built in Phase 4, see ADR-028.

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

## ADR-024: Outbox ordering: per-object lock and supersession (built, Phase 4)
The audit row and the outbox row commit together, and all work on one object holds a PostgreSQL advisory lock from insert to apply, so changes apply in `seq` order. A new change marks unapplied rows for the same tuple `superseded_by`, so an old grant is never written after a newer revoke. A change that gives access waits while any older change that takes access away is unapplied anywhere in the tenant; revocations are never held back. Cost: one stuck revocation stops all grants in its tenant.

## ADR-025: Revocations are written twice
A write that timed out, or whose process died, can reach OpenFGA after a later revocation, and OpenFGA offers no conditional write to fence it. The worker writes each applied revocation again after 10 s. A write delayed beyond that is only found by `python -m rbac_acl.worker reconcile`, which repairs in the access-removing direction only.

## ADR-026: No admin check, no queued change
With OpenFGA unreachable the actor cannot be verified, so nothing is recorded and the caller gets an error. A revocation is queued only when the check succeeds and the write fails. Queuing unverified changes would let anyone remove access.

## ADR-027: A tenant always keeps one admin
Removing the last admin is refused, because only an admin can appoint another. Removing tenant membership from an admin is also refused: `admin` implies `member`, so it would report success and change nothing.

## ADR-028: Redis Streams ingestion with a submission sequence
Ack after commit, reclaim by idle time, dead-letter after 5 deliveries. Revisions cannot order revision 0 documents and a retry runs after newer messages, so each submission gets a sequence number and the indexer drops, under the document lock, one that a later submission replaces. Limits: if the later one is dead-lettered, neither is indexed and the previous version stays; a redelivered unversioned document can return after a delete.

## ADR-029: The ingest worker gives folder access, never the API
Accepting an upload records it and removes any other folder; it grants nothing. Under the index's per-document lock the worker removes other folders, commits the new version, then grants its folder, so served content is only visible to that version's folder or to nobody. `/acl` refuses to grant a document a folder. Costs: a moved or new document is unreadable until indexed, and stays unreadable if its job fails or is dead-lettered (upload it again). The ingest worker now needs OpenFGA and the outbox. Rejected: ordering the permission change with the enqueue, which still showed the old content to the new audience until indexing finished.

## ADR-030: Answering is plain async, not a Workflow
A straight line with early exits. A Workflow would add events that carry document text and a second cancellation path. Retrieval, which loops, stays a Workflow.

## ADR-031: A low score floor before the model
-7.52 on the BGE reranker: 1st percentile of the top score of answerable DEV queries; keeps 99% of them, rejects 13% of unanswerable ones (AUC 0.77). It saves hopeless calls and is not the quality gate. Valid only for this reranker; nothing enforces that.

## ADR-032: Re-check every document sent to the model
Not only cited ones: a claim can draw on a block it does not cite. A change gives the same abstention as missing evidence.

## ADR-033: Any verifier failure rejects the whole draft
Dropping one claim could leave an answer that says the opposite. Links are compared whole, commands and code verbatim, numbers as tokens. It proves provenance, not truth; false rejections are accepted.

## ADR-034: A stuck revocation closes the tenant's reads
`RevocationGuard` refuses reads while a narrowing change has failed or is older than 5 s. Coarse, because finding who is affected would rely on the stale graph. Cost: one stuck row is a tenant read outage.

## ADR-035: Separate audiences, stateless read-only MCP
API and MCP tokens are not interchangeable. MCP keeps no session, so identity cannot outlive a request, and has no write tools. No authorization server is included.

## ADR-036: No `superseded` flag in document views
It is set for a successor in any folder, so it revealed documents the reader may not see. Open: search still omits superseded documents whatever the reader can see, which allows the same inference more weakly.

Replaced by ADR-051.

## ADR-037: A small default model, called with nothing stored
`gpt-6-luna` (cheapest text model on OpenAI's page on 2026-12-30), strict JSON schema, `store=false`, no cache breakpoint, no tools, no retries, fixed base URL. Effort, output cap and timeout are unmeasured choices. Paid evaluation needs `--paid --max-usd` with worst-case reservation per call.

## ADR-038: The judge is a different model from the answerer
Default `gpt-6.1-terra`; a model grading its own answers is a weak check. `gpt-6-luna` is the cheap option. Neither is validated against human labels.

## ADR-039: Our own Ragas LLM class
`llm_factory` uses `instructor`, whose retries make calls the spending cap cannot see. Ours reserves the worst case before each call, never retries, and pins the standard service tier. Cost: it must follow Ragas API changes; the ID metrics already use a deprecated API with no replacement in 1.0.

## ADR-040: promptfoo gates a recorded report
The provider calls no model, so promptfoo cannot bypass the cap with concurrency or caching. A pass describes that run only.

## ADR-041: Ragas as a development dependency only
`ragas>=0.4.4,<0.5` brought 58 packages (LangChain and LangGraph among them) and moved `jiter` from 0.21.0 to 0.18.0. No runtime package imports it. Analytics are switched off.

## ADR-042: Unmet expectations stay as strict expected failures
No superseded note, conflicts only if the model reports them, and a hidden successor removes a public document from search (ADR-036). Not fixed yet: each changes what users are told, or needs another model check.

## ADR-043: Judge one query at a time by default
`--workers` can judge several queries at once under the same spending cap, but on the development laptop 4 workers beside a second eval pushed permission checks past their deadline and invalidated the run. The default is 1; raise it only on a machine with headroom and check `judge_errors`.

## ADR-044: The trace carries no deny information
Own authorized hits and stage times only: no denied ids, titles or counts, and scores only from the reranker. Deviates from the brief's "allow/deny decisions". Timing stays a weak side channel, so it needs `RBAC_DEV_TRACE` on loopback.

## ADR-045: Dev identities through a guarded loopback proxy
The UI uses the existing `X-Test-Principal` flag, unchanged. Because the Vite proxy makes requests look local, it binds loopback and refuses foreign peers, hosts and origins. No login is built; a production build has no identity.

## ADR-046: SQS standard queue, PostgreSQL ledger, number at acceptance
FIFO would order by send time, after the S3 upload. Each upload is numbered under the document lock with its folder change, and the highest (revision, number) wins, in both queues.

## ADR-047: Every body goes to S3
One code path instead of a size threshold, and the queue holds no document text. Bodies expire at 30 days, longer than both retentions together.

## ADR-048: Qdrant on an EC2 host, not Fargate
Qdrant requires block storage and rules out network filesystems. Cost: a single point of failure.

## ADR-049: The ALB forwards only listed paths
Default 404, so internal endpoints are unreachable however they are encoded. A test fails when a route is missing from the list.

## ADR-050: Two-step deploy
Application services stay at zero until the OpenFGA store and model ids are supplied as context. There is no empty-store bootstrap yet.

## ADR-051: Supersession is judged per caller
A document counts as superseded only for a caller who may view a served successor. Then it is left out and the answer says what replaced it. For anyone else it behaves like any current document, so nothing reveals that a restricted successor exists. Trade-off: those readers can be answered from content that is out of date, and they are not told. Search now retrieves superseded points and drops them after the permission check, so they take candidate places. Response time can still hint that a successor exists.

## ADR-052: A best-effort log of denials
Tenant admins see, through `/audit`, which caller was refused which document id. Ids, caller, time and surface only. It is written after the decision, on a bounded queue, so it cannot change or delay an answer; under load or database failure entries are lost and logged. It is not a compliance-grade audit trail.

## ADR-053: Restricted documents may not go where the whole tenant can read
A `RESTRICTED_SECURITY` document is refused at upload and publication if every tenant member who is in some team could view its folder or direct grants. Limits: a later grant can still widen a folder; queued grants are not seen; the corpus command line does not run the rule; `TEAM_CONFIDENTIAL` is not covered; where the only populated team is the authorized one, restricted uploads are refused.

## ADR-054: Tracing without an SDK, off by default
Langfuse receives spans built from an explicit list of fields over its OpenTelemetry HTTP endpoint: ids, scores, counts, times and outcome codes. No text, titles or anchors, and nothing about denials. No auto-instrumentation can capture more. Sending is in the background with a deadline. Never tried against a real Langfuse server.

## ADR-055: Byte positions next to line numbers
Chunks and citations carry UTF-8 byte offsets of the exact slice of the source, checked at ingest, as the blueprint asked. Line numbers stay for people.

## ADR-056: Upload status is derived, not written by the queue
`GET /documents/{doc_id}/status` (tenant admins) compares the newest accepted upload with the registry row, instead of adding a status column that the API, queue and worker would all have to keep correct. Limits: a job that never reaches the indexer (refused by the queue, malformed, worker crashing, dropped as stale) stays `PENDING_INGEST`; `INGEST_FAILED` can turn into `INDEXED` on a retry; `SKIPPED_UNCHANGED` is not stored.
