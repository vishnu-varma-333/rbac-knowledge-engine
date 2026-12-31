"""Permission changes, through a transactional outbox into OpenFGA."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from rbac_authz import Principal, TupleKey
from rbac_domain import DocumentSource, PolicyViolation


class AclOp(StrEnum):
    GRANT = "GRANT"
    REVOKE = "REVOKE"


class AclStatus(StrEnum):
    PENDING_SYNC = "PENDING_SYNC"
    SYNCED = "SYNCED"
    SYNC_FAILED = "SYNC_FAILED"


class AclForbidden(Exception):
    """The actor may not make this change. Carries no detail about the object."""


class AclInvalid(Exception):
    """The change is not a tuple the model and tenant allow."""


class TierViolation(AclInvalid, PolicyViolation):
    """A restricted document would be visible to the whole tenant."""


class AclRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    event_id: str
    tenant_id: str
    actor: str
    op: AclOp
    tuple_key: TupleKey
    status: AclStatus
    created_at: datetime
    processed_at: datetime | None = None
    revocation_lag_ms: float | None = None
    superseded_by: int | None = None
    """A later change to the same tuple replaced this one before it was ever applied."""


class UploadRecord(BaseModel):
    """An accepted upload of a document. The hash covers title, folder, tier and content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    actor: str
    doc_id: str
    content_hash: str
    revision: int
    folder_id: str
    created_at: datetime


class AclManaging(Protocol):
    async def change(self, actor: Principal, op: AclOp, tuple_key: TupleKey) -> AclRecord:
        """A REVOKE returns only once OpenFGA has applied it, else raises AuthzUnavailable
        (the row stays queued). A GRANT may return PENDING_SYNC. Tenant admins only; a
        GRANT of restricted_exclude takes access away, so it is treated like a REVOKE."""

    async def history(self, actor: Principal, limit: int = 100) -> Sequence[AclRecord]:
        """This tenant's changes, newest first. Tenant admins only."""

    async def uploads(self, actor: Principal, limit: int = 100) -> Sequence[UploadRecord]:
        """This tenant's accepted uploads, newest first. Tenant admins only."""

    async def upload(self, actor: Principal, doc_id: str) -> UploadRecord | None:
        """The newest accepted upload of one of this tenant's documents. Tenant admins only."""

    async def require_admin(self, actor: Principal) -> None:
        """Raises AclForbidden."""

    async def register_document(
        self,
        actor: Principal,
        document: DocumentSource,
        number: Callable[[], Awaitable[int]] | None = None,
    ) -> int | None:
        """Called when an upload is accepted: record it, and remove any folder other than the
        new one. It never gives access; the ingest worker does that once the new version is
        the one being served. number is called under the document's lock, after that removal,
        and its result returned."""
