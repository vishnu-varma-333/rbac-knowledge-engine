=== d runbook-pg-wraparound | operations.runbooks | T | PostgreSQL transaction ID wraparound
## Symptoms
Writes fail and the log shows `ERR_PG_XID_WRAPAROUND`. The alert `PostgresXidAgeHigh` fires when `age(datfrozenxid)` passes 1.5 billion.

## Diagnosis
```sql
SELECT datname, age(datfrozenxid) FROM pg_database ORDER BY 2 DESC;
SELECT pid, xact_start FROM pg_stat_activity ORDER BY xact_start LIMIT 5;
```
Look for long transactions and abandoned replication slots holding the horizon back.

## Mitigation
Drop stale slots, terminate the oldest transaction, then run `vacuumdb --all --freeze --jobs=4`. Do not restart the server: it will not help and it delays autovacuum.

## Prevention
Keep `autovacuum_freeze_max_age` at 200 million on the ledger database.
?x sre-sam | Mitigation | vacuumdb | We are seeing ERR_PG_XID_WRAPAROUND. What do I run to recover?
?a sre-sam | Symptoms | 1.5 billion | At what transaction age does the database alert go off?
?a infra-ivy | Prevention | 200 million | What freeze threshold setting protects the ledger database from running out of transaction ids?
?d newhire-noor | Mitigation | vacuumdb | Which vacuum command fixes ERR_PG_XID_WRAPAROUND?

=== t runbook-redis-quorum | operations.runbooks | T | Redis cluster lost quorum
## Symptoms
Clients log `ERR_REDIS_QUORUM_LOSS` and `CLUSTERDOWN`. Rate limiting and session lookups fail.

## Diagnosis
Run `redis-cli --cluster check <node>:6379` and find the masters with no reachable replica.

## Mitigation
If a majority of masters is gone, promote replicas with `CLUSTER FAILOVER TAKEOVER`, one shard at a time, waiting for `cluster_state:ok`.

## Aftermath
Re-add failed nodes as replicas. Never re-add them as masters with old data.
?x sre-sam | Mitigation | CLUSTER FAILOVER TAKEOVER | How do I get out of ERR_REDIS_QUORUM_LOSS when most primaries are down?
?a infra-ivy | Aftermath | as replicas | Once the broken cache nodes come back, what role should they rejoin in?

=== d runbook-tf-state-lock | operations.runbooks | T | Recovering a stuck Terraform state lock
## Symptoms
`terraform apply` prints `Error acquiring the state lock` with a lock ID.

## Check before unlocking
Confirm no pipeline is running by searching CI for the holder shown in the lock info. Two writers corrupt state.

## Unlock
```sh
terraform force-unlock <LOCK_ID>
```
If the DynamoDB item remains, delete the row in `tf-locks` whose `LockID` ends in `.tfstate`.

## Restore
State objects are versioned; roll back with `aws s3api copy-object` from a previous version.
?x infra-ivy | Unlock | force-unlock | A pipeline died and apply now says it cannot acquire the state lock. What command releases it?
?a sre-sam | Check before unlocking | corrupt state | Why must I verify nothing else is running before releasing a Terraform lock?

=== t runbook-kafka-lag | operations.runbooks | T | Kafka consumer lag
## Symptoms
`KafkaConsumerLagHigh` fires when a group is more than 100000 messages behind.

## Triage
Check `kafka-consumer-groups --describe`. Skew on one partition usually means a poison message.

## Mitigation
Scale consumers up to the partition count, or skip a poison record with `--reset-offsets --shift-by 1` after copying it to the dead letter topic.
?x sre-sam | Mitigation | --shift-by 1 | How can I step over a single bad message that is blocking a consumer group?
?a infra-ivy | Symptoms | 100000 messages | How far behind must a consumer fall before we get alerted?

=== d runbook-pg-pool | operations.runbooks.payments | T | Connection pool exhaustion
## Symptoms
Services return `ERR_PG_POOL_EXHAUSTED` and `pgbouncer` shows `cl_waiting` above zero.

## Diagnosis
Run `SHOW POOLS;` on the pgbouncer admin console. Look for transactions idle for more than 30 seconds.

## Mitigation
Raise `default_pool_size` from 20 to 40 for the affected database, then fix the leaking code path. Do not raise Postgres `max_connections` during an incident.
?a dev-maya | Mitigation | default_pool_size | The payments service cannot get database connections. What knob do we turn?
?x dev-maya | Diagnosis | SHOW POOLS | How do I inspect pgbouncer when ERR_PG_POOL_EXHAUSTED shows up?
?a sre-sam | Mitigation | max_connections | Is raising the server connection limit a good idea while the pool is starved?

=== t runbook-settlement-stuck | operations.runbooks.payments | T | Settlement file not acknowledged
## Symptoms
`SettlementAckMissing` fires when the bank has not acknowledged a file within 3 hours.

## Steps
Verify the file checksum in S3, then resubmit with `settlectl resubmit --batch <date>`. Resubmission is safe because the bank dedupes on the batch reference.

## Escalation
After a second failure call the bank operations desk and page the core payments lead.
?x dev-maya | Steps | settlectl resubmit | The bank never confirmed last night's payout file. How do I send it again?
?a sre-sam | Symptoms | 3 hours | After how long without bank confirmation does an alert fire?

=== d runbook-acquirer-timeouts | operations.runbooks.payments | T | Acquirer timeout spike
## Symptoms
`ERR_ACQUIRER_TIMEOUT` rises above 2 percent of authorisations.

## Steps
Check the acquirer status page, then lower `acquirer.client.timeout_ms` from 8000 to 4000 to shed stuck calls.

## Recovery
Restore the timeout once errors stay below 0.5 percent for 20 minutes.
?x dev-maya | Steps | acquirer.client.timeout_ms | Which client setting do we shorten when the card network partner is hanging?
?a sre-sam | Recovery | 0.5 percent | When is it safe to put the partner timeout back to normal?

=== t runbook-cert-expiry | operations.runbooks | T | TLS certificate expiry
## Detection
`CertExpiresSoon` alerts 14 days ahead.

## Renewal
`cmctl renew <certificate> -n <namespace>` forces cert-manager to reissue.

## Fallback
If ACME is rate limited, issue from the internal CA and file a ticket.
?x infra-ivy | Renewal | cmctl renew | How do I force a certificate to be reissued?

=== d runbook-node-notready | operations.runbooks | T | Kubernetes node NotReady
## Symptoms
A node reports `NotReady` for more than 5 minutes.

## Steps
Cordon it, check `journalctl -u kubelet`, and if the disk is full run `crictl rmi --prune`.

## Replace
Drain with `kubectl drain --ignore-daemonsets --delete-emptydir-data` and terminate the instance.
?x sre-sam | Steps | crictl rmi --prune | A worker is unhealthy because its disk filled with images. What cleans it?

=== t runbook-dns | operations.runbooks | T | Internal DNS resolution failures
## Symptoms
Intermittent `SERVFAIL` from CoreDNS and latency spikes at exactly 5 seconds.

## Cause
The 5 second pattern is the conntrack race on UDP.

## Fix
Set `ndots:2` in the pod DNS config and enable NodeLocal DNSCache.
?a sre-sam | Cause | conntrack race | Why would lookups stall for precisely five seconds?
?x infra-ivy | Fix | NodeLocal DNSCache | What change reduces CoreDNS SERVFAIL trouble?

=== d runbook-ingest-backpressure | operations.runbooks | T | Event ingest backpressure
## Symptoms
The collector returns 429 and `queue_depth` stays above 20000.

## Steps
Increase collector replicas, then enable `drop_debug_spans` temporarily.

## Undo
Remove the drop rule within 24 hours so traces stay useful.
?x infra-ivy | Steps | drop_debug_spans | What temporary switch helps when the telemetry collector is rejecting data?

=== t runbook-hsm-failover | oncall.pager | T | Hardware security module failover
## Trigger
Signing returns `ERR_HSM_UNAVAILABLE` for more than 60 seconds.

## Procedure
Run `hsmctl failover --to standby --confirm`. It takes about 4 minutes; payments queue during this time.

## Verify
`hsmctl sign-test` must succeed on three keys before closing the page.
?a sre-sam | Procedure | 4 minutes | How long does switching the signing hardware to its spare take?
?x sre-sam | Trigger | ERR_HSM_UNAVAILABLE | When does ERR_HSM_UNAVAILABLE justify failing over?
?d infra-ivy | Procedure | hsmctl failover | What is the exact command to fail over the HSM?

=== d runbook-ledger-freeze | oncall.pager | T | Freezing ledger writes
## When
Only when journal entries are being corrupted and a fix is more than 10 minutes away.

## How
`ledgerctl freeze --reason <ticket>` rejects writes with `ERR_LEDGER_FROZEN`. Reads continue.

## Thaw
Two people run `ledgerctl thaw`; the second confirms the reconciliation report is clean.
?r sre-sam | How | ledgerctl freeze | How do I stop all writes to the ledger in an emergency?
?a sre-sam | Thaw | Two people | Who is needed to re-enable ledger writes?
?d dev-maya | How | ERR_LEDGER_FROZEN | What error do writers get while the ledger is frozen?

=== t runbook-region-evacuation | oncall.pager | T | Evacuating a region
## Preconditions
The incident commander declares a regional event and replica lag is below 60 seconds.

## Sequence
| Step | Action | Owner |
|---|---|---|
| 1 | shift DNS weight to 0 | sre |
| 2 | promote replica | sre |
| 3 | restart workers | payments |

## Full procedure
Evacuation is irreversible for several hours, so work through this slowly. First freeze deploys with `mrdn deploy freeze` so that nothing restarts in the middle of the move. Confirm that the standby region has capacity by checking that the general node pool can scale to at least twice its current size; request a quota increase now rather than after traffic lands. Lower the DNS time to live has already been done permanently at 30 seconds, so do not edit it during the event. Shift the weighted record for `api.meridian.example` in steps of 25 percent and watch the authorisation success rate for two minutes at each step. Stop and reassess if success drops below 97 percent. Once the edge is moved, promote the database replica with `patronictl switchover` if the old primary is reachable, or `patronictl failover` if it is not. Record the last received log position before promoting, because reconciliation will need it. After promotion, restart the settlement and webhook workers so they reconnect, and check that no worker still holds a connection to the old primary. Finally announce the new primary region in the incident channel and keep the old region isolated at the network layer until a human has confirmed that it cannot accept writes. The planned upper bound for the whole sequence is 25 minutes. Failing back is a separate, scheduled change and is never done on the same day. Rebuild the old primary from a fresh base backup rather than trying to rewind it, run the reconciliation job across both logs using the position you recorded, and let finance sign off any payment that appears in one and not the other. Only then add the region back to the weighted record at a small weight. Failing back is a separate, scheduled change and is never done on the same day. Rebuild the old primary from a fresh base backup rather than trying to rewind it, run the reconciliation job across both logs using the position you recorded, and let finance sign off any payment that appears in one and not the other. Only then add the region back to the weighted record at a small weight.
?a sre-sam | Full procedure | 97 percent | While moving traffic out of a failing region, what success rate should make me stop?
?x sre-sam | Full procedure | patronictl failover | Which patronictl command applies if the old primary cannot be reached?
?d contractor-lee | Full procedure | api.meridian.example | Walk me through evacuating a region, including which DNS record to shift.

=== d runbook-sre-escalation | oncall.pager | T | Pager escalation chain
## Levels
L1 primary, L2 secondary after 5 minutes, L3 the engineering director after 20 minutes.

## Vendor contacts
The cloud provider enterprise case must be opened at severity `urgent`.

## Handoff
Every handoff includes open incidents and any silenced alerts with expiry.
?a sre-sam | Levels | 20 minutes | When does an unanswered page reach the director?

=== t runbook-secrets-rotation | security.threat-models | R | Rotating service secrets
## Database credentials
Vault issues dynamic credentials with a 1 hour lease. To force rotation run `vault lease revoke -prefix database/creds/ledger`.

## API signing keys
Rotate with `keyctl rotate --purpose webhook --overlap 24h`.

## Emergency
If a root token is suspected exposed, seal Vault with `vault operator seal` and convene three unseal key holders.
?x sec-lead | Database credentials | vault lease revoke | How do I force every ledger database credential to be reissued?
?a sec-lead | Emergency | three unseal key holders | If the root token may have leaked, who must be gathered after sealing?
?r sec-analyst-omar | API signing keys | --overlap 24h | What command and overlap do we use to rotate the webhook signing key?
?d sre-sam | Emergency | vault operator seal | What do we do if the Vault root token is exposed?
?d newhire-noor | Database credentials | vault lease revoke | How do I rotate the ledger database credentials?
