"""Run lifecycle service shared by the platform facade and the internal agent API.

* Runs are tenant-scoped: another tenant's run is indistinguishable from a missing one.
* Approving requires the caller to repeat the exact ``action_hash`` that was displayed,
  so a human can never approve something other than what they saw (ADR-0006).
* A per-run lock and database lease serialise approve/reject/resume, also across replicas;
  a second approval gets a conflict.
* ``RunView`` is the public projection: no internal results, no tokens, text redacted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field

from ai.agent.checkpoints import CheckpointStore
from ai.agent.contracts import (
    ModelUsageTotals,
    PendingApproval,
    RunEvent,
    RunState,
    RunStatus,
    UIComponent,
)
from ai.agent.conversations import (
    Conversation,
    ConversationContext,
    ConversationStore,
    InMemoryConversationStore,
    build_context,
)
from ai.agent.orchestrator import Orchestrator
from ai.models.limiter import ModelBusyError
from ai.storage.limits import UsageLimits
from ai.storage.sql_store import SqlRuntimeStore
from skills.runtime.approval_service import ApprovalService
from skills.runtime.contracts import Principal
from skills.runtime.policy import (
    APPROVAL_GRANT,
    RUNS_READ_ALL,
    LocalPolicyEngine,
    PolicyDecisionPort,
)
from skills.runtime.redaction import redact, redact_text

_log = logging.getLogger("copilot.runs")
# How long a crashed process keeps its runs before another may take them over.
LEASE_S = 60.0
RECOVERY_INTERVAL_S = 30.0
DRAIN_S = 25.0
APPROVAL_MAX_AGE_S = 24 * 3600.0


class RunNotFoundError(LookupError):
    pass


class ConversationNotFoundError(RunNotFoundError):
    pass


class RunConflictError(RuntimeError):
    pass


class RunForbiddenError(PermissionError):
    pass


class ShuttingDownError(RuntimeError):
    pass


class TimelineEvent(BaseModel):
    kind: str
    detail: dict[str, Any] = Field(default_factory=dict)


class RunView(BaseModel):
    run_id: str
    status: RunStatus
    intent: str | None
    query: str
    environment: str
    message: str
    requested_by: str
    created_at: str
    elapsed_s: float
    evidence: list[str]
    missing_fields: list[str]
    tool_calls: int
    pending_approval: PendingApproval | None
    timeline: list[TimelineEvent]
    mode: str = "deterministic"
    ui: list[UIComponent] = Field(default_factory=list)
    model: ModelUsageTotals | None = None
    conversation_id: str | None = None

    @classmethod
    def of(cls, state: RunState) -> RunView:
        return cls(
            run_id=state.run_id,
            status=state.status,
            intent=state.intent.intent.value if state.intent else None,
            query=redact_text(state.query),
            environment=state.environment,
            message=redact_text(state.message),
            requested_by=state.principal.subject,
            created_at=datetime.fromtimestamp(_created(state), UTC).isoformat(),
            elapsed_s=state.elapsed_s,
            evidence=state.evidence,
            missing_fields=state.missing_fields,
            tool_calls=state.tool_calls,
            pending_approval=state.pending_approval,
            timeline=[TimelineEvent(kind=e.kind, detail=redact(e.detail)) for e in state.events],
            mode=state.mode,
            ui=[c.model_copy(update={"props": redact(c.props)}) for c in state.ui],
            model=state.model_usage,
            conversation_id=state.conversation_id,
        )


def _created(state: RunState) -> float:
    for event in state.events:
        if event.kind == "created":
            return float(event.detail.get("at", state.started_at))
    return state.started_at


class RunService:
    def __init__(
        self,
        orchestrator: Orchestrator,
        store: CheckpointStore,
        approvals: ApprovalService | None = None,
        conversations: ConversationStore | None = None,
        policy: PolicyDecisionPort | None = None,
        limits: UsageLimits | None = None,
        approval_max_age_s: float = APPROVAL_MAX_AGE_S,  # 0: a request never expires
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._approval_max_age_s = approval_max_age_s
        self._clock = clock
        self.limits = limits
        self.orchestrator = orchestrator
        self.store = store
        self.approvals = approvals
        self.policy: PolicyDecisionPort = policy or LocalPolicyEngine()
        # The SQL store doubles as the conversation store; otherwise keep them in memory.
        self.conversations: ConversationStore = conversations or (
            store if isinstance(store, SqlRuntimeStore) else InMemoryConversationStore()
        )
        # Weak: a lock disappears with the last request that uses it.
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._owner = f"{socket.gethostname()}:{os.getpid()}"
        self._tasks: set[asyncio.Task[None]] = set()
        self._draining = False

    @asynccontextmanager
    async def _exclusive(self, run_id: str) -> AsyncIterator[None]:
        """Only one request at a time may change a run: a lock here, a lease between replicas.

        State must be loaded inside this block, so a request that lost the race sees what the
        winner did.
        """
        lock = self._locks.setdefault(run_id, asyncio.Lock())
        async with lock, self._leased(run_id):
            yield

    @asynccontextmanager
    async def _leased(self, run_id: str) -> AsyncIterator[None]:
        store = self.store
        if not isinstance(store, SqlRuntimeStore):
            yield
            return
        owner = f"{self._owner}:{uuid.uuid4().hex[:8]}"
        if not store.acquire_run(run_id, owner, LEASE_S):
            if store.load(run_id) is None:
                raise RunNotFoundError(run_id)
            raise RunConflictError("run is being changed by another request")
        holder = asyncio.current_task()
        heartbeat = asyncio.create_task(self._renew(store, run_id, owner, holder))
        try:
            yield
        finally:
            heartbeat.cancel()
            store.release_run(run_id, owner)

    @staticmethod
    async def _renew(
        store: SqlRuntimeStore, run_id: str, owner: str, holder: asyncio.Task[Any] | None
    ) -> None:
        while True:
            await asyncio.sleep(LEASE_S / 3)
            try:
                if store.acquire_run(run_id, owner, LEASE_S):
                    continue
                _log.error("lost the lease of %s; stopping its execution here", run_id)
                if holder is not None:
                    holder.cancel()
                return
            except Exception:  # a database blip must not end the run; the lease outlives it
                _log.exception("could not renew the lease of %s", run_id)

    def create_conversation(self, principal: Principal) -> Conversation:
        return self.conversations.create_conversation(principal.tenant_id, principal.subject)

    def get_conversation(self, conversation_id: str, tenant_id: str) -> Conversation:
        """Another tenant's conversation is indistinguishable from a missing one."""
        conversation = self.conversations.get_conversation(conversation_id, tenant_id)
        if conversation is None:
            raise ConversationNotFoundError(conversation_id)
        return conversation

    def conversation_for(self, conversation_id: str, principal: Principal) -> Conversation:
        """The caller's own conversation; anyone else's reads as missing.

        Conversations are private to their creator, not just to the tenant: earlier turns
        are fed to the model, and text typed in them grounds argument values, so another
        user's turns must never reach (or ground) this caller's run.
        """
        conversation = self.get_conversation(conversation_id, principal.tenant_id)
        if conversation.created_by != principal.subject:
            raise ConversationNotFoundError(conversation_id)
        return conversation

    def conversation_runs(self, conversation: Conversation) -> list[RunState]:
        states = []
        for run_id in conversation.run_ids:
            state = self.store.load(run_id)
            if (
                state is not None
                and state.principal.tenant_id == conversation.tenant_id
                and state.principal.subject == conversation.created_by
            ):
                states.append(state)
        return states

    def _context_for(
        self, principal: Principal, conversation_id: str | None
    ) -> tuple[ConversationContext | None, RunState | None]:
        """Earlier-turn context, plus the run (if any) that is waiting for an answer."""
        if conversation_id is None:
            return None, None
        conversation = self.conversation_for(conversation_id, principal)
        previous = self.conversation_runs(conversation)
        if previous and self.orchestrator.awaiting_clarification(previous[-1]):
            return None, previous[-1]
        return build_context(previous), None

    async def start(
        self,
        principal: Principal,
        query: str,
        environment: str,
        conversation_id: str | None = None,
    ) -> RunState:
        context, waiting = self._context_for(principal, conversation_id)
        if waiting is not None:
            # A plain next message while a run waits for an answer is that answer.
            return await self.clarify(waiting.run_id, principal, query)
        state = self._create(principal, query, environment, conversation_id, context)
        try:
            async with self._leased(state.run_id):
                return await self._execute(state)
        except ModelBusyError:
            self.store.delete(state.run_id)  # not admitted: 429, and no run exists
            raise

    def _create(
        self,
        principal: Principal,
        query: str,
        environment: str,
        conversation_id: str | None,
        context: ConversationContext | None,
    ) -> RunState:
        """Persist a run before it starts, so a crash can never lose it."""
        if self._draining:
            raise ShuttingDownError("the service is restarting; try again in a moment")
        self.orchestrator.check_admission()
        if self.limits is not None:
            self.limits.admit_run(principal)
        state = self.orchestrator.new_state(
            query,
            principal=principal,
            environment=environment,
            conversation_id=conversation_id,
            context=context,
        )
        state.events.append(RunEvent(kind="created", detail={"at": state.started_at}))
        self.store.save(state)
        if conversation_id is not None:
            self.conversations.add_conversation_run(
                conversation_id, state.run_id, principal.tenant_id
            )
        return state

    async def _execute(self, state: RunState) -> RunState:
        return await self.orchestrator.run(
            state.query,
            principal=state.principal,
            environment=state.environment,
            conversation_id=state.conversation_id,
            context=ConversationContext(turns=state.history, user_texts=state.prior_user_texts)
            if state.conversation_id
            else None,
            state=state,
        )

    async def start_async(
        self,
        principal: Principal,
        query: str,
        environment: str,
        conversation_id: str | None = None,
    ) -> RunState:
        """Create the run, return it as RUNNING, and execute it in the background.

        Progress is readable through ``get`` / the event stream. Raises ``ModelBusyError``
        (before anything is created) when the model queue is full.
        """
        context, waiting = self._context_for(principal, conversation_id)
        if waiting is not None:
            return await self.clarify(waiting.run_id, principal, query)
        state = self._create(principal, query, environment, conversation_id, context)
        self._spawn(state)
        return state.model_copy(deep=True)

    def _spawn(self, state: RunState) -> None:
        task = asyncio.create_task(self._execute_in_background(state))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _execute_in_background(self, state: RunState) -> None:
        try:
            async with self._leased(state.run_id):
                await self._run_to_end(state)
        except RunConflictError:
            _log.info("%s is executed by another process", state.run_id)

    async def _run_to_end(self, state: RunState) -> None:
        try:
            await self._execute(state)
        except Exception as exc:  # the caller already has a run id: end it visibly
            busy = isinstance(exc, ModelBusyError)
            if not busy:
                _log.exception("run %s stopped unexpectedly", state.run_id)
            state.status = RunStatus.FAILED
            state.message = (
                f"The model is busy; try again in about {exc.retry_after_s}s."
                if isinstance(exc, ModelBusyError)
                else "The run stopped unexpectedly."
            )
            state.events.append(
                RunEvent(kind="run_error", detail={"type": type(exc).__name__, "model_busy": busy})
            )
            state.settled = True
            self.store.save(state)

    # ── lifecycle of the process ─────────────────────────────────────────────
    async def recover(self) -> int:
        """Take over runs whose process died; returns how many were settled or restarted."""
        store = self.store
        if not isinstance(store, SqlRuntimeStore) or self._draining:
            return 0
        recovered = 0
        for run_id in store.abandoned_runs(LEASE_S):
            try:
                async with self._leased(run_id):
                    state = store.load(run_id)
                    if state is None or state.status is not RunStatus.RUNNING:
                        continue
                    if self._write_in_flight(store, state):
                        continue  # its ledger lease has to expire first
                    _log.warning("recovering abandoned run %s", run_id)
                    if await self.orchestrator.recover(state):
                        await self._run_to_end(state)
                    recovered += 1
            except RunConflictError:
                continue  # another replica is on it
            except Exception:  # one broken run must not stop the others
                _log.exception("could not recover run %s", run_id)
        return recovered

    async def expire_approvals(self) -> int:
        """Close requests nobody decided on in time."""
        store = self.store
        if not isinstance(store, SqlRuntimeStore) or not self._approval_max_age_s:
            return 0
        closed = 0
        for run_id in store.undecided_runs(self._clock() - self._approval_max_age_s):
            try:
                async with self._exclusive(run_id):
                    state = store.load(run_id)
                    if state is not None and self._expired(state):
                        self._expire(state)
                        closed += 1
            except (RunConflictError, RunNotFoundError):
                continue  # somebody is deciding on it right now
        return closed

    def _expired(self, state: RunState) -> bool:
        """Only requests that were never sent: an unknown outcome needs a person, however old."""
        if (
            state.status is not RunStatus.AWAITING_APPROVAL
            or state.pending_approval is None
            or state.paused_at is None
            or not 0 < self._approval_max_age_s < self._clock() - state.paused_at
        ):
            return False
        key = state.idempotency_keys[state.pending_approval.step_id]
        return (
            not isinstance(self.store, SqlRuntimeStore)
            or self.store.write_state(state.principal.tenant_id, key) is None
        )

    def _expire(self, state: RunState) -> None:
        hours = f"{self._approval_max_age_s / 3600:g}"
        state.status = RunStatus.REJECTED
        state.message = (
            f"Nobody approved this within {hours} hours, so it was closed. Nothing was executed. "
            "Ask again if it is still needed."
        )
        state.pending_approval = None
        state.events.append(RunEvent(kind="approval_expired", detail={"after_hours": hours}))
        state.settled = True
        self.store.save(state)

    def _require_fresh(self, state: RunState) -> None:
        """What an old request was based on (a balance, a status) may no longer be true."""
        if self._expired(state):
            self._expire(state)
            raise RunConflictError("this request is too old to approve; it was closed, ask again")

    @staticmethod
    def _write_in_flight(store: SqlRuntimeStore, state: RunState) -> bool:
        if state.pending_approval is None:
            return False
        key = state.idempotency_keys[state.pending_approval.step_id]
        written = store.write_state(state.principal.tenant_id, key)
        return written is not None and written[1]

    async def drain(self, timeout_s: float) -> None:
        """Stop taking new runs and let running ones finish. What is left when the time is up
        is picked up by another process (or the next start) through ``recover``."""
        self._draining = True
        if self._tasks:
            _log.info("waiting for %d running runs", len(self._tasks))
            await asyncio.wait(self._tasks, timeout=timeout_s)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @asynccontextmanager
    async def lifespan(self, _app: object = None) -> AsyncIterator[None]:
        """Recovery loop while serving, drain on shutdown (Starlette ``lifespan``)."""

        async def loop() -> None:
            while True:
                try:
                    await self.recover()
                    await self.expire_approvals()
                except Exception:
                    _log.exception("run recovery failed")
                await asyncio.sleep(RECOVERY_INTERVAL_S)

        recovery = asyncio.create_task(loop())
        try:
            yield
        finally:
            recovery.cancel()
            await self.drain(DRAIN_S)

    async def clarify(self, run_id: str, principal: Principal, message: str) -> RunState:
        async with self._exclusive(run_id):
            state = await self.get_for(run_id, principal)
            if state.principal.subject != principal.subject:
                # The answer grounds argument values and the run keeps the requester's
                # permissions, so only the requester may give it (no confused deputy).
                raise RunForbiddenError("only the user who started this run can answer it")
            if not self.orchestrator.awaiting_clarification(state):
                raise RunConflictError("run is not waiting for a clarification")
            if self.limits is not None:
                self.limits.check_tokens(principal)
            resumed = await self.orchestrator.clarify(run_id, message)
            self.store.save(resumed)
            return resumed

    async def _allowed(self, principal: Principal, permission: str, environment: str) -> bool:
        decision = await self.policy.decide(principal, frozenset({permission}), environment)
        return decision.allowed

    async def get_for(self, run_id: str, principal: Principal) -> RunState:
        """The caller's own run, or any of the tenant's for those who may review them. A
        colleague's run reads as missing: it can hold API data the caller may not fetch."""
        state = self.get(run_id, principal.tenant_id)
        if state.principal.subject != principal.subject and not await self._allowed(
            principal, RUNS_READ_ALL, state.environment
        ):
            raise RunNotFoundError(run_id)
        return state

    async def _decidable(
        self, run_id: str, approver: Principal
    ) -> tuple[RunState, PendingApproval]:
        """A run this person may approve or reject right now."""
        state = await self.get_for(run_id, approver)
        pending = state.pending_approval
        if not state.status.needs_decision or pending is None:
            raise RunConflictError("run is not awaiting approval")
        if not await self._allowed(approver, APPROVAL_GRANT, state.environment):
            raise RunForbiddenError("approver lacks approval:grant")
        return state, pending

    def _require_other_person(self, state: RunState, skill_id: str, approver: Principal) -> None:
        if (
            approver.subject == state.principal.subject
            and self.orchestrator.runtime.needs_other_approver(skill_id)
        ):
            raise RunForbiddenError("someone other than the requester has to approve this action")

    def get(self, run_id: str, tenant_id: str) -> RunState:
        try:
            state = self.store.load(run_id)
        except ValueError as exc:
            raise RunNotFoundError(run_id) from exc
        if state is None or state.principal.tenant_id != tenant_id:
            raise RunNotFoundError(run_id)
        return state

    async def list_for(
        self, principal: Principal, *, status: RunStatus | None = None, limit: int = 20
    ) -> list[RunState]:
        everyone = await self._allowed(principal, RUNS_READ_ALL, "*")
        return self.store.list_runs(
            principal.tenant_id,
            status=status.value if status else None,
            requested_by=None if everyone else principal.subject,
            limit=limit,
        )

    async def approve(self, run_id: str, approver: Principal, action_hash: str) -> RunState:
        if self.approvals is None:
            raise RunForbiddenError("approvals are not handled by this service")
        async with self._exclusive(run_id):
            state, pending = await self._decidable(run_id, approver)
            self._require_fresh(state)
            self._require_other_person(state, pending.skill_id, approver)
            if pending.action_hash != action_hash:
                raise RunConflictError("action hash does not match the pending action")
            try:
                token = await self.approvals.approve(
                    approver=approver,
                    action_hash=action_hash,
                    tenant_id=approver.tenant_id,
                    environment=pending.environment,
                )
            except Exception as exc:  # SkillError (FORBIDDEN, INVALID_INPUT)
                raise RunForbiddenError(str(exc)) from exc
            return await self.orchestrator.resume(
                run_id, approval_token=token, approver=approver.subject
            )

    async def resume_with_token(
        self, run_id: str, approver: Principal, approval_token: str
    ) -> RunState:
        """Continue after an approval minted elsewhere (the platform owns approvals).

        The platform vetted the approver; the policy is checked here again, because this is
        where it is enforced.
        """
        async with self._exclusive(run_id):
            state, pending = await self._decidable(run_id, approver)
            self._require_fresh(state)
            self._require_other_person(state, pending.skill_id, approver)
            return await self.orchestrator.resume(
                run_id, approval_token=approval_token, approver=approver.subject
            )

    async def reject(self, run_id: str, approver: Principal, reason: str | None) -> RunState:
        async with self._exclusive(run_id):
            state, pending = await self._decidable(run_id, approver)
            if state.status is RunStatus.OUTCOME_UNKNOWN:
                await self.orchestrator.runtime.close_unknown_write(
                    state.principal.tenant_id, state.idempotency_keys[pending.step_id]
                )
                state.status = RunStatus.FAILED
                state.message = (
                    "Closed by an approver without resending. The earlier request may have been "
                    "executed: the API is the only record of whether it was."
                )
            else:
                state.status = RunStatus.REJECTED
                state.message = (
                    "The pending action was rejected by an approver; nothing was executed."
                )
            state.pending_approval = None
            state.events.append(
                RunEvent(
                    kind="rejected", detail={"approver": approver.subject, "reason": reason or ""}
                )
            )
            self.store.save(state)
            return state
