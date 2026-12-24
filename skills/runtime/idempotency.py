"""Idempotency and the write ledger for side-effecting skills.

Keys are scoped per tenant. Reusing a key for the *same* action returns the stored result
(``replayed=True``); reusing it for a *different* action is rejected.

The ledger records the intent to write **before** the request is sent, so a lost response or
a crash leaves evidence that the write may have happened:

* ``begin`` claims the key atomically (also across processes) for a limited lease;
* ``finish`` records whether the outcome is known;
* ``find_unresolved`` finds an identical action whose outcome is still unknown, so asking
  again in a new run cannot silently repeat it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from weakref import WeakValueDictionary

from skills.runtime.contracts import SkillResult


class IdempotencyRecord:
    __slots__ = ("action_hash", "result")

    def __init__(self, action_hash: str, result: SkillResult) -> None:
        self.action_hash = action_hash
        self.result = result


class WriteStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    UNKNOWN = "UNKNOWN"  # sent, no definitive answer
    DONE = "DONE"  # definitive outcome (success or refusal)
    CLOSED = "CLOSED"  # never sent, or a person closed the unknown outcome


UNRESOLVED = (WriteStatus.IN_PROGRESS, WriteStatus.UNKNOWN)


class Claim(StrEnum):
    NEW = "new"
    RESEND = "resend"  # an earlier attempt with this key may have been executed
    REFUSED = "refused"  # someone else is executing it now


@dataclass(frozen=True)
class UnresolvedWrite:
    idempotency_key: str
    run_id: str | None
    status: WriteStatus


class IdempotencyStore(Protocol):
    async def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None: ...

    async def put(self, tenant_id: str, key: str, record: IdempotencyRecord) -> None: ...

    def lock(self, tenant_id: str, key: str) -> asyncio.Lock: ...

    async def begin(
        self, tenant_id: str, key: str, action_hash: str, run_id: str | None, lease_s: float
    ) -> Claim: ...

    async def finish(self, tenant_id: str, key: str, status: WriteStatus) -> None: ...

    async def find_unresolved(
        self, tenant_id: str, action_hash: str, *, exclude_key: str
    ) -> UnresolvedWrite | None: ...

    async def status(self, tenant_id: str, key: str) -> WriteStatus | None: ...


@dataclass
class _Entry:
    action_hash: str
    run_id: str | None
    status: WriteStatus
    lease_until: float


class InMemoryIdempotencyStore:
    """Single-process store for tests and local runs (not durable)."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._records: dict[tuple[str, str], IdempotencyRecord] = {}
        self._locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._writes: dict[tuple[str, str], _Entry] = {}
        self._clock = clock

    async def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None:
        return self._records.get((tenant_id, key))

    async def put(self, tenant_id: str, key: str, record: IdempotencyRecord) -> None:
        self._records[(tenant_id, key)] = record

    def lock(self, tenant_id: str, key: str) -> asyncio.Lock:
        return self._locks.setdefault((tenant_id, key), asyncio.Lock())

    async def begin(
        self, tenant_id: str, key: str, action_hash: str, run_id: str | None, lease_s: float
    ) -> Claim:
        now = self._clock()
        existing = self._writes.get((tenant_id, key))
        if existing is not None and (
            existing.status is WriteStatus.DONE
            or (existing.status is WriteStatus.IN_PROGRESS and existing.lease_until > now)
        ):
            return Claim.REFUSED
        resend = existing is not None and existing.status in UNRESOLVED
        self._writes[(tenant_id, key)] = _Entry(
            action_hash, run_id, WriteStatus.IN_PROGRESS, now + lease_s
        )
        return Claim.RESEND if resend else Claim.NEW

    async def finish(self, tenant_id: str, key: str, status: WriteStatus) -> None:
        entry = self._writes.get((tenant_id, key))
        if entry is not None:
            entry.status = status

    async def status(self, tenant_id: str, key: str) -> WriteStatus | None:
        entry = self._writes.get((tenant_id, key))
        return entry.status if entry else None

    async def find_unresolved(
        self, tenant_id: str, action_hash: str, *, exclude_key: str
    ) -> UnresolvedWrite | None:
        for (tenant, key), entry in self._writes.items():
            if (
                tenant == tenant_id
                and key != exclude_key
                and entry.action_hash == action_hash
                and entry.status in UNRESOLVED
            ):
                return UnresolvedWrite(key, entry.run_id, entry.status)
        return None
