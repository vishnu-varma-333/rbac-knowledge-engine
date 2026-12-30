"""Random organisations, including the mistakes a real one makes: cross-tenant grants,
users who have left their tenant, and deny entries that cut across other grants."""

import random
from dataclasses import dataclass

from rbac_authz import TupleKey


@dataclass(frozen=True)
class World:
    tuples: tuple[TupleKey, ...]
    users: tuple[str, ...]
    documents: tuple[str, ...]
    tenant_of: dict[str, str]


def build(seed: int) -> World:
    rng = random.Random(seed)
    tuples: list[TupleKey] = []
    users: list[str] = []
    documents: list[str] = []
    tenant_of: dict[str, str] = {}
    grantable: list[str] = []  # users and teams of every tenant, for mistaken grants

    def add(user: str, relation: str, obj: str) -> None:
        tuples.append(TupleKey(user=user, relation=relation, object=obj))

    for name in ("alpha", "beta"):
        ns = f"w{seed}-{name}"
        tenant = f"tenant:{ns}"
        mine = [f"user:{ns}/u{n}" for n in range(6)]
        teams = [f"team:{ns}/t{n}" for n in range(5)]
        folders = [f"folder:{ns}/f{n}" for n in range(5)]
        for index, user in enumerate(mine):
            users.append(user)
            tenant_of[user] = tenant
            if index != 5:  # the last one has been offboarded but keeps other tuples
                add(user, "admin" if index == 0 else "member", tenant)
        for n, team in enumerate(teams):
            add(tenant, "parent_tenant", team)
            for user in rng.sample(mine, rng.randint(0, 3)):
                add(user, "member", team)
            for nested in teams[n + 1 :]:
                if rng.random() < 0.25:
                    add(f"{nested}#member", "member", team)
        local = mine + [f"{team}#member" for team in teams]
        for n, folder in enumerate(folders):
            add(tenant, "parent_tenant", folder)
            if n and rng.random() < 0.7:
                add(folders[rng.randrange(n)], "parent_folder", folder)
            for subject in rng.sample(local, rng.randint(0, 2)):
                add(subject, "viewer", folder)
        for n in range(8):
            doc = f"document:{ns}/d{n}"
            documents.append(doc)
            tenant_of[doc] = tenant
            add(tenant, "parent_tenant", doc)
            if rng.random() < 0.8:
                add(rng.choice(folders), "parent_folder", doc)
            for subject in rng.sample(local, rng.choice((0, 0, 1, 2))):
                add(subject, "direct_viewer", doc)
            if rng.random() < 0.35:
                add(rng.choice(local), "restricted_exclude", doc)
            if grantable and rng.random() < 0.4:  # a mistaken cross-tenant grant
                add(rng.choice(grantable), "direct_viewer", doc)
        grantable = local
    # Mistakes in the other direction too, so both tenants are exposed to them.
    for doc in documents[:8]:
        if rng.random() < 0.4:
            add(rng.choice(grantable), "direct_viewer", doc)
    return World(tuple(dict.fromkeys(tuples)), tuple(users), tuple(documents), tenant_of)
