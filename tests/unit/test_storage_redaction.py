"""Credentials a user pastes are used once and never written to disk."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import jwt
import pytest
from starlette.testclient import TestClient

from ai.agent.contracts import RunStatus
from ai.agent.orchestrator import Orchestrator
from ai.api.platform_app import PlatformConfig, create_platform_app
from ai.storage.sql_store import SqlRuntimeStore
from skills.runtime.contracts import Principal
from tests.support import build_harness

ALICE = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
TOKEN = jwt.encode({"sub": "x", "scope": "payments:read"}, "q" * 40, algorithm="HS256")
AWS = "AKIAABCDEFGHIJKLMNOP"


@pytest.mark.parametrize(
    ("query", "secret"),
    [(f"Inspect this token {TOKEN}", TOKEN), (f"Why 401 with key {AWS} on orders?", AWS)],
)
async def test_pasted_credentials_are_not_stored(tmp_path: Path, query: str, secret: str) -> None:
    h = build_harness()
    db = tmp_path / "s.db"
    store = SqlRuntimeStore.sqlite(db)
    state = await Orchestrator(h.services.runtime, checkpoints=store).run(
        query, principal=ALICE, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED, state.message  # the token was still usable
    rows = sqlite3.connect(db).execute("SELECT state_json FROM runtime_runs").fetchall()
    assert rows and all(secret not in row[0] for row in rows)


async def test_an_oversized_chunked_body_is_refused_early() -> None:
    app = create_platform_app(build_harness().services, PlatformConfig(token_key=b"p" * 32))
    read = 0

    async def receive() -> dict[str, Any]:
        nonlocal read
        read += 16_384
        return {"type": "http.request", "body": b"a" * 16_384, "more_body": read < 2**24}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/dev-token",
        "raw_path": b"",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 1),
    }
    await app(scope, receive, send)  # type: ignore[arg-type]
    assert sent[0]["status"] == 413 and read <= 5 * 16_384
    with TestClient(app) as client:
        assert client.post("/api/v1/auth/dev-token", json={"subject": "alice"}).status_code == 200
