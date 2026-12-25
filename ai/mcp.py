"""Offer the skills to an MCP client (an editor, another agent) over standard input and output.

    COPILOT_MCP_USER=alice:acme:developer python -m ai.mcp

For local development. The client starts this process, so nothing proves who the user is: it
refuses to run outside local mode. Every call passes the skill runtime, with the same policy,
approvals and audit as the agent; a write needs an approval token in the request metadata.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from mcp.server.stdio import stdio_server

from ai.api.platform_app import parse_dev_users
from ai.api.specs import SpecRegistry
from ai.bootstrap import Settings, build_services
from skills.mcp_server import create_mcp_server


async def serve() -> None:
    settings = Settings.from_env({"COPILOT_LLM_PROVIDER": "none", **os.environ})
    if settings.runtime_mode not in {"local", "test"}:
        raise SystemExit("the MCP server only runs in local mode: it cannot verify who the user is")
    users = parse_dev_users(os.environ.get("COPILOT_MCP_USER", "alice:acme:developer"))
    if len(users) != 1:
        raise SystemExit("COPILOT_MCP_USER must be subject:tenant:role[+role]")
    environment = os.environ.get("COPILOT_DEFAULT_ENVIRONMENT", "sandbox")
    services = build_services(settings)
    SpecRegistry(services)  # the tenant's own APIs, as of now
    server = create_mcp_server(
        services.runtime, principal=next(iter(users.values())), environment=environment
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)  # stdout carries the protocol
    asyncio.run(serve())


if __name__ == "__main__":
    main()
