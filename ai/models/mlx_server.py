"""mlx-lm server provider (``ModelProvider``) over plain httpx — the default local LLM.

Talks to ``mlx_lm.server`` (Apple Silicon), which serves the OpenAI-compatible
``POST {base_url}/v1/chat/completions``. Start it with, for example::

    mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-4bit --port 8000

(``--port`` is required: the server's own default, 8080, is the platform API's port.)
The server loads whatever model a request names, so ``COPILOT_LLM_MODEL`` must match
the ``--model`` it was started with, or it downloads and loads a second model.

When the request carries a JSON schema the schema is stated in the system prompt. A probe
on the first structured call (``probe_structured_output``) detects whether the server
enforces ``response_format``; only then is it also sent (mlx-lm 0.29 ignores it, so it is
not). ``generate_structured`` validates the reply either way. The default model is the
non-thinking Instruct-2507 variant; for hybrid Qwen3 checkpoints start the server with
``--chat-template-args '{"enable_thinking":false}'``. Any ``<think>`` block is stripped.
Untrusted context is wrapped and sent as user content, never merged into the system
prompt.
"""

from __future__ import annotations

import time

import httpx

from ai.models.base import (
    ModelRequest,
    ModelResponse,
    ModelUnavailableError,
    PriceTable,
    with_untrusted_context,
)
from ai.models.http import HttpModelClient
from ai.models.openai_compatible import parse_chat_completion, schema_instructions

DEFAULT_MODEL = "mlx-community/Qwen3-4B-Instruct-2507-4bit"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"


class MLXServerProvider:
    name = "mlx"

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 120.0,
        thinking: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self._http = HttpModelClient(
            "the mlx-lm server", base_url, timeout_s=timeout_s, transport=transport
        )
        self._thinking = thinking
        # None = not probed yet. ``response_format`` is only sent when the server honours it.
        self.honours_response_format: bool | None = None

    async def ping(self) -> bool:
        return await self._http.ping()

    async def probe_structured_output(self) -> bool:
        """Does the server enforce ``response_format``? (mlx-lm 0.29 does not.)

        Asks for a reply that only a schema-constrained decoder can produce: the prompt says
        to answer in prose, the schema allows exactly one enum value. Constrained decoding
        returns that value; an ignoring server answers in prose.
        """
        marker = "zq-constrained"
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string", "enum": [marker]}},
            "required": ["answer"],
        }
        body = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 40,
            "messages": [{"role": "user", "content": "Say hello in one short English sentence."}],
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "probe", "schema": schema},
            },
        }
        try:
            data = await self._http.post("/v1/chat/completions", body)
            text = str(data["choices"][0]["message"]["content"])
            self.honours_response_format = marker in text
        except (ModelUnavailableError, KeyError, IndexError, TypeError):
            self.honours_response_format = False  # unknown: do not rely on it
        return self.honours_response_format

    async def generate(self, request: ModelRequest) -> ModelResponse:
        if request.json_schema is not None and self.honours_response_format is None:
            await self.probe_structured_output()
        system = request.system
        if request.json_schema is not None:
            system += schema_instructions(request.json_schema)
        body: dict[str, object] = {
            "model": self.model,
            "stream": False,
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": with_untrusted_context(request)},
            ],
            "chat_template_kwargs": {"enable_thinking": self._thinking},
        }
        if request.json_schema is not None and self.honours_response_format:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": request.task, "schema": request.json_schema},
            }
        started = time.perf_counter()
        data = await self._http.post("/v1/chat/completions", body)
        return parse_chat_completion(
            data, provider=self.name, model=self.model, started=started, prices=PriceTable()
        )
