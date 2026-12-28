"""Durable stores for runs, consumed approvals and idempotency records.

One SQL store implements three runtime interfaces:

* ``CheckpointStore`` — run state, listed per tenant through an index on
  ``(tenant_id, created_at)`` instead of scanning files;
* ``ApprovalStore`` — single use enforced by the database: consuming inserts the approval
  id under a primary key, so two processes cannot both consume the same approval;
* ``IdempotencyStore`` — results keyed by ``(tenant_id, key)``.

SQLite (standard library, WAL mode) serves local and single-node use; PostgreSQL (psycopg and
a connection pool) serves everything else, including several agent replicas. Both run the same
statements; ``COPILOT_STATE_DB`` selects one (a file path or a ``postgresql://`` URL).

Concurrency note: the per-key ``asyncio.Lock`` serialises idempotent execution inside one
process. Across processes the write ledger (``runtime_writes``) does: ``begin`` claims a key
with one conditional upsert, so of two processes holding two valid approvals only one sends.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ai.agent.contracts import RunState, for_storage
from ai.agent.conversations import Conversation
from skills.runtime.audit import AuditEvent, LoggingAuditSink
from skills.runtime.contracts import SkillResult
from skills.runtime.idempotency import Claim, IdempotencyRecord, UnresolvedWrite, WriteStatus

_log = logging.getLogger("copilot.storage")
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
# PostgreSQL (tests/unit/test_sql_store.py runs on both).
STATEMENTS: dict[str, str] = {
    "save_run": (
        "INSERT INTO runtime_runs "
        "(run_id, tenant_id, requested_by, status, created_at, updated_at, state_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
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
    "list_own_runs": (
        "SELECT state_json FROM runtime_runs WHERE tenant_id = ? AND requested_by = ? "
        "ORDER BY created_at DESC LIMIT ?"
    ),
    "list_own_runs_status": (
        "SELECT state_json FROM runtime_runs WHERE tenant_id = ? AND requested_by = ? "
        "AND status = ? ORDER BY created_at DESC LIMIT ?"
    ),
    "add_audit": (
        "INSERT INTO runtime_audit (occurred_at, tenant_id, subject, run_id, skill_id, outcome, "
        "event_json) VALUES (?, ?, ?, ?, ?, ?, ?)"
    ),
    "list_audit": (
        "SELECT event_json FROM runtime_audit WHERE tenant_id = ? AND occurred_at < ? "
        "ORDER BY occurred_at DESC, id DESC LIMIT ?"
    ),
    "list_audit_run": (
        "SELECT event_json FROM runtime_audit WHERE tenant_id = ? AND run_id = ? "
        "AND occurred_at < ? ORDER BY occurred_at DESC, id DESC LIMIT ?"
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
    "spec_changes": "SELECT changes FROM runtime_api_spec_changes WHERE id = 1",
    "bump_specs": "UPDATE runtime_api_spec_changes SET changes = changes + 1 WHERE id = 1",
    "active_specs": (
        "SELECT tenant_id, api_id, revision, title, api_version, operations, content_hash, "
        "active, created_by, created_at FROM runtime_api_specs WHERE active = 1 "
        "ORDER BY tenant_id, api_id"
    ),
    "spec_revisions": (
        "SELECT tenant_id, api_id, revision, title, api_version, operations, content_hash, "
        "active, created_by, created_at FROM runtime_api_specs "
        "WHERE tenant_id = ? AND api_id = ? ORDER BY revision DESC"
    ),
    "spec_document": (
        "SELECT document FROM runtime_api_specs WHERE tenant_id = ? AND api_id = ? AND revision = ?"
    ),
    "deactivate_spec": (
        "UPDATE runtime_api_specs SET active = 0 WHERE tenant_id = ? AND api_id = ? AND active = 1"
    ),
    "activate_spec": (
        "UPDATE runtime_api_specs SET active = 1 "
        "WHERE tenant_id = ? AND api_id = ? AND revision = ?"
    ),
    "add_spec": (
        "INSERT INTO runtime_api_specs (tenant_id, api_id, revision, title, api_version, "
        "operations, content_hash, document, active, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
    ),
    "add_usage": (
        "INSERT INTO runtime_usage (tenant_id, kind, period, amount, updated_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (tenant_id, kind, period) DO UPDATE SET "
        "amount = runtime_usage.amount + excluded.amount, updated_at = excluded.updated_at "
        "RETURNING amount"
    ),
    "usage": "SELECT amount FROM runtime_usage WHERE tenant_id = ? AND kind = ? AND period = ?",
    "purge_usage": "DELETE FROM runtime_usage WHERE updated_at < ?",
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
    "acquire_run": (
        "UPDATE runtime_runs SET lease_owner = ?, lease_until = ? WHERE run_id = ? "
        "AND (lease_owner IS NULL OR lease_until <= ? OR lease_owner = ?)"
    ),
    "release_run": (
        "UPDATE runtime_runs SET lease_owner = NULL, lease_until = NULL "
        "WHERE run_id = ? AND lease_owner = ?"
    ),
    "abandoned_runs": (
        "SELECT run_id FROM runtime_runs WHERE status = 'RUNNING' AND (lease_until <= ? "
        "OR (lease_until IS NULL AND updated_at <= ?)) ORDER BY updated_at LIMIT ?"
    ),
    "open_runs": (
        "SELECT status, COUNT(*) FROM runtime_runs WHERE status IN "
        "('RUNNING', 'AWAITING_APPROVAL', 'NEEDS_CLARIFICATION', 'OUTCOME_UNKNOWN') "
        "GROUP BY status"
    ),
    "write_state": (
        "SELECT status, lease_until FROM runtime_writes WHERE tenant_id = ? AND idem_key = ?"
    ),
    "delete_run": "DELETE FROM runtime_runs WHERE run_id = ?",
    "purge_runs": (
        "DELETE FROM runtime_runs WHERE updated_at < ? "
        "AND status IN ('COMPLETED', 'REJECTED', 'FAILED')"
    ),
    "purge_conversation_runs": (
        "DELETE FROM runtime_conversation_runs WHERE added_at < ? "
        "AND run_id NOT IN (SELECT run_id FROM runtime_runs)"
    ),
    "purge_conversations": (
        "DELETE FROM runtime_conversations WHERE created_at < ? "
        "AND conversation_id NOT IN (SELECT conversation_id FROM runtime_conversation_runs)"
    ),
    "purge_idempotency": "DELETE FROM runtime_idempotency WHERE created_at < ?",
    "purge_writes": (
        "DELETE FROM runtime_writes WHERE updated_at < ? AND status IN ('DONE', 'CLOSED')"
    ),
}
# In this order: a conversation goes when its last run has gone.
PURGES = (
    "purge_runs",
    "purge_conversation_runs",
    "purge_conversations",
    "purge_idempotency",
    "purge_writes",
    "purge_usage",
)


@dataclass(frozen=True)
class SpecRecord:
    """One published revision of an API description (without the document)."""

    tenant_id: str
    api_id: str
    revision: int
    title: str
    api_version: str
    operations: int
    content_hash: str
    active: bool
    created_by: str
    created_at: float

    @classmethod
    def of(cls, row: tuple[Any, ...]) -> SpecRecord:
        return cls(
            tenant_id=row[0],
            api_id=row[1],
            revision=row[2],
            title=row[3],
            api_version=row[4],
            operations=row[5],
            content_hash=row[6],
            active=bool(row[7]),
            created_by=row[8],
            created_at=row[9],
        )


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


class _SqliteDatabase:
    """One shared connection: SQLite serialises writers anyway."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._mutex = threading.Lock()
        with self.transaction() as cur:
            apply_migrations(cur, "sqlite")

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self._mutex:
            cur = self._conn.cursor()
            # IMMEDIATE takes the write lock first, so processes queue up (busy_timeout)
            # instead of failing with "database is locked".
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")

    @contextmanager
    def reading(self) -> Iterator[Any]:
        with self._mutex:
            yield self._conn.cursor()

    def close(self) -> None:
        with self._mutex:
            self._conn.close()


_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
# A blocked statement or a silent network must fail, not hold the service: every request, the
# health check included, waits for the database call in front of it.
_SESSION_LIMITS = (
    "-c statement_timeout=10s -c lock_timeout=5s -c idle_in_transaction_session_timeout=30s"
)
_NETWORK_LIMITS: dict[str, Any] = {
    "connect_timeout": 5,
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
    "tcp_user_timeout": 15_000,  # ms until unacknowledged data ends the connection
}
_MIGRATION_LOCK = 7_305_519_283_401  # arbitrary key of pg_advisory_xact_lock


class _PostgresDatabase:
    """A connection pool. The tables live in their own schema, so the platform's Flyway
    migrations can share the database without seeing them."""

    def __init__(self, url: str, *, schema: str = "copilot_agent", max_connections: int = 10):
        from psycopg_pool import ConnectionPool

        if not _SCHEMA_NAME.match(schema):
            raise ValueError("invalid PostgreSQL schema name")
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=max_connections,
            timeout=10,
            kwargs={
                "options": f"-c search_path={schema} {_SESSION_LIMITS}",
                "application_name": "copilot-agent",
                **_NETWORK_LIMITS,
            },
            check=ConnectionPool.check_connection,  # replace connections a failover has cut
            open=False,
        )
        self._pool.open(wait=True, timeout=30)
        with self.transaction() as cur:
            # A migration may take long, and so may waiting for another replica's migration.
            cur.execute("SET LOCAL statement_timeout = '10min'")
            cur.execute("SET LOCAL lock_timeout = '10min'")
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            apply_migrations(cur, "postgres")

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self._pool.connection() as conn, conn.cursor() as cur:
            yield cur  # the pool commits, or rolls back on an exception

    reading = transaction

    def close(self) -> None:
        self._pool.close()


def database_unavailable(exc: Exception) -> bool:
    """The database is down, locked or too slow: nothing is wrong with the request."""
    if isinstance(exc, sqlite3.OperationalError):
        return True
    psycopg = sys.modules.get("psycopg")  # only imported when PostgreSQL is used
    return psycopg is not None and isinstance(exc, psycopg.OperationalError)


class SqlRuntimeStore:
    def __init__(
        self,
        database: _SqliteDatabase | _PostgresDatabase,
        dialect: SqlDialect = SQLITE,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = database
        self._dialect = dialect
        self._clock = clock
        self._locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    @classmethod
    def sqlite(cls, path: Path | str, **kw: Any) -> SqlRuntimeStore:
        return cls(_SqliteDatabase(path), SQLITE, **kw)

    @classmethod
    def postgres(cls, url: str, *, schema: str = "copilot_agent", **kw: Any) -> SqlRuntimeStore:
        return cls(_PostgresDatabase(url, schema=schema), POSTGRES, **kw)

    @classmethod
    def open(cls, target: str, **kw: Any) -> SqlRuntimeStore:
        """``postgresql://…`` opens PostgreSQL; anything else is a SQLite file."""
        if target.startswith(("postgresql://", "postgres://")):
            return cls.postgres(target, **kw)
        return cls.sqlite(target, **kw)

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._db.transaction() as cur:
            yield cur

    def _query(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        with self._db.reading() as cur:
            cur.execute(self._dialect.q(sql), params)
            return list(cur.fetchall())

    def ping(self) -> None:
        """Raise if the database cannot answer."""
        self._query("SELECT 1", ())

    # ── run leases ───────────────────────────────────────────────────────────
    def acquire_run(self, run_id: str, owner: str, lease_s: float) -> bool:
        """Take the exclusive right to change a run, across processes, until the lease ends."""
        now = self._clock()
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["acquire_run"]),
                (owner, now + lease_s, run_id, now, owner),
            )
            return bool(cur.rowcount == 1)

    def release_run(self, run_id: str, owner: str) -> None:
        with self._tx() as cur:
            cur.execute(self._dialect.q(STATEMENTS["release_run"]), (run_id, owner))

    def abandoned_runs(self, grace_s: float, limit: int = 50) -> list[str]:
        """RUNNING runs that no live process holds."""
        now = self._clock()
        rows = self._query(STATEMENTS["abandoned_runs"], (now, now - grace_s, limit))
        return [row[0] for row in rows]

    def open_runs(self) -> dict[str, int]:
        """How many runs are unfinished, by status (all tenants, for monitoring)."""
        return {str(r[0]): int(r[1]) for r in self._query(STATEMENTS["open_runs"], ())}

    def write_state(self, tenant_id: str, key: str) -> tuple[WriteStatus, bool] | None:
        """Ledger status of a write, and whether a process may still be executing it."""
        rows = self._query(STATEMENTS["write_state"], (tenant_id, key))
        if not rows:
            return None
        status = WriteStatus(rows[0][0])
        return status, status is WriteStatus.IN_PROGRESS and rows[0][1] > self._clock()

    # ── retention ────────────────────────────────────────────────────────────
    def purge(self, older_than_s: float, *, dry_run: bool = False) -> dict[str, int]:
        """Delete finished work older than ``older_than_s``.

        Runs that still wait for somebody, and writes whose outcome is unknown, are kept.
        """
        cutoff = self._clock() - older_than_s
        counts: dict[str, int] = {}
        with self._tx() as cur:
            if self._dialect is POSTGRES:
                cur.execute("SET LOCAL statement_timeout = '10min'")
            for name in PURGES:
                where = STATEMENTS[name]
                table = where.split()[2]
                cur.execute(
                    self._dialect.q(where.replace("DELETE", "SELECT COUNT(*)", 1)), (cutoff,)
                )
                counts[table] = int(cur.fetchone()[0])
                if not dry_run:
                    cur.execute(self._dialect.q(where), (cutoff,))
        return counts

    # ── CheckpointStore ──────────────────────────────────────────────────────
    def save(self, state: RunState) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["save_run"]),
                (
                    state.run_id,
                    state.principal.tenant_id,
                    state.principal.subject,
                    state.status.value,
                    _created_at(state),
                    self._clock(),
                    for_storage(state).model_dump_json(),
                ),
            )

    def delete(self, run_id: str) -> None:
        with self._tx() as cur:
            cur.execute(self._dialect.q(STATEMENTS["delete_run"]), (run_id,))

    def load(self, run_id: str) -> RunState | None:
        rows = self._query(STATEMENTS["load_run"], (run_id,))
        return RunState.model_validate_json(rows[0][0]) if rows else None

    def list_runs(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        requested_by: str | None = None,
        limit: int = 1000,
    ) -> list[RunState]:
        name = "list_own_runs" if requested_by is not None else "list_runs"
        params = [p for p in (tenant_id, requested_by, status) if p is not None]
        if status is not None:
            name += "_status"
        rows = self._query(STATEMENTS[name], (*params, limit))
        return [RunState.model_validate_json(r[0]) for r in rows]

    # ── audit ────────────────────────────────────────────────────────────────
    def add_audit(self, event: AuditEvent) -> None:
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["add_audit"]),
                (
                    event.timestamp.timestamp(),
                    event.tenant_id,
                    event.subject,
                    event.run_id,
                    event.skill_id,
                    event.outcome,
                    event.model_dump_json(),
                ),
            )

    def list_audit(
        self, tenant_id: str, *, run_id: str | None = None, before: float = 9e12, limit: int = 100
    ) -> list[AuditEvent]:
        """Newest first; ``before`` (epoch seconds) pages backwards."""
        if run_id is None:
            rows = self._query(STATEMENTS["list_audit"], (tenant_id, before, limit))
        else:
            rows = self._query(STATEMENTS["list_audit_run"], (tenant_id, run_id, before, limit))
        return [AuditEvent.model_validate_json(r[0]) for r in rows]

    # ── usage counters ───────────────────────────────────────────────────────
    def add_usage(self, tenant_id: str, kind: str, period: int, amount: int) -> int:
        """Add to a counter that all processes share; returns its new value."""
        with self._tx() as cur:
            cur.execute(
                self._dialect.q(STATEMENTS["add_usage"]),
                (tenant_id, kind, period, amount, self._clock()),
            )
            return int(cur.fetchone()[0])

    def usage(self, tenant_id: str, kind: str, period: int) -> int:
        rows = self._query(STATEMENTS["usage"], (tenant_id, kind, period))
        return int(rows[0][0]) if rows else 0

    # ── API descriptions ─────────────────────────────────────────────────────
    def spec_changes(self) -> int:
        """Grows with every change, so a process can tell cheaply whether to reload."""
        return int(self._query(STATEMENTS["spec_changes"], ())[0][0])

    def active_specs(self) -> list[SpecRecord]:
        return [SpecRecord.of(r) for r in self._query(STATEMENTS["active_specs"], ())]

    def spec_revisions(self, tenant_id: str, api_id: str) -> list[SpecRecord]:
        rows = self._query(STATEMENTS["spec_revisions"], (tenant_id, api_id))
        return [SpecRecord.of(r) for r in rows]

    def spec_document(self, tenant_id: str, api_id: str, revision: int) -> str | None:
        rows = self._query(STATEMENTS["spec_document"], (tenant_id, api_id, revision))
        return str(rows[0][0]) if rows else None

    def publish_spec(
        self,
        tenant_id: str,
        api_id: str,
        *,
        title: str,
        api_version: str,
        operations: int,
        content_hash: str,
        document: str,
        created_by: str,
    ) -> int:
        """Store a new revision and make it the active one; returns its number."""
        q = self._dialect.q
        with self._tx() as cur:
            cur.execute(q(STATEMENTS["bump_specs"]))  # row lock: one publisher at a time
            cur.execute(q(STATEMENTS["spec_revisions"]), (tenant_id, api_id))
            newest = cur.fetchone()
            revision = int(newest[2]) + 1 if newest else 1
            cur.execute(q(STATEMENTS["deactivate_spec"]), (tenant_id, api_id))
            cur.execute(
                q(STATEMENTS["add_spec"]),
                (
                    tenant_id,
                    api_id,
                    revision,
                    title,
                    api_version,
                    operations,
                    content_hash,
                    document,
                    created_by,
                    self._clock(),
                ),
            )
        return revision

    def activate_spec(self, tenant_id: str, api_id: str, revision: int | None) -> bool:
        """Make ``revision`` the active one, or none of them (``None`` removes the API)."""
        q = self._dialect.q
        with self._tx() as cur:
            cur.execute(q(STATEMENTS["bump_specs"]))
            if revision is not None:
                cur.execute(q(STATEMENTS["spec_document"]), (tenant_id, api_id, revision))
                if cur.fetchone() is None:
                    return False
            cur.execute(q(STATEMENTS["deactivate_spec"]), (tenant_id, api_id))
            changed = bool(cur.rowcount)
            if revision is not None:
                cur.execute(q(STATEMENTS["activate_spec"]), (tenant_id, api_id, revision))
            return changed or revision is not None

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

    async def status(self, tenant_id: str, key: str) -> WriteStatus | None:
        found = self.write_state(tenant_id, key)
        return found[0] if found else None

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
        self._db.close()


class SqlAuditSink:
    """Audit events in the database, and on the log as a second, independent copy.

    The event describes something that already happened, so a database failure must not turn it
    into an error (a write would look failed and be repeated): it is logged loudly instead.
    """

    def __init__(self, store: SqlRuntimeStore) -> None:
        self._store = store
        self._log_sink = LoggingAuditSink()

    async def emit(self, event: AuditEvent) -> None:
        await self._log_sink.emit(event)
        try:
            self._store.add_audit(event)
        except Exception:
            _log.exception("audit event %s could not be stored", event.correlation_id)
