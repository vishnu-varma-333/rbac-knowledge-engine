"""In-memory stand-ins for the services, for the API and MCP tests. Never used by a server."""

from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime

from rbac_acl.types import AclForbidden, AclOp, AclRecord, AclStatus, UploadRecord
from rbac_authz import Principal, TupleKey
from rbac_authz.client import ListResult
from rbac_domain import DocumentSource, QueryOutcome
from rbac_grounding.types import Citation, Claim, QueryResponse
from rbac_retrieval import (
    RetrievalConfig,
    RetrievalResult,
    RetrievalStats,
    RetrievedChunk,
    SupersededNote,
)

from rbac_api.admin import AccessReader
from rbac_api.documents import DocumentView, Section
from rbac_api.services import Services
from rbac_api.status import StatusReader

SECRET_DOC = "sec-postmortem-014"  # noqa: S105 - not a secret
SECRET_TEXT = "the signing key was rotated after the incident"  # noqa: S105 - not a secret


class Fail:
    """Set `error` to make every fake raise it."""

    def __init__(self) -> None:
        self.error: BaseException | None = None
        self.calls: list[tuple[str, object]] = []

    def hit(self, name: str, detail: object) -> None:
        self.calls.append((name, detail))
        if self.error is not None:
            raise self.error


class FakeTuples:
    """What the tuple store holds, for the access listing."""

    def __init__(self, fail: Fail) -> None:
        self.fail = fail
        self.tuples: list[TupleKey] = []

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        self.fail.hit("list_objects", (user, relation, object_type))
        return ListResult(
            objects=tuple(
                t.object
                for t in self.tuples
                if (t.user, t.relation) == (user, relation)
                and t.object.startswith(f"{object_type}:")
            ),
            possibly_truncated=False,
        )

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]:
        self.fail.hit("read_tuples", (obj, relation))
        return [t for t in self.tuples if t.object == obj and relation in (None, t.relation)]


class FakeWorld:
    """sec-lead (and only sec-lead) of meridian-eng may see the one document."""

    def __init__(self) -> None:
        self.fail = Fail()
        self.admins = {"user:meridian-eng/admin-ada"}
        self.outcome: QueryOutcome | None = None
        self.records: list[AclRecord] = []
        self.registered: list[DocumentSource] = []
        self.submitted: list[DocumentSource] = []
        self.numbers: list[int | None] = []
        self.status = AclStatus.SYNCED
        self.tuple_store = FakeTuples(self.fail)

    def may_see(self, principal: Principal) -> bool:
        return principal.ref == "user:meridian-eng/sec-lead"

    async def answer(self, principal: Principal, question: str) -> QueryResponse:
        self.fail.hit("answer", (principal, question))
        if self.outcome is not None:
            return QueryResponse(request_id="answer-1", outcome=self.outcome)
        if not self.may_see(principal):
            return QueryResponse(
                request_id="answer-1", outcome=QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE
            )
        citation = Citation(
            doc_id=SECRET_DOC,
            title="Key incident",
            section_anchor="summary",
            chunk_id="chunk-1",
            quote=SECRET_TEXT,
            start_line=3,
            end_line=3,
        )
        return QueryResponse(
            request_id="answer-1",
            outcome=QueryOutcome.ANSWERED,
            claims=(Claim(text="The key was rotated.", citations=(citation,)),),
        )

    async def retrieve(
        self, principal: Principal, query: str, config: RetrievalConfig
    ) -> RetrievalResult:
        self.fail.hit("retrieve", (principal, query))
        chunk = RetrievedChunk(
            tenant_id=principal.tenant_id,
            doc_id=SECRET_DOC,
            chunk_id="chunk-1",
            section_anchor="summary",
            heading_path=("Key incident", "Summary"),
            title="Key incident",
            text=SECRET_TEXT,
            start_line=3,
            end_line=3,
            score=1.0,
        )
        stats = RetrievalStats(
            candidates_seen=1,
            documents_checked=1,
            documents_denied=0,
            stale_dropped=0,
            refills=0,
            starved=False,
            timings_ms={},
        )
        return RetrievalResult(chunks=(chunk,) if self.may_see(principal) else (), stats=stats)

    async def replaced(
        self, principal: Principal, doc_ids: Sequence[str]
    ) -> tuple[SupersededNote, ...]:
        self.fail.hit("replaced", (principal, tuple(doc_ids)))
        return ()

    async def unchanged(
        self,
        principal: Principal,
        chunks: Sequence[RetrievedChunk],
        *,
        include_superseded: bool = False,
        also: Collection[str] = (),
    ) -> bool:
        self.fail.hit("unchanged", (principal, tuple(also)))
        return not chunks or self.may_see(principal)

    async def read(self, principal: Principal, doc_id: str) -> DocumentView | None:
        self.fail.hit("read", (principal, doc_id))
        if doc_id != SECRET_DOC or not self.may_see(principal):
            return None
        section = Section(
            section_anchor="summary",
            chunk_id="chunk-1",
            heading_path=("Key incident", "Summary"),
            text=SECRET_TEXT,
            start_line=3,
            end_line=3,
        )
        return DocumentView(doc_id=doc_id, title="Key incident", sections=(section,))

    async def require_admin(self, actor: Principal) -> None:
        self.fail.hit("require_admin", actor)
        if actor.ref not in self.admins:
            raise AclForbidden

    async def change(self, actor: Principal, op: AclOp, tuple_key: TupleKey) -> AclRecord:
        await self.require_admin(actor)
        record = AclRecord(
            seq=len(self.records) + 1,
            event_id=f"event-{len(self.records) + 1}",
            tenant_id=actor.tenant_id,
            actor=actor.ref,
            op=op,
            tuple_key=tuple_key,
            status=self.status,
            created_at=datetime.now(UTC),
        )
        self.records.append(record)
        return record

    async def history(self, actor: Principal, limit: int = 100) -> Sequence[AclRecord]:
        await self.require_admin(actor)
        return [r for r in reversed(self.records) if r.tenant_id == actor.tenant_id][:limit]

    async def uploads(self, actor: Principal, limit: int = 100) -> Sequence[UploadRecord]:
        await self.require_admin(actor)
        return [
            UploadRecord(
                tenant_id=actor.tenant_id,
                actor=actor.ref,
                doc_id=d.doc_id,
                content_hash=d.content_hash,
                revision=d.revision,
                folder_id=d.folder_id,
                created_at=datetime.now(UTC),
            )
            for d in reversed(self.registered)
            if d.tenant_id == actor.tenant_id
        ][:limit]

    async def upload(self, actor: Principal, doc_id: str) -> UploadRecord | None:
        await self.require_admin(actor)
        for document in reversed(self.registered):
            if (document.tenant_id, document.doc_id) == (actor.tenant_id, doc_id):
                return UploadRecord(
                    tenant_id=actor.tenant_id,
                    actor=actor.ref,
                    doc_id=doc_id,
                    content_hash=document.content_hash,
                    revision=document.revision,
                    folder_id=document.folder_id,
                    created_at=datetime.now(UTC),
                )
        return None

    async def get(self, tenant_id: str, doc_id: str) -> None:
        """The registry, with nothing indexed yet."""
        self.fail.hit("registry_get", (tenant_id, doc_id))

    async def register_document(
        self,
        actor: Principal,
        document: DocumentSource,
        number: Callable[[], Awaitable[int]] | None = None,
    ) -> int | None:
        await self.require_admin(actor)
        self.registered.append(document)
        return await number() if number else None

    async def reserve(self, document: DocumentSource) -> int:
        self.fail.hit("reserve", document.doc_id)
        return len(self.submitted) + 1

    async def submit(self, document: DocumentSource, number: int | None = None) -> str:
        self.fail.hit("submit", document.doc_id)
        self.submitted.append(document)
        self.numbers.append(number)
        return "job-1"

    def services(self) -> Services:
        access = AccessReader(self.tuple_store, self)
        return Services(
            answering=self,
            retrieval=self,
            documents=self,
            acl=self,
            queue=self,
            access=access,
            status=StatusReader(self, self),
        )
