from datetime import UTC, datetime, timedelta

import pytest
from rbac_acl.types import UploadRecord
from rbac_api.status import status_of
from rbac_domain import IngestState
from rbac_index import DocumentRow

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def upload(content_hash: str = "new", minutes: int = 10) -> UploadRecord:
    return UploadRecord(
        tenant_id="t",
        actor="user:t/ada",
        doc_id="d",
        content_hash=content_hash,
        revision=2,
        folder_id="f",
        created_at=T0 + timedelta(minutes=minutes),
    )


def row(
    state: IngestState | None,
    meta_hash: str | None = "new",
    minutes: int = 11,
    *,
    deleted: bool = False,
    error: str | None = None,
) -> DocumentRow:
    at = T0 + timedelta(minutes=minutes)
    return DocumentRow(
        "t", "d", state, deleted, "key", meta_hash, 1, 1, None, [], error, at, at, at
    )


WAIT, DONE = IngestState.PENDING_INGEST, IngestState.INDEXED
OLD, FAIL = IngestState.SUPERSEDED, IngestState.INGEST_FAILED


@pytest.mark.parametrize(
    ("uploaded", "indexed", "expected"),
    [
        (upload(), None, WAIT),
        (upload(), row(DONE), DONE),
        (upload(), row(OLD), OLD),
        (upload(), row(DONE, "old", 5), WAIT),  # the previous version is still the served one
        (upload(), row(FAIL, None, error="parse: X"), FAIL),
        (upload(), row(FAIL, None, 5, error="parse: X"), WAIT),  # an earlier upload failed
        (upload(), row(WAIT, None), WAIT),
        (upload("same"), row(DONE, "same", 5), DONE),  # resubmitted unchanged
        (upload(minutes=20), row(None, None, 11, deleted=True), WAIT),  # uploaded again
        (None, row(DONE), DONE),  # loaded without the API
    ],
)
def test_the_state_follows_the_newest_upload(
    uploaded: UploadRecord | None, indexed: DocumentRow | None, expected: IngestState
) -> None:
    found = status_of("d", uploaded, indexed)
    assert found is not None and found.state is expected
    assert (found.error is not None) == (expected is FAIL)


@pytest.mark.parametrize(
    ("uploaded", "indexed"),
    [
        (None, None),
        (None, row(None, None, deleted=True)),
        (upload(), row(None, None, 11, deleted=True)),
        (None, row(None)),
    ],
)
def test_no_such_document(uploaded: UploadRecord | None, indexed: DocumentRow | None) -> None:
    assert status_of("d", uploaded, indexed) is None
