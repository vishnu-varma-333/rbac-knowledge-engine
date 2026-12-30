"""The contract between whoever accepts documents and whoever indexes them."""

from typing import Protocol

from rbac_domain import DocumentSource


class IngestQueue(Protocol):
    async def submit(self, document: DocumentSource) -> str:
        """Queue for indexing and return a job id. Delivery is at least once."""
