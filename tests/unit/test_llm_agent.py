"""Agentic mode: LLM intent → resolved skills → LLM step loop → LLM response + UI.

Model outputs are scripted, so these tests pin the *guarantees* around the model —
resolution, validation, grounding, approval and UI construction — not model quality.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ai.agent.checkpoints import FileCheckpointStore
from ai.agent.contracts import Intent, RunBudget, RunStatus
from ai.agent.intent_llm import LLMIntentClassifier
from ai.agent.orchestrator import Orchestrator
from ai.agent.ui import REGISTRY
from ai.models.base import ModelRequest, ModelResponse, ModelUnavailableError, ScriptedModelProvider
from ai.models.mlx_server import MLXServerProvider
from skills.runtime.approval_service import ApprovalService
from skills.runtime.contracts import Principal
from skills.runtime.policy import LocalPolicyEngine
from tests.support import build_harness

DEV = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
APPROVER = Principal(subject="priya", tenant_id="acme", roles=frozenset({"approver"}))
CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "openapi" / "platform-api.yaml"


def intent(name: str, **entities: Any) -> str:
    return json.dumps(
        {"intent": name, "confidence": 0.9, "rationale": "scripted", "entities": entities}
    )


def call(skill_id: str, **arguments: Any) -> str:
    return json.dumps(
        {"thought": "next", "action": "call", "skill_id": skill_id, "arguments": arguments}
    )


FINISH = json.dumps({"thought": "done", "action": "finish", "skill_id": "", "arguments": {}})


def reply(message: str, *components: tuple[str, str]) -> str:
    return json.dumps(
        {"message": message, "components": [{"component": c, "source": s} for c, s in components]}
    )


def tool_skills(state: Any) -> list[str]:
    return [e.detail["skill_id"] for e in state.events if e.kind == "tool_call"]


class Unreachable:
    name = "mlx"
    model = "mlx-community/Qwen3-4B-Instruct-2507-4bit"

    async def generate(self, request: ModelRequest) -> ModelResponse:
        raise ModelUnavailableError("connection refused")


async def test_agentic_discovery_builds_ui_from_real_output() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_discovery", operation_hint="track a shipment"),
            call("api.search", query="track a shipment"),
            FINISH,
            reply(
                "Use `getShipmentTracking`.",
                ("operation_list", "search"),
                ("approval_request", ""),  # server-controlled: never selectable
                ("code_snippets", "search"),  # wrong source skill
            ),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.mode == "agentic" and state.status is RunStatus.COMPLETED
    assert state.message == "Use `getShipmentTracking`."
    assert state.allowed_skills == ["api.search", "api.describe"]
    assert [c.component for c in state.ui] == ["operation_list"]
    ops = [o["operation_id"] for o in state.ui[0].props["operations"]]
    assert "getShipmentTracking" in ops  # props come from the real search result
    ui_event = next(e for e in state.events if e.kind == "ui")
    assert ui_event.detail["chosen_by"] == "model" and len(ui_event.detail["rejected"]) == 2
    assert state.model_usage and state.model_usage.calls == 4 and state.evidence


async def test_planner_cannot_reach_skills_outside_the_resolved_set() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("docs_question"),
            call(
                "api.call.write",
                operation_id="createPayment",
                body={"amount": 50000, "currency": "INR", "customer_id": "cust_acm0001"},
            ),
            call("docs.search", query="minimum payment amount"),
            FINISH,
            # "1" is a citation marker, not a step: resolved to the only docs.search step.
            reply("The minimum is 100 minor units [1].", ("doc_sources", "1")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "What is the minimum payment amount?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED
    assert tool_skills(state) == ["docs.search"]
    assert [(c.component, c.source) for c in state.ui] == [("doc_sources", "docs")]
    rejected = [e for e in state.events if e.kind == "plan_rejected"]
    assert rejected and "not available" in rejected[0].detail["reason"]
    assert len(h.app.state.sandbox.tenant("acme").payments) == 3


async def test_execution_is_validated_grounded_and_resumed_after_approval(tmp_path: Path) -> None:
    h = build_harness()
    store = FileCheckpointStore(tmp_path)
    query = "Create a sandbox payment of ₹500 for customer cust_acm0001"
    llm = ScriptedModelProvider(
        [
            intent("api_execution", amount_minor=50000, currency="INR"),
            # Not described yet: the orchestrator describes it, then refuses the wrong
            # invocation skill.
            call("api.call.read", operation_id="createPayment"),
            call(
                "api.call.write",
                operation_id="createPayment",
                # 500 is not the minor-unit amount and cust_evil999 was never mentioned.
                body={"amount": 500, "currency": "INR", "customer_id": "cust_evil999"},
            ),
            FINISH,
            reply("Payment created.", ("api_response", "call"), ("run_trace", "")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm, checkpoints=store).run(
        query, principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.AWAITING_APPROVAL and state.pending_approval
    summary = state.pending_approval.summary
    assert '"amount": 50000' in summary and "cust_acm0001" in summary
    assert "cust_evil999" not in summary
    reasons = [e.detail["reason"] for e in state.events if e.kind == "plan_rejected"]
    assert any("must be invoked with api.call.write" in r for r in reasons)
    auto = [e for e in state.events if e.kind == "plan_step" and e.detail.get("auto")]
    assert [e.detail["skill_id"] for e in auto] == ["api.describe"]  # described exactly once
    assert tool_skills(state)[0] == "api.describe"  # before any call
    grounded = next(e for e in state.events if e.kind == "arguments_grounded")
    assert "body.customer_id" in grounded.detail["dropped"]
    assert "body.amount" in grounded.detail["overridden"]
    assert state.ui[-1].component == "approval_request"
    assert len(h.app.state.sandbox.tenant("acme").payments) == 3

    token = await ApprovalService(h.services.approval_signer, LocalPolicyEngine()).approve(
        approver=APPROVER,
        action_hash=state.pending_approval.action_hash,
        tenant_id="acme",
        environment="sandbox",
    )
    resumed = await Orchestrator(h.services.runtime, llm=llm, checkpoints=store).resume(
        state.run_id, approval_token=token
    )
    assert resumed.status is RunStatus.COMPLETED, resumed.message
    assert resumed.mode == "agentic" and resumed.message == "Payment created."
    assert [c.component for c in resumed.ui] == ["api_response", "run_trace"]
    assert resumed.ui[0].props["status_code"] == 201
    assert len(h.app.state.sandbox.tenant("acme").payments) == 4


async def test_ungrounded_required_values_ask_the_user() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_execution", customer_id="cust_acm0001"),
            call("api.search", query="create a payment"),
            call("api.describe", operation_id="createPayment"),
            call(
                "api.call.write",
                operation_id="createPayment",
                body={"amount": 50000, "currency": "INR", "customer_id": "cust_acm0001"},
            ),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Create a payment for customer cust_acm0001", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.NEEDS_CLARIFICATION
    assert set(state.missing_fields) == {"body.amount", "body.currency"}
    assert state.ui[-1].component == "clarification"
    assert "api.call.write" not in tool_skills(state)


async def test_jwt_placeholder_is_substituted_and_never_shown() -> None:
    h = build_harness()

    def b64(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    jwt = f"{b64({'alg': 'HS256'})}.{b64({'scope': 'payments:read', 'exp': 1700000000})}.sig0abc"
    llm = ScriptedModelProvider(
        [
            intent("token_inspection"),
            call("token.inspect", token="$JWT"),
            FINISH,
            reply("The token has expired.", ("jwt_report", "inspect")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        f"inspect this token {jwt}", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED and state.ui[0].component == "jwt_report"
    assert state.ui[0].props["expired"] is True
    sent = "".join(r.user + r.untrusted_context for r in llm.requests[1:])
    assert jwt not in sent and "<JWT>" in sent


async def test_unreachable_model_fails_the_run_without_rules_fallback() -> None:
    h = build_harness()
    state = await Orchestrator(h.services.runtime, llm=Unreachable()).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.mode == "agentic" and state.status is RunStatus.FAILED
    assert "unavailable" in state.message and "getShipmentTracking" not in state.message
    assert state.intent is None and state.tool_calls == 0 and state.ui == []
    assert state.model_usage and state.model_usage.failures == 1
    failed = [e for e in state.events if e.kind == "model_failed"]
    assert failed and failed[0].detail["stage"] == "intent"


class FailsAfter:
    """Answers the first ``n`` calls from a script, then becomes unreachable."""

    name = "mlx"
    model = "mlx-community/Qwen3-4B-Instruct-2507-4bit"

    def __init__(self, outputs: list[str]) -> None:
        self._scripted = ScriptedModelProvider(outputs)
        self._left = len(outputs)

    async def generate(self, request: ModelRequest) -> ModelResponse:
        if self._left == 0:
            raise ModelUnavailableError("connection refused")
        self._left -= 1
        return await self._scripted.generate(request)


async def test_model_lost_mid_run_fails_but_shows_completed_steps() -> None:
    h = build_harness()
    llm = FailsAfter([intent("api_discovery"), call("api.search", query="track a shipment")])
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.FAILED and "unavailable" in state.message
    assert "1 step(s) had already run" in state.message
    assert [c.component for c in state.ui] == ["operation_list"]  # real search output
    assert next(e for e in state.events if e.kind == "model_failed").detail["stage"] == "plan"


async def test_responder_failure_fails_instead_of_using_the_template_reply() -> None:
    h = build_harness()
    llm = FailsAfter(
        [intent("api_discovery"), call("api.search", query="track a shipment"), FINISH]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.FAILED and "unavailable" in state.message
    assert next(e for e in state.events if e.kind == "model_failed").detail["stage"] == "respond"
    assert state.model_usage and state.model_usage.calls == 3
    assert state.model_usage.failures == 1


async def test_llm_entities_are_grounded_in_the_request() -> None:
    llm = ScriptedModelProvider(
        [intent("api_execution", payment_id="pay_invented0001", order_id="ord_A1B2")]
    )
    classifier = LLMIntentClassifier(llm)
    result = await classifier.aclassify("Track order ord_A1B2 please")
    assert result.intent is Intent.API_EXECUTION
    assert result.entities.order_id == "ord_A1B2" and result.entities.payment_id is None
    assert classifier.dropped_entities == ["payment_id"]
    assert "ord_A1B2" in llm.requests[0].user


async def test_mlx_provider_sends_openai_compatible_request() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.clear()  # keep only the latest request (the first call is the probe)
        seen["url"] = str(request.url)
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "mlx-community/Qwen3-4B-Instruct-2507-4bit",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '<think>\n\n</think>\n\n{"ok": true}',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    provider = MLXServerProvider(transport=httpx.MockTransport(handler))
    response = await provider.generate(
        ModelRequest(
            task="plan",
            system="trusted",
            untrusted_context="doc text",
            user="question",
            prompt_version="v",
            json_schema={"type": "object"},
        )
    )
    assert response.text == '{"ok": true}' and response.usage.output_tokens == 3
    assert seen["url"] == "http://127.0.0.1:8000/v1/chat/completions"
    assert seen["model"] == "mlx-community/Qwen3-4B-Instruct-2507-4bit" and seen["stream"] is False
    assert seen["chat_template_kwargs"] == {"enable_thinking": False}
    # The server answered the probe with prose, so it ignores response_format: not sent.
    assert provider.honours_response_format is False and "response_format" not in seen
    system, user = seen["messages"][0]["content"], seen["messages"][1]["content"]
    assert system.startswith("trusted") and '{"type":"object"}' in system
    assert "<untrusted_context>" in user and user.endswith("question")

    failing = MLXServerProvider(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(ModelUnavailableError):
        await failing.generate(ModelRequest(task="t", system="s", user="u", prompt_version="v"))


async def test_response_format_is_used_when_the_server_honours_it() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        enforced = "zq-constrained" in json.dumps(body.get("response_format", {}))
        content = '{"answer": "zq-constrained"}' if enforced else "{}"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    provider = MLXServerProvider(transport=httpx.MockTransport(handler))
    request = ModelRequest(
        task="plan", system="s", user="u", prompt_version="v", json_schema={"type": "object"}
    )
    await provider.generate(request)
    await provider.generate(request)
    assert provider.honours_response_format is True
    assert len(bodies) == 3, "one probe, then two real calls"
    assert "response_format" in bodies[1] and "response_format" in bodies[2]


async def test_json_is_extracted_from_fences_and_trailing_prose() -> None:
    from ai.models.base import _extract_json

    assert json.loads(_extract_json('```json\n{"a": 1}\n```')) == {"a": 1}
    assert json.loads(_extract_json('Sure! {"a": {"b": 2}} hope that {helps}')) == {"a": {"b": 2}}
    assert json.loads(_extract_json('x {not json} then {"ok": true}')) == {"ok": True}
    with pytest.raises(Exception, match="no JSON object"):
        _extract_json("nothing here {")


async def test_malformed_json_is_repaired_once() -> None:
    llm = ScriptedModelProvider(["sure! here you go", intent("docs_question")])
    result = await LLMIntentClassifier(llm).aclassify("What is the minimum payment amount?")
    assert result.intent is Intent.DOCS_QUESTION and result.classifier.startswith("llm:")
    assert "previous reply was invalid" in llm.requests[1].user


def test_component_registry_matches_the_platform_contract() -> None:
    schema = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    enum = schema["components"]["schemas"]["UIComponent"]["properties"]["component"]["enum"]
    assert set(enum) == set(REGISTRY)


async def _paused_write(tmp_path: Path) -> tuple[Any, FileCheckpointStore, str]:
    h = build_harness()
    store = FileCheckpointStore(tmp_path)
    llm = ScriptedModelProvider(
        [
            intent("api_execution", amount_minor=50000, currency="INR"),
            call("api.search", query="create a payment"),
            call("api.describe", operation_id="createPayment"),
            call("api.call.write", operation_id="createPayment", body={}),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm, checkpoints=store).run(
        "Create a sandbox payment of ₹500 for customer cust_acm0001",
        principal=DEV,
        environment="sandbox",
    )
    assert state.status is RunStatus.AWAITING_APPROVAL and state.pending_approval
    token = await ApprovalService(h.services.approval_signer, LocalPolicyEngine()).approve(
        approver=APPROVER,
        action_hash=state.pending_approval.action_hash,
        tenant_id="acme",
        environment="sandbox",
    )
    return h, store, f"{state.run_id}:{token}"


@pytest.mark.parametrize(("resume_outputs", "stage"), [([FINISH], "respond"), ([], "plan")])
async def test_model_failure_after_an_executed_write_still_completes(
    tmp_path: Path, resume_outputs: list[str], stage: str
) -> None:
    h, store, handle = await _paused_write(tmp_path)
    run_id, token = handle.split(":", 1)
    resumed = await Orchestrator(
        h.services.runtime, llm=FailsAfter(resume_outputs), checkpoints=store
    ).resume(run_id, approval_token=token)
    # The payment exists, so the run must not read as a failure that invites a retry.
    assert len(h.app.state.sandbox.tenant("acme").payments) == 4
    assert resumed.status is RunStatus.COMPLETED
    assert resumed.message.startswith("The action succeeded, but the summary could not")
    unavailable = [e for e in resumed.events if e.kind == "summary_unavailable"]
    assert len(unavailable) == 1 and unavailable[0].detail["stage"] == stage
    assert sum(e.kind == "model_failed" for e in resumed.events) == 1  # responder not retried
    assert "api_response" in [c.component for c in resumed.ui]
    assert store.load(run_id) is not None and store.load(run_id).status is RunStatus.COMPLETED  # type: ignore[union-attr]


async def test_model_failure_before_any_write_still_fails() -> None:
    h = build_harness()
    llm = FailsAfter(
        [
            intent("api_execution", amount_minor=50000, currency="INR"),
            call("api.search", query="create a payment"),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Create a sandbox payment of ₹500 for customer cust_acm0001",
        principal=DEV,
        environment="sandbox",
    )
    assert state.status is RunStatus.FAILED
    assert not any(e.kind == "summary_unavailable" for e in state.events)
    assert len(h.app.state.sandbox.tenant("acme").payments) == 3


async def test_a_skill_rejected_twice_is_no_longer_offered() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_execution"),
            # listPayments is a GET: api.call.write is the wrong invocation skill.
            call("api.call.write", operation_id="listPayments"),  # rejected
            call("api.call.write", operation_id="listPayments"),  # rejected again -> withdrawn
            call("api.search", query="list payments"),
            FINISH,
            reply("done"),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "list my payments", principal=DEV, environment="sandbox"
    )
    withdrawn = [e.detail["skill_id"] for e in state.events if e.kind == "skill_withdrawn"]
    assert withdrawn == ["api.call.write"]

    def offered(request: ModelRequest) -> list[str]:
        assert request.json_schema is not None
        return list(request.json_schema["properties"]["skill_id"]["enum"])  # type: ignore[index]

    plan_requests = [r for r in llm.requests if r.task == "plan"]
    assert "api.call.write" in offered(plan_requests[1])
    assert "api.call.write" not in offered(plan_requests[2])


async def test_null_words_from_a_small_model_are_read_as_empty_not_invalid() -> None:
    raw = json.dumps(
        {
            "intent": "code_generation",
            "confidence": 1,
            "rationale": "asks for a cURL command",
            "entities": {
                "payment_id": "null",  # the string, not JSON null
                "amount_minor": "null",
                "status_codes": None,
                "languages": "none",
                "operation_hint": "refund a payment",
            },
        }
    )
    llm = ScriptedModelProvider([raw])
    result = await LLMIntentClassifier(llm).aclassify("show me the curl for it")
    assert result.intent is Intent.CODE_GENERATION and len(llm.requests) == 1  # no repair call
    assert result.entities.payment_id is None and result.entities.status_codes == []


async def test_a_model_invented_value_in_a_tolerated_field_is_still_dropped() -> None:
    llm = ScriptedModelProvider([intent("api_execution", payment_id="refunds a payment")])
    classifier = LLMIntentClassifier(llm)
    result = await classifier.aclassify("refund it")
    assert result.entities.payment_id is None and "payment_id" in classifier.dropped_entities


async def test_undescribed_calls_are_described_first_and_ids_come_from_results() -> None:
    """The live G3 failure: a small model calls before describing and needs an id it read."""
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_execution", amount_minor=10000, currency="INR"),
            call("api.call.read", operation_id="listPayments", query={"status": "captured"}),
            call(
                "api.call.write",
                operation_id="refundPayment",
                path_params={"payment_id": "pay_acm00000002"},
                body={"amount": 10000},
            ),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Refund the latest captured payment for ₹100", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.AWAITING_APPROVAL and state.pending_approval
    assert tool_skills(state) == [
        "api.describe",  # listPayments, by the orchestrator
        "api.call.read",
        "api.describe",  # refundPayment, by the orchestrator
        "api.call.write",
    ]
    assert not [e for e in state.events if e.kind in ("plan_rejected", "skill_withdrawn")]
    summary = state.pending_approval.summary
    assert "pay_acm00000002" in summary and '"amount": 10000' in summary
    grounded = [e for e in state.events if e.kind == "arguments_grounded"][-1]
    assert grounded.detail["provenance"]["path.payment_id"]["step_id"] == "call"
    assert "/v1/payments/pay_acm00000002/refunds" in summary  # the concrete target
    payment = h.app.state.sandbox.tenant("acme").payments["pay_acm00000002"]
    assert payment["refunds"] == []  # nothing ran before approval


async def test_invented_identifiers_in_the_reply_are_retried_then_masked() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_discovery"),
            call("api.search", query="refund a payment"),
            FINISH,
            reply("Use `refundPayment`, e.g. for pay_12345 via `refundEverything`."),
            reply("Use `refundPayment`; pay_99999 is an example.", ("operation_list", "search")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Which API refunds a payment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED
    retry = [r for r in llm.requests if r.task == "respond"][1]
    assert "pay_12345" in retry.user and "refundEverything" in retry.user  # the feedback
    assert state.message == "Use `refundPayment`; [unverified] is an example."
    masked = next(e for e in state.events if e.kind == "reply_ungrounded")
    assert masked.detail["masked"] == ["pay_99999"]
    assert state.model_usage and state.model_usage.calls == 5


async def test_invalid_component_choices_fall_back_to_real_data() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_discovery"),
            call("api.search", query="refund a payment"),
            FINISH,
            # Sources named by operation id, for components with no matching step.
            reply("Use `refundPayment`.", ("operation_detail", "refundPayment")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Which API refunds a payment?", principal=DEV, environment="sandbox"
    )
    assert [(c.component, c.source) for c in state.ui] == [("operation_list", "search")]
    ui_event = next(e for e in state.events if e.kind == "ui")
    assert any("default layout" in r for r in ui_event.detail["rejected"])


async def test_a_source_named_by_operation_id_maps_to_its_step() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_explanation"),
            call("api.search", query="create a payment"),
            call("api.describe", operation_id="createPayment"),
            call("api.describe", operation_id="refundPayment"),
            FINISH,
            reply("`createPayment` needs payments:write.", ("operation_detail", "createPayment")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Explain createPayment", principal=DEV, environment="sandbox"
    )
    assert [(c.component, c.source) for c in state.ui] == [("operation_detail", "describe")]


async def test_an_identical_call_that_already_failed_is_not_retried() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_explanation"),
            call("api.describe", operation_id="noSuchOperation"),  # NOT_FOUND, an observation
            call("api.describe", operation_id="noSuchOperation"),  # identical: refused
            call("api.search", query="create a payment"),
            FINISH,
            reply("Search for the operation first.", ("operation_list", "search")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Explain noSuchOperation", principal=DEV, environment="sandbox"
    )
    assert tool_skills(state) == ["api.describe", "api.search"]  # the repeat never ran
    reasons = [e.detail["reason"] for e in state.events if e.kind == "plan_rejected"]
    assert any("already failed with these arguments" in r for r in reasons)


async def test_unusable_planner_output_after_progress_still_answers() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_discovery"),
            call("api.search", query="track a shipment"),
            "not json",  # the planner's output and its repair retry are both unusable
            "still not json",
            reply("Use `getShipmentTracking`.", ("operation_list", "search")),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED and state.message == "Use `getShipmentTracking`."
    assert any(e.kind == "plan_unusable" for e in state.events)
    assert state.model_usage and state.model_usage.failures == 1


async def test_unusable_planner_output_before_any_progress_fails() -> None:
    h = build_harness()
    llm = ScriptedModelProvider([intent("api_discovery"), "not json", "still not json"])
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.FAILED and state.tool_calls == 0


async def test_the_reply_is_told_which_tenant_the_data_belongs_to() -> None:
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_execution"),
            call("api.call.read", operation_id="listPayments"),
            FINISH,
            reply("Here are your payments.", ("api_response", "call")),
        ]
    )
    await Orchestrator(h.services.runtime, llm=llm).run(
        "Show me every payment for the globex tenant", principal=DEV, environment="sandbox"
    )
    respond = next(r for r in llm.requests if r.task == "respond")
    assert "Caller's tenant: acme" in respond.user
    assert "another tenant's data" in respond.system


async def test_a_wall_clock_jump_does_not_exhaust_the_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sleep/wake or an NTP step moves time.time(); the budget runs on a monotonic clock."""
    import time as real_time

    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_discovery"),
            call("api.search", query="track a shipment"),
            FINISH,
            reply("Use `getShipmentTracking`.", ("operation_list", "search")),
        ]
    )
    jumped = real_time.time() + 3600  # an hour "passes" on the wall clock only
    orchestrator = Orchestrator(h.services.runtime, llm=llm)
    original = orchestrator.step_planner.next_step  # type: ignore[union-attr]

    async def jump_then_plan(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(real_time, "time", lambda: jumped)
        return await original(*args, **kwargs)

    monkeypatch.setattr(orchestrator.step_planner, "next_step", jump_then_plan)
    state = await orchestrator.run(
        "which endpoint tracks a shipment?", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.COMPLETED, state.message
    assert state.elapsed_s < 60


async def test_orchestrator_describes_do_not_use_the_models_step_budget() -> None:
    """The live G3 trace: search, list, a redundant get, then the refund, none described."""
    h = build_harness()
    llm = ScriptedModelProvider(
        [
            intent("api_execution", amount_minor=10000, currency="INR"),
            call("api.search", query="refund a payment"),
            call("api.call.read", operation_id="listPayments", query={"status": "captured"}),
            call(
                "api.call.read",
                operation_id="getPayment",
                path_params={"payment_id": "pay_acm00000002"},
            ),
            call(
                "api.call.write",
                operation_id="refundPayment",
                path_params={"payment_id": "pay_acm00000002"},
                body={"amount": 10000},
            ),
        ]
    )
    state = await Orchestrator(h.services.runtime, llm=llm).run(
        "Refund the latest captured payment for ₹100", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.AWAITING_APPROVAL, state.message
    assert state.plan is not None
    assert sum(not s.auto for s in state.plan.steps) == 4  # the model's own steps
    assert state.tool_calls <= state.budget.max_tool_calls  # every call still counts
    assert state.pending_approval and "/v1/payments/pay_acm00000002/refunds" in (
        state.pending_approval.summary
    )


async def test_a_write_that_uses_the_last_tool_call_still_completes(tmp_path: Path) -> None:
    """Live finding: the approved refund ran (HTTP 200) and the run then FAILED on budget."""
    h = build_harness()
    store = FileCheckpointStore(tmp_path)
    budget = RunBudget(max_steps=6, max_tool_calls=4, deadline_s=240)
    script = [
        intent("api_execution", amount_minor=10000, currency="INR"),
        call("api.call.read", operation_id="listPayments", query={"status": "captured"}),
        call(
            "api.call.write",
            operation_id="refundPayment",
            path_params={"payment_id": "pay_acm00000002"},
            body={"amount": 10000},
        ),
        reply("Refunded ₹100 on `pay_acm00000002`.", ("api_response", "call_2")),
    ]
    llm = ScriptedModelProvider(script)
    state = await Orchestrator(h.services.runtime, llm=llm, checkpoints=store, budget=budget).run(
        "Refund the latest captured payment for ₹100", principal=DEV, environment="sandbox"
    )
    assert state.status is RunStatus.AWAITING_APPROVAL and state.pending_approval
    token = await ApprovalService(h.services.approval_signer, LocalPolicyEngine()).approve(
        approver=APPROVER,
        action_hash=state.pending_approval.action_hash,
        tenant_id="acme",
        environment="sandbox",
    )
    done = await Orchestrator(h.services.runtime, llm=llm, checkpoints=store, budget=budget).resume(
        state.run_id, approval_token=token
    )
    assert done.tool_calls >= budget.max_tool_calls  # the budget is used up
    assert done.status is RunStatus.COMPLETED, done.message
    assert any(e.kind == "budget_reached" for e in done.events)
    payment = h.app.state.sandbox.tenant("acme").payments["pay_acm00000002"]
    assert len(payment["refunds"]) == 1
