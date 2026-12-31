"""Every failure a caller can see: a fixed code and a fixed sentence, nothing from inside."""

import psycopg
from qdrant_client.http.exceptions import ApiException, ResponseHandlingException
from rbac_acl.types import AclForbidden, AclInvalid
from rbac_authz import AuthzUnavailable
from rbac_grounding import AnswerUnavailable
from rbac_index.queue import QueueUnavailable
from rbac_retrieval import RetrievalError, RetrievalTimeout
from redis.exceptions import RedisError

MESSAGES = {
    "INVALID_REQUEST": (422, "The request is not valid."),
    "UNAUTHENTICATED": (401, "A valid bearer token is required."),
    "FORBIDDEN": (403, "You may not do that."),
    "NOT_FOUND": (404, "Not found."),
    "METHOD_NOT_ALLOWED": (405, "Method not allowed."),
    "PAYLOAD_TOO_LARGE": (413, "The request body is too large."),
    "RATE_LIMITED": (429, "Too many requests."),
    "INTERNAL": (500, "The request failed."),
    "AUTHZ_UNAVAILABLE": (503, "Permissions cannot be checked, so nothing is returned."),
    "UNAVAILABLE": (503, "A required service is unavailable."),
    "TIMEOUT": (504, "The request took too long."),
}


class ApiError(Exception):
    def __init__(self, code: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.headers = headers or {}


def code_for(error: BaseException) -> str:
    """The order matters: subclasses first."""
    for kinds, code in (
        ((AuthzUnavailable,), "AUTHZ_UNAVAILABLE"),
        ((AclForbidden,), "FORBIDDEN"),
        ((AclInvalid,), "INVALID_REQUEST"),
        ((RetrievalTimeout, TimeoutError), "TIMEOUT"),
        (
            (
                RetrievalError,
                AnswerUnavailable,
                psycopg.OperationalError,
                RedisError,
                QueueUnavailable,
                ApiException,
                ResponseHandlingException,
            ),
            "UNAVAILABLE",
        ),
    ):
        if isinstance(error, kinds):
            return code
    if isinstance(error, ApiError):
        return error.code
    return "INTERNAL"
