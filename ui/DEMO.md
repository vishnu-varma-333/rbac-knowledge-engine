# UI and 2-minute revocation demo

## Run it

```bash
make up        # OpenFGA, PostgreSQL, Qdrant, Redis
make ingest    # once: index the sample corpus
make ui        # http://127.0.0.1:5173
```

Needs Node 22 or later (tried with 24) and `uv`. `RBAC_PORT` and `UI_PORT` change the ports.

`make ui` starts the API, the permission worker and the Vite dev server on loopback. It always
uses the free fake answer model, which quotes one line of a retrieved passage: it shows what was
retrieved and cited, not answer quality. Each run makes a new OpenFGA store (so earlier
revocations are gone) and new `ui_*` outbox tables, which are left behind.

## Before recording

Ask one question as any persona and wait for it: the first request loads the models, and later
ones take a few seconds each because of the reranker.

## Script

| Time | Do | Say |
|---|---|---|
| 0:00 | Show the page. | Two tenants, several identities. Permissions are checked before the reranker or the model sees a chunk. |
| 0:10 | `sec-analyst-omar`, click **Explain the bluefin detector.**, **Run query**. | A security analyst gets an answer with a citation. |
| 0:30 | Click `[sec-postmortem-014#actions]`. | The cited section, with the exact quote the verifier matched. |
| 0:40 | Open **Retrieval trace**. | His own hits, reranker scores and stage times. Nothing about documents he may not see. |
| 0:55 | In the console, **Revoke access** for `sec-analyst-omar` in `security-eng`. | An admin removes him from the team. Note `SYNCED` and `revocation_lag_ms`; nothing is re-embedded. |
| 1:10 | **Run query** again. | The same question now abstains, with the same response as for something that does not exist. |
| 1:20 | **Restore access**, wait for `SYNCED`, **Run query**. | The answer is back. |
| 1:35 | `intern-excluded`, **Run query**. | Same team, but explicitly excluded from this post-mortem: abstains. |
| 1:45 | `orbit-eng`, **Run query**. | Another tenant: nothing. |

Optional, for `503 AUTHZ_UNAVAILABLE`: run `docker compose stop openfga`, run a query, then
`docker compose start openfga`. Permissions live in PostgreSQL and survive.

## Identities and what production would need

The browser sends `X-Test-Principal`, which the API accepts only with `RBAC_DEV_TEST_PRINCIPAL`
on a loopback request. The Vite proxy makes such requests, so it is bound to 127.0.0.1 and
refuses other origins (`devGuard.ts`). Anyone who can run programs on this machine can still act
as any persona. A production build sends no identity and shows no UI. It would need:

- sign-in with an identity provider (OIDC authorization code with PKCE) and bearer tokens with
  this API's audience; no persona switcher;
- the built files and the API behind one TLS origin, with a Content-Security-Policy;
- `RBAC_DEV_TEST_PRINCIPAL` and `RBAC_DEV_TRACE` unset.

## The trace

`POST /trace` exists only with `RBAC_DEV_TRACE` and answers only loopback requests. It returns the
caller's own authorized chunks and stage times, never the number of candidates, checks or denials.
Without a reranker it returns no scores, because search scores depend on everything searched.
Stage times are still indirect evidence (denied candidates can cost extra search rounds), which
is why it is off by default.

## The console

It acts as the tenant's admin (`admin-ada`), whoever is asking on the left. `orbit-labs` has no
seeded admin, so it has no console. `GET /admin/access` lists the tenant's team memberships and
`restricted_exclude` entries; a removed entry stays listed while it is among the newest 1,000
outbox rows. Changes go through `POST /acl`.

## Checks

```bash
cd ui && npm test && npm run build    # build includes the typecheck
```
