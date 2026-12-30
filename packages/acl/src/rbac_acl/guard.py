"""Refuse reads while a revocation is known not to have reached OpenFGA."""

from collections.abc import Sequence

import httpx
from rbac_authz import AuthzUnavailable, OpenFGA, Principal

from rbac_acl.store import PostgresOutbox


class RevocationGuard(OpenFGA):
    """Use for every read path; the ACL service itself uses a plain client so it can retry.

    A revocation whose write failed leaves OpenFGA granting access that was meant to be
    gone, so the whole tenant's reads fail closed until the outbox has applied it. Coarse
    on purpose: working out who a pending tuple affects would mean trusting the very graph
    that is out of date.
    """

    def __init__(
        self,
        outbox: PostgresOutbox,
        http: httpx.AsyncClient,
        store_id: str,
        model_id: str,
    ) -> None:
        super().__init__(http, store_id, model_id)
        self._outbox = outbox

    async def viewable_documents(self, principal: Principal, doc_ids: Sequence[str]) -> set[str]:
        allowed = await super().viewable_documents(principal, doc_ids)
        # Asked after the check, so a revocation that failed while it ran is seen too.
        try:
            stuck = await self._outbox.stuck_revocation(principal.tenant_id)
        except Exception as error:
            raise AuthzUnavailable("cannot tell whether revocations are pending") from error
        if stuck:
            raise AuthzUnavailable("a revocation is still being applied")
        return allowed
