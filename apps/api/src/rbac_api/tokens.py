"""Minting HS256 tokens, for local development and tests only."""

import time
from collections.abc import Mapping

import jwt

from rbac_api.config import Settings


def mint(
    settings: Settings,
    tenant: str,
    user: str,
    audience: str,
    ttl_s: int = 3600,
    claims: Mapping[str, object] | None = None,
) -> str:
    """claims replaces or (with None) removes claims; tests use it to make bad tokens."""
    if settings.jwt_secret is None:
        raise ValueError("local tokens need RBAC_JWT_SECRET")
    now = int(time.time())
    merged: dict[str, object] = {
        "iss": settings.jwt_issuer,
        "aud": audience,
        "sub": user,
        "tenant_id": tenant,
        "iat": now,
        "exp": now + ttl_s,
        **(claims or {}),
    }
    return jwt.encode(
        {k: v for k, v in merged.items() if v is not None},
        settings.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
