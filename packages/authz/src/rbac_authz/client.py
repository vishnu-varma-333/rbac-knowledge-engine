"""A small, fail-closed OpenFGA HTTP client.

Written over httpx instead of an SDK so that timeouts, retries (none) and the handling of every
malformed answer are explicit in one file.
"""

import asyncio
import json
from collections.abc import Sequence
from importlib import resources
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from rbac_authz.refs import Principal, TupleKey, document_ref

MAX_CHECKS_PER_BATCH = 50  # OpenFGA's default limit
MAX_TUPLES_PER_WRITE = 100
LIST_OBJECTS_CAP = 1000  # default; the server stops here, or after 3 s, without saying so
CONSISTENCY = "HIGHER_CONSISTENCY"


class AuthzUnavailable(Exception):
    """No decision could be made. Callers must return no protected content."""


class ListResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    objects: tuple[str, ...]
    possibly_truncated: bool


def load_model() -> dict[str, Any]:
    text = resources.files("rbac_authz").joinpath("model.json").read_text()
    model: dict[str, Any] = json.loads(text)
    return model


class OpenFGA:
    def __init__(
        self,
        http: httpx.AsyncClient,
        store_id: str,
        model_id: str,
        deadline_s: float = 3.0,
        concurrency: int = 4,
    ) -> None:
        """http carries the base URL, the bearer token and the per-request timeout."""
        self.http = http
        self.store_id = store_id
        self.model_id = model_id
        self.deadline_s = deadline_s
        self._limit = asyncio.Semaphore(concurrency)

    @classmethod
    async def create(
        cls, http: httpx.AsyncClient, name: str, model: dict[str, Any] | None = None
    ) -> "OpenFGA":
        """A new store with the given model (the packaged one by default)."""
        store = await _post(http, "/stores", {"name": name})
        written = await _post(
            http, f"/stores/{store['id']}/authorization-models", model or load_model()
        )
        return cls(http, store["id"], written["authorization_model_id"])

    async def write(
        self, writes: Sequence[TupleKey] = (), deletes: Sequence[TupleKey] = ()
    ) -> None:
        """Idempotent. Deletes go first, so an interrupted call never leaves more access."""
        for key, mode, tuples in (
            ("deletes", {"on_missing": "ignore"}, deletes),
            ("writes", {"on_duplicate": "ignore"}, writes),
        ):
            for start in range(0, len(tuples), MAX_TUPLES_PER_WRITE):
                chunk = [t.model_dump() for t in tuples[start : start + MAX_TUPLES_PER_WRITE]]
                await self._call(
                    "write",
                    {key: {"tuple_keys": chunk, **mode}, "authorization_model_id": self.model_id},
                )

    async def check_many(self, user: str, relation: str, objects: Sequence[str]) -> set[str]:
        """The objects the user has the relation on. All are decided, or it raises."""
        unique = list(dict.fromkeys(objects))
        try:
            async with asyncio.timeout(self.deadline_s):
                parts = await asyncio.gather(
                    *(
                        self._batch(user, relation, unique[i : i + MAX_CHECKS_PER_BATCH])
                        for i in range(0, len(unique), MAX_CHECKS_PER_BATCH)
                    )
                )
        except TimeoutError as error:
            raise AuthzUnavailable("authorization deadline exceeded") from error
        return set().union(*parts)

    async def _batch(self, user: str, relation: str, objects: list[str]) -> set[str]:
        checks = [
            {
                "tuple_key": {"user": user, "relation": relation, "object": obj},
                "correlation_id": str(n),
            }
            for n, obj in enumerate(objects)
        ]
        async with self._limit:
            body = await self._call(
                "batch-check",
                {
                    "checks": checks,
                    "authorization_model_id": self.model_id,
                    "consistency": CONSISTENCY,
                },
            )
        results = body.get("result")
        if not isinstance(results, dict):
            raise AuthzUnavailable("batch-check returned no result map")
        allowed: set[str] = set()
        for n, obj in enumerate(objects):
            entry = results.get(str(n))
            if (
                not isinstance(entry, dict)
                or "error" in entry
                or not isinstance(entry.get("allowed"), bool)
            ):
                raise AuthzUnavailable("batch-check left a check undecided")
            if entry["allowed"]:
                allowed.add(obj)
        return allowed

    async def viewable_documents(self, principal: Principal, doc_ids: Sequence[str]) -> set[str]:
        """Which of these documents, within the caller's own tenant, the caller may view."""
        refs = {document_ref(principal.tenant_id, doc_id): doc_id for doc_id in doc_ids}
        allowed = await self.check_many(principal.ref, "viewer", list(refs))
        return {refs[ref] for ref in allowed}

    async def list_objects(self, user: str, relation: str, object_type: str) -> ListResult:
        """For narrowing a search only; every result is still checked before use."""
        body = await self._call(
            "list-objects",
            {
                "user": user,
                "relation": relation,
                "type": object_type,
                "authorization_model_id": self.model_id,
                "consistency": CONSISTENCY,
            },
        )
        objects = body.get("objects")
        if not isinstance(objects, list) or not all(isinstance(o, str) for o in objects):
            raise AuthzUnavailable("list-objects returned no object list")
        return ListResult(
            objects=tuple(objects), possibly_truncated=len(objects) >= LIST_OBJECTS_CAP
        )

    async def read(self, obj: str, relation: str | None = None) -> list[TupleKey]:
        """The tuples stored on one object (not computed access). All pages, or it raises."""
        key = {"object": obj} | ({"relation": relation} if relation else {})
        found: list[TupleKey] = []
        token = ""
        try:
            async with asyncio.timeout(self.deadline_s):
                while True:
                    body = await self._call(
                        "read",
                        {
                            "tuple_key": key,
                            "page_size": MAX_TUPLES_PER_WRITE,
                            "continuation_token": token,
                            "consistency": CONSISTENCY,
                        },
                    )
                    tuples = body.get("tuples")
                    following = body.get("continuation_token")
                    if not isinstance(tuples, list) or not isinstance(following, str):
                        raise AuthzUnavailable("read returned no tuple list")
                    try:
                        found.extend(TupleKey.model_validate(t["key"]) for t in tuples)
                    except (KeyError, TypeError, ValueError) as error:
                        raise AuthzUnavailable("read returned a malformed tuple") from error
                    if not following:
                        return found
                    token = following
        except TimeoutError as error:
            raise AuthzUnavailable("authorization deadline exceeded") from error

    async def _call(self, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        return await _post(self.http, f"/stores/{self.store_id}/{operation}", body)


async def _post(http: httpx.AsyncClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        response = await http.post(path, json=body)
        if response.status_code not in (200, 201):
            raise AuthzUnavailable(f"OpenFGA answered {response.status_code}")
        data = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise AuthzUnavailable(f"OpenFGA request failed: {type(error).__name__}") from error
    if not isinstance(data, dict):
        raise AuthzUnavailable("OpenFGA returned an unexpected body")
    return data
