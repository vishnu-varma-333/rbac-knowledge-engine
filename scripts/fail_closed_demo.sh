#!/usr/bin/env bash
# Starts the API with the free fake answer model, stops the OpenFGA container and shows
# that nothing is returned. Needs `make up` and `make ingest`. Restarts OpenFGA at the end.
set -euo pipefail
cd "$(dirname "$0")/.."

export RBAC_JWT_SECRET="$(openssl rand -hex 32)"
export RBAC_ANSWER_MODEL=fake
port="${RBAC_PORT:-8000}"
export RBAC_PORT="$port"

# Seeding refuses an existing store, so only do it when none is configured.
if [[ -z "${KB_OPENFGA_STORE_ID:-}" ]]; then
  eval "$(uv run python -m rbac_api seed | grep '^export KB_')"
fi
log="$(mktemp)"
uv run python -m rbac_api >"$log" 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true; docker compose start openfga >/dev/null 2>&1' EXIT

for _ in $(seq 1 90); do
  curl -sf "http://127.0.0.1:$port/healthz" >/dev/null 2>&1 && break
  sleep 1
done
token="$(uv run python scripts/dev_token.py meridian-eng dev-maya)"
ask() {
  curl -s -w '\nHTTP %{http_code}\n' "http://127.0.0.1:$port/query" \
    -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
    -d '{"question": "What do the docs say about ERR_PG_POOL_EXHAUSTED?"}' | cut -c1-400
}

echo "--- OpenFGA running"
ask
docker compose stop openfga >/dev/null 2>&1
echo "--- OpenFGA stopped"
ask
docker compose start openfga >/dev/null 2>&1
for _ in $(seq 1 60); do
  curl -sf http://127.0.0.1:18080/healthz >/dev/null 2>&1 && break
  sleep 1
done
echo "--- OpenFGA back"
ask
