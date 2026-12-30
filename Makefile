.PHONY: seed api mcp ingest-worker acl-worker ingest up down check test test-integration model model-check

up:
	docker compose up -d --wait

down:
	docker compose down

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest -q

test:
	uv run pytest -q

test-integration:
	uv run pytest -q -m integration -s

FGA_CLI = docker run --rm -v "$(CURDIR)/packages/authz:/w:ro" openfga/cli:v0.9.0
TRANSFORM = $(FGA_CLI) model transform --file /w/model.fga | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), indent=2, sort_keys=True))'

model:
	$(TRANSFORM) > packages/authz/src/rbac_authz/model.json

# Fails if model.json was not regenerated after editing model.fga.
model-check:
	$(TRANSFORM) | diff - packages/authz/src/rbac_authz/model.json

# Loads the sample corpus into Qdrant. Downloads two small public embedding models the first time.
ingest:
	uv run python -m rbac_ingest corpus

# The app processes. Set RBAC_JWT_SECRET (32+ bytes) first; `seed` prints the ids to export.
seed:
	uv run python -m rbac_api seed
api:
	uv run python -m rbac_api
mcp:
	uv run python -m rbac_mcp
ingest-worker:
	uv run python -m rbac_ingest worker
acl-worker:
	uv run python -m rbac_acl.worker
