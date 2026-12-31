"""What became of an upload, for the tenant's admins: GET /documents/{doc_id}/status.

POST /documents only queues. The state is worked out from the newest accepted upload and the
document's registry row, both of the caller's tenant:

- INGEST_FAILED: the last attempt at this document failed after that upload was accepted. The
  queue may still retry it, so it can change.
- INDEXED or SUPERSEDED: the served version is the uploaded one. SUPERSEDED means a newer
  document replaces it, whoever may see that one.
- PENDING_INGEST: neither of these yet.

Limits: a job that never reached the indexer (the queue refused it, a malformed message, a
worker that kept crashing) stays PENDING_INGEST, as does one dropped as stale. A resubmission
of the content already served reads as INDEXED at once. SKIPPED_UNCHANGED is what one indexing
call reports and is not stored.
"""

from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from rbac_acl.types import AclManaging, UploadRecord
from rbac_authz import Principal
from rbac_authz.refs import check_id
from rbac_domain import IngestState
from rbac_index import DocumentRow


class DocumentStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    doc_id: str
    state: IngestState
    revision: int
    """Of the newest accepted upload, else of the served document."""
    uploaded_at: datetime | None = None
    """When the newest upload was accepted. None for a document loaded without the API."""
    updated_at: datetime | None = None
    """When indexing last touched the document."""
    error: str | None = None
    """For INGEST_FAILED: the stage and the kind of error. Never document text."""


class Rows(Protocol):
    async def get(self, tenant_id: str, doc_id: str) -> DocumentRow | None: ...


class StatusReading(Protocol):
    async def read(self, actor: Principal, doc_id: str) -> DocumentStatus | None:
        """None if the tenant has no such document. Raises rbac_acl.AclForbidden unless the
        caller is an admin of the tenant."""


def status_of(
    doc_id: str, upload: UploadRecord | None, row: DocumentRow | None
) -> DocumentStatus | None:
    newer_upload = upload is not None and (row is None or upload.created_at > row.updated_at)
    if row is not None and row.deleted and not newer_upload:
        return None
    if upload is None and (row is None or row.state is None):
        return None
    state = IngestState.PENDING_INGEST
    error = None
    if row is not None and not newer_upload and row.state is IngestState.INGEST_FAILED:
        state, error = IngestState.INGEST_FAILED, row.error
    elif (
        row is not None
        and row.state in (IngestState.INDEXED, IngestState.SUPERSEDED)
        and (upload is None or row.meta_hash == upload.content_hash)
    ):
        state = row.state
    revision = upload.revision if upload is not None else row.revision if row else 0
    return DocumentStatus(
        doc_id=doc_id,
        state=state,
        revision=revision,
        uploaded_at=upload.created_at if upload else None,
        updated_at=row.updated_at if row else None,
        error=error,
    )


class StatusReader:
    def __init__(self, acl: AclManaging, registry: Rows) -> None:
        self._acl = acl
        self._registry = registry

    async def read(self, actor: Principal, doc_id: str) -> DocumentStatus | None:
        # Refuses anyone who is not an admin of their tenant, before anything is looked up.
        await self._acl.require_admin(actor)
        try:
            check_id(doc_id)
        except ValueError:
            return None
        upload = await self._acl.upload(actor, doc_id)
        return status_of(doc_id, upload, await self._registry.get(actor.tenant_id, doc_id))
