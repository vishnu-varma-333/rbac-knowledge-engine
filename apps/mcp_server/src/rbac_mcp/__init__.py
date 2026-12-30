"""The MCP server: read-only, authorized search and answers for MCP clients."""

from rbac_mcp.server import create_app, create_server

__all__ = ["create_app", "create_server"]
