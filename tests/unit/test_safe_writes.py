"""A write whose response is lost must never lead to a second effect."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from ai.agent.contracts import RunState, RunStatus
from ai.agent.orchestrator import Orchestrator
from ai.api.runs import RunConflictError, RunService
from ai.storage.sql_store import SqlRuntimeStore
from skills.runtime.approval_service import ApprovalService
from skills.runtime.contracts import Principal
from skills.runtime.errors import SkillErrorCode
from skills.runtime.idempotency import Claim, WriteStatus
from skills.runtime.policy import LocalPolicyEngine
from skills.runtime.runtime import SkillRuntime
from tests.conftest import OpenStore
from tests.support import Harness, build_harness

ALICE = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
PRIYA = Principal(subject="priya", tenant_id="acme", roles=frozenset({"approver"}))
WRITE = "Create a payment of ₹750 for customer cust_acm0002"


class LossyTransport(httpx.AsyncBaseTransport):
    """The upstream executes the request, then the first ``lose`` POST responses vanish."""

    def __init__(self, inner: httpx.AsyncBaseTransport, *, lose: int = 0, delay: float = 0) -> None:
        self.inner, self.lose, self.delay = inner, lose, delay
        self.error: type[httpx.TransportError] = httpx.ReadTimeout
        self.executes = True
        self.keys: list[str | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        api_write = request.method == "POST" and not request.url.path.startswith("/oauth")
        if api_write and self.lose and not self.executes:
            self.lose -= 1
            raise self.error("refused")
        response = await self.inner.handle_async_request(request)
        if api_write:
            self.keys.append(request.headers.get("idempotency-key"))
            await asyncio.sleep(self.delay)
            if self.lose:
                self.lose -= 1
                raise self.error("response lost")
        return response


def lossy(h: Harness, **kw: float) -> LossyTransport:
    http = h.services.gateway._http
    assert http._transport is not None
    transport = LossyTransport(http._transport, **kw)  # type: ignore[arg-type]
    http._transport = transport
    return transport


def service(h: Harness, store: SqlRuntimeStore) -> RunService:
    """An agent process of its own over the shared database."""
    base = h.services.runtime
    runtime = SkillRuntime(
        registry=base.registry,
        policy=base._policy,
        environments=base._environments,
        approval_signer=base._signer,
        approval_store=store,
        idempotency_store=store,
        audit_sink=base._audit,
    )
    approvals = ApprovalService(h.services.approval_signer, LocalPolicyEngine())
    return RunService(Orchestrator(runtime, checkpoints=store), store, approvals)


def payments(h: Harness) -> int:
    return len(h.app.state.sandbox.tenant("acme").payments)


async def approve(svc: RunService, state: RunState) -> RunState:
    assert state.pending_approval is not None
    return await svc.approve(state.run_id, PRIYA, state.pending_approval.action_hash)


async def test_lost_response_then_retry_creates_exactly_one_payment(open_store: OpenStore) -> None:
    h = build_harness()
    before, wire, svc = payments(h), lossy(h, lose=3), service(h, open_store())
    run = await approve(svc, await svc.start(ALICE, WRITE, "sandbox"))
    assert run.status is RunStatus.OUTCOME_UNKNOWN and run.pending_approval
    assert "do not start it again" in run.message

    # The user asks again: refused while the first outcome is open.
    again = await svc.start(ALICE, WRITE, "sandbox")
    assert again.status is RunStatus.REJECTED and run.run_id in again.message

    done = await approve(svc, run)  # identical request, same key
    assert done.status is RunStatus.COMPLETED, done.message
    assert payments(h) - before == 1 and len(set(wire.keys)) == 1

    # Once resolved, an intentional second payment is possible.
    assert (await svc.start(ALICE, WRITE, "sandbox")).status is RunStatus.AWAITING_APPROVAL


async def test_closing_an_unknown_outcome_sends_nothing(open_store: OpenStore) -> None:
    h = build_harness()
    wire, svc = lossy(h, lose=3), service(h, open_store())
    run = await approve(svc, await svc.start(ALICE, WRITE, "sandbox"))
    sent = len(wire.keys)
    closed = await svc.reject(run.run_id, PRIYA, "checked upstream")
    assert closed.status is RunStatus.FAILED and "may have been executed" in closed.message
    assert len(wire.keys) == sent
    assert (await svc.start(ALICE, WRITE, "sandbox")).status is RunStatus.AWAITING_APPROVAL


async def test_a_request_that_was_never_sent_is_an_ordinary_failure(open_store: OpenStore) -> None:
    h = build_harness()
    wire, svc = lossy(h, lose=3), service(h, open_store())
    wire.error, wire.executes = httpx.ConnectError, False
    run = await approve(svc, await svc.start(ALICE, WRITE, "sandbox"))
    assert run.status is RunStatus.FAILED and wire.keys == []


async def test_two_replicas_send_an_approved_write_once(open_store: OpenStore) -> None:
    h = build_harness()
    wire = lossy(h, delay=0.1)
    a, b = service(h, open_store()), service(h, open_store())
    state = await a.start(ALICE, WRITE, "sandbox")
    results = await asyncio.gather(approve(a, state), approve(b, state), return_exceptions=True)
    assert len(wire.keys) == 1
    # The loser gets a conflict and does not overwrite the winner's result.
    assert sum(isinstance(r, RunConflictError) for r in results) == 1
    assert a.get(state.run_id, "acme").status is RunStatus.COMPLETED


@pytest.mark.parametrize("declared", [True, False])
async def test_automatic_retry_only_when_the_api_deduplicates(declared: bool) -> None:
    h = build_harness()
    wire = lossy(h, lose=3)
    op, tenant = h.services.catalog._ops["createPayment"]
    h.services.catalog._ops["createPayment"] = (
        op if declared else op.model_copy(update={"parameters": []}),
        tenant,
    )
    args = {
        "operation_id": "createPayment",
        "body": {"amount": 10000, "currency": "INR", "customer_id": "cust_acm0001"},
    }
    rt = h.services.runtime
    pending = await rt.invoke("api.call.write", args, h.ctx(idempotency_key="k"))
    token = h.services.approval_signer.issue(
        action=pending.action_hash or "", approver="priya", tenant_id="acme"
    )
    result = await rt.invoke(
        "api.call.write", args, h.ctx(idempotency_key="k", approval_token=token)
    )
    assert result.error and result.error.code is SkillErrorCode.OUTCOME_UNKNOWN
    assert len(wire.keys) == (3 if declared else 1)
    assert h.audit.events[-1].outcome == "unknown"


async def test_write_claims_are_exclusive_until_the_lease_expires(open_store: OpenStore) -> None:
    now = [100.0]
    a = open_store(clock=lambda: now[0])
    b = open_store(clock=lambda: now[0])
    assert await a.begin("t", "k", "h", "run_1", 10) is Claim.NEW
    assert await b.begin("t", "k", "h", "run_1", 10) is Claim.REFUSED
    now[0] = 111  # the first process died mid-write
    assert await b.begin("t", "k", "h", "run_1", 10) is Claim.RESEND
    await b.finish("t", "k", WriteStatus.DONE)
    assert await a.begin("t", "k", "h", "run_1", 10) is Claim.REFUSED
    assert await a.find_unresolved("t", "h", exclude_key="other") is None


def test_migrations_upgrade_an_unversioned_database(tmp_path: Path) -> None:
    import sqlite3

    from ai.storage.sql_store import SQL_DIR, migration_files

    conn = sqlite3.connect(tmp_path / "s.db")
    conn.executescript((SQL_DIR / "V001__runtime.sqlite.sql").read_text())
    conn.close()
    store = SqlRuntimeStore.sqlite(tmp_path / "s.db")
    applied = [r[0] for r in store._query("SELECT version FROM runtime_schema_version", ())]
    assert applied == [version for version, _ in migration_files("sqlite")]
