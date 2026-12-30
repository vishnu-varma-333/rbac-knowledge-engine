"""`python -m rbac_api [serve|seed]`. Configuration comes from the environment only."""

import argparse
import asyncio
import sys

import uvicorn
from pydantic import ValidationError

from rbac_api import logs
from rbac_api.app import create_app
from rbac_api.composition import build_services
from rbac_api.config import Settings


async def serve(settings: Settings) -> None:
    async with build_services(settings) as services:
        config = uvicorn.Config(
            create_app(services, settings),
            host=settings.host,
            port=settings.port,
            # uvicorn's access log records query strings; ours records route templates.
            access_log=False,
            # The loopback check must see the real peer, not a forwarded header.
            proxy_headers=False,
            log_config=None,
        )
        await uvicorn.Server(config).serve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbac_api")
    parser.add_argument("command", nargs="?", choices=("serve", "seed"), default="serve")
    command = parser.parse_args(argv).command
    logs.configure()
    try:
        if command == "seed":
            from rbac_api.seed import seed

            print(asyncio.run(seed(Settings.from_env())))
        else:
            asyncio.run(serve(Settings.from_env()))
    except ValidationError as error:
        print(f"rbac_api: invalid configuration: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
