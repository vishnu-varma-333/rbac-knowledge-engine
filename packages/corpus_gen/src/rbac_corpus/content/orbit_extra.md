=== t orbit-infra-artifact-gc | infra.guides | T | Artifact garbage collection policy
## Scope
Applies to unreferenced build artifacts.

## Retention
Unreferenced artifacts are deleted 7 days after their last access.
?a orbit-eng | Scope | unreferenced build artifacts | What kind of objects does the cleanup policy cover?

=== t orbit-runbook-artifact-gc | operations.runbooks | T | Reclaiming artifact storage
## When
Storage passes 80 percent of quota.

## Retention
Unreferenced artifacts must be kept for 30 days before removal, for rollback.
?a orbit-eng | When | 80 percent | At what fill level do we start freeing space in the artifact store?

=== d orbit-api-logs | api.specs | T | Log query API
## Query
`GET /v1/logs` with `project`, `since` and `level`.

## Pagination
At most 1000 lines per page with a `next_token`.

## Streaming
Add `follow=true` for server sent events.
?x orbit-eng | Streaming | follow=true | How do I tail logs through the HTTP interface?

=== t orbit-adr-011 | architecture.adrs | T | ADR-011 Rust for the edge router
## Context
Garbage collection pauses hurt tail latency.

## Decision
Rewrite the router in Rust on `hyper`.

## Consequences
p99 fell from 18ms to 6ms in the canary.
?a orbit-eng | Consequences | 6ms | What tail latency did the router rewrite achieve in the trial?

=== d orbit-runbook-dns | operations.runbooks | T | Edge DNS misrouting
## Symptoms
Users are sent to a distant location.

## Steps
Compare the answer from `dig +subnet` with the expected point of presence.

## Fix
Lower the geo database refresh interval to 6 hours.

## Notes
Misrouting after a provider change usually clears once the geolocation data refreshes. Before changing anything, collect three samples from affected users: their resolver address, the location that answered and the round trip time. A resolver that forwards queries from far away will legitimately be routed near the resolver rather than near the user, and no change on our side fixes that. If the samples show a whole network mapped to the wrong continent, open a correction with the geolocation vendor and record the ticket in the incident channel. As a stopgap, the router supports a static override file keyed by network prefix. Overrides must carry an expiry date no more than 14 days out, because stale overrides have caused more outages than the original misrouting. After adding one, watch the per-location request rate for ten minutes, since moving a large network can push a small location past its capacity and trigger shedding. Remove the override as soon as the vendor confirms the correction and verify with another set of samples. Do not withdraw the location that received the misrouted traffic; it is serving those users correctly, only slowly, and withdrawing it moves everyone else as well. Latency dashboards group by resolver country, so expect them to lag the fix by a few minutes while cached answers expire. When the incident closes, add the affected prefix to the synthetic probe list so that a repeat is caught by monitoring and not by a customer. If the same vendor has been wrong three times in a quarter, raise it at the infrastructure review.
?x orbit-eng | Steps | dig +subnet | Which lookup tool option shows where a client subnet gets routed?
?a orbit-eng | Notes | no more than 14 days | How long may a manual routing override stay in place?
