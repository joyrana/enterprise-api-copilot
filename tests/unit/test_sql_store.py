"""Durable SQL runtime store (SQLite): runs, single-use approvals, idempotency."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from ai.agent.contracts import RunEvent, RunState, RunStatus
from ai.storage.sql_store import SqlAuditSink, SqlRuntimeStore
from skills.runtime.approval_service import ApprovalService
from skills.runtime.audit import AuditEvent
from skills.runtime.contracts import Principal, SkillResult
from skills.runtime.errors import SkillErrorCode
from skills.runtime.idempotency import IdempotencyRecord
from skills.runtime.policy import LocalPolicyEngine
from tests.conftest import OpenStore
from tests.support import build_harness

ACME = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
GLOBEX = Principal(subject="gina", tenant_id="globex", roles=frozenset({"developer"}))


def _run(i: int, principal: Principal, status: RunStatus = RunStatus.COMPLETED) -> RunState:
    state = RunState(
        run_id=f"run_{i:016x}",
        query=f"q{i}",
        principal=principal,
        environment="sandbox",
        status=status,
    )
    state.events.append(RunEvent(kind="created", detail={"at": 1000.0 + i}))
    return state


def test_runs_round_trip_ordering_filters_and_isolation(open_store: OpenStore) -> None:
    store = open_store()
    for i in range(5):
        store.save(_run(i, ACME, RunStatus.AWAITING_APPROVAL if i % 2 else RunStatus.COMPLETED))
    store.save(_run(9, GLOBEX))
    assert [r.run_id for r in store.list_runs("acme", limit=3)] == [
        f"run_{i:016x}" for i in (4, 3, 2)
    ]
    assert [r.query for r in store.list_runs("acme", status="AWAITING_APPROVAL")] == ["q3", "q1"]
    assert [r.query for r in store.list_runs("globex")] == ["q9"]
    updated = _run(1, ACME, RunStatus.COMPLETED)
    store.save(updated)  # upsert keeps one row
    assert len(store.list_runs("acme")) == 5
    assert store.load("run_0000000000000001").status is RunStatus.COMPLETED  # type: ignore[union-attr]
    assert store.load("run_ffffffffffffffff") is None


def test_state_survives_reopen(open_store: OpenStore) -> None:
    odd = _run(8, ACME)
    odd.query = "nul \x00 and % and ? and 'quote'"
    open_store().save(odd)
    assert open_store().load(odd.run_id).query == odd.query  # type: ignore[union-attr]
    open_store().save(_run(7, ACME))
    assert open_store().load("run_0000000000000007") is not None


async def test_approval_single_use_across_connections_and_threads(open_store: OpenStore) -> None:
    a = open_store()
    b = open_store()  # second "process"
    assert await a.consume("appr-1", 9e12) is True
    assert await b.consume("appr-1", 9e12) is False

    results: list[bool] = []

    def worker(store: SqlRuntimeStore) -> None:
        results.append(asyncio.run(store.consume("appr-race", 9e12)))

    threads = [threading.Thread(target=worker, args=(s,)) for s in (a, b) * 8]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and len(results) == 16


async def test_expired_approvals_are_purged(open_store: OpenStore) -> None:
    now = [1000.0]
    store = open_store(clock=lambda: now[0])
    assert await store.consume("old", 1001.0)
    now[0] = 2000.0
    await store.consume("other", 3000.0)  # triggers purge
    rows = store._query("SELECT approval_id FROM runtime_used_approvals", ())
    assert [r[0] for r in rows] == ["other"]


async def test_idempotency_round_trip_first_write_wins(open_store: OpenStore) -> None:
    store = open_store()
    result = SkillResult(
        skill_id="s", skill_version="1", ok=True, output={"id": 1}, correlation_id="c"
    )
    await store.put("acme", "k", IdempotencyRecord("a" * 64, result))
    await store.put("acme", "k", IdempotencyRecord("b" * 64, result))
    got = await store.get("acme", "k")
    assert got is not None and got.action_hash == "a" * 64 and got.result.output == {"id": 1}
    assert await store.get("globex", "k") is None


async def test_runtime_replay_and_approval_reuse_survive_restart(open_store: OpenStore) -> None:
    """A write executed before a restart is replayed (not re-executed) after it, and its
    approval cannot be reused — the guarantees no longer depend on process memory."""
    h = build_harness()
    rt = h.services.runtime
    store = open_store()
    rt._approvals, rt._idempotency = store, store
    args = {
        "operation_id": "createPayment",
        "body": {"amount": 10000, "currency": "INR", "customer_id": "cust_acm0001"},
    }
    pending = await rt.invoke("api.call.write", args, h.ctx(idempotency_key="k-restart"))
    approver = Principal(subject="priya", tenant_id="acme", roles=frozenset({"approver"}))
    token = await ApprovalService(h.services.approval_signer, LocalPolicyEngine()).approve(
        approver=approver,
        action_hash=pending.action_hash or "",
        tenant_id="acme",
        environment="sandbox",
    )
    assert (
        await rt.invoke(
            "api.call.write", args, h.ctx(idempotency_key="k-restart", approval_token=token)
        )
    ).ok
    payments = h.app.state.sandbox.tenant("acme").payments
    count = len(payments)

    restarted = open_store()  # fresh store == process restart
    rt._approvals, rt._idempotency = restarted, restarted
    replay = await rt.invoke(
        "api.call.write", args, h.ctx(idempotency_key="k-restart", approval_token=token)
    )
    assert replay.ok and replay.replayed and len(payments) == count
    reuse = await rt.invoke(
        "api.call.write", args, h.ctx(idempotency_key="k-other", approval_token=token)
    )
    assert (
        reuse.error
        and reuse.error.code is SkillErrorCode.APPROVAL_INVALID
        and len(payments) == count
    )


def test_a_run_lease_is_exclusive_until_it_expires(open_store: OpenStore) -> None:
    now = [100.0]
    a, b = open_store(clock=lambda: now[0]), open_store(clock=lambda: now[0])
    a.save(_run(1, ACME))
    run_id = _run(1, ACME).run_id
    assert a.acquire_run(run_id, "a", 10) and a.acquire_run(run_id, "a", 10)  # renewal
    assert not b.acquire_run(run_id, "b", 10)
    b.release_run(run_id, "b")  # not the owner: no effect
    assert not b.acquire_run(run_id, "b", 10)
    now[0] = 111
    assert b.acquire_run(run_id, "b", 10)
    b.release_run(run_id, "b")
    assert a.acquire_run(run_id, "a", 10)


def test_purge_removes_only_old_finished_work(open_store: OpenStore) -> None:
    now = [1000.0]
    store = open_store(clock=lambda: now[0])
    conversation = store.create_conversation("acme", "alice")
    store.save(_run(1, ACME))
    store.add_conversation_run(conversation.conversation_id, _run(1, ACME).run_id, "acme")
    store.save(_run(2, ACME, RunStatus.OUTCOME_UNKNOWN))
    store.save(_run(3, ACME, RunStatus.AWAITING_APPROVAL))
    now[0] = 5000
    store.save(_run(4, ACME))
    assert store.purge(1000, dry_run=True)["runtime_runs"] == 1
    assert store.load(_run(1, ACME).run_id) is not None
    counts = store.purge(1000)
    assert counts["runtime_runs"] == 1 and counts["runtime_conversations"] == 1
    assert [r.run_id[-1] for r in store.list_runs("acme")] == ["4", "3", "2"]


def test_conversations_are_tenant_scoped(open_store: OpenStore) -> None:
    store = open_store()
    cid = store.create_conversation("acme", "alice").conversation_id
    store.add_conversation_run(cid, "run_00000000000000b2", "acme")
    store.add_conversation_run(cid, "run_00000000000000c3", "globex")  # wrong tenant: no-op
    found = store.get_conversation(cid, "acme")
    assert found is not None and found.run_ids == ["run_00000000000000b2"]
    assert store.get_conversation(cid, "globex") is None


def _event(i: int, tenant: str) -> AuditEvent:
    return AuditEvent.build(
        arguments={"token": "secret-value"},
        timestamp=datetime.fromtimestamp(1000 + i, UTC),
        skill_id=f"s{i}",
        skill_version="1",
        side_effect="WRITE",
        tenant_id=tenant,
        subject="alice",
        environment="sandbox",
        correlation_id=f"c{i}",
        run_id=f"r{i}",
        outcome="succeeded",
    )


async def test_audit_is_stored_tenant_scoped_and_paged(open_store: OpenStore) -> None:
    store = open_store()
    for i, tenant in enumerate(["acme", "acme", "globex"]):
        await SqlAuditSink(store).emit(_event(i, tenant))
    assert [e.skill_id for e in store.list_audit("acme")] == ["s1", "s0"]
    assert [e.skill_id for e in store.list_audit("acme", before=1001)] == ["s0"]
    assert [e.skill_id for e in store.list_audit("acme", run_id="r0")] == ["s0"]
    assert store.list_audit("acme")[0].arguments == {"token": "[REDACTED]"}


async def test_a_failing_audit_store_does_not_fail_the_action(open_store: OpenStore) -> None:
    store = open_store()
    store.close()
    await SqlAuditSink(store).emit(_event(1, "acme"))


async def test_runs_are_listed_per_requester(open_store: OpenStore) -> None:
    store = open_store()
    bob = Principal(subject="bob", tenant_id="acme", roles=frozenset())
    store.save(_run(1, ACME))
    store.save(_run(2, bob, RunStatus.FAILED))
    assert [r.query for r in store.list_runs("acme", requested_by="bob")] == ["q2"]
    assert store.list_runs("acme", requested_by="bob", status="COMPLETED") == []


def test_api_descriptions_keep_revisions_and_one_active(open_store: OpenStore) -> None:
    stores = [open_store(), open_store()]
    before = stores[0].spec_changes()

    def publish(i: int) -> int:
        return stores[i % 2].publish_spec(
            "acme",
            "billing",
            title="Billing",
            api_version="1",
            operations=1,
            content_hash=f"{i:064d}",
            document=f"document {i}",
            created_by="root",
        )

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(publish, range(8))) == list(range(1, 9))
    store = stores[0]
    assert store.spec_changes() > before
    assert [r.revision for r in store.active_specs() if r.tenant_id == "acme"] == [8]
    assert store.activate_spec("acme", "billing", 3)
    assert not store.activate_spec("acme", "billing", 99)
    assert [r.revision for r in store.spec_revisions("acme", "billing") if r.active] == [3]
    assert store.spec_document("globex", "billing", 3) is None
    assert store.activate_spec("acme", "billing", None)
    assert not store.activate_spec("acme", "billing", None)
    assert store.active_specs() == []
