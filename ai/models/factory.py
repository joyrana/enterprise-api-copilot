"""Build the agent's model provider from configuration.

``mlx`` (default for processes started from the environment) talks to a local
``mlx_lm.server`` (OpenAI-compatible, Apple Silicon); ``openai`` to any server with the OpenAI
chat completions API; ``anthropic`` uses the Messages API;
``none`` runs the deterministic stack only (tests, CI and air-gapped installs).
"""

from __future__ import annotations

import os

from ai.models.base import ModelProvider, PriceTable

PROVIDERS = ("mlx", "openai", "anthropic", "none")
# mlx-lm serves one request at a time; servers for production batch many.
DEFAULT_CONCURRENCY = {"mlx": 1}


def build_provider(
    provider: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 120.0,
    api_key: str = "",
    allow_http: bool = False,
    prices: PriceTable | None = None,
) -> ModelProvider | None:
    if provider == "none":
        return None
    if provider == "mlx":
        from ai.models.mlx_server import DEFAULT_BASE_URL, DEFAULT_MODEL, MLXServerProvider

        return MLXServerProvider(
            model=model or DEFAULT_MODEL,
            base_url=base_url or DEFAULT_BASE_URL,
            timeout_s=timeout_s,
        )
    if provider == "openai":
        from ai.models.openai_compatible import OpenAICompatibleProvider

        return OpenAICompatibleProvider(
            model=model or "",
            base_url=base_url or "",
            api_key=api_key,
            timeout_s=timeout_s,
            allow_http=allow_http,
            prices=prices,
        )
    if provider == "anthropic":
        from ai.models.anthropic import DEFAULT_MODEL as CLAUDE_DEFAULT
        from ai.models.anthropic import AnthropicProvider

        return AnthropicProvider(
            api_key or os.environ.get("ANTHROPIC_API_KEY", ""),
            model=model or CLAUDE_DEFAULT,
            base_url=base_url or "https://api.anthropic.com",
            timeout_s=timeout_s,
            allow_http=allow_http,
            prices=prices,
        )
    raise ValueError(f"unknown LLM provider '{provider}' (expected one of {', '.join(PROVIDERS)})")
