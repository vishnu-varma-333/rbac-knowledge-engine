"""Settings, read from the process environment only. No file is loaded."""

import os
from collections.abc import Mapping
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from rbac_index import DEFAULT_COLLECTION, DEFAULT_DSN, DEFAULT_QDRANT
from rbac_ingest.queue import DEFAULT_REDIS, DEFAULT_STREAM

from rbac_api.leak_report import DEFAULT_PATH as DEFAULT_LEAK_REPORT

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
MIN_SECRET_BYTES = 32

_ENV = {
    "jwt_issuer": "RBAC_JWT_ISSUER",
    "jwt_audience": "RBAC_JWT_AUDIENCE",
    "jwt_secret": "RBAC_JWT_SECRET",
    "jwt_jwks_url": "RBAC_JWT_JWKS_URL",
    "jwt_algorithm": "RBAC_JWT_ALGORITHM",
    "host": "RBAC_HOST",
    "port": "RBAC_PORT",
    "dev_test_principal": "RBAC_DEV_TEST_PRINCIPAL",
    "dev_trace": "RBAC_DEV_TRACE",
    "rate_per_minute": "RBAC_RATE_PER_MINUTE",
    "rate_burst": "RBAC_RATE_BURST",
    "revocation_rate_per_minute": "RBAC_REVOCATION_RATE_PER_MINUTE",
    "revocation_rate_burst": "RBAC_REVOCATION_RATE_BURST",
    "request_timeout_s": "RBAC_REQUEST_TIMEOUT_S",
    "max_document_bytes": "RBAC_MAX_DOCUMENT_BYTES",
    "mcp_resource_url": "RBAC_MCP_RESOURCE_URL",
    "mcp_host": "RBAC_MCP_HOST",
    "mcp_port": "RBAC_MCP_PORT",
    "fga_api_url": "KB_OPENFGA_URL",
    "fga_api_token": "KB_OPENFGA_TOKEN",
    "fga_store_id": "KB_OPENFGA_STORE_ID",
    "fga_model_id": "KB_OPENFGA_MODEL_ID",
    "dsn": "KB_DSN",
    "qdrant_url": "QDRANT_URL",
    "collection": "KB_COLLECTION",
    "redis_url": "KB_REDIS_URL",
    "ingest_stream": "KB_INGEST_STREAM",
    "rerank": "RBAC_RERANK",
    "answer_model": "RBAC_ANSWER_MODEL",
    "acl_prefix": "KB_ACL_PREFIX",
    "queue_backend": "KB_QUEUE_BACKEND",
    "sqs_queue_url": "KB_SQS_QUEUE_URL",
    "sqs_dead_letter_url": "KB_SQS_DLQ_URL",
    "s3_bucket": "KB_S3_BUCKET",
    "qdrant_api_key": "KB_QDRANT_API_KEY",
    "denial_retention_days": "RBAC_DENIAL_RETENTION_DAYS",
    "leak_report_path": "RBAC_LEAK_REPORT",
    "langfuse_url": "RBAC_LANGFUSE_URL",
    "langfuse_public_key": "RBAC_LANGFUSE_PUBLIC_KEY",
    "langfuse_secret_key": "RBAC_LANGFUSE_SECRET_KEY",
}


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    jwt_issuer: str = "https://auth.rbac.test"
    jwt_audience: str = "rbac-api"
    jwt_secret: SecretStr | None = None
    """HS256, for local development. Set this or jwt_jwks_url, not both."""
    jwt_jwks_url: str | None = None
    jwt_algorithm: str = ""
    """Pinned. Defaults to HS256 with a secret and RS256 with a JWKS URL."""

    host: str = "127.0.0.1"
    port: int = 8000
    dev_test_principal: bool = False
    """Accept X-Test-Principal. Only for a server bound to loopback."""
    dev_trace: bool = False
    """Serve POST /trace (the caller's own hits and stage times). Loopback only."""
    rate_per_minute: int = Field(default=60, ge=1)
    rate_burst: int = Field(default=10, ge=1)
    revocation_rate_per_minute: int = Field(default=600, ge=1)
    """Changes that take access away have their own bucket: other use must not delay them."""
    revocation_rate_burst: int = Field(default=100, ge=1)
    request_timeout_s: float = Field(default=90, gt=0)
    max_body_bytes: int = 16 * 1024
    max_document_bytes: int = 1024 * 1024

    mcp_resource_url: str = "http://127.0.0.1:8001/mcp"
    """The MCP server's canonical URL, and the only audience its tokens may have."""
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8001

    fga_api_url: str = "http://127.0.0.1:18080"
    fga_api_token: SecretStr = SecretStr("local-dev-key")
    fga_store_id: str | None = None
    fga_model_id: str | None = None
    dsn: str = DEFAULT_DSN
    qdrant_url: str = DEFAULT_QDRANT
    qdrant_api_key: SecretStr | None = None
    collection: str = DEFAULT_COLLECTION
    redis_url: str = DEFAULT_REDIS
    ingest_stream: str = DEFAULT_STREAM
    """The worker must read the same stream."""
    rerank: bool = True
    answer_model: Literal["openai", "fake"] = "openai"
    """"fake" repeats a line of a retrieved passage: for trying the server without paid calls."""
    acl_prefix: str = "acl"
    """Outbox table prefix; the drain worker must use the same one."""
    queue_backend: Literal["redis", "sqs"] = "redis"
    """The worker must use the same one."""
    sqs_queue_url: str | None = None
    sqs_dead_letter_url: str | None = None
    s3_bucket: str | None = None
    """Where SQS ingestion keeps document bodies."""
    denial_retention_days: int = Field(default=30, ge=1, le=3650)
    """How long GET /audit keeps an entry of the denied-access log after its last attempt."""
    leak_report_path: str = DEFAULT_LEAK_REPORT
    """Where the eval suite wrote its last summary; relative to the working directory."""
    langfuse_url: str | None = None
    """Traces (ids, scores, times) go here when this and both keys are set. Off by default."""
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.jwt_secret is None) == (self.jwt_jwks_url is None):
            raise ValueError("set exactly one of RBAC_JWT_SECRET and RBAC_JWT_JWKS_URL")
        if self.jwt_secret is not None:
            if len(self.jwt_secret.get_secret_value().encode()) < MIN_SECRET_BYTES:
                raise ValueError(f"RBAC_JWT_SECRET needs at least {MIN_SECRET_BYTES} bytes")
            if self.algorithm != "HS256":
                raise ValueError("a shared secret is only used with HS256")
        elif self.algorithm not in ("RS256", "ES256"):
            raise ValueError("a JWKS URL is only used with RS256 or ES256")
        if self.jwt_jwks_url is not None:
            url = urlsplit(self.jwt_jwks_url)
            local = url.scheme == "http" and url.hostname in LOOPBACK_HOSTS
            # Whoever can alter the keys on the way can sign tokens for anyone.
            if not url.hostname or not (url.scheme == "https" or local):
                raise ValueError("RBAC_JWT_JWKS_URL must be https (http only on loopback)")
        given = (self.langfuse_url, self.langfuse_public_key, self.langfuse_secret_key)
        if any(given) and not all(given):
            raise ValueError("set all of RBAC_LANGFUSE_URL, _PUBLIC_KEY and _SECRET_KEY, or none")
        if self.langfuse_url is not None:
            url = urlsplit(self.langfuse_url)
            local = url.scheme == "http" and url.hostname in LOOPBACK_HOSTS
            if not url.hostname or not (url.scheme == "https" or local):
                raise ValueError("RBAC_LANGFUSE_URL must be https (http only on loopback)")
        if self.dev_test_principal and self.host not in LOOPBACK_HOSTS:
            raise ValueError("RBAC_DEV_TEST_PRINCIPAL needs a loopback RBAC_HOST")
        if self.dev_trace and self.host not in LOOPBACK_HOSTS:
            raise ValueError("RBAC_DEV_TRACE needs a loopback RBAC_HOST")
        if self.queue_backend == "sqs" and not (
            self.sqs_queue_url and self.sqs_dead_letter_url and self.s3_bucket
        ):
            raise ValueError(
                "KB_QUEUE_BACKEND=sqs needs KB_SQS_QUEUE_URL, KB_SQS_DLQ_URL and KB_S3_BUCKET"
            )
        return self

    @property
    def algorithm(self) -> str:
        return self.jwt_algorithm or ("HS256" if self.jwt_secret is not None else "RS256")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        env = os.environ if env is None else env
        return cls.model_validate({k: env[v] for k, v in _ENV.items() if env.get(v)})
