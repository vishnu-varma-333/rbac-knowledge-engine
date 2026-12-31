import os
from collections.abc import AsyncIterator

import httpx
import pytest
from leak_summary import pytest_runtest_logreport, pytest_sessionfinish

__all__ = ["pytest_runtest_logreport", "pytest_sessionfinish"]

URL = os.environ.get("KB_OPENFGA_URL", "http://127.0.0.1:18080")
TOKEN = os.environ.get("KB_OPENFGA_TOKEN", "local-dev-key")


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=URL, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=5
    ) as client:
        yield client
