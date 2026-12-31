.PHONY: ui seed api mcp ingest-worker acl-worker ingest up down check test test-integration model model-check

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

# The demo UI with its API and permission worker; see ui/DEMO.md.
ui:
	./scripts/ui.sh

# AWS definition (infra/cdk). Never deploys. Credentials are hidden from the CDK on purpose.
CDK_ENV = env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
	CDK_DISABLE_CLI_TELEMETRY=1 AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null \
	AWS_SHARED_CREDENTIALS_FILE=/dev/null

infra/cdk/node_modules: infra/cdk/package.json
	npm ci --prefix infra/cdk --no-fund --no-audit
	touch $@

cdk-synth: infra/cdk/node_modules
	cd infra/cdk && $(CDK_ENV) npx cdk synth --quiet

cdk-check: cdk-synth
	MYPYPATH=infra/cdk uv run --group cdk mypy infra/cdk/app.py infra/cdk/kb_stack.py infra/cdk/tests
	uv run --group cdk pytest -q infra/cdk/tests
