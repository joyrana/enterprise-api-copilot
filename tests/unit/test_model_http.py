"""Model adapters over HTTP: retries, error mapping, key safety, structured output, budgets."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

import ai.models.http as model_http
from ai.agent.contracts import Intent
from ai.agent.intent_llm import LLMIntentClassifier
from ai.bootstrap import Settings
from ai.models.anthropic import AnthropicProvider, closed_schema
from ai.models.base import (
    ModelRequest,
    ModelResponse,
    ModelUnavailableError,
    ModelUsage,
    inline_schema,
)
from ai.models.factory import build_provider
from ai.models.limiter import FairLimiter, LimitedProvider
from ai.models.observe import llm_scope
from ai.models.openai_compatible import OpenAICompatibleProvider
from ai.storage.limits import QuotaExceededError, UsageLimits
from ai.telemetry import Telemetry
from skills.runtime.contracts import Principal
from tests.conftest import OpenStore

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"n": {"type": "integer", "minimum": 1, "default": 1}},
    "required": ["n"],
}
REQUEST = ModelRequest(
    task="intent", system="SYS", untrusted_context="DOC", user="Q", prompt_version="v"
)
ALICE = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
Handler = Callable[[dict[str, Any]], httpx.Response]


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(model_http.asyncio, "sleep", sleep)
    return slept


def chat(text: str = "hi") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        },
    )


def claude(text: str = "hi", **extra: Any) -> httpx.Response:
    content = [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]
    return httpx.Response(200, json={"content": content, "usage": {}, **extra})


def openai(*answers: httpx.Response | Exception | Handler) -> tuple[Any, list[dict[str, Any]]]:
    return _provider(
        lambda transport: OpenAICompatibleProvider(
            model="m", base_url="https://models.test/v1", api_key="key", transport=transport
        ),
        answers,
    )


def anthropic(*answers: httpx.Response | Exception | Handler) -> tuple[Any, list[dict[str, Any]]]:
    return _provider(lambda t: AnthropicProvider("key", transport=t), answers)


def _provider(build: Any, answers: Any) -> tuple[Any, list[dict[str, Any]]]:
    pending, bodies = list(answers), []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        answer = pending.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    return build(httpx.MockTransport(handler)), bodies


async def test_overload_is_retried_and_retry_after_is_respected(waits: list[float]) -> None:
    provider, bodies = openai(
        httpx.Response(429, headers={"Retry-After": "7"}), httpx.ConnectError("refused"), chat()
    )
    response = await provider.generate(REQUEST)
    assert (response.text, response.usage.input_tokens) == ("hi", 7)
    assert len(bodies) == 3 and waits[0] == 7


@pytest.mark.parametrize(
    ("answers", "calls"),
    [
        ([httpx.Response(503)] * 3, 3),
        ([httpx.Response(401)], 1),
        ([httpx.Response(429, headers={"Retry-After": "600"})], 1),
        ([httpx.ReadTimeout("slow")], 1),
        ([httpx.Response(200, text="<html>")], 1),
        ([httpx.Response(400, text="the prompt was: secret plans")], 1),
    ],
)
@pytest.mark.parametrize("build", [openai, anthropic])
async def test_failures_become_unavailable_without_leaking_the_reply(
    build: Any, answers: list[Any], calls: int
) -> None:
    provider, bodies = build(*answers)
    with pytest.raises(ModelUnavailableError) as failure:
        await provider.generate(REQUEST)
    assert len(bodies) == calls
    assert "secret plans" not in str(failure.value)


async def test_fields_a_server_refuses_are_left_out_from_then_on() -> None:
    provider, bodies = openai(
        httpx.Response(400, text="Unsupported parameter: use 'max_completion_tokens'"),
        httpx.Response(400, text="'temperature' does not support 0"),
        httpx.Response(400, text="response_format is not supported"),
        chat('{"n": 1}'),
        chat('{"n": 1}'),
    )
    request = REQUEST.model_copy(update={"json_schema": SCHEMA})
    await provider.generate(request)
    await provider.generate(request)
    assert len(bodies) == 5
    for body in bodies[-2:]:
        assert not body.keys() & {"max_tokens", "temperature", "response_format"}
        assert "JSON Schema" in body["messages"][0]["content"]
    assert bodies[0]["response_format"]["json_schema"]["schema"] == SCHEMA


async def test_claude_gets_a_closed_schema_and_room_to_think() -> None:
    provider, bodies = anthropic(claude('{"n": 1}'))
    response = await provider.generate(REQUEST.model_copy(update={"json_schema": SCHEMA}))
    assert response.text == '{"n": 1}'
    body = bodies[0]
    assert body["output_config"]["format"]["schema"] == {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    }
    assert "temperature" not in body and body["max_tokens"] > REQUEST.max_output_tokens
    assert body["system"] == "SYS" and "DOC" in body["messages"][0]["content"]


async def test_claude_free_form_or_refused_schemas_go_into_the_prompt() -> None:
    free = {"type": "object", "properties": {"arguments": {"type": "object"}}}
    provider, bodies = anthropic(
        claude("{}"), httpx.Response(400, text="output_config.format.schema: too complex"), claude()
    )
    await provider.generate(REQUEST.model_copy(update={"json_schema": free, "task": "plan"}))
    assert "output_config" not in bodies[0] and "JSON Schema" in bodies[0]["system"]
    await provider.generate(REQUEST.model_copy(update={"json_schema": SCHEMA}))
    assert "output_config" in bodies[1] and "output_config" not in bodies[2]


async def test_claude_refusal_is_a_model_failure() -> None:
    provider, _ = anthropic(claude("", stop_reason="refusal"))
    with pytest.raises(ModelUnavailableError, match="declined"):
        await provider.generate(REQUEST)


async def test_the_intent_schema_can_be_enforced_by_claude() -> None:
    from ai.agent.intent_llm import _LLMIntent

    assert closed_schema(inline_schema(_LLMIntent.model_json_schema()))
    reply = {
        "intent": "api_discovery",
        "confidence": 0.9,
        "rationale": "asks which",
        "entities": {},
    }
    provider, _ = anthropic(claude(json.dumps(reply)))
    result = await LLMIntentClassifier(provider).aclassify("Which API lists orders?")
    assert result.intent is Intent.API_DISCOVERY


def test_a_key_is_never_sent_over_plain_http_by_accident() -> None:
    def build(url: str, **kw: Any) -> Any:
        return build_provider("openai", model="m", base_url=url, api_key="key", **kw)

    with pytest.raises(ValueError, match="plain HTTP"):
        build("http://vllm.models:8000")
    assert build("http://127.0.0.1:8000") and build("http://vllm.models:8000", allow_http=True)
    with pytest.raises(ValueError, match="COPILOT_LLM_MODEL"):
        build_provider("openai", base_url="https://models.test")


class _Counting:
    name, model = "fake", "m"

    async def generate(self, request: ModelRequest) -> ModelResponse:
        usage = ModelUsage(input_tokens=60, output_tokens=40)
        return ModelResponse(text="", model="m", provider="fake", usage=usage)


async def test_limits_hold_across_processes_and_renew(open_store: OpenStore) -> None:
    now = [86_400.0 * 100 + 10]

    def process() -> UsageLimits:
        return UsageLimits(
            open_store(),
            runs_per_minute=2,
            tokens_per_day={"acme": 150, "*": 0},
            clock=lambda: now[0],
        )

    a, b = process(), process()
    a.admit_run(ALICE)
    b.admit_run(ALICE)
    with pytest.raises(QuotaExceededError) as limited:
        a.admit_run(ALICE)
    assert (limited.value.code, limited.value.retry_after_s) == ("RATE_LIMITED", 51)
    b.admit_run(ALICE.model_copy(update={"subject": "bob"}))  # counted per user
    now[0] += 60
    a.admit_run(ALICE)

    model = LimitedProvider(_Counting(), FairLimiter(4), a.record_tokens)
    with llm_scope(Telemetry(None), "acme"):
        await model.generate(REQUEST)
        b.check_tokens(ALICE)
        await model.generate(REQUEST)
    with pytest.raises(QuotaExceededError) as spent:
        b.check_tokens(ALICE)
    assert spent.value.code == "TOKEN_BUDGET_EXHAUSTED"
    b.check_tokens(ALICE.model_copy(update={"tenant_id": "globex"}))
    now[0] += 86_400
    b.check_tokens(ALICE)


def test_limit_settings() -> None:
    settings = Settings.from_env({"COPILOT_LLM_PROVIDER": "openai"})
    assert (settings.llm_concurrency, settings.runs_per_minute) == (8, 30)
    assert Settings.from_env({}).llm_concurrency == 1
    assert Settings.from_env({"COPILOT_TOKENS_PER_DAY": "500"}).tokens_per_day == {"*": 500}
    with pytest.raises(ValueError, match="COPILOT_TOKENS_PER_DAY"):
        Settings.from_env({"COPILOT_TOKENS_PER_DAY": '{"acme": "many"}'})
