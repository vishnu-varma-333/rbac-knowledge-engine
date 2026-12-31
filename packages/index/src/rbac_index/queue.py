"""The contract between whoever accepts documents and whoever indexes them."""

from typing import Protocol

from rbac_domain import DocumentSource


class QueueUnavailable(Exception):
    """The document was not accepted: the caller has to submit it again. No detail from inside."""


class IngestQueue(Protocol):
    async def reserve(self, document: DocumentSource) -> int:
        """Number a submission at the moment it is accepted.

        The numbers, not the order in which messages are sent or delivered, decide which of
        two submissions is newer, so call this in the same critical section as whatever else
        the acceptance changes (AclService.register_document).
        """

    async def submit(self, document: DocumentSource, number: int | None = None) -> str:
        """Queue for indexing and return a job id. Delivery is at least once.

        number is from reserve(); without one, it is reserved now.
        """
