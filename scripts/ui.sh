#!/usr/bin/env bash
# The local demo: API, permission worker and UI dev server, all on loopback, with the free fake
# answer model. Needs `make up` and `make ingest`. Ctrl-C stops what this script started.
#
# Every run makes a new OpenFGA store with the sample permissions, so earlier revocations are
# gone, and its own outbox tables to match. Ports: RBAC_PORT (8000), UI_PORT (5173).
set -euo pipefail
cd "$(dirname "$0")/.."

export RBAC_HOST=127.0.0.1
export RBAC_PORT="${RBAC_PORT:-8000}"
export UI_PORT="${UI_PORT:-5173}"
export RBAC_JWT_SECRET="$(openssl rand -hex 32)"
export RBAC_ANSWER_MODEL=fake
export RBAC_DEV_TEST_PRINCIPAL=true
export RBAC_DEV_TRACE=true
# One person clicking through personas; the defaults are tighter.
export RBAC_RATE_PER_MINUTE=600
export RBAC_RATE_BURST=60
unset OPENAI_API_KEY KB_OPENFGA_STORE_ID KB_OPENFGA_MODEL_ID

[[ -d ui/node_modules ]] || (cd ui && npm ci)

# An occupied port would leave the UI talking to somebody else's server.
for port in "$RBAC_PORT" "$UI_PORT"; do
  if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
    echo "port $port is in use; set RBAC_PORT or UI_PORT" >&2
    exit 1
  fi
done

seeded="$(uv run python -m rbac_api seed)"
eval "$(grep '^export KB_' <<<"$seeded")"
export KB_ACL_PREFIX="ui_$(tr '[:upper:]' '[:lower:]' <<<"$KB_OPENFGA_STORE_ID")"

pids=()
stop() {
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
}
trap stop EXIT
trap 'exit 0' INT TERM

# The interpreter and vite directly, so that these ids are the processes to stop.
.venv/bin/python -m rbac_api &
pids+=($!)
for _ in $(seq 1 120); do
  curl -sf "http://127.0.0.1:$RBAC_PORT/healthz" >/dev/null 2>&1 && break
  kill -0 "${pids[0]}" 2>/dev/null || { echo "the API did not start" >&2; exit 1; }
  sleep 1
done
curl -sf "http://127.0.0.1:$RBAC_PORT/readyz" >/dev/null ||
  { echo "the API is not ready; run \`make up\` and \`make ingest\`" >&2; exit 1; }
# Applies grants (restores); revocations are applied by the API itself.
.venv/bin/python -m rbac_acl.worker &
pids+=($!)
(cd ui && exec node_modules/.bin/vite) &
pids+=($!)

echo "UI: http://127.0.0.1:$UI_PORT"
while true; do
  for pid in "${pids[@]}"; do
    kill -0 "$pid" 2>/dev/null || { echo "a process stopped; stopping the rest" >&2; exit 1; }
  done
  sleep 1
done
