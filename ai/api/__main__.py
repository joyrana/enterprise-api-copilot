"""Serve the APIs.

    python -m ai.api platform --port 8080   # local reference platform API (local mode only)
    python -m ai.api agent --port 8001      # internal agent-service API

Configuration comes from the environment (``.env.example``). The agent API needs
``COPILOT_PLATFORM_PUBLIC_KEY``; in local mode ``COPILOT_SERVICE_TOKEN_KEY`` (≥32 bytes) works too,
and a random one is generated and printed once to stderr if it is missing.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import sys

import uvicorn

from ai.api.agent_app import create_agent_app
from ai.api.platform_app import PlatformConfig, create_platform_app
from ai.bootstrap import Settings, build_services
from ai.telemetry import TraceLogFilter, configure_export


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ai.api")
    parser.add_argument("service", choices=["platform", "agent"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s [%(trace)s] %(message)s"
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(TraceLogFilter())
    if configure_export():
        logging.getLogger("copilot").info("exporting traces over OTLP")

    settings = Settings.from_env()
    if settings.state_db is None:
        if settings.runtime_mode not in {"local", "test"}:
            raise SystemExit("COPILOT_STATE_DB is required outside local/test mode")
        settings.state_db = ".copilot/state.db"
    services = build_services(settings)
    if args.service == "platform":
        app = create_platform_app(services, PlatformConfig.from_env())
        port = args.port or 8080
    else:
        key = os.environ.get("COPILOT_SERVICE_TOKEN_KEY", "").encode()
        if settings.runtime_mode not in {"local", "test"}:
            key = b""  # only the platform's public key counts (checked by build_services)
        elif not key:
            generated = secrets.token_urlsafe(48)
            print(f"dev-only COPILOT_SERVICE_TOKEN_KEY={generated}", file=sys.stderr)
            key = generated.encode()
        if services.state is None:
            raise SystemExit("COPILOT_STATE_DB is required for the agent service (durable runs)")
        app = create_agent_app(services, service_key=key or None, store=services.state)
        port = args.port or 8001
    # Event streams can stay open for minutes: cut them after 5 s so that running runs get the
    # rest of the shutdown window (RunService.drain).
    uvicorn.run(app, host=args.host, port=port, log_level="info", timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
