"""Put the sample corpus's permissions into an OpenFGA store, for local development.

This writes tuples directly, without the outbox: it sets up a new world rather than changing
one. Index the documents themselves with `make ingest`.
"""

import httpx
from rbac_authz import OpenFGA

from rbac_api.composition import OPENFGA_TIMEOUT_S
from rbac_api.config import Settings

STORE_NAME = "rbac-knowledge-dev"


async def seed(settings: Settings) -> str:
    """Creates a new store. Returns the lines to export.

    Never writes into a configured one: that would silently give back revoked access.
    """
    if settings.fga_store_id:
        raise SystemExit(
            "rbac_api seed: KB_OPENFGA_STORE_ID is set. Seeding an existing store would restore "
            "revoked access; unset it to create a new store."
        )
    from rbac_corpus import build  # development only: not needed to serve

    async with httpx.AsyncClient(
        base_url=settings.fga_api_url,
        headers={"Authorization": f"Bearer {settings.fga_api_token.get_secret_value()}"},
        timeout=OPENFGA_TIMEOUT_S * 3,
    ) as http:
        authz = await OpenFGA.create(http, STORE_NAME)
        await authz.write(build().tuples)
    return (
        f"export KB_OPENFGA_STORE_ID={authz.store_id}\nexport KB_OPENFGA_MODEL_ID={authz.model_id}"
    )
