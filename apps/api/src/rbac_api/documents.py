"""Reading one document: the served version, only for someone allowed to view it."""

from collections.abc import Callable, Collection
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
    start_byte: int | None = None
    """UTF-8 offsets into the source. None only for points indexed before parser version 2."""
    end_byte: int | None = None


class DocumentView(_Model):
    doc_id: str
    title: str
    sections: tuple[Section, ...]
    """In document order. A long section appears as several entries with the same anchor."""
    superseded_by: str | None = None
    """The newest served document replacing this one that the caller may view. None both when
    nothing replaced it and when only documents they may not view did."""


class DocumentReading(Protocol):
    async def read(self, principal: Principal, doc_id: str) -> DocumentView | None:
        """None for a document that does not exist and for one the caller may not see.

        Raises rbac_authz.AuthzUnavailable rather than returning unchecked content.
        """


class IndexedDocumentReader:
    def __init__(
        self,
        client: AsyncQdrantClient,
        collection: str,
        registry: Servable,
        authz: OpenFGA,
        on_denied: Callable[[Principal, Collection[str]], None] | None = None,
    ) -> None:
        self._client = client
        self._collection = collection
        self._registry = registry
        self._authz = authz
        self._on_denied = on_denied

    async def _viewable(
        self, principal: Principal, doc_id: str, others: tuple[str, ...] = ()
    ) -> set[str] | None:
        """Which of them the caller may view, or None (and reported) if not doc_id itself."""
        allowed = await self._authz.viewable_documents(principal, [doc_id, *others])
        if doc_id in allowed:
            return allowed
        if self._on_denied:
            self._on_denied(principal, (doc_id,))
        return None

    async def read(self, principal: Principal, doc_id: str) -> DocumentView | None:
        try:
            check_id(doc_id)
        except ValueError:
            return None
        if await self._viewable(principal, doc_id) is None:
            return None
        tenant_id = principal.tenant_id
        served = (await self._registry.servable(tenant_id, [doc_id])).get(doc_id)
        if served is None:
            return None
        payloads = await self._points(tenant_id, doc_id, served.index_key)
        if not payloads:
            return None
        successors: tuple[str, ...] = ()
        if served.superseded:
            successors = (await self._registry.successors(tenant_id, [doc_id])).get(doc_id, ())
        # Asked again: the reads above may have been slow, or raced a revocation.
        allowed = await self._viewable(principal, doc_id, successors)
        if allowed is None:
            return None
        payloads.sort(key=lambda p: p["start_char"])
        return DocumentView(
            doc_id=doc_id,
            title=payloads[0]["title"],
            sections=tuple(
                Section.model_validate({n: p[n] for n in Section.model_fields if n in p})
                for p in payloads
            ),
            superseded_by=next((s for s in successors if s in allowed), None),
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
