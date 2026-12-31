"""What the API and the MCP server are built on. Both get the same objects."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from rbac_acl.types import AclManaging
from rbac_grounding.service import GroundingRetriever
from rbac_grounding.types import Answering
from rbac_index.queue import IngestQueue
from rbac_retrieval import RetrievalConfig

from rbac_api.admin import AccessListing
from rbac_api.denials import DenialReading
from rbac_api.documents import DocumentReading
from rbac_api.status import StatusReading

Probe = Callable[[], Awaitable[None]]
"""Returns if the dependency answers, raises if not."""


@dataclass(frozen=True)
class Services:
    answering: Answering
    retrieval: GroundingRetriever
    documents: DocumentReading
    acl: AclManaging
    queue: IngestQueue
    access: AccessListing
    status: StatusReading
    search_config: RetrievalConfig = field(default_factory=RetrievalConfig)
    probes: Mapping[str, Probe] = field(default_factory=dict)
    denials: DenialReading | None = None
