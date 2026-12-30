import asyncio

import httpx
import pytest
from rbac_authz import OpenFGA
from rbac_corpus import build
from reference import Reference

pytestmark = pytest.mark.integration


async def test_openfga_agrees_with_the_reference_on_the_corpus() -> None:
    """Every user against every document, all users at once on a brand-new store.

    No retries and the client's real deadline: with OpenFGA's default connection
    pool (see docker-compose.yml) overlapping cold checks time out here.
    """
    corpus = build()
    reference = Reference(corpus.tuples)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:18080",
        headers={"Authorization": "Bearer local-dev-key"},
        timeout=10,
    ) as http:
        fga = await OpenFGA.create(http, "corpus")
        await fga.write(corpus.tuples)
        documents = [f"document:{d.tenant_id}/{d.doc_id}" for d in corpus.documents]
        answers = await asyncio.gather(
            *(fga.check_many(user.ref, "viewer", documents) for user in corpus.users)
        )
    for user, got in zip(corpus.users, answers, strict=True):
        assert got == {d for d in documents if reference.can_view(user.ref, d)}, user.ref
