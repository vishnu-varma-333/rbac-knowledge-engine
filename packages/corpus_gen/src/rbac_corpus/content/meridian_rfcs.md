=== d rfc-012 | architecture.rfcs | T | RFC-012 Payment retry policy
Status: superseded. Kept for the record of how retries behaved during 2024.

## Retry schedule
Failed card authorisations are retried 5 times with a fixed delay of 30 seconds. There is no jitter.

## Which errors are retried
Any response with an HTTP 5xx status is retried, including `ERR_ACQUIRER_TIMEOUT`.

## Known weaknesses
The fixed delay caused synchronised retry waves against the acquirer after short outages.

=== d rfc-042 | architecture.rfcs | T | RFC-042 Payment retry policy v2 | rfc-012
Status: active. This replaces RFC-012.

## Retry schedule
Card authorisations are retried at most 3 times using exponential backoff starting at 2 seconds, factor 4, with full jitter. The total retry budget is 45 seconds, after which the payment moves to `PENDING_REVIEW`.

| Attempt | Base delay | Jitter |
|---|---|---|
| 1 | 2s | full |
| 2 | 8s | full |
| 3 | 32s | full |

## Idempotency requirement
Every retry reuses the original `Idempotency-Key` header. A retry without it is rejected with `ERR_IDEMPOTENCY_KEY_MISSING`.

## Which errors are retried
Only `ERR_ACQUIRER_TIMEOUT` and HTTP 503 are retried. A hard decline is final. The config key is `payments.retry.max_attempts`.

## Rollout
Enabled per merchant with the flag `retry_v2_enabled`, starting at 5 percent of traffic.
?g dev-maya | Retry schedule | at most 3 times | What is our current approach to re-attempting a failed card charge, and how many tries are allowed?
?g newhire-noor | Retry schedule | 45 seconds | How much total time do we spend re-attempting before a payment is parked for a human?
?x dev-maya | Which errors are retried | payments.retry.max_attempts | What does the setting payments.retry.max_attempts relate to, and which failures qualify?
?i dev-maya | Idempotency requirement | ERR_IDEMPOTENCY_KEY_MISSING | In RFC-042, what error comes back if a repeated attempt drops its idempotency header?

=== t rfc-019 | architecture.rfcs | T | RFC-019 Webhook delivery guarantees
Status: superseded by RFC-051.

## Delivery model
Webhooks are delivered at most once. A failed delivery is logged and dropped.

## Signing
Payloads are signed with a shared secret using HMAC SHA-1.

## Limits
Endpoints must answer within 30 seconds.

=== t rfc-051 | architecture.rfcs | T | RFC-051 Webhook delivery v2 | rfc-019
Status: active.

## Delivery model
Webhooks are delivered at least once. Failed deliveries are retried for 72 hours with increasing gaps, then moved to a dead letter queue the merchant can replay from the dashboard.

## Signing
Each payload carries an `X-Meridian-Signature` header: HMAC SHA-256 over the timestamp and body. Receivers must reject timestamps older than 5 minutes.

## Limits
Endpoints must answer within 10 seconds. After 500 consecutive failures the endpoint is disabled.
?g dev-maya | Delivery model | 72 hours | If a merchant's receiver is down, how long do we keep trying to push the event today?
?x newhire-noor | Signing | X-Meridian-Signature | What should a receiver check in the X-Meridian-Signature header to block replays?

=== d rfc-023 | architecture.rfcs | T | RFC-023 Double entry ledger schema
## Motivation
Balances were previously mutable columns, which made reconciliation guesswork. An append-only journal fixes that.

## Journal tables
```sql
CREATE TABLE journal_entry (
  entry_id uuid PRIMARY KEY,
  posted_at timestamptz NOT NULL,
  source_ref text NOT NULL UNIQUE
);
CREATE TABLE posting (
  entry_id uuid REFERENCES journal_entry,
  account_id bigint NOT NULL,
  amount_minor bigint NOT NULL,
  currency char(3) NOT NULL
);
```
Amounts are integers in minor units. Floating point is banned from the ledger.

## Balancing invariant
A deferred constraint trigger requires the postings of one entry to sum to zero per currency. A violation raises `ERR_LEDGER_UNBALANCED` and aborts the transaction.

## Balance materialisation
Balances are rebuilt from postings by a projector that checkpoints every 10000 entries. The journal stays the source of truth; the projection can be dropped and replayed at any time. During replay the API serves the last complete checkpoint and marks responses with `stale=true` so that callers can decide whether to wait. We considered synchronous balance updates inside the posting transaction and rejected them: hot merchant accounts would serialise every writer on a single row lock, and the lock waits we measured in the load test grew with the square of concurrency. We also considered a materialized view refreshed on a timer, which was simple but could not express per-account checkpoints and rebuilt everything even when one account had changed. The projector instead reads the journal by commit order, groups postings by account, and applies them in batches inside a transaction that also advances its checkpoint, which makes a crash safe to retry. Lag is exported as `ledger_projector_lag_entries`. The alert fires above 50000 entries for ten minutes, because at that size a balance can be several minutes old and settlement must not start. Operators rebuild a single account with `ledgerctl project --account <id>`, which takes a shared advisory lock so it cannot race the continuous projector. A full rebuild of the current journal takes roughly four hours on the replica. Run it there and compare the two projections account by account before swapping them, because a rebuild on the primary competes with authorisations for I/O. Any difference is a projector bug, never something to patch by hand: fix the code, replay the affected accounts and attach the comparison output to the ticket. Run it there and compare the two projections account by account before swapping them, because a rebuild on the primary competes with authorisations for I/O. Any difference is a projector bug, never something to patch by hand: fix the code, replay the affected accounts and attach the comparison output to the ticket.
?a dev-maya | Balancing invariant | ERR_LEDGER_UNBALANCED | What stops a journal entry whose debits and credits do not cancel out?
?x dev-maya | Balance materialisation | ledgerctl project | How do I recompute the balance of just one account from the journal?
?a dev-maya | Journal tables | minor units | In what numeric form do we store money amounts?

=== t rfc-027 | architecture.rfcs | T | RFC-027 Idempotency keys for public APIs
## Key format
Clients send an `Idempotency-Key` header of at most 128 characters. UUIDv4 is recommended.

## Storage
Keys are stored in Postgres with a hash of the request body and expire after 24 hours.

## Conflicts
Reusing a key with a different body returns 409 with `ERR_IDEMPOTENCY_MISMATCH`. A concurrent duplicate waits up to 2 seconds for the first request to finish.
?x dev-maya | Conflicts | ERR_IDEMPOTENCY_MISMATCH | What does ERR_IDEMPOTENCY_MISMATCH mean for a client?
?a newhire-noor | Storage | 24 hours | For how long does the API remember a previously seen request key?

=== d rfc-031 | architecture.rfcs | T | RFC-031 Service mesh adoption
## Choice
We adopt Linkerd for mutual TLS and golden metrics. Istio was rejected for its operational surface.

## Certificates
Workload certificates live 24 hours. The trust anchor is rotated yearly.

## Rollout order
Stateless services first, the ledger last, in three waves.
?a infra-ivy | Certificates | 24 hours | How long is each pod identity certificate good for under the mesh?
?g newhire-noor | Choice | Linkerd | Which mesh did we pick for encrypting traffic between services?

=== t rfc-036 | architecture.rfcs | T | RFC-036 Multi region read replicas
## Topology
The primary stays in `eu-west-1`. Read replicas run in `us-east-1` and `ap-southeast-2`.

## Staleness contract
Reads that tolerate lag may use a replica when `pg_stat_replication` lag is under 2 seconds. Ledger reads always go to the primary.

## Failover
Promotion is manual. The target recovery time is 15 minutes and the recovery point is under 1 minute.
?a dev-maya | Staleness contract | under 2 seconds | When is it acceptable to serve a query from a replica in another region?
?a sre-sam | Failover | 15 minutes | What recovery time objective did we set for promoting a standby region?

=== d rfc-047 | architecture.rfcs | T | RFC-047 Event schema registry
## Format
Events are Protobuf. Every topic has exactly one root message type registered before first publish.

## Compatibility
The registry enforces backward compatibility. Removing a field requires reserving its number.

## Naming
Topics are named `<domain>.<entity>.<verb>`, for example `payments.refund.created`.
?x dev-maya | Naming | payments.refund.created | What is the convention for naming a Kafka topic such as the refund one?
?a newhire-noor | Compatibility | reserving its number | What must I do if I delete a field from an event message?

=== t rfc-055 | architecture.rfcs | T | RFC-055 Rate limiting at the edge
## Algorithm
A sliding window counter in Redis, keyed by merchant and route.

## Default quotas
| Tier | Requests per second | Burst |
|---|---|---|
| starter | 25 | 50 |
| growth | 200 | 400 |
| enterprise | 1500 | 3000 |

## Failure behaviour
If Redis is unreachable the gateway fails open for reads and fails closed for payment creation, returning 503 with `ERR_RATELIMIT_BACKEND`.
?a dev-maya | Default quotas | 200 | What request rate does a growth plan merchant get by default?
?x dev-maya | Failure behaviour | ERR_RATELIMIT_BACKEND | Under what conditions would a caller see ERR_RATELIMIT_BACKEND?

=== d rfc-061 | architecture.rfcs | T | RFC-061 Preview environments
## Lifecycle
Each pull request gets a namespace `pr-<number>`, destroyed on merge or close.

## Data
Previews are seeded with synthetic data only. Copying production snapshots is forbidden.

## Quotas
Each namespace is capped at 4 CPU and 8Gi of memory.
?a infra-ivy | Quotas | 4 CPU | How much compute can one pull request environment consume?
?a newhire-noor | Data | synthetic data | Can I load a copy of production into my review environment?

=== t rfc-066 | architecture.rfcs | T | RFC-066 Tokenisation vault boundaries
## Scope
Only the `vault-tokenizer` service sees raw card numbers. Everyone else handles tokens prefixed `tok_`.

## Network isolation
The tokenizer runs in its own VPC with no egress to the internet.

## Performance
Target p99 for tokenise is 35 milliseconds.
?a dev-maya | Performance | 35 milliseconds | What latency objective applies to turning a card number into a token?
?a dev-maya | Scope | vault-tokenizer | Which single component is allowed to handle unmasked PANs?

=== d rfc-072 | architecture.rfcs | T | RFC-072 Background job framework
## Queues
Jobs run on Temporal. Cron-style shell jobs are being removed.

## Retries
Activities retry with a maximum interval of 5 minutes. Non-retryable errors must be typed.

## Visibility
Every workflow sets the `merchant_id` search attribute.
?x dev-maya | Visibility | merchant_id | Which search attribute must workflows set so we can find them per customer?
?a newhire-noor | Queues | Temporal | What orchestration engine replaces our old scheduled scripts?

=== t rfc-077 | architecture.rfcs | T | RFC-077 Feature flag governance
## Ownership
Each flag has an owner and an expiry date in `flags.yaml`.

## Expiry
A flag older than 90 days fails the nightly lint and pages nobody, but blocks the owner's next merge.

## Kill switches
Operational kill switches are exempt and are prefixed `ks_`.
?a dev-maya | Expiry | 90 days | What happens to a toggle that has been around for more than a quarter?
?x infra-ivy | Kill switches | ks_ | How are emergency off switches distinguished from ordinary flags?

=== d rfc-080 | architecture.rfcs | T | RFC-080 Zero downtime schema migrations
## Expand and contract
Add nullable columns first, backfill in batches, switch reads, then drop the old column a release later.

## Lock budget
Every migration sets `lock_timeout = '2s'`. A migration that cannot take its lock aborts and retries later.

## Backfill pacing
Batches of 5000 rows with a 100ms pause, watching replica lag.
?x dev-maya | Lock budget | lock_timeout | What lock_timeout value must a database migration use?
?a infra-ivy | Backfill pacing | 5000 rows | How large is each chunk when we backfill a new column?

=== t rfc-083 | architecture.rfcs | T | RFC-083 Settlement batching
## Cutoff
The settlement batch closes at 23:00 UTC. Later captures roll to the next day.

## File generation
Files are written to `s3://meridian-settlement/outbound/` and acknowledged by the bank within 2 hours.

## Partial failure
A rejected line is excluded and re-queued; the rest of the file proceeds.
?a dev-maya | Cutoff | 23:00 UTC | Until what time can a capture still make today's payout run?
?a newhire-noor | Partial failure | re-queued | What happens to the other payouts when the bank rejects a single row?

=== d rfc-088 | architecture.payments-private | T | RFC-088 Acquirer failover routing
Restricted to core payments while the commercial terms are being negotiated.

## Routing rule
When the primary acquirer error rate exceeds 8 percent over 5 minutes, route 100 percent of new authorisations to the secondary acquirer, code name Heron.

## Cost ceiling
Failover may run at most 6 hours before a finance review, because Heron charges 0.35 percent more.

## Manual override
`routectl force --acquirer heron --ttl 1h` pins traffic.
?a dev-maya | Routing rule | 8 percent | At what error level do we shift card traffic to the backup acquirer?
?r dev-maya | Cost ceiling | 6 hours | How long can we stay on the secondary acquirer before finance has to look?
?d newhire-noor | Routing rule | Heron | What is the code name of the backup acquirer in RFC-088?
?d infra-ivy | Manual override | routectl force | Show me the routectl command that pins traffic to another acquirer.

=== t rfc-089 | architecture.payments-private | T | RFC-089 Reserve requirements for high risk merchants
## Reserve percentage
Merchants flagged high risk keep a rolling reserve of 10 percent for 180 days.

## Review
The risk model is recalibrated quarterly by core payments.

## Exceptions
An exception needs two approvers and expires after one year.
?d sre-sam | Reserve percentage | 10 percent | What rolling reserve do we hold back from risky merchants?
?r dev-maya | Reserve percentage | 180 days | How long is money withheld from a high risk seller before release?

=== d rfc-091 | architecture.rfcs | T | RFC-091 Config distribution
## Mechanism
Services read configuration from `etcd` through the `confd` sidecar, which watches and rewrites `/etc/app/config.yaml`.

## Safety
A config push is staged to one cell, held for 10 minutes, then rolled out. Invalid YAML is rejected with `ERR_CONFIG_SCHEMA`.

## Rollback
`confctl rollback <revision>` restores any of the last 50 revisions.
?x infra-ivy | Safety | ERR_CONFIG_SCHEMA | What triggers ERR_CONFIG_SCHEMA when pushing settings?
?a newhire-noor | Rollback | last 50 revisions | How far back can I revert configuration changes?
