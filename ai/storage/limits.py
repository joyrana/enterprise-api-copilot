"""Shared limits: runs per user and model tokens per tenant.

The model limiter protects one process's model connection. These limits protect tenants from
each other and the operator from cost, so they are counted in the database and hold across
replicas. They are checked when a run starts or a clarification continues it. A run that has
started, and above all an approved write, is never stopped by them, so a tenant can exceed its
tokens by the runs that were already going.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from ai.storage.sql_store import SqlRuntimeStore
from skills.runtime.contracts import Principal

DAY_S = 86_400


class QuotaExceededError(RuntimeError):
    def __init__(self, code: str, message: str, retry_after_s: int) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


class UsageLimits:
    def __init__(
        self,
        store: SqlRuntimeStore,
        *,
        runs_per_minute: int,
        tokens_per_day: Mapping[str, int],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._runs_per_minute = runs_per_minute
        self._tokens_per_day = tokens_per_day
        self._clock = clock

    def _token_limit(self, tenant_id: str) -> int:
        return self._tokens_per_day.get(tenant_id, self._tokens_per_day.get("*", 0))

    def check_tokens(self, principal: Principal) -> None:
        limit, now = self._token_limit(principal.tenant_id), self._clock()
        if not limit:
            return
        if self._store.usage(principal.tenant_id, "tokens", int(now // DAY_S)) >= limit:
            raise QuotaExceededError(
                "TOKEN_BUDGET_EXHAUSTED",
                "your organisation has used its model budget for today (it renews at 00:00 UTC)",
                int(DAY_S - now % DAY_S) + 1,
            )

    def admit_run(self, principal: Principal) -> None:
        self.check_tokens(principal)
        if not self._runs_per_minute:
            return
        now = self._clock()
        count = self._store.add_usage(
            principal.tenant_id, f"runs:{principal.subject}", int(now // 60), 1
        )
        if count > self._runs_per_minute:
            raise QuotaExceededError(
                "RATE_LIMITED",
                f"you can start {self._runs_per_minute} requests per minute; try again shortly",
                int(60 - now % 60) + 1,
            )

    def record_tokens(self, tenant_id: str, tokens: int) -> None:
        if tokens > 0 and tenant_id != "-":
            self._store.add_usage(tenant_id, "tokens", int(self._clock() // DAY_S), tokens)
