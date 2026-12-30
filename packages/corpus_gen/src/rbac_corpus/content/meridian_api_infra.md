=== d api-payments-create | api.specs | T | Payments API create endpoint
## Request
`POST /v2/payments` with `amount_minor`, `currency`, `source` and `capture_mode`.

```json
{"amount_minor": 1299, "currency": "EUR", "source": "tok_4f9a", "capture_mode": "automatic"}
```

## Responses
| Status | Meaning |
|---|---|
| 201 | authorised |
| 402 | declined with `decline_code` |
| 422 | validation failed |

## Limits
The minimum amount is 50 minor units and the maximum is 99999999.
?a newhire-noor | Limits | 50 minor units | What is the smallest charge the create payment call accepts?
?x dev-maya | Request | capture_mode | What field controls whether funds are captured right away?

=== t api-refunds | api.specs | T | Refunds API
## Request
`POST /v2/payments/{id}/refunds` with an optional `amount_minor` for partial refunds.

## Constraints
Refunds are allowed for 180 days after capture. The sum of refunds cannot exceed the captured amount, else `ERR_REFUND_EXCEEDS_CAPTURE`.

## Events
Emits `payments.refund.created` and later `payments.refund.settled`.
?x dev-maya | Constraints | ERR_REFUND_EXCEEDS_CAPTURE | When do we reply with ERR_REFUND_EXCEEDS_CAPTURE?
?a newhire-noor | Constraints | 180 days | What is the window for giving a customer their money back after capture?

=== d api-ledger-grpc | api.specs | T | Ledger gRPC service
## Methods
```proto
service Ledger {
  rpc Post(PostRequest) returns (PostReply);
  rpc Balance(BalanceRequest) returns (BalanceReply);
}
```

## Errors
`Post` returns `ALREADY_EXISTS` when `source_ref` was used before, which callers treat as success.

## Deadlines
Clients should set a 500ms deadline for `Balance`.
?a dev-maya | Errors | treat as success | How should a caller react if posting says the source reference already exists?

=== t api-merchant-onboarding | api.specs | T | Merchant provisioning API
## Create
`POST /internal/merchants` requires `legal_name`, `country` and `risk_tier`.

## Activation
A merchant stays `pending_kyb` until the verification webhook arrives. Payments are refused with `ERR_MERCHANT_INACTIVE`.

## Pagination
List endpoints use cursor pagination with a page size of at most 100.
?x dev-maya | Activation | ERR_MERCHANT_INACTIVE | Why would a brand new account get ERR_MERCHANT_INACTIVE?
?a newhire-noor | Pagination | at most 100 | What is the largest page I can request from list calls?

=== d api-webhooks-admin | api.specs | T | Webhook endpoint management API
## Registration
`POST /v2/webhook_endpoints` accepts up to 16 endpoints per merchant.

## Secrets
The signing secret is shown once at creation. Rotation keeps the old secret valid for 24 hours.

## Replay
`POST /v2/events/{id}/redeliver` resends one event.
?a dev-maya | Secrets | 24 hours | After rotating a signing secret, how long does the previous one keep working?

=== t api-audit-export | api.specs | T | Audit export API
## Exports
`POST /v1/audit/exports` produces newline-delimited JSON for a date range of at most 31 days.

## Delivery
A presigned link valid for 15 minutes is returned when the job completes.

## Format
Each line has `actor`, `action`, `object` and `at`.
?a newhire-noor | Delivery | 15 minutes | How long can I use the download link for an audit dump?

=== d infra-kubernetes-clusters | infra.guides | T | Kubernetes cluster layout
## Clusters
Three production clusters, one per region, plus `staging-eu`.

## Node pools
| Pool | Instance | Purpose |
|---|---|---|
| general | m7g.2xlarge | stateless services |
| memory | r7g.4xlarge | caches and projectors |
| batch | c7g.4xlarge spot | settlement jobs |

## Upgrades
Control planes are upgraded one minor version at a time, staging first, with a 7 day soak.
?a newhire-noor | Upgrades | 7 day soak | How long does a new Kubernetes version sit in staging before production?
?x infra-ivy | Node pools | c7g.4xlarge | What machine type do the settlement batch workloads run on?

=== t infra-terraform-modules | infra.guides | T | Terraform module conventions
## Layout
Modules live in `terraform/modules`, stacks in `terraform/stacks/<env>`.

## Versioning
Modules are pinned by git tag. Floating references are rejected by CI.

## Drift
A nightly `terraform plan` posts drift to `#infra-drift`.
?a newhire-noor | Drift | nightly | How do we notice when real cloud resources no longer match the code?

=== d infra-log-retention | infra.guides | T | Logging platform guide
## Pipeline
Vector agents forward to Loki, partitioned by namespace.

## Retention
Application logs are retained for 30 days in Loki and then deleted.

## Cardinality
Never use request IDs as labels; put them in the line body.
?a newhire-noor | Cardinality | request IDs | Should I turn a request identifier into a Loki label?

=== d infra-log-storage-costs | infra.guides | T | Observability cost controls
## Sampling
Debug logs are dropped at the agent in production.

## Retention
To control spend, application logs are kept for 14 days and are not archived.

## Budgets
Each team gets a monthly ingestion budget of 500 GB.
?a newhire-noor | Budgets | 500 GB | What log volume allowance does each team have per month?

=== t infra-db-backups | infra.guides | T | Database backup standard
## Schedule
Full base backups nightly at 01:00 UTC with continuous WAL archiving.

## Restore drills
A restore is rehearsed on the first Wednesday of every month.

## Encryption
Backups are encrypted with a KMS key separate from the data volume key.
?a infra-ivy | Restore drills | first Wednesday | When do we practise recovering the database from backup?

=== t infra-ci-runners | infra.guides | T | Self hosted CI runners
## Pools
Runners are ephemeral pods managed by `actions-runner-controller`.

## Cache
Docker layer cache lives on a 200Gi volume per node, wiped weekly.

## Secrets
Runners get OIDC tokens, never long-lived cloud keys.
?a newhire-noor | Secrets | OIDC tokens | How do build agents authenticate to the cloud?
