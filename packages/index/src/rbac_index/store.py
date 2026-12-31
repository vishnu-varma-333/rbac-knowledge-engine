"""The Qdrant collection. Every read or write of points is scoped by tenant_id."""

import uuid
from collections.abc import Sequence
from typing import Protocol

from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse
from rbac_domain import Chunk, DocumentSource

from rbac_index.embed import Embedding

DENSE = "dense"
SPARSE = "sparse"
ACTIVE = "ACTIVE"
SUPERSEDED = "SUPERSEDED"
INDEXED_FIELDS = ("tenant_id", "doc_id", "folder_id", "status", "sensitivity_tier", "index_key")
_BATCH = 256


def point_id(tenant_id: str, doc_id: str, index_key: str, chunk_id: str) -> str:
    """Includes the owner and the version, so writing one never overwrites another."""
    name = f"rbac-chunk|{tenant_id}|{doc_id}|{index_key}|{chunk_id}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _match(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def document_filter(
    tenant_id: str,
    doc_id: str,
    *,
    except_key: str | None = None,
    except_status: str | None = None,
) -> models.Filter:
    excluded = [
        _match(key, value)
        for key, value in (("index_key", except_key), ("status", except_status))
        if value is not None
    ]
    return models.Filter(
        must=[_match("tenant_id", tenant_id), _match("doc_id", doc_id)],
        must_not=list(excluded) or None,
    )


def metadata(doc: DocumentSource) -> dict[str, str]:
    """Payload fields that can change without the text being embedded again."""
    return {
        "title": doc.title,
        "folder_id": doc.folder_id,
        "sensitivity_tier": doc.tier.value,
        "content_hash": doc.content_hash,
    }


class VectorStore(Protocol):
    async def exists(self) -> bool: ...

    async def ensure(self, dim: int) -> None: ...

    async def upsert(
        self,
        doc: DocumentSource,
        index_key: str,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Embedding],
        status: str,
    ) -> None:
        """Add the chunks of one version, leaving other versions alone."""

    async def delete_points(
        self, tenant_id: str, doc_id: str, except_key: str | None = None
    ) -> int:
        """Delete the document's points, keeping one version. Returns how many went."""

    async def set_metadata(self, doc: DocumentSource) -> None: ...

    async def has_other_status(self, tenant_id: str, doc_id: str, status: str) -> bool: ...

    async def set_status(self, tenant_id: str, doc_id: str, status: str) -> None: ...


class QdrantStore:
    def __init__(self, client: AsyncQdrantClient, collection: str) -> None:
        self._client = client
        self.collection = collection

    async def exists(self) -> bool:
        return await self._client.collection_exists(self.collection)

    async def ensure(self, dim: int) -> None:
        if not await self.exists():
            try:
                await self._client.create_collection(
                    self.collection,
                    vectors_config={
                        DENSE: models.VectorParams(size=dim, distance=models.Distance.COSINE)
                    },
                    sparse_vectors_config={
                        SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)
                    },
                )
            except UnexpectedResponse as error:
                if error.status_code != 409:  # created concurrently
                    raise
        params = (await self._client.get_collection(self.collection)).config.params
        vectors, sparse = params.vectors, params.sparse_vectors
        if (
            not isinstance(vectors, dict)
            or DENSE not in vectors
            or vectors[DENSE].size != dim
            or not sparse
            or SPARSE not in sparse
            or sparse[SPARSE].modifier != models.Modifier.IDF
        ):
            raise RuntimeError(f"collection {self.collection!r} has an incompatible schema")
        for field in INDEXED_FIELDS:
            await self._client.create_payload_index(
                self.collection,
                field,
                field_schema=models.KeywordIndexParams(
                    type=models.KeywordIndexType.KEYWORD, is_tenant=field == "tenant_id"
                ),
                wait=True,
            )

    async def upsert(
        self,
        doc: DocumentSource,
        index_key: str,
        chunks: Sequence[Chunk],
        embeddings: Sequence[Embedding],
        status: str,
    ) -> None:
        points = [
            models.PointStruct(
                id=point_id(doc.tenant_id, doc.doc_id, index_key, chunk.chunk_id),
                vector={
                    DENSE: embedding.dense,
                    SPARSE: models.SparseVector(
                        indices=embedding.sparse.indices, values=embedding.sparse.values
                    ),
                },
                # Structural metadata only. Who may see a document lives in OpenFGA.
                payload={
                    **metadata(doc),
                    "index_key": index_key,
                    "tenant_id": doc.tenant_id,
                    "doc_id": doc.doc_id,
                    "chunk_id": chunk.chunk_id,
                    "section_anchor": chunk.section_anchor,
                    "heading_path": list(chunk.heading_path),
                    "status": status,
                    "text": chunk.text,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "start_char": chunk.start_char,
                    "end_char": chunk.end_char,
                    "start_byte": chunk.start_byte,
                    "end_byte": chunk.end_byte,
                },
            )
            for chunk, embedding in zip(chunks, embeddings, strict=True)
        ]
        for start in range(0, len(points), _BATCH):
            await self._client.upsert(
                self.collection, points=points[start : start + _BATCH], wait=True
            )

    async def delete_points(
        self, tenant_id: str, doc_id: str, except_key: str | None = None
    ) -> int:
        selected = document_filter(tenant_id, doc_id, except_key=except_key)
        count = (await self._client.count(self.collection, count_filter=selected)).count
        if count:
            await self._client.delete(
                self.collection,
                points_selector=models.FilterSelector(filter=selected),
                wait=True,
            )
        return count

    async def set_metadata(self, doc: DocumentSource) -> None:
        await self._client.set_payload(
            self.collection,
            payload=metadata(doc),
            points=models.FilterSelector(filter=document_filter(doc.tenant_id, doc.doc_id)),
            wait=True,
        )

    async def has_other_status(self, tenant_id: str, doc_id: str, status: str) -> bool:
        selected = document_filter(tenant_id, doc_id, except_status=status)
        return (await self._client.count(self.collection, count_filter=selected)).count > 0

    async def set_status(self, tenant_id: str, doc_id: str, status: str) -> None:
        await self._client.set_payload(
            self.collection,
            payload={"status": status},
            points=models.FilterSelector(filter=document_filter(tenant_id, doc_id)),
            wait=True,
        )
