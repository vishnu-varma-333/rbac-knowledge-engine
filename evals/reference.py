"""A second, independent implementation of who may view what.

It shares no code with the OpenFGA model, so a disagreement means one of the two is wrong.
"""

from collections import defaultdict
from collections.abc import Iterable

from rbac_authz import TupleKey


class Reference:
    def __init__(self, tuples: Iterable[TupleKey]) -> None:
        self.subjects: dict[tuple[str, str], set[str]] = defaultdict(set)
        for t in tuples:
            self.subjects[(t.object, t.relation)].add(t.user)

    def _includes(self, user: str, subjects: set[str], seen: frozenset[str]) -> bool:
        """Whether the user is one of these subjects, following nested teams."""
        if user in subjects:
            return True
        for subject in subjects:
            team = subject.removesuffix("#member")
            if (
                team != subject
                and team not in seen
                and self._includes(user, self.subjects[(team, "member")], seen | {team})
            ):
                return True
        return False

    def _folder_allows(self, user: str, folder: str, seen: frozenset[str]) -> bool:
        if self._includes(user, self.subjects[(folder, "viewer")], frozenset()):
            return True
        return any(
            self._folder_allows(user, parent, seen | {parent})
            for parent in self.subjects[(folder, "parent_folder")] - seen
        )

    def can_view(self, user: str, document: str) -> bool:
        if self._includes(user, self.subjects[(document, "restricted_exclude")], frozenset()):
            return False
        in_tenant = any(
            user in self.subjects[(tenant, "member")] | self.subjects[(tenant, "admin")]
            for tenant in self.subjects[(document, "parent_tenant")]
        )
        if not in_tenant:
            return False
        return self._includes(user, self.subjects[(document, "direct_viewer")], frozenset()) or any(
            self._folder_allows(user, folder, frozenset({folder}))
            for folder in self.subjects[(document, "parent_folder")]
        )
