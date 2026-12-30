=== d adr-001 | architecture.adrs | T | ADR-001 Use PostgreSQL for the ledger
## Context
We need serialisable transactions and mature tooling. Document stores were considered.

## Decision
PostgreSQL 16 with synchronous replication to one standby in the same region.

## Consequences
Write scaling is vertical for now. We revisit sharding when sustained writes pass 8000 per second.
?a dev-maya | Consequences | 8000 per second | At what write volume do we plan to reconsider splitting the ledger database?

=== t adr-004 | architecture.adrs | T | ADR-004 Kafka over SQS for domain events
## Context
Several consumers need to replay history.

## Decision
Kafka with three brokers per availability zone and `min.insync.replicas=2`.

## Consequences
We operate brokers ourselves. Topic retention defaults to 7 days.
?x dev-maya | Decision | min.insync.replicas=2 | What value of min.insync.replicas did we settle on for the event brokers?
?a newhire-noor | Context | replay history | Why did we not choose a plain queue for domain events?

=== d adr-007 | architecture.adrs | T | ADR-007 gRPC internally and REST externally
## Context
Internal calls are chatty and typed; partners want plain HTTP.

## Decision
gRPC between services, REST at the edge, translated by the gateway.

## Consequences
Deadlines propagate on every internal call, defaulting to 800 milliseconds.

=== t adr-009 | architecture.adrs | T | ADR-009 Single writer per merchant partition
## Context
Concurrent updates to one merchant caused lock contention.

## Decision
Partition command processing by `merchant_id` across 64 partitions.

## Consequences
A very large merchant can saturate its partition; we accept this and monitor `partition_skew_ratio`.
?x dev-maya | Consequences | partition_skew_ratio | Which metric tells us one customer is overloading a shard of the command processor?
?a dev-maya | Decision | 64 partitions | Into how many slices is per-merchant command processing divided?

=== d adr-012 | architecture.adrs | T | ADR-012 Terraform state in S3 with DynamoDB locks
## Context
Local state files were being overwritten.

## Decision
Remote state in S3 with versioning, locks in the `tf-locks` DynamoDB table.

## Consequences
A crashed pipeline can leave a stale lock that must be removed by hand.
?x infra-ivy | Decision | tf-locks | What table holds the infrastructure-as-code lock entries?

=== t adr-015 | architecture.adrs | T | ADR-015 OpenTelemetry for instrumentation
## Context
Three vendor SDKs were in use at once.

## Decision
OpenTelemetry SDKs exporting OTLP to a collector daemonset.

## Consequences
Vendor changes now happen in collector config only. Span attributes are limited to 128 per span.
?a newhire-noor | Consequences | 128 per span | Is there a cap on how many attributes a span may carry?

=== d adr-018 | architecture.adrs | T | ADR-018 Money as integer minor units
## Context
Float rounding caused one cent mismatches in settlement.

## Decision
All amounts are `int64` minor units with an explicit ISO 4217 currency.

## Consequences
Zero-decimal currencies such as JPY use an exponent table in the `money` library.
?x dev-maya | Consequences | JPY | How does our money library cope with yen, which has no cents?

=== t adr-021 | architecture.adrs | T | ADR-021 Argo CD for GitOps delivery
## Context
Imperative deploy scripts drifted from reality.

## Decision
Argo CD with automated sync and self-heal enabled for everything except the ledger.

## Consequences
Manual `kubectl edit` changes are reverted within 3 minutes.
?a infra-ivy | Consequences | 3 minutes | If I hand-edit a deployment in the cluster, how soon is it undone?

=== d adr-025 | architecture.adrs | T | ADR-025 Read models in ClickHouse
## Context
Dashboard queries were harming the primary database.

## Decision
Change data capture into ClickHouse through Debezium.

## Consequences
Dashboards may lag by up to 60 seconds.
?a newhire-noor | Consequences | 60 seconds | How stale can merchant dashboards be?

=== t adr-028 | architecture.adrs | T | ADR-028 Deprecate the monolith billing job
## Context
The nightly billing job ran for 9 hours and could not resume.

## Decision
Rewrite as resumable workflows, one per account.

## Consequences
Peak database load drops, at the cost of 40000 extra workflow executions a night.
?a dev-maya | Context | 9 hours | How long did the old overnight invoicing process take?
