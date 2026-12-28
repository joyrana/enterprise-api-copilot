"""PostgreSQL may be locked, slow or gone: the service has to notice, not wait for ever."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from ai.storage.sql_store import SqlRuntimeStore


def _setting(store: SqlRuntimeStore, name: str) -> str:
    return str(store._query(f"SHOW {name}", ())[0][0])


def test_a_blocked_statement_fails_instead_of_holding_the_service(
    open_store: Callable[..., SqlRuntimeStore],
) -> None:
    store = open_store()
    if store._dialect.name != "postgres":
        pytest.skip("SQLite has busy_timeout")
    import psycopg

    assert _setting(store, "statement_timeout") == "10s"
    assert _setting(store, "idle_in_transaction_session_timeout") == "30s"
    other = open_store()
    with other._tx() as cur:
        cur.execute("LOCK TABLE runtime_runs IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            store.open_runs()
        assert time.monotonic() - started < 8
    assert store.open_runs() == {}  # and the connection is usable again
