"""Reading one document: the served version, only for someone allowed to view it."""

from typing import Protocol

from pydantic import BaseModel, ConfigDict
from qdrant_client import AsyncQdrantClient, models
from rbac_authz import OpenFGA, Principal
from rbac_authz.refs import check_id
from rbac_retrieval import Servable


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class Section(_Model):
    section_anchor: str
    chunk_id: str
    heading_path: tuple[str, ...]
    text: str
    start_line: int
    end_line: int


class DocumentView(_Model):
    """Deliberately no "superseded" flag: the registry sets it for a successor in any folder,
    so it would tell a reader that a document they may not see exists."""

    doc_id: str
    title: str
    sections: tuple[Section, ...]
    """In document order. A long section appears as several entries with the same anchor."""


class DocumentReading(Protocol):
    async def read(self, principal: Principal, doc_id: str) -> DocumentView | None:
        """None for a document that does not exist and for one the caller may not see.

        Raises rbac_authz.AuthzUnavailable rather than returning unchecked content.
        """


class IndexedDocumentReader:
    def __init__(
        self, client: AsyncQdrantClient, collection: str, registry: Servable, authz: OpenFGA
    ) -> None:
        self._client = client
        self._collection = collection
        self._registry = registry
        self._authz = authz

    async def _allowed(self, principal: Principal, doc_id: str) -> bool:
        return doc_id in await self._authz.viewable_documents(principal, [doc_id])

    async def read(self, principal: Principal, doc_id: str) -> DocumentView | None:
        try:
            check_id(doc_id)
        except ValueError:
            return None
        if not await self._allowed(principal, doc_id):
            return None
        tenant_id = principal.tenant_id
        served = (await self._registry.servable(tenant_id, [doc_id])).get(doc_id)
        if served is None:
            return None
        payloads = await self._points(tenant_id, doc_id, served.index_key)
        # Asked again: the read above may have been slow, or raced a revocation.
        if not payloads or not await self._allowed(principal, doc_id):
            return None
        payloads.sort(key=lambda p: p["start_char"])
        return DocumentView(
            doc_id=doc_id,
            title=payloads[0]["title"],
            sections=tuple(
                Section.model_validate({name: p[name] for name in Section.model_fields})
                for p in payloads
            ),
        )

    async def _points(self, tenant_id: str, doc_id: str, index_key: str) -> list[models.Payload]:
        wanted = {"tenant_id": tenant_id, "doc_id": doc_id, "index_key": index_key}
        selected = models.Filter(
            must=[
                models.FieldCondition(key=key, match=models.MatchValue(value=value))
                for key, value in wanted.items()
            ]
        )
        payloads: list[models.Payload] = []
        offset = None
        while True:
            records, offset = await self._client.scroll(
                self._collection,
                scroll_filter=selected,
                limit=256,
                offset=offset,
                with_vectors=False,
            )
            payloads.extend(record.payload or {} for record in records)
            if offset is None:
                return payloads
