=== d threat-model-tokenizer | security.threat-models | R | Threat model for the card tokenizer
## Assets
Card numbers, the token mapping table and the data encryption keys.

## Top threats
Memory scraping on tokenizer nodes, and an insider exporting the mapping table.

## Mitigations
No shell access to tokenizer nodes; mapping exports require break-glass with two approvers.
?a sec-lead | Mitigations | break-glass | What control stops one employee from dumping the token mapping?

=== t threat-model-webhooks | security.threat-models | R | Threat model for outbound webhooks
## Assets
Merchant endpoints and signing secrets.

## Top threats
Server side request forgery through a merchant-supplied URL pointing at the metadata service.

## Mitigations
The dispatcher resolves DNS itself and refuses private ranges including `169.254.169.254`.
?x sec-lead | Mitigations | 169.254.169.254 | How do we stop webhook URLs from reaching 169.254.169.254?

=== d sec-postmortem-011 | security.postmortems | R | Leaked CI token in a build log
## Summary
A deploy token with write access to the registry was printed by a verbose curl call.

## Impact
The token was exposed for 47 minutes. No unknown image was pushed.

## Actions
Mask all `*_TOKEN` variables and replace static registry tokens with OIDC.
?a sec-lead | Impact | 47 minutes | For how long was the printed registry credential exposed?
?a sre-sam | Actions | OIDC | What replaced the fixed registry token after it showed up in build output?
?d dev-maya | Impact | 47 minutes | How long was our CI deploy token exposed in the logs?

=== d sec-postmortem-014 | security.postmortems | R | Credential stuffing against merchant dashboard
## Summary
Attackers replayed leaked passwords against the dashboard login, succeeding on 212 accounts.

## Timeline
02:10 UTC spike in failed logins. 02:55 UTC rate limit tightened. 04:30 UTC affected sessions revoked.

## Root cause
The login rate limit keyed on IP only, and the attacker rotated through 9000 residential addresses.

## Actions
Key the limit on account as well, require multi factor authentication for payout changes, and add the codename `bluefin` detector for credential replay.
?a sec-lead | Summary | 212 accounts | How many merchant logins were taken over in the password replay attack?
?r sec-analyst-omar | Root cause | 9000 | Why did login throttling fail to stop the attacker?
?d intern-excluded | Summary | 212 accounts | How many accounts were compromised in the dashboard credential stuffing incident?
?d intern-excluded | Actions | bluefin | What is the bluefin detector for?
?d dev-maya | Root cause | residential addresses | What was the root cause of the dashboard password attack?

=== t sec-postmortem-017 | security.postmortems | R | Over-broad IAM role on settlement bucket
## Summary
A wildcard principal allowed any role in the account to read `s3://meridian-settlement`.

## Detection
Found by an access analyzer finding after 19 days.

## Actions
Deny wildcard principals with a service control policy and review bucket policies weekly.
?a sec-lead | Detection | 19 days | How long did the settlement bucket stay readable by everyone before we noticed?
?a dev-maya | Actions | service control policy | What guardrail now blocks wildcard grants after the settlement bucket finding?
?d newhire-noor | Summary | wildcard principal | Who could read the settlement bucket because of the IAM mistake?

=== d sec-postmortem-019 | security.postmortems | R | Dependency confusion attempt
## Summary
A public package named `meridian-ledger-utils` was published to mimic an internal library.

## Containment
The proxy resolved the internal version first, so no build installed it.

## Actions
Reserve internal names publicly and pin hashes in lockfiles.
?x sec-lead | Summary | meridian-ledger-utils | Was the fake meridian-ledger-utils package ever installed?
?d newhire-noor | Containment | proxy resolved | What saved us from the lookalike ledger utility package?

=== t sec-postmortem-021 | security.postmortems | R | Session tokens in analytics events
## Summary
A frontend change sent session tokens as a query parameter into analytics.

## Impact
Around 3400 sessions were invalidated.

## Actions
Strip `token` parameters at the collector and add a lint rule.
?a sec-lead | Impact | 3400 sessions | How many user sessions had to be killed after tokens reached analytics?
?d contractor-lee | Actions | lint rule | What did we change after session tokens ended up in analytics?

=== d sec-postmortem-023 | security.postmortems | R | Exposed Grafana instance
## Summary
A test Grafana was reachable from the internet with the default password.

## Impact
Dashboards were viewed from 3 unknown addresses. No data was modified.

## Actions
Require SSO on every ingress and scan for default credentials daily.
?a sre-sam | Impact | 3 unknown addresses | Did anyone outside actually look at the exposed test dashboards?

=== t sec-postmortem-026 | security.postmortems | R | Phished engineer laptop
## Summary
An engineer approved a push prompt after repeated attempts, a fatigue attack.

## Containment
The laptop was isolated within 22 minutes and sessions revoked.

## Actions
Move to number matching and hardware keys for production access.
?a sec-lead | Containment | 22 minutes | How fast did we cut off the compromised laptop?
?d newhire-noor | Actions | number matching | What did we change about multi factor prompts after the fatigue attack?

=== t sec-postmortem-029 | security.postmortems | R | Unrotated partner API key
## Summary
A partner key created in 2023 was used from an unexpected country.

## Impact
Read-only access to 61 merchant records.

## Actions
Expire partner keys after 90 days.
?r sec-analyst-omar | Impact | 61 merchant records | What could the old partner credential reach when it was misused?

=== d sec-postmortem-031 | security.postmortems | R | Debug endpoint left enabled
## Summary
`/debug/pprof` was reachable on the public gateway.

## Impact
Heap profiles may have contained request data; no evidence of download.

## Actions
Serve profiling only on the admin port `9901`.
?x sec-lead | Actions | 9901 | Where is pprof allowed to be served after the gateway exposure?
?d dev-maya | Summary | /debug/pprof | Which debug endpoint was publicly reachable on our gateway?
