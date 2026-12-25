"""Where run states are kept between requests: the interface, and the stores without a database.

``ai.storage.sql_store.SqlRuntimeStore`` is the durable implementation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ai.agent.contracts import RunState, for_storage


class CheckpointStore(Protocol):
    def save(self, state: RunState) -> None: ...

    def load(self, run_id: str) -> RunState | None: ...

    def delete(self, run_id: str) -> None: ...

    def list_runs(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        requested_by: str | None = None,
        limit: int = 1000,
    ) -> list[RunState]:
        """Runs of one tenant, newest first."""
        ...


def _run_created(state: RunState) -> float:
    for event in state.events:
        if event.kind == "created":
            return float(event.detail.get("at", state.started_at))
    return state.started_at


def _filter_runs(
    states: list[RunState],
    tenant_id: str,
    status: str | None,
    requested_by: str | None,
    limit: int,
) -> list[RunState]:
    out = [
        s
        for s in states
        if s.principal.tenant_id == tenant_id
        and (status is None or s.status.value == status)
        and (requested_by is None or s.principal.subject == requested_by)
    ]
    out.sort(key=_run_created, reverse=True)
    return out[:limit]


class InMemoryCheckpointStore:
    def __init__(self) -> None:
        self._states: dict[str, str] = {}

    def save(self, state: RunState) -> None:
        self._states[state.run_id] = for_storage(state).model_dump_json()

    def load(self, run_id: str) -> RunState | None:
        raw = self._states.get(run_id)
        return RunState.model_validate_json(raw) if raw else None

    def delete(self, run_id: str) -> None:
        self._states.pop(run_id, None)

    def list_runs(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        requested_by: str | None = None,
        limit: int = 1000,
    ) -> list[RunState]:
        states = [RunState.model_validate_json(raw) for raw in self._states.values()]
        return _filter_runs(states, tenant_id, status, requested_by, limit)


class FileCheckpointStore:
    """Durable local checkpoints (one JSON file per run). Postgres replaces this in Phase 4."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, run_id: str) -> Path:
        if not run_id.replace("-", "").replace("_", "").isalnum():
            raise ValueError("invalid run id")
        return self.root / f"{run_id}.json"

    def save(self, state: RunState) -> None:
        tmp = self._path(state.run_id).with_suffix(".tmp")
        tmp.write_text(for_storage(state).model_dump_json(), encoding="utf-8")
        tmp.replace(self._path(state.run_id))

    def load(self, run_id: str) -> RunState | None:
        path = self._path(run_id)
        return (
            RunState.model_validate_json(path.read_text(encoding="utf-8"))
            if path.exists()
            else None
        )

    def delete(self, run_id: str) -> None:
        self._path(run_id).unlink(missing_ok=True)

    def list_runs(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        requested_by: str | None = None,
        limit: int = 1000,
    ) -> list[RunState]:
        """Linear scan — tests/demos only; use the SQL store for anything larger."""
        states = [
            RunState.model_validate_json(p.read_text(encoding="utf-8"))
            for p in self.root.glob("run_*.json")
        ]
        return _filter_runs(states, tenant_id, status, requested_by, limit)
