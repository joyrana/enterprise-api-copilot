"""An approval is a decision about now: old requests are closed, and the approver is on record
before anything is sent."""

from __future__ import annotations

import asyncio
import time

import pytest

from ai.agent.contracts import RunStatus
from ai.api.runs import RunConflictError
from tests.conftest import OpenStore
from tests.support import build_harness
from tests.unit.test_safe_writes import ALICE, WRITE, approve, lossy, payments, service

DAY = 24 * 3600.0


def in_(seconds: float) -> dict[str, object]:
    return {"clock": lambda: time.time() + seconds}


async def test_an_old_request_cannot_be_approved(open_store: OpenStore) -> None:
    h = build_harness()
    before = payments(h)
    paused = await service(h, open_store()).start(ALICE, WRITE, "sandbox")
    late = service(h, open_store(), **in_(DAY + 60))
    with pytest.raises(RunConflictError, match="too old"):
        await approve(late, paused)
    run = late.get(paused.run_id, "acme")
    assert run.status is RunStatus.REJECTED and run.pending_approval is None
    assert "within 24 hours" in run.message and "Nothing was executed" in run.message
    assert payments(h) == before


async def test_requests_nobody_decides_on_close_by_themselves(open_store: OpenStore) -> None:
    h = build_harness()
    paused = await service(h, open_store()).start(ALICE, WRITE, "sandbox")
    assert await service(h, open_store(), **in_(DAY - 60)).expire_approvals() == 0
    never = service(h, open_store(), approval_max_age_s=0, **in_(99 * DAY))
    assert await never.expire_approvals() == 0
    late = service(h, open_store(), **in_(DAY + 60))
    assert await late.expire_approvals() == 1
    run = late.get(paused.run_id, "acme")
    assert run.status is RunStatus.REJECTED and run.events[-1].kind == "approval_expired"
    assert await late.expire_approvals() == 0


async def test_an_unknown_outcome_never_expires(open_store: OpenStore) -> None:
    h = build_harness()
    lossy(h, lose=3)
    svc = service(h, open_store())
    run = await approve(svc, await svc.start(ALICE, WRITE, "sandbox"))
    assert run.status is RunStatus.OUTCOME_UNKNOWN
    late = service(h, open_store(), **in_(30 * DAY))
    assert await late.expire_approvals() == 0
    assert (await approve(late, run)).status is RunStatus.COMPLETED


async def test_the_approver_is_recorded_before_the_write_is_sent(open_store: OpenStore) -> None:
    h = build_harness()
    lossy(h, delay=30)
    svc = service(h, open_store())
    paused = await svc.start(ALICE, WRITE, "sandbox")
    sending = asyncio.create_task(approve(svc, paused))
    await asyncio.sleep(0.2)
    stored = service(h, open_store()).get(paused.run_id, "acme")
    assert [e.detail for e in stored.events if e.kind == "approved"] == [{"approver": "priya"}]
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
