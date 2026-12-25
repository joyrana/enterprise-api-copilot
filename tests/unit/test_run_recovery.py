"""A run survives the death of the process that executes it, or ends saying what happened."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from ai.agent.contracts import RunState, RunStatus
from ai.api.runs import RunService, ShuttingDownError
from ai.storage.sql_store import SqlRuntimeStore
from skills.runtime.idempotency import WriteStatus
from tests.conftest import OpenStore
from tests.support import Harness, build_harness
from tests.unit.test_safe_writes import ALICE, WRITE, approve, lossy, payments, service

LATER = 3600.0  # every lease of the dead process has expired


def later() -> float:
    return time.time() + LATER


def successor(h: Harness, open_store: OpenStore) -> RunService:
    return service(h, open_store(clock=later))


async def crash(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class Hangs:
    async def aclassify(self, *_: Any) -> None:
        await asyncio.sleep(60)


async def test_a_run_that_had_not_started_is_run_again(open_store: OpenStore) -> None:
    h = build_harness()
    first = service(h, open_store())
    first.orchestrator.classifier = Hangs()  # type: ignore[assignment]
    run = await first.start_async(ALICE, "which API lists customers?", "sandbox")
    await asyncio.sleep(0.05)
    await crash(*first._tasks)
    assert first.get(run.run_id, "acme").status is RunStatus.RUNNING

    second = successor(h, open_store)
    assert await second.recover() == 1
    done = second.get(run.run_id, "acme")
    assert done.status is RunStatus.COMPLETED and done.settled
    assert await second.recover() == 0


async def test_a_run_that_keeps_crashing_is_not_restarted_forever(open_store: OpenStore) -> None:
    h = build_harness()
    first = service(h, open_store())
    first.orchestrator.classifier = Hangs()  # type: ignore[assignment]
    run = await first.start_async(ALICE, "which API lists customers?", "sandbox")
    await asyncio.sleep(0.05)
    await crash(*first._tasks)
    second = successor(h, open_store)
    second.orchestrator.classifier = Hangs()  # type: ignore[assignment]
    recovering = asyncio.create_task(second.recover())
    await asyncio.sleep(0.05)
    await crash(recovering)
    third = service(h, open_store(clock=lambda: time.time() + 2 * LATER))
    assert await third.recover() == 1
    ended = third.get(run.run_id, "acme")
    assert ended.status is RunStatus.FAILED and "Nothing was changed" in ended.message


async def test_a_live_run_is_left_alone(open_store: OpenStore) -> None:
    h = build_harness()
    first = service(h, open_store())
    first.orchestrator.classifier = Hangs()  # type: ignore[assignment]
    await first.start_async(ALICE, "which API lists customers?", "sandbox")
    await asyncio.sleep(0.05)
    assert await service(h, open_store()).recover() == 0
    await crash(*first._tasks)


async def test_a_crash_while_a_write_is_sent_becomes_outcome_unknown(
    open_store: OpenStore,
) -> None:
    h = build_harness()
    before, wire = payments(h), lossy(h, delay=30)
    first = service(h, open_store())
    paused = await first.start(ALICE, WRITE, "sandbox")
    task = asyncio.create_task(approve(first, paused))
    await asyncio.sleep(0.2)  # the API has executed it; the response is on its way
    await crash(task)
    assert len(wire.keys) == 1

    second = successor(h, open_store)
    assert await second.recover() == 1
    run = second.get(paused.run_id, "acme")
    assert run.status is RunStatus.OUTCOME_UNKNOWN and run.pending_approval
    wire.delay = 0
    done = await approve(second, run)
    assert done.status is RunStatus.COMPLETED, done.message
    assert payments(h) - before == 1 and len(set(wire.keys)) == 1


async def _interrupted_at(
    h: Harness, store: SqlRuntimeStore, written: WriteStatus | None
) -> RunState:
    """A run persisted as RUNNING on its approved step, as a crash leaves it."""
    svc = service(h, store)
    paused = await svc.start(ALICE, WRITE, "sandbox")
    if written is WriteStatus.DONE:
        done = await approve(svc, paused)
        assert done.status is RunStatus.COMPLETED
    paused.status, paused.settled = RunStatus.RUNNING, False
    store.save(paused)
    return paused


@pytest.mark.parametrize(
    ("written", "expected"),
    [(None, RunStatus.AWAITING_APPROVAL), (WriteStatus.DONE, RunStatus.COMPLETED)],
)
async def test_the_ledger_decides_what_happened_to_an_approved_write(
    open_store: OpenStore, written: WriteStatus | None, expected: RunStatus
) -> None:
    h = build_harness()
    wire = lossy(h)
    paused = await _interrupted_at(h, open_store(), written)
    sent = len(wire.keys)
    second = successor(h, open_store)
    assert await second.recover() == 1
    run = second.get(paused.run_id, "acme")
    assert run.status is expected, run.message
    assert len(wire.keys) == sent  # recovery itself never sends anything


async def test_draining_finishes_running_work_and_refuses_new(open_store: OpenStore) -> None:
    h = build_harness()
    svc = service(h, open_store())
    inner = svc.orchestrator.classifier

    class Slow:
        async def aclassify(self, query: str) -> Any:
            await asyncio.sleep(0.2)
            return await inner.aclassify(query)

    svc.orchestrator.classifier = Slow()  # type: ignore[assignment]
    run = await svc.start_async(ALICE, "which API lists customers?", "sandbox")
    await svc.drain(5)
    assert svc.get(run.run_id, "acme").status is RunStatus.COMPLETED
    with pytest.raises(ShuttingDownError):
        await svc.start(ALICE, "which API lists customers?", "sandbox")
