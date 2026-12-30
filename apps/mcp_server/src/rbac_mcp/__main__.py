"""`python -m rbac_mcp`: serve MCP over streamable HTTP."""

import asyncio

import uvicorn
from rbac_api import logs
from rbac_api.composition import build_services
from rbac_api.config import Settings

from rbac_mcp.server import create_app, create_server


async def serve(settings: Settings) -> None:
    async with build_services(settings) as services:
        app = create_app(create_server(services, settings), settings)
        config = uvicorn.Config(
            app,
            host=settings.mcp_host,
            port=settings.mcp_port,
            access_log=False,
            proxy_headers=False,
            log_config=None,
        )
        await uvicorn.Server(config).serve()


def main() -> None:
    logs.configure()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
