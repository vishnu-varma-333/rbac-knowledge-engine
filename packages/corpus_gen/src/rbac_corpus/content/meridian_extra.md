=== d rfc-094 | architecture.rfcs | T | RFC-094 Payment state machine
## States
A payment moves through `CREATED`, `AUTHORIZED`, `CAPTURED`, `SETTLED`, with `PENDING_REVIEW` and `FAILED` as side exits.

## Transition rules
Transitions are not free form. Each one is a row in the transition table, checked inside the same database transaction that writes the event, so that two workers cannot move the same payment in different directions. The command handler reads the current state with `SELECT ... FOR UPDATE`, looks up the pair of current state and requested event, and rejects anything that is absent with `ERR_INVALID_TRANSITION`. We deliberately do not let callers request a target state. They submit an event such as capture, void or settle, and the table decides where that leads. This keeps partner integrations from depending on our internal state names and lets us add an intermediate state without breaking anyone. A capture on an authorisation older than 7 days is rejected, because card schemes release the hold by then and a late capture would be charged back. Voids are accepted only before capture; after capture the caller must issue a refund instead. Events that arrive twice are harmless: the handler compares the event identifier with the last applied one and returns the current state without writing. Out of order events from the acquirer, most often a settlement notice that overtakes the capture confirmation, are parked in the `deferred_events` table and replayed every 30 seconds for up to one hour. After that hour they are surfaced to an operator queue, since silently dropping them would leave money unaccounted for. Every applied transition emits one domain event through the outbox, never a direct publish, so consumers cannot see a change that later rolled back. Reporting reads these events and must tolerate at-least-once delivery.

## Metrics
`payment_transition_rejected_total` is labelled by the event name.
?x dev-maya | Transition rules | ERR_INVALID_TRANSITION | What response do I get when I ask for a move the payment lifecycle does not permit?
?a newhire-noor | Transition rules | older than 7 days | Can we still capture money that was authorised more than a week ago?
?a dev-maya | Transition rules | deferred_events | What happens to an acquirer notice that arrives before the step it depends on?

=== t rfc-096 | architecture.rfcs | T | RFC-096 Data residency for European merchants
## Scope
Merchants with `data_region = eu` keep personal data in `eu-west-1` and `eu-central-1` only.

## Routing
The gateway pins these merchants to the European cell. A request that would cross regions fails with `ERR_REGION_PINNED`.

## Analytics
Only aggregated figures leave the region.
?x dev-maya | Routing | ERR_REGION_PINNED | What does ERR_REGION_PINNED indicate?
?a newhire-noor | Analytics | aggregated figures | Is any information about European customers exported for reporting elsewhere?

=== d adr-031 | architecture.adrs | T | ADR-031 Redis Streams for local queues
## Context
Developers could not run SQS offline.

## Decision
Redis Streams with consumer groups locally, SQS in the cloud, behind one queue interface.

## Consequences
Poison messages move to a dead letter stream after 5 deliveries.
?a dev-maya | Consequences | 5 deliveries | How many attempts does a bad message get locally before it is parked?

=== t api-reporting | api.specs | T | Reporting API
## Jobs
`POST /v1/reports` creates an asynchronous report.

## Columns
| Column | Type |
|---|---|
| payment_id | uuid |
| net_minor | int64 |
| fee_minor | int64 |

## Rate limit
Five concurrent report jobs per merchant, then `ERR_REPORT_BUSY`.
?x dev-maya | Rate limit | ERR_REPORT_BUSY | When will the reporting service answer ERR_REPORT_BUSY?

=== d infra-network-segmentation | infra.guides | T | Network segmentation
## Zones
Edge, application, data and a sealed card zone.

## Rules
Security groups are default deny. The card zone accepts traffic only from the gateway on port 8443.

## Changes
Every rule change goes through Terraform review.
?a infra-ivy | Rules | port 8443 | Which port may reach the cardholder zone?

=== t infra-capacity-planning | infra.guides | T | Capacity planning
## Cadence
Capacity is reviewed monthly, with a deeper look before the November peak.

## Method
We plan from the busiest five minute window of the previous quarter, not from averages, because payment traffic is spiky and an average hides the lunchtime and payday peaks that actually break things. For each tier we record the peak request rate, the CPU and memory used at that rate, and the point at which latency starts to bend upward in load tests. The headroom target is that a tier can absorb twice the observed peak while losing one availability zone. That means the steady state utilisation target is about 35 percent of CPU for stateless services. Databases are planned differently: we size the primary so that write throughput at peak stays under half of what the load test sustained, and we keep storage growth visible twelve months ahead. Queues are planned on drain time rather than depth: after a one hour consumer outage the backlog must clear within twenty minutes, which fixes the minimum number of partitions and consumers. Quota requests to the cloud provider are filed six weeks before they are needed, since increases for large instance families are not instant. Autoscaling is configured to react to queue lag and request concurrency rather than CPU alone, and every scaling policy has a maximum so that a retry storm cannot scale us into a bill or exhaust database connections. The outcome of each review is a short table of tiers, current headroom and the date at which headroom runs out if growth continues. Anything with less than three months of runway gets a named owner and a ticket before the meeting ends. We also record what we got wrong last time, comparing the forecast with the observed peak, and if the error is larger than a fifth we revisit the growth assumption instead of quietly adding machines.

## Ownership
Platform infra owns the model; service teams own their numbers.
?a infra-ivy | Method | 35 percent | What steady state processor utilisation do we aim for on stateless services?
?a newhire-noor | Method | twenty minutes | After an hour long consumer outage, how quickly must the queued work be cleared?

=== d infra-vault-operations | security.threat-models | R | Vault operations guide
## Topology
Five Vault nodes using integrated storage, spread over three zones.

## Unsealing
Auto unseal uses a KMS key. Manual recovery needs three of five key shares.

## Audit
Audit devices write to an append-only bucket for 400 days.
?a sec-lead | Audit | 400 days | For how long is the secret store's access trail preserved?
?x sec-analyst-omar | Unsealing | three of five | How many shares are needed to recover the secret store by hand?

=== t runbook-clickhouse-lag | operations.runbooks | T | Analytics replication lag
## Symptoms
`CDCLagHigh` when Debezium is more than 300 seconds behind.

## Steps
Check the replication slot with `pg_replication_slots`, then restart the connector with `connectctl restart ledger-cdc`.

## Caution
An inactive slot retains WAL and can fill the primary disk.
?x infra-ivy | Steps | connectctl restart | The change data capture feed stalled. How do I bounce the connector?
?a sre-sam | Caution | fill the primary disk | What is the danger of leaving an unused replication slot behind?

=== d sec-postmortem-034 | security.postmortems | R | Public snapshot of a staging database
## Summary
A staging snapshot was shared publicly during a migration.

## Impact
It held synthetic data only and was public for 5 hours.

## Actions
Block public snapshot sharing with an organisation policy.
?a sec-lead | Impact | 5 hours | How long was the staging database copy open to the world?
?d newhire-noor | Impact | synthetic data only | Did the public snapshot contain real customer data?
