"""Provider for any server with the OpenAI chat completions API: vLLM, LiteLLM, a hosted model.

    COPILOT_LLM_PROVIDER=openai
    COPILOT_LLM_BASE_URL=https://models.example.com      (with or without /v1)
    COPILOT_LLM_MODEL=…            COPILOT_LLM_API_KEY=…

Servers differ in what they accept. The request asks for schema-constrained output and states
the schema in the prompt as well. If the server refuses a field (``response_format``,
``temperature``, ``max_tokens``), the request is repeated without it and the server's choice is
remembered. ``generate_structured`` validates the reply in every case.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from ai.models.base import (
    ModelRequest,
    ModelResponse,
    ModelUsage,
    PriceTable,
    with_untrusted_context,
)
from ai.models.http import HttpModelClient, ModelRequestError

_THINK = re.compile(r"<think>.*?(</think>|$)", re.DOTALL)


def schema_instructions(schema: dict[str, object]) -> str:
    return (
        "\n\nReply with a single JSON object and nothing else (no prose, no code "
        "fences) that conforms to this JSON Schema:\n" + json.dumps(schema, separators=(",", ":"))
    )


def parse_chat_completion(
    data: dict[str, Any], *, provider: str, model: str, started: float, prices: PriceTable
) -> ModelResponse:
    choices = data.get("choices") or [{}]
    text = str((choices[0].get("message") or {}).get("content") or "")
    raw_usage = data.get("usage") or {}
    usage = ModelUsage(
        input_tokens=int(raw_usage.get("prompt_tokens") or 0),
        output_tokens=int(raw_usage.get("completion_tokens") or 0),
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    usage.estimated_cost_usd = prices.cost(model, usage)
    return ModelResponse(
        text=_THINK.sub("", text).strip(),
        model=str(data.get("model") or model),
        provider=provider,
        usage=usage,
    )


class OpenAICompatibleProvider:
    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        api_key: str = "",
        timeout_s: float = 120.0,
        allow_http: bool = False,
        prices: PriceTable | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not model or not base_url:
            raise ValueError("the openai provider needs COPILOT_LLM_MODEL and COPILOT_LLM_BASE_URL")
        self.model = model
        self._prices = prices or PriceTable()
        self._http = HttpModelClient(
            "the model server",
            base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
            timeout_s=timeout_s,
            allow_http=allow_http,
            transport=transport,
        )
        self._refused: set[str] = set()

    async def ping(self) -> bool:
        return await self._http.ping()

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        system = request.system
        if request.json_schema is not None:
            system += schema_instructions(request.json_schema)
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": with_untrusted_context(request)},
            ],
        }
        if "max_tokens" in self._refused:  # reasoning models: the limit includes their thinking
            body["max_completion_tokens"] = request.max_output_tokens + 4096
        else:
            body["max_tokens"] = request.max_output_tokens
        if "temperature" not in self._refused:
            body["temperature"] = request.temperature
        if request.json_schema is not None and "response_format" not in self._refused:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": request.task, "schema": request.json_schema},
            }
        return body

    async def generate(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        while True:
            body = self._body(request)
            try:
                data = await self._http.post("/v1/chat/completions", body)
            except ModelRequestError as exc:
                field = self._refused_field(exc.detail, body)
                if field is None:
                    raise
                self._refused.add(field)
                continue
            return parse_chat_completion(
                data, provider=self.name, model=self.model, started=started, prices=self._prices
            )

    @staticmethod
    def _refused_field(detail: str, body: dict[str, Any]) -> str | None:
        lowered = detail.lower()
        for field, words in (
            ("max_tokens", ("max_completion_tokens",)),
            ("temperature", ("temperature",)),
            ("response_format", ("response_format", "json_schema", "schema", "guided")),
        ):
            if field in body and any(w in lowered for w in words):
                return field
        return None
