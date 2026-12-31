"""Which folders a RESTRICTED_SECURITY document may not be published into.

A document is visible to the whole tenant if every tenant member who belongs to a team can
view it through its folder, that folder's ancestors or a direct grant. Restricted documents
like that are refused. Why it is decided this way:

- A folder grant can name teams and users only, never "the whole tenant".
- "Every member" would not work: a single member in no team (an admin, say) would let a folder
  granted to the company-wide team pass. Members in no team are therefore not counted, unless
  no member is in any team.
- restricted_exclude is ignored, so excluding one person does not make a folder narrow.
- If there is a grant but no member to compare it with, the answer is yes (fail closed).

TEAM_CONFIDENTIAL is not covered: the corpus files such documents in folders that the
company-wide team reads (architecture, API specs, infrastructure guides).

This is checked at upload and publication only. A later grant can still widen a folder.
"""

from typing import Protocol

from rbac_authz import AuthzUnavailable, TupleKey, document_ref
from rbac_authz.client import ListResult
from rbac_domain import DocumentSource


class TupleReader(Protocol):
    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]: ...

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult: ...


async def visible_to_whole_tenant(fga: TupleReader, document: DocumentSource) -> bool:
    """Raises rbac_authz.AuthzUnavailable if OpenFGA cannot say."""
    tenant = document.tenant_id
    grants = [
        t.user for t in await fga.read(document_ref(tenant, document.doc_id), "direct_viewer")
    ]
    folders, seen = [f"folder:{tenant}/{document.folder_id}"], set[str]()
    while folders:
        folder = folders.pop()
        if folder in seen:
            continue
        seen.add(folder)
        grants += [t.user for t in await fga.read(folder, "viewer")]
        folders += [t.user for t in await fga.read(folder, "parent_folder")]
    if not grants:
        return False

    read: dict[str, list[str]] = {}

    async def users(subjects: list[str]) -> set[str]:
        """The users behind these subjects, through nested teams. Safe on cycles."""
        queue, visited, found = list(subjects), set[str](), set[str]()
        while queue:
            team, userset, _ = queue.pop().partition("#")
            if not userset:
                found.add(team)
            elif team not in visited:
                visited.add(team)
                if team not in read:
                    read[team] = [t.user for t in await fga.read(team, "member")]
                queue += read[team]
        return found

    audience = await users(grants)

    root = f"tenant:{tenant}"
    members = {t.user for r in ("member", "admin") for t in await fga.read(root, r)}
    listed = await fga.list_objects(root, "parent_tenant", "team")
    # A listing cut short would shrink the population and could refuse a narrow folder for
    # good; this way the publication is retried instead.
    if listed.possibly_truncated:
        raise AuthzUnavailable("the list of teams may be incomplete")
    in_teams = await users([f"{team}#member" for team in listed.objects])
    # Someone removed from the tenant but left on a team cannot view anything.
    population = (in_teams & members) or members
    return population <= audience
