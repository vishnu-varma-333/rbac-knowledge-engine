"""The workers must read the same settings as the API, or queued work never arrives."""

import argparse
from typing import Any

import pytest
import rbac_acl.worker
import rbac_ingest.__main__ as ingest_cli

ENV = {"KB_COLLECTION": "c1", "KB_INGEST_STREAM": "s1", "KB_ACL_PREFIX": "p1"}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[argparse.Namespace]:
    found: list[argparse.Namespace] = []

    async def capture(args: Any) -> int:
        found.append(args)
        return 0

    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ingest_cli, "work", capture)
    monkeypatch.setattr(rbac_acl.worker, "_main", capture)
    return found


def test_the_workers_follow_the_environment(
    seen: list[argparse.Namespace], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.argv", ["rbac_ingest", "worker"])
    assert ingest_cli.main() == 0
    monkeypatch.setattr("sys.argv", ["rbac_acl.worker"])
    assert rbac_acl.worker.main() == 0
    ingest, acl = seen
    assert (ingest.collection, ingest.stream, ingest.acl_prefix) == ("c1", "s1", "p1")
    assert acl.prefix == "p1"
