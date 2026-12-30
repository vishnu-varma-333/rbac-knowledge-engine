"""Object references. Ids are validated so that no id can name another tenant's object."""

import re

from pydantic import BaseModel, ConfigDict, field_validator

_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def check_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError(f"invalid id: {value!r}")
    return value


class TupleKey(BaseModel):
    model_config = ConfigDict(frozen=True)

    user: str
    relation: str
    object: str


class Principal(BaseModel):
    """A caller, taken from a validated token and never from a request body."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    user_id: str

    @field_validator("tenant_id", "user_id")
    @classmethod
    def _valid(cls, value: str) -> str:
        return check_id(value)

    @property
    def ref(self) -> str:
        return f"user:{self.tenant_id}/{self.user_id}"


def document_ref(tenant_id: str, doc_id: str) -> str:
    return f"document:{check_id(tenant_id)}/{check_id(doc_id)}"
