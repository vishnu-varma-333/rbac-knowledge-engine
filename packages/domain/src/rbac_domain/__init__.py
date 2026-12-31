"""Types shared by the corpus, parser, indexer and, later, retrieval and the API."""

import hashlib
import json
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Id = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Tier(StrEnum):
    PUBLIC_INTERNAL = "PUBLIC_INTERNAL"
    TEAM_CONFIDENTIAL = "TEAM_CONFIDENTIAL"
    RESTRICTED_SECURITY = "RESTRICTED_SECURITY"


class PolicyViolation(Exception):
    """The document may not be published as submitted. Messages carry ids only, never text."""


class IngestState(StrEnum):
    PENDING_INGEST = "PENDING_INGEST"
    INDEXED = "INDEXED"
    SKIPPED_UNCHANGED = "SKIPPED_UNCHANGED"
    SUPERSEDED = "SUPERSEDED"
    INGEST_FAILED = "INGEST_FAILED"


class QueryOutcome(StrEnum):
    ANSWERED = "ANSWERED"
    ABSTAINED_INSUFFICIENT_EVIDENCE = "ABSTAINED_INSUFFICIENT_EVIDENCE"
    ABSTAINED_CONFLICTING_SOURCES = "ABSTAINED_CONFLICTING_SOURCES"
    CITATION_CHECK_FAILED = "CITATION_CHECK_FAILED"
    AUTHZ_UNAVAILABLE = "AUTHZ_UNAVAILABLE"


class DocumentSource(Model):
    """A document as submitted. Who may see it is NOT here: that lives only in OpenFGA."""

    tenant_id: Id
    doc_id: Id
    title: str = Field(min_length=1)
    folder_id: Id
    """Folder path with "." between levels, e.g. "architecture.rfcs"."""
    tier: Tier
    content: str
    """Markdown."""
    supersedes_doc_id: Id | None = None
    revision: int = Field(default=0, ge=0)
    """The source system's version number. 0 means unversioned; a lower one is rejected."""

    @property
    def content_hash(self) -> str:
        """Over everything that ends up in the index."""
        fields = [self.title, self.folder_id, self.tier, self.content, self.supersedes_doc_id]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


class Chunk(Model):
    chunk_id: str
    """A UUID, the same for the same (tenant, document, anchor, part)."""
    tenant_id: Id
    doc_id: Id
    section_anchor: str
    """Unique within the document; what a citation names."""
    heading_path: tuple[str, ...]
    ordinal: int
    """Position of the chunk in the document, from 0."""
    text: str
    """Exactly the source characters [start_char, end_char), so a quote can be checked."""
    start_char: int
    end_char: int
    start_line: int
    """1-based, inclusive."""
    end_line: int
    start_byte: int
    """The same span as start_char and end_char, as offsets [start_byte, end_byte) into the
    UTF-8 encoding of the source."""
    end_byte: int


class Split(StrEnum):
    DEV = "dev"
    TEST = "test"
    """Held out: not looked at while tuning retrieval."""


class GoldenQuery(Model):
    query_id: str
    tenant_id: Id
    user_id: Id
    text: str
    category: str
    split: Split
    expected_outcome: QueryOutcome
    relevant: tuple[tuple[Id, str], ...] = ()
    """(doc_id, section_anchor) pairs that answer it, all viewable by the user."""
    forbidden_doc_ids: tuple[Id, ...] = ()
    """Documents that must never appear for this user, even as candidates for generation."""
