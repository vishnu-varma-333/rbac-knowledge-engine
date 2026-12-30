"""What the API and the MCP server may show a caller. Nothing about what was withheld."""

from typing import Protocol

from pydantic import BaseModel, ConfigDict
from rbac_authz import Principal
from rbac_domain import QueryOutcome


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Citation(_Model):
    doc_id: str
    title: str
    section_anchor: str
    chunk_id: str
    quote: str
    """Verbatim from the cited chunk."""
    start_line: int
    end_line: int


class Claim(_Model):
    text: str
    citations: tuple[Citation, ...]


class QueryResponse(_Model):
    """No counts, scores or titles of anything that was not cited: an abstention must look
    the same whether the evidence does not exist or the caller may not see it."""

    request_id: str
    outcome: QueryOutcome
    claims: tuple[Claim, ...] = ()
    """Empty unless ANSWERED, or ABSTAINED_CONFLICTING_SOURCES showing both sides."""


class Answering(Protocol):
    async def answer(self, principal: Principal, question: str) -> QueryResponse:
        """Raises rbac_authz.AuthzUnavailable; never answers from unchecked content."""
