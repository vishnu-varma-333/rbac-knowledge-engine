"""Who is calling. Identity comes from a verified token, never from a request body."""

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import jwt
from rbac_authz import Principal

from rbac_api.config import Settings

LEEWAY_S = 30
MAX_LIFETIME_S = 24 * 3600
MAX_TOKEN_CHARS = 8192
JWKS_MIN_FETCH_INTERVAL_S = 10.0

Key = Any
KeyResolver = Callable[[str], Key]
"""token -> verification key. May block; it is run off the event loop."""


class InvalidToken(Exception):
    """Carries no reason: the caller learns only that the token was refused."""


class _ThrottledJwks(jwt.PyJWKClient):
    """At most one request to the key server per interval, whether or not it succeeds.

    A token's key id is read before anything is verified, so without this anyone could make
    every request of theirs a fetch. A new key can take one interval to be picked up.
    """

    def __init__(self, url: str) -> None:
        # No per-key cache: it never expires, so a withdrawn key would stay trusted.
        super().__init__(url, cache_keys=False, timeout=3)
        self._attempted: float | None = None
        self._attempt_lock = threading.Lock()

    def fetch_data(self) -> Any:
        with self._attempt_lock:
            now = time.monotonic()
            if self._attempted is not None and now - self._attempted < JWKS_MIN_FETCH_INTERVAL_S:
                raise jwt.PyJWKClientConnectionError("key server was asked too recently")
            self._attempted = now
        return super().fetch_data()


@dataclass(frozen=True)
class Identity:
    principal: Principal
    claims: dict[str, Any] = field(repr=False)


class JwtVerifier:
    """One issuer, one audience, one algorithm."""

    def __init__(self, issuer: str, audience: str, algorithm: str, key: KeyResolver) -> None:
        self._issuer = issuer
        self._audience = audience
        self._algorithm = algorithm
        self._key = key

    @classmethod
    def from_settings(cls, settings: Settings, audience: str) -> "JwtVerifier":
        if settings.jwt_secret is not None:
            secret = settings.jwt_secret.get_secret_value()

            def key(token: str) -> Key:
                return secret

        else:
            assert settings.jwt_jwks_url is not None  # noqa: S101 - Settings requires one
            client = _ThrottledJwks(settings.jwt_jwks_url)

            def key(token: str) -> Key:
                return client.get_signing_key_from_jwt(token).key

        return cls(settings.jwt_issuer, audience, settings.algorithm, key)

    async def verify(self, token: str) -> Identity:
        if len(token) > MAX_TOKEN_CHARS:
            raise InvalidToken
        try:
            key = await asyncio.to_thread(self._key, token)
            claims = jwt.decode(
                token,
                key,
                algorithms=[self._algorithm],
                audience=self._audience,
                issuer=self._issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
            # A token also meant for another service could be replayed here by that service.
            if claims["aud"] not in (self._audience, [self._audience]):
                raise InvalidToken
            if claims["exp"] - claims["iat"] > MAX_LIFETIME_S:
                raise InvalidToken
            principal = Principal(tenant_id=claims["tenant_id"], user_id=claims["sub"])
        except (jwt.PyJWTError, KeyError, TypeError, ValueError):
            raise InvalidToken from None
        return Identity(principal, claims)
