"""The Qdrant side of retrieval: the filters and the three search modes.

Every query, and every prefetch inside one, carries the tenant filter. Nothing here decides
who may see a document: a scope only narrows what is searched. The payload status is not
filtered on: whether a document is superseded depends on the caller.
"""

from collections.abc import Collection

from qdrant_client import AsyncQdrantClient, models
from rbac_index import DENSE, SPARSE, Embedding

from rbac_retrieval.types import Mode, RetrievalConfig


def _value(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def any_of(key: str, values: Collection[str]) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchAny(any=sorted(values)))


def candidate_filter(
    tenant_id: str,
    config: RetrievalConfig,
    scope: models.Condition | None,
    seen: Collection[models.ExtendedPointId],
    denied: Collection[str],
) -> models.Filter:
    """The caller's tenant, narrowed by scope, without points or documents already ruled out."""
    must: list[models.Condition] = [_value("tenant_id", tenant_id)]
    if scope is not None:
        must.append(scope)
    must_not: list[models.Condition] = []
    if seen:
        must_not.append(models.HasIdCondition(has_id=list(seen)))
    if denied:
        must_not.append(any_of("doc_id", denied))
    return models.Filter(must=must, must_not=must_not or None)


async def search(
    client: AsyncQdrantClient,
    collection: str,
    embedding: Embedding,
    tenant_id: str,
    config: RetrievalConfig,
    query_filter: models.Filter,
) -> list[models.ScoredPoint]:
    """At most config.candidates points, best first. Fewer means there are no more."""
    limit = config.candidates
    sparse = models.SparseVector(indices=embedding.sparse.indices, values=embedding.sparse.values)
    # Without this, term rarity is measured over every tenant's chunks.
    params = (
        models.SearchParams(
            idf=models.IdfCorpusParams(corpus=models.Filter(must=[_value("tenant_id", tenant_id)]))
        )
        if config.per_tenant_idf
        else None
    )
    if config.mode is Mode.DENSE:
        response = await client.query_points(
            collection,
            query=embedding.dense,
            using=DENSE,
            query_filter=query_filter,
            limit=limit,
        )
    elif config.mode is Mode.SPARSE:
        response = await client.query_points(
            collection,
            query=sparse,
            using=SPARSE,
            query_filter=query_filter,
            search_params=params,
            limit=limit,
        )
    else:
        response = await client.query_points(
            collection,
            prefetch=[
                models.Prefetch(
                    query=embedding.dense, using=DENSE, filter=query_filter, limit=limit
                ),
                models.Prefetch(
                    query=sparse, using=SPARSE, filter=query_filter, params=params, limit=limit
                ),
            ],
            query=models.RrfQuery(rrf=models.Rrf()),
            query_filter=query_filter,
            limit=limit,
        )
    return response.points
