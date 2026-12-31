"""Choosing the ingestion queue. No AWS connection is opened."""

import pytest
from rbac_api.composition import build_services
from rbac_api.config import Settings
from rbac_api.errors import code_for
from rbac_grounding.fake import FakeModel
from rbac_index import FakeEmbedder
from rbac_index.queue import QueueUnavailable
from rbac_ingest import RedisIngestQueue, SqsIngestQueue

BASE = {"RBAC_JWT_SECRET": "x" * 32}
SQS = {
    "KB_QUEUE_BACKEND": "sqs",
    "KB_SQS_QUEUE_URL": "https://sqs.test/000000000000/ingest",
    "KB_SQS_DLQ_URL": "https://sqs.test/000000000000/ingest-dead",
    "KB_S3_BUCKET": "claims",
}


def test_redis_is_the_default() -> None:
    assert Settings.from_env(BASE).queue_backend == "redis"


@pytest.mark.parametrize("missing", ["KB_SQS_QUEUE_URL", "KB_SQS_DLQ_URL", "KB_S3_BUCKET"])
def test_sqs_needs_all_its_settings(missing: str) -> None:
    with pytest.raises(ValueError, match="KB_QUEUE_BACKEND=sqs needs"):
        Settings.from_env(BASE | {k: v for k, v in SQS.items() if k != missing})


def test_a_queue_outage_is_reported_as_unavailable() -> None:
    assert code_for(QueueUnavailable("x")) == "UNAVAILABLE"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("env", "kind", "probe"), [({}, RedisIngestQueue, "redis"), (SQS, SqsIngestQueue, "sqs")]
)
async def test_the_composition_builds_the_chosen_queue(
    env: dict[str, str], kind: type, probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    ids = {"KB_OPENFGA_STORE_ID": "unused", "KB_OPENFGA_MODEL_ID": "unused"}
    settings = Settings.from_env(BASE | ids | env | {"RBAC_RERANK": "false"})
    async with build_services(
        settings, embedder=FakeEmbedder(), answer_model=FakeModel()
    ) as services:
        assert isinstance(services.queue, kind)
        assert probe in services.probes and len(services.probes) == 4
