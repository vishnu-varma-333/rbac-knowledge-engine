"""What the service needs from an answer model, and the structured draft it gets back.

A draft is untrusted: nothing in it reaches a caller until verify.py has accepted it.
"""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    # Validation errors would otherwise quote their input, which can be document text.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class DraftCitation(_Model):
    ref: str = Field(description="The ref of a document block, such as S1.")
    quote: str = Field(repr=False, description="Copied verbatim from that block's body.")


class DraftClaim(_Model):
    text: str = Field(repr=False, description="One factual statement.")
    citations: list[DraftCitation]


class Draft(_Model):
    status: Literal["answered", "insufficient", "conflicting"]
    claims: list[DraftClaim]


class PromptDocument(_Model):
    ref: str
    title: str = Field(repr=False)
    section: str = Field(repr=False)
    text: str = Field(repr=False)


class Prompt(_Model):
    """One request. `system` and `user` are exactly what a model is sent."""

    nonce: str
    system: str = Field(repr=False)
    user: str = Field(repr=False)
    documents: tuple[PromptDocument, ...]
    """The blocks inside `user`, for fake models. A real model reads only the strings."""


class Usage(_Model):
    """Token counts as billed. input_tokens includes the cached and cache-written ones."""

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class ModelOutput(_Model):
    draft: Draft
    usage: Usage


class AnswerUnavailable(Exception):
    """The model could not be asked or did not reply. The message never carries text."""


class OutputRejected(Exception):
    """The model replied, but with nothing usable: a refusal, a cut-off or a malformed draft."""

    def __init__(self, reason: str, usage: Usage | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.usage = usage


class AnswerModel(Protocol):
    @property
    def id(self) -> str: ...

    async def generate(self, prompt: Prompt) -> ModelOutput:
        """Raises AnswerUnavailable or OutputRejected."""
