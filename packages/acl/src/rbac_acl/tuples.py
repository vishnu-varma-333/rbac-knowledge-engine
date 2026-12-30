"""Which tuples a tenant may write. The allowed shapes come from the authorization model itself."""

from functools import cache

from rbac_authz import TupleKey, load_model
from rbac_authz.refs import check_id

from rbac_acl.types import AclInvalid, AclOp

EXCLUDE = "restricted_exclude"


@cache
def assignable() -> dict[tuple[str, str], frozenset[tuple[str, str | None]]]:
    """(object type, relation) -> the (user type, userset relation) that may be written."""
    out: dict[tuple[str, str], frozenset[tuple[str, str | None]]] = {}
    for definition in load_model()["type_definitions"]:
        relations = (definition.get("metadata") or {}).get("relations", {})
        for relation, data in relations.items():
            kinds = data.get("directly_related_user_types")
            if kinds:
                out[(definition["type"], relation)] = frozenset(
                    (kind["type"], kind.get("relation")) for kind in kinds
                )
    return out


def narrows(op: AclOp, relation: str) -> bool:
    """Whether applying the change takes access away."""
    return (op is AclOp.GRANT) == (relation == EXCLUDE)


def validate(tenant_id: str, key: TupleKey) -> None:
    """The model allows the shape, and both ends are inside the tenant. Raises AclInvalid.

    Messages do not repeat the input.
    """
    object_type, object_id = _split(key.object)
    kinds = assignable().get((object_type, key.relation))
    if kinds is None:
        raise AclInvalid("the model does not allow writing that relation on that type")
    user, separator, userset = key.user.partition("#")
    user_type, user_id = _split(user)
    if (user_type, userset if separator else None) not in kinds:
        raise AclInvalid("the model does not allow that kind of user there")
    for kind, ident in ((object_type, object_id), (user_type, user_id)):
        _within(tenant_id, kind, ident)
    if user == key.object:
        raise AclInvalid("an object cannot be related to itself")


def _split(ref: str) -> tuple[str, str]:
    kind, separator, ident = ref.partition(":")
    if not separator:
        raise AclInvalid("a reference must look like type:id")
    return kind, ident


def _within(tenant_id: str, kind: str, ident: str) -> None:
    if kind == "tenant":
        if ident != tenant_id:
            raise AclInvalid("the reference is outside the tenant")
        return
    owner, separator, local = ident.partition("/")
    if not separator or owner != tenant_id:
        raise AclInvalid("the reference is outside the tenant")
    try:
        check_id(local)
    except ValueError:
        raise AclInvalid("invalid id") from None
