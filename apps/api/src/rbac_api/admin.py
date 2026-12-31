"""What a tenant admin sees of their own tenant's permissions. Reads only.

Changes go through POST /acl. This lists the two kinds of entry an admin takes access away
with: team memberships and restricted_exclude.
"""

import asyncio
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from rbac_acl.types import AclManaging, AclRecord
from rbac_authz import Principal, TupleKey
from rbac_authz.client import ListResult

HISTORY_LIMIT = 1000
READ_CONCURRENCY = 8
_RELATIONS = {"team": "member", "document": "restricted_exclude"}


class AccessKind(StrEnum):
    MEMBERSHIP = "membership"
    EXCLUSION = "exclusion"


class AccessEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AccessKind
    tuple_key: TupleKey
    present: bool
    """Whether OpenFGA holds the tuple now."""
    last_change: AclRecord | None = None
    """The newest outbox row for this tuple: status and revocation_lag_ms."""


class AccessOverview(BaseModel):
    entries: tuple[AccessEntry, ...]
    truncated: bool
    """OpenFGA caps a listing, so some teams or documents may be missing."""


class TupleReading(Protocol):
    """The part of rbac_authz.OpenFGA used here."""

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult: ...

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]: ...


class AccessListing(Protocol):
    async def overview(self, actor: Principal) -> AccessOverview:
        """Raises rbac_acl.types.AclForbidden unless the actor is an admin of their tenant."""


class AccessReader:
    def __init__(self, authz: TupleReading, acl: AclManaging) -> None:
        self._authz = authz
        self._acl = acl

    async def overview(self, actor: Principal) -> AccessOverview:
        await self._acl.require_admin(actor)
        tenant = actor.tenant_id
        limit = asyncio.Semaphore(READ_CONCURRENCY)

        async def tuples(obj: str, relation: str) -> list[TupleKey]:
            async with limit:
                return await self._authz.read(obj, relation)

        truncated = False
        reads: list[tuple[str, str]] = []
        for kind, relation in _RELATIONS.items():
            listed = await self._authz.list_objects(f"tenant:{tenant}", "parent_tenant", kind)
            truncated = truncated or listed.possibly_truncated
            reads += [
                (obj, relation)
                for obj in sorted(listed.objects)
                if obj.startswith(f"{kind}:{tenant}/")
            ]
        held = {key for keys in await asyncio.gather(*(tuples(*r) for r in reads)) for key in keys}
        changes = _newest(await self._acl.history(actor, HISTORY_LIMIT), tenant)
        entries = (
            AccessEntry(
                kind=AccessKind.MEMBERSHIP if key.relation == "member" else AccessKind.EXCLUSION,
                tuple_key=key,
                present=key in held,
                last_change=changes.get(key),
            )
            for key in sorted(held | changes.keys(), key=lambda k: (k.relation, k.object, k.user))
        )
        return AccessOverview(entries=tuple(entries), truncated=truncated)


def _newest(history: Sequence[AclRecord], tenant: str) -> dict[TupleKey, AclRecord]:
    """The newest change of each membership or exclusion; history is newest first."""
    found: dict[TupleKey, AclRecord] = {}
    for record in history:
        key = record.tuple_key
        kind = key.object.partition(":")[0]
        if key.relation == _RELATIONS.get(kind) and key.object.startswith(f"{kind}:{tenant}/"):
            found.setdefault(key, record)
    return found
