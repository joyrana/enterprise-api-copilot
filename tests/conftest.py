"""Shared test configuration.

Async test functions are run with ``asyncio.run`` by the hook below, so the suite needs
no async plugin (pytest-asyncio was not installable in the environment that built it).
"""

from __future__ import annotations

import asyncio
import inspect
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ai.storage.sql_store import SqlRuntimeStore


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    if inspect.iscoroutinefunction(pyfuncitem.obj):
        funcargs = pyfuncitem.funcargs
        names = pyfuncitem._fixtureinfo.argnames
        kwargs: dict[str, Any] = {name: funcargs[name] for name in names}
        asyncio.run(pyfuncitem.obj(**kwargs))
        return True
    return None


OpenStore = Callable[..., SqlRuntimeStore]


@pytest.fixture(params=["sqlite", "postgres"])
def open_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[OpenStore]:
    """Opens the test's database; each call acts like another process. Runs on both stores
    (PostgreSQL when ``COPILOT_TEST_PGURL`` points at a disposable database)."""
    opened: list[SqlRuntimeStore] = []
    url = os.environ.get("COPILOT_TEST_PGURL")
    schema = f"test_{uuid.uuid4().hex[:12]}"
    if request.param == "postgres" and not url:
        pytest.skip("COPILOT_TEST_PGURL not set")

    def open_(**kw: Any) -> SqlRuntimeStore:
        store = (
            SqlRuntimeStore.postgres(str(url), schema=schema, **kw)
            if request.param == "postgres"
            else SqlRuntimeStore.sqlite(tmp_path / "rt.db", **kw)
        )
        opened.append(store)
        return store

    yield open_
    if request.param == "postgres":
        cleaner = open_()  # the test may have closed its own
        with cleaner._tx() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")
    for store in opened:
        store.close()
