"""Claude through the Anthropic Messages API (``ModelProvider``), over plain httpx.

``POST {base_url}/v1/messages`` with ``x-api-key`` and ``anthropic-version``. Trusted
instructions go in ``system``; untrusted context is wrapped and sent as user content.

* JSON output uses ``output_config.format``. It needs closed objects and few constraints, so the
  schema is reduced to what is supported; ``generate_structured`` checks the rest. A schema with
  a free-form object (planner arguments) cannot be closed and is stated in the prompt instead.
* Current models think before they answer and refuse sampling parameters, so none are sent and
  ``max_tokens`` leaves room for thinking.

Not exercised against the live API: no key was available when this was written.
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from ai.models.base import (
    ModelRequest,
    ModelResponse,
    ModelUnavailableError,
    ModelUsage,
    PriceTable,
    with_untrusted_context,
)
from ai.models.http import HttpModelClient, ModelRequestError
from ai.models.openai_compatible import schema_instructions

API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-5-6"
THINKING_ROOM = 4096
_SUPPORTED = ("type", "enum", "const", "description", "required")


def closed_schema(node: Any) -> dict[str, Any] | None:
    """``node`` with supported keywords only and every object closed; None if impossible."""
    if not isinstance(node, dict):
        return None
    out: dict[str, Any] = {k: node[k] for k in _SUPPORTED if k in node}
    if "anyOf" in node:
        options = [closed_schema(option) for option in node["anyOf"]]
        if any(option is None for option in options):
            return None
        out["anyOf"] = options
    if "items" in node:
        if (items := closed_schema(node["items"])) is None:
            return None
        out["items"] = items
    if node.get("type") == "array" and "items" not in node:
        return None
    if node.get("type") == "object":
        if not node.get("properties"):
            return None
        properties = {name: closed_schema(value) for name, value in node["properties"].items()}
        if any(value is None for value in properties.values()):
            return None
        out["properties"] = properties
        out["additionalProperties"] = False
    return out if out.keys() & {"type", "enum", "const", "anyOf"} else None


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        base_url: str = "https://api.anthropic.com",
        prices: PriceTable | None = None,
        timeout_s: float = 60.0,
        allow_http: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is required for the anthropic provider")
        self.model = model
        self._prices = prices or PriceTable()
        self._http = HttpModelClient(
            "the Claude API",
            base_url,
            headers={"x-api-key": api_key, "anthropic-version": API_VERSION},
            timeout_s=timeout_s,
            allow_http=allow_http,
            transport=transport,
        )
        self._schemas_refused: set[str] = set()  # tasks whose schema the API did not accept

    @classmethod
    def from_env(cls) -> AnthropicProvider:
        return cls(
            os.environ.get("ANTHROPIC_API_KEY", ""),
            model=os.environ.get("COPILOT_JUDGE_MODEL", DEFAULT_MODEL),
        )

    async def ping(self) -> bool:
        return await self._http.ping()

    async def generate(self, request: ModelRequest) -> ModelResponse:
        schema = closed_schema(request.json_schema) if request.json_schema else None
        if request.task in self._schemas_refused:
            schema = None
        system = request.system
        if request.json_schema and schema is None:
            system += schema_instructions(request.json_schema)
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": request.max_output_tokens + THINKING_ROOM,
            "system": system,
            "messages": [{"role": "user", "content": with_untrusted_context(request)}],
        }
        if schema is not None:
            body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        started = time.perf_counter()
        try:
            data = await self._http.post("/v1/messages", body)
        except ModelRequestError as exc:
            if schema is None or not any(w in exc.detail for w in ("output_config", "schema")):
                raise
            self._schemas_refused.add(request.task)
            return await self.generate(request)
        if data.get("stop_reason") == "refusal":
            raise ModelUnavailableError("the model declined to answer this request")
        text = "".join(
            block.get("text", "")
            for block in data.get("content") or []
            if block.get("type") == "text"
        )
        raw_usage = data.get("usage") or {}
        usage = ModelUsage(
            input_tokens=int(raw_usage.get("input_tokens") or 0),
            output_tokens=int(raw_usage.get("output_tokens") or 0),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        usage.estimated_cost_usd = self._prices.cost(self.model, usage)
        return ModelResponse(
            text=text, model=str(data.get("model") or self.model), provider=self.name, usage=usage
        )
