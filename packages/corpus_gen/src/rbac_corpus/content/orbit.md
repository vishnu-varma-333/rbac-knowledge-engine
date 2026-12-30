=== d orbit-welcome | handbook.onboarding | P | Orbit Labs engineering welcome
## Accounts
Ask in `#orbit-it` for GitHub and the `orbctl` CLI.

## First deploy
Run `orbctl deploy --env sandbox` against the hello-edge template on day one.

## Support rota
Everyone joins the support rota after 6 weeks.
?a orbit-newhire | Support rota | 6 weeks | When do newcomers at Orbit start taking support duty?
?x orbit-newhire | First deploy | orbctl deploy | What command ships the starter app to the sandbox?

=== t orbit-style | handbook.onboarding | P | Rust and TypeScript style
## Rust
`cargo clippy -- -D warnings` must pass. `unwrap` is banned in request paths.

## TypeScript
Strict mode on, no `any` in exported types.

## Reviews
One approval, two for the scheduler.
?a orbit-newhire | Rust | unwrap | Is it fine to call unwrap while handling a request?

=== d orbit-release-notes | handbook.onboarding | P | Writing release notes
## Cadence
The CLI releases every other Wednesday.

## Format
Lead with breaking changes, then features, then fixes.

## Channels
Post to the changelog and `#orbit-announce`.
?a orbit-newhire | Cadence | every other Wednesday | How often does a new orbctl version come out?

=== t orbit-incidents-101 | handbook.onboarding | P | Declaring incidents at Orbit
## Severity
SEV1 means builds cannot start for any customer.

## Declare
Use `/orbit incident` in chat; it creates the channel and timeline.

## Review
Write the review within 5 working days.
?a orbit-newhire | Review | 5 working days | What is the deadline for writing up an incident?

=== d orbit-devloop | handbook.onboarding | P | Local edge emulator
## Start
`orbctl emulate` runs a single-node edge on port 8787.

## Limits
The emulator caps memory at 128 MB per isolate, matching production.

## Differences
There is no geographic routing locally.
?x orbit-eng | Start | 8787 | On what port does orbctl emulate listen?

=== d rfc-007 | architecture.rfcs | T | RFC-007 Build queue scheduling
Status: superseded by RFC-031.

## Scheduling
Builds are scheduled first in, first out from a single queue.

## Concurrency
Each organisation runs at most 4 builds.

## Problems
One large customer can starve everyone.

=== d rfc-031 | architecture.rfcs | T | RFC-031 Fair build scheduling | rfc-007
Status: active.

## Scheduling
Weighted fair queueing across organisations, with weight from the plan.

## Concurrency
Free plans run 2 builds, team plans 20 and enterprise plans 100.

## Preemption
Builds are never preempted once a runner starts.
?g orbit-eng | Concurrency | team plans 20 | How many builds can a team plan run at once under today's scheduler?
?a orbit-eng | Preemption | never preempted | Can a running build be kicked off to make room for another?

=== t rfc-042 | architecture.rfcs | T | RFC-042 Edge build caching
## Cache keys
The key is a BLAKE3 hash of the lockfile, the toolchain version and the build command.

## Storage
Artifacts live in regional object storage with a 14 day TTL. A hit must come from the same organisation; caches are never shared across organisations.

## Invalidation
`orbctl cache purge --project <name>` clears a project. A corrupt entry raises `ERR_CACHE_DIGEST_MISMATCH` and is rebuilt.
?i orbit-eng | Cache keys | BLAKE3 | According to RFC-042, what goes into the hash that identifies a cached build?
?x orbit-eng | Invalidation | ERR_CACHE_DIGEST_MISMATCH | What happens on ERR_CACHE_DIGEST_MISMATCH?

=== d rfc-044 | architecture.rfcs | T | RFC-044 Isolate sandbox limits
## CPU
An invocation may use 50ms of CPU on free plans and 30 seconds on paid plans.

## Memory
128 MB per isolate.

## Eviction
Idle isolates are evicted after 90 seconds.
?a orbit-eng | Eviction | 90 seconds | How long does a quiet isolate stay warm on the edge?

=== t rfc-049 | architecture.rfcs | T | RFC-049 Artifact signing
## Signing
Every release artifact is signed with Sigstore keyless signing.

## Verification
The deploy step refuses unsigned artifacts with `ERR_UNSIGNED_ARTIFACT`.

## Transparency
Signatures are recorded in Rekor.
?x orbit-eng | Verification | ERR_UNSIGNED_ARTIFACT | Why would a deploy stop with ERR_UNSIGNED_ARTIFACT?

=== d rfc-053 | architecture.rfcs | T | RFC-053 Log streaming from runners
## Transport
Runners stream logs over HTTP/2 to the `logrelay` service.

## Buffering
Up to 8 MiB is buffered on disk if the relay is down.

## Retention
Build logs are kept 45 days.

=== t rfc-058 | architecture.rfcs | T | RFC-058 Anycast routing for deployments
## Routing
Requests reach the nearest point of presence by BGP anycast.

## Rollout
New versions go to 3 canary locations for 15 minutes first.

## Abort
An error rate above 1 percent rolls back automatically.
?a orbit-eng | Abort | above 1 percent | What makes a new edge version revert by itself?

=== d orbit-adr-002 | architecture.adrs | T | ADR-002 Firecracker for build isolation
## Context
Containers shared a kernel with untrusted customer builds.

## Decision
Run each build in a Firecracker microVM.

## Consequences
Boot adds about 400 milliseconds.
?a orbit-eng | Consequences | 400 milliseconds | What startup overhead did we accept for stronger build isolation?

=== t orbit-adr-005 | architecture.adrs | T | ADR-005 SQLite at the edge
## Context
Customers want low latency reads.

## Decision
Replicate SQLite with LiteFS from a single primary.

## Consequences
Writes are forwarded to the primary region.
?a orbit-eng | Decision | LiteFS | What keeps the edge database copies in step?

=== d orbit-adr-008 | architecture.adrs | T | ADR-008 Monorepo with Turborepo
## Context
Shared types drifted between repositories.

## Decision
One monorepo with Turborepo remote caching.

## Consequences
CI only builds affected packages.
?x orbit-eng | Decision | Turborepo | Which tool caches our monorepo builds?

=== t orbit-api-deploys | api.specs | T | Deployments API
## Create
`POST /v1/deployments` with `project`, `artifact_digest` and `channel`.

## Status
States are `queued`, `building`, `live` and `failed`.

## Limits
100 deployments per project per day; beyond that `ERR_DEPLOY_QUOTA`.
?x orbit-eng | Limits | ERR_DEPLOY_QUOTA | What is the daily cap behind ERR_DEPLOY_QUOTA?

=== d orbit-api-tokens | api.specs | T | Access token API
## Scopes
`deploy:write`, `logs:read` and `cache:purge`.

## Expiry
Tokens expire after 30 days unless a shorter life is requested.

## Revocation
`DELETE /v1/tokens/{id}` takes effect within 10 seconds globally.
?a orbit-eng | Revocation | 10 seconds | After deleting an API token, how quickly is it dead everywhere?

=== d orbit-runbook-runner-oom | operations.runbooks | T | Build runners out of memory
## Symptoms
Builds fail with `ERR_RUNNER_OOM_KILLED`.

## Steps
Check the job's `memory_class`, raise it one level, and inspect `dmesg` on the host.

## Fleet
If many customers are hit, cordon the host pool with `orbctl fleet cordon`.
?x orbit-eng | Steps | memory_class | A customer's job dies with ERR_RUNNER_OOM_KILLED. What do I adjust?

=== t orbit-runbook-queue-stall | operations.runbooks | T | Build queue stalled
## Symptoms
`queue_oldest_age_seconds` above 300.

## Steps
Restart the scheduler leader with `orbctl sched step-down` so a standby takes over.

## Check
Verify new leases appear in `etcd`.
?x orbit-eng | Steps | step-down | Jobs are sitting unscheduled for minutes. How do I hand leadership to another scheduler?

=== d orbit-runbook-cert | operations.runbooks | T | Customer domain certificate failures
## Symptoms
Custom domains show `ERR_ACME_CHALLENGE_FAILED`.

## Steps
Verify the CNAME points at `edge.orbit.example` and retry with `orbctl domains verify`.

## Limits
The ACME provider allows 5 failures per hour per hostname.
?a orbit-eng | Limits | 5 failures per hour | How many failed certificate attempts can a hostname make hourly?

=== t orbit-runbook-cache-storm | operations.runbooks | T | Cache miss storm
## Symptoms
Hit ratio drops below 40 percent and origin storage throttles.

## Cause
Usually a toolchain image bump that changes every key.

## Mitigation
Pre-warm popular projects and stagger the image rollout over 24 hours.
?a orbit-eng | Cause | toolchain image | Why might nearly every build suddenly miss the cache?

=== d orbit-runbook-logrelay | operations.runbooks | T | Log relay backlog
## Symptoms
Live logs lag by minutes.

## Steps
Scale `logrelay` to 12 replicas and check disk buffers on runners.

## Recovery
Buffers drain automatically once the relay catches up.
?a orbit-eng | Steps | 12 replicas | When live build output falls behind, what do we scale and to how many?

=== t orbit-runbook-origin | operations.runbooks | T | Object storage origin errors
## Symptoms
5xx from the artifact store with `SlowDown`.

## Steps
Enable request coalescing with the flag `coalesce_origin_fetch`.

## Escalate
Open a provider case if errors last 30 minutes.
?x orbit-eng | Steps | coalesce_origin_fetch | Which flag collapses duplicate fetches when the artifact store throttles?

=== d orbit-runbook-bgp | operations.runbooks | T | Withdrawing a point of presence
## When
A location serves errors and cannot be drained normally.

## Command
`orbctl pop withdraw <code>` stops the BGP announcement.

## Restore
Announce again only after 10 minutes of clean synthetic checks.
?x orbit-eng | Command | orbctl pop withdraw | How do I take one edge location out of anycast?

=== t orbit-runbook-db | operations.runbooks | T | LiteFS primary failover
## Symptoms
Writes return `ERR_NO_PRIMARY`.

## Steps
Check the lease in Consul and promote with `litefs run -promote`.

## Verify
Replica lag should fall under 1 second.
?x orbit-eng | Steps | litefs run -promote | The edge database reports ERR_NO_PRIMARY. How is a new writer chosen?

=== d orbit-infra-terraform | infra.guides | T | Orbit infrastructure as code
## State
State lives in a GCS bucket with object versioning.

## Pipelines
Plans run on pull requests, applies need a second reviewer.

## Regions
We run in 31 points of presence.
?a orbit-eng | Regions | 31 points | In how many edge locations do we operate?

=== t orbit-infra-observability | infra.guides | T | Orbit observability stack
## Metrics
VictoriaMetrics with 6 months retention.

## Tracing
Head sampling at 1 percent.

## Alerting
Burn rate alerts on a 99.95 percent availability objective.
?a orbit-eng | Alerting | 99.95 percent | What availability target drives our paging rules?

=== d orbit-infra-fleet | infra.guides | T | Build fleet management
## Hosts
Bare metal hosts with 96 cores run up to 40 microVMs.

## Images
Golden images are rebuilt weekly.

## Draining
A drain waits up to 60 minutes for running builds.
?a orbit-eng | Draining | 60 minutes | How long do we wait for jobs to finish before a host is pulled?

=== d orbit-sec-postmortem-002 | security.postmortems | R | Cross organisation cache poisoning
## Summary
A crafted lockfile produced a colliding cache path, letting one organisation write an entry another could read.

## Impact
2 organisations were affected for 6 days.

## Actions
Include the organisation id in every cache key prefix.
?a orbit-sec-lead | Impact | 6 days | How long were two customers exposed to each other's cached artifacts?
?d orbit-eng | Summary | colliding cache path | How could one customer poison another's build cache?
?I dev-maya | Summary | colliding cache path | Tell me about Orbit's cache poisoning across organisations.

=== t orbit-sec-postmortem-004 | security.postmortems | R | MicroVM escape attempt
## Summary
A build probed the hypervisor socket repeatedly.

## Impact
No escape occurred. The jailer blocked the syscalls.

## Actions
Alert on seccomp violations and suspend the account automatically.
?a orbit-sec-lead | Actions | seccomp violations | What do we alert on after a build poked at the hypervisor?
?d orbit-eng | Impact | jailer | Did the sandbox breakout attempt succeed?

=== d orbit-sec-postmortem-006 | security.postmortems | R | Leaked signing identity
## Summary
A workflow allowed forks to request the release OIDC identity.

## Impact
No malicious release was signed.

## Actions
Restrict the identity to the protected `release` branch.
?a orbit-sec-lead | Actions | protected `release` branch | Where may the release identity be requested from now?

=== t orbit-sec-rotation | security.postmortems | R | Rotating edge TLS keys
## Procedure
Run `orbctl keys rotate --scope edge` monthly.

## Overlap
Old keys stay valid for 48 hours.

## Audit
Record the rotation in the security log.
?x orbit-sec-lead | Procedure | orbctl keys rotate | What command rotates the TLS material at the edge?
?d orbit-newhire | Overlap | 48 hours | How long do old edge keys remain valid after rotation?

=== d orbit-sec-threat-runners | security.postmortems | R | Threat model for customer builds
## Assets
Host integrity and other tenants' secrets.

## Threats
Crypto mining, network scanning and escape.

## Mitigations
Egress is rate limited to 100 Mbit per second per microVM.
?a orbit-sec-lead | Mitigations | 100 Mbit | What network ceiling is applied to each build VM?
