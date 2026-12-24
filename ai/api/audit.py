"""Reading the audit trail (``GET …/audit``): tenant-scoped, for ``audit:read`` only."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from starlette.responses import Response

from ai.api.http import ApiProblemError, json
from ai.bootstrap import Services
from skills.runtime.audit import AuditEvent, InMemoryAuditSink
from skills.runtime.contracts import Principal
from skills.runtime.policy import AUDIT_READ


def _events(
    services: Services, tenant_id: str, run_id: str | None, before: float, limit: int
) -> list[AuditEvent]:
    if services.state is not None:
        return services.state.list_audit(tenant_id, run_id=run_id, before=before, limit=limit)
    if isinstance(services.audit, InMemoryAuditSink):
        found = [
            e
            for e in reversed(services.audit.events)
            if e.tenant_id == tenant_id
            and run_id in (None, e.run_id)
            and e.timestamp.timestamp() < before
        ]
        return found[:limit]
    return []


async def list_audit(
    services: Services, principal: Principal, params: Mapping[str, str]
) -> Response:
    decision = await services.policy.decide(principal, frozenset({AUDIT_READ}), "*")
    if not decision.allowed:
        raise ApiProblemError(403, "ACCESS_DENIED", "reading the audit trail needs audit:read")
    try:
        limit = int(params.get("limit", "50"))
        before = (
            datetime.fromisoformat(params["before"]).timestamp() if "before" in params else 9e12
        )
    except ValueError as exc:
        raise ApiProblemError(400, "VALIDATION_ERROR", "invalid limit or before") from exc
    if not 1 <= limit <= 200:
        raise ApiProblemError(400, "VALIDATION_ERROR", "limit must be 1-200")
    events = _events(services, principal.tenant_id, params.get("run_id"), before, limit)
    return json({"events": [e.model_dump(mode="json") for e in events]})
