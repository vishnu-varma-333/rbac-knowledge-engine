"""Authorization for the knowledge engine. Every failure raises; nothing defaults to allow."""

from rbac_authz.client import AuthzUnavailable, ListResult, OpenFGA, load_model
from rbac_authz.refs import Principal, TupleKey, document_ref

__all__ = [
    "AuthzUnavailable",
    "ListResult",
    "OpenFGA",
    "Principal",
    "TupleKey",
    "document_ref",
    "load_model",
]
