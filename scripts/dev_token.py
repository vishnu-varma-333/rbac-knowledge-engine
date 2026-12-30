"""Mint a short-lived local token: uv run python scripts/dev_token.py meridian-eng dev-maya

Needs RBAC_JWT_SECRET (at least 32 bytes), the same value the server runs with.
"""

import argparse
import sys

from pydantic import ValidationError
from rbac_api.config import Settings
from rbac_api.tokens import mint
from rbac_authz import Principal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dev_token", description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("user")
    parser.add_argument("--for", dest="target", choices=("api", "mcp"), default="api")
    parser.add_argument("--ttl", type=int, default=3600, help="seconds (default 3600)")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
        Principal(tenant_id=args.tenant, user_id=args.user)
        audience = settings.jwt_audience if args.target == "api" else settings.mcp_resource_url
        print(mint(settings, args.tenant, args.user, audience, args.ttl))
    except (ValidationError, ValueError) as error:
        print(f"dev_token: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
