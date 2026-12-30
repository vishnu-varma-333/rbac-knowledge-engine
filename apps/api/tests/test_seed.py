import pytest
from pydantic import SecretStr
from rbac_api import Settings
from rbac_api.seed import seed


async def test_seeding_a_configured_store_is_refused() -> None:
    """It would write every tuple again, including ones since revoked."""
    settings = Settings(
        jwt_secret=SecretStr("k" * 40),
        fga_store_id="existing",
        fga_model_id="model",
        fga_api_url="http://127.0.0.1:1",  # never contacted
    )
    with pytest.raises(SystemExit, match="restore revoked access"):
        await seed(settings)
