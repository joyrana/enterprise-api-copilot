"""Durable stores for runs, consumed approvals and idempotency records.

One SQL store implements three runtime interfaces:

* ``CheckpointStore`` — run state, listed per tenant through an index on
  ``(tenant_id, created_at)`` instead of scanning files;
* ``ApprovalStore`` — single use enforced by the database: consuming inserts the approval
  id under a primary key, so two processes cannot both consume the same approval;
* ``IdempotencyStore`` — results keyed by ``(tenant_id, key)``.

It runs today on the standard library's ``sqlite3`` (local/dev, WAL mode). The SQL is
portable (``ON CONFLICT``, bound parameters) and the schema has a PostgreSQL twin in
``ai/storage/sql/V001__runtime.postgres.sql``; a psycopg connection factory plugs in
through :class:`SqlDialect` when the driver can be installed (STATUS.md).

Concurrency note: the per-key ``asyncio.Lock`` serialises idempotent execution inside one
process. Across processes the write ledger (``runtime_writes``) does: ``begin`` claims a key
with one conditional upsert, so of two processes holding two valid approvals only one sends.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai.agent.contracts import RunState, for_storage
from ai.agent.conversations import Conversation
from skills.runtime.contracts import SkillResult
from skills.runtime.idempotency import Claim, IdempotencyRecord, UnresolvedWrite, WriteStatus

SQL_DIR = Path(__file__).resolve().parent / "sql"


def migration_files(dialect: str) -> list[tuple[int, Path]]:
    """``V<version>__<name>.<dialect>.sql`` files in version order."""
    return sorted((int(p.name[1:4]), p) for p in SQL_DIR.glob(f"V*.{dialect}.sql"))


def split_statements(script: str) -> list[str]:
    """Statements of a migration script (``--`` comments removed)."""
    text = "\n".join(line.split("--", 1)[0] for line in script.splitlines())
    return [s.strip() for s in text.split(";") if s.strip()]


def apply_migrations(cur: Any, dialect: str, clock: Callable[[], float] = time.time) -> None:
    """Apply pending migrations. The caller holds a transaction that excludes other migrators."""
    cur.execute(
        "CREATE TABLE IF NOT EXISTS runtime_schema_version "
        "(version INTEGER PRIMARY KEY, applied_at DOUBLE PRECISION NOT NULL)"
    )
    cur.execute("SELECT version FROM runtime_schema_version")
    done = {row[0] for row in cur.fetchall()}
    for version, path in migration_files(dialect):
        if version in done:
            continue
        for statement in split_statements(path.read_text(encoding="utf-8")):
            cur.execute(statement)
        cur.execute(
            "INSERT INTO runtime_schema_version (version, applied_at) "  # noqa: S608
            f"VALUES ({version}, {clock()!r})"
        )


# Portable statements ("?" placeholders, rewritten per dialect). Tested on SQLite and,
# via PREPARE, on PostgreSQL (tests/integration/test_runtime_sql_postgres.py).
STATEMENTS: dict[str, str] = {
    "save_run": (
        "INSERT INTO runtime_runs (run_id, tenant_id, status, created_at, updated_at, state_json) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (run_id) DO UPDATE SET status = excluded.status, "
        "updated_at = excluded.updated_at, state_json = excluded.state_json"
    ),
    "load_run": "SELECT state_json FROM runtime_runs WHERE run_id = ?",
    "list_runs": (
        "SELECT state_json FROM runtime_runs WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?"
    ),
    "list_runs_status": (
        "SELECT state_json FROM runtime_runs WHERE tenant_id = ? AND status = ? "
        "ORDER BY created_at DESC LIMIT ?"
    ),
    "create_conversation": (
        "INSERT INTO runtime_conversations (conversation_id, tenant_id, created_by, created_at) "
        "VALUES (?, ?, ?, ?)"
    ),
    "get_conversation": (
        "SELECT conversation_id, tenant_id, created_by, created_at FROM runtime_conversations "
        "WHERE conversation_id = ? AND tenant_id = ?"
    ),
    "add_conversation_run": (
        "INSERT INTO runtime_conversation_runs (run_id, conversation_id, tenant_id, added_at) "
        "SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM runtime_conversations "
        "WHERE conversation_id = ? AND tenant_id = ?) ON CONFLICT (run_id) DO NOTHING"
    ),
    "conversation_runs": (
        "SELECT run_id FROM runtime_conversation_runs "
        "WHERE conversation_id = ? AND tenant_id = ? ORDER BY added_at, run_id"
    ),
    "purge_approvals": "DELETE FROM runtime_used_approvals WHERE expires_at < ?",
    "consume_approval": (
        "INSERT INTO runtime_used_approvals (approval_id, expires_at, used_at) VALUES (?, ?, ?) "
        "ON CONFLICT (approval_id) DO NOTHING"
    ),
    "get_idem": (
        "SELECT action_hash, result_json FROM runtime_idempotency "
        "WHERE tenant_id = ? AND idem_key = ?"
    ),
    "put_idem": (
        "INSERT INTO runtime_idempotency "
        "(tenant_id, idem_key, action_hash, result_json, created_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (tenant_id, idem_key) DO NOTHING"
    ),
    "write_status": ("SELECT status FROM runtime_writes WHERE tenant_id = ? AND idem_key = ?"),
    "begin_write": (
        "INSERT INTO runtime_writes "
        "(tenant_id, idem_key, action_hash, run_id, status, lease_until, updated_at) "
        "VALUES (?, ?, ?, ?, 'IN_PROGRESS', ?, ?) "
        "ON CONFLICT (tenant_id, idem_key) DO UPDATE SET status = 'IN_PROGRESS', "
        "lease_until = excluded.lease_until, updated_at = excluded.updated_at "
        "WHERE runtime_writes.status IN ('UNKNOWN', 'CLOSED') "
        "OR (runtime_writes.status = 'IN_PROGRESS' "
        "AND runtime_writes.lease_until <= excluded.updated_at)"
    ),
    "finish_write": (
        "UPDATE runtime_writes SET status = ?, updated_at = ? WHERE tenant_id = ? AND idem_key = ?"
    ),
    "unresolved_write": (
        "SELECT idem_key, run_id, status FROM runtime_writes "
        "WHERE tenant_id = ? AND action_hash = ? AND idem_key <> ? "
        "AND status IN ('IN_PROGRESS', 'UNKNOWN') ORDER BY updated_at LIMIT 1"
    ),
}


@dataclass(frozen=True)
class SqlDialect:
    name: str
    placeholder: str  # "?" for sqlite3, "%s" for psycopg

    def q(self, sql: str) -> str:
        return sql.replace("?", self.placeholder)


SQLITE = SqlDialect("sqlite", "?")
POSTGRES = SqlDialect("postgres", "%s")


def _created_at(state: RunState) -> float:
    for event in state.events:
        if event.kind == "created":
            return float(event.detail.get("at", state.started_at))
    return state.started_at


class SqlRuntimeStore:
    def __init__(
        self,
        connect: Callable[[], Any],
        dialect: SqlDialect = SQLITE,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._conn = connect()
        self._dialect = dialect
        self._clock = clock
        self._mutex = threading.Lock()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @classmethod
    def sqlite(cls, path: Path | str, **kw: Any) -> SqlRuntimeStore:
        def connect() -> sqlite3.Connection:
            if str(path) != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            # IMMEDIATE takes the write lock first, so processes starting together queue up
            # (busy_timeout) instead of failing with "database is locked".
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                apply_migrations(cur, "sqlite")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            cur.execute("COMMIT")
            return conn

        return cls(connect, SQLITE, **kw)

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._mutex:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE" if self._dialect is SQLITE else "BEGIN")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")

    def _query(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        with self._mutex:
            cur = self._conn.cursor()
            cur.execute(self._dialect.q(sql), params)
            return list(cur.fetchall())

    # ── CheckpointStore ──────────────────────────────────────────────────────
    def save(self, state: RunState) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["save_run"]),
                (
                    state.run_id,
                    state.principal.tenant_id,
                    state.status.value,
                    _created_at(state),
                    self._clock(),
                    for_storage(state).model_dump_json(),
                ),
            )

    def load(self, run_id: str) -> RunState | None:
        rows = self._query(STATEMENTS["load_run"], (run_id,))
        return RunState.model_validate_json(rows[0][0]) if rows else None

    def list_runs(
        self, tenant_id: str, *, status: str | None = None, limit: int = 1000
    ) -> list[RunState]:
        if status is None:
            rows = self._query(STATEMENTS["list_runs"], (tenant_id, limit))
        else:
            rows = self._query(STATEMENTS["list_runs_status"], (tenant_id, status, limit))
        return [RunState.model_validate_json(r[0]) for r in rows]

    # ── ConversationStore ────────────────────────────────────────────────────
    def create_conversation(self, tenant_id: str, subject: str) -> Conversation:
        item = Conversation(
            conversation_id=f"conv_{uuid.uuid4().hex[:16]}",
            tenant_id=tenant_id,
            created_by=subject,
            created_at=self._clock(),
        )
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["create_conversation"]),
                (item.conversation_id, tenant_id, subject, item.created_at),
            )
        return item

    def get_conversation(self, conversation_id: str, tenant_id: str) -> Conversation | None:
        rows = self._query(STATEMENTS["get_conversation"], (conversation_id, tenant_id))
        if not rows:
            return None
        runs = self._query(STATEMENTS["conversation_runs"], (conversation_id, tenant_id))
        return Conversation(
            conversation_id=rows[0][0],
            tenant_id=rows[0][1],
            created_by=rows[0][2],
            created_at=rows[0][3],
            run_ids=[r[0] for r in runs],
        )

    def add_conversation_run(self, conversation_id: str, run_id: str, tenant_id: str) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["add_conversation_run"]),
                (run_id, conversation_id, tenant_id, self._clock(), conversation_id, tenant_id),
            )

    # ── ApprovalStore ────────────────────────────────────────────────────────
    async def consume(self, approval_id: str, expires_at: float) -> bool:
        now = self._clock()
        with self._tx() as cur:
            cur.execute(self._dialect.q(STATEMENTS["purge_approvals"]), (now,))
            cur.execute(
                self._dialect.q(STATEMENTS["consume_approval"]), (approval_id, expires_at, now)
            )
            return bool(cur.rowcount == 1)

    # ── IdempotencyStore ─────────────────────────────────────────────────────
    async def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None:
        rows = self._query(STATEMENTS["get_idem"], (tenant_id, key))
        if not rows:
            return None
        return IdempotencyRecord(rows[0][0], SkillResult.model_validate_json(rows[0][1]))

    async def put(self, tenant_id: str, key: str, record: IdempotencyRecord) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["put_idem"]),
                (
                    tenant_id,
                    key,
                    record.action_hash,
                    record.result.model_dump_json(),
                    self._clock(),
                ),
            )

    # ── write ledger ─────────────────────────────────────────────────────────
    async def begin(
        self, tenant_id: str, key: str, action_hash: str, run_id: str | None, lease_s: float
    ) -> Claim:
        now = self._clock()
        with self._tx() as cur:
            cur.execute(self._dialect.q(STATEMENTS["write_status"]), (tenant_id, key))
            row = cur.fetchone()
            cur.execute(
                self._dialect.q(STATEMENTS["begin_write"]),
                (tenant_id, key, action_hash, run_id, now + lease_s, now),
            )
            if cur.rowcount != 1:
                return Claim.REFUSED
        resend = row is not None and row[0] in ("IN_PROGRESS", "UNKNOWN")
        return Claim.RESEND if resend else Claim.NEW

    async def finish(self, tenant_id: str, key: str, status: WriteStatus) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["finish_write"]),
                (status.value, self._clock(), tenant_id, key),
            )

    async def find_unresolved(
        self, tenant_id: str, action_hash: str, *, exclude_key: str
    ) -> UnresolvedWrite | None:
        rows = self._query(STATEMENTS["unresolved_write"], (tenant_id, action_hash, exclude_key))
        if not rows:
            return None
        return UnresolvedWrite(rows[0][0], rows[0][1], WriteStatus(rows[0][2]))

    def lock(self, tenant_id: str, key: str) -> asyncio.Lock:
        return self._locks.setdefault((tenant_id, key), asyncio.Lock())

    def close(self) -> None:
        with self._mutex:
            self._conn.close()
