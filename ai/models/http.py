"""What the HTTP model adapters share: retries, connection reuse and error mapping.

* Overload and gateway errors (429, 5xx) and failed connections are retried twice, waiting as
  long as ``Retry-After`` asks (up to 20 s) or with exponential backoff and jitter. A timeout is
  not retried: the caller already waited, and the run has a deadline.
* Every failure becomes :class:`ModelUnavailableError` without the response body on the message
  a user sees; the body can quote the prompt. It is logged, redacted and shortened.
* An API key only travels over HTTPS or to this machine, unless configured otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx

from ai.models.base import ModelUnavailableError
from skills.runtime.redaction import redact_text

_log = logging.getLogger("copilot.models")
RETRIED = frozenset({408, 429, 500, 502, 503, 504, 529})
MAX_RETRIES = 2
MAX_WAIT_S = 20.0


class ModelRequestError(ModelUnavailableError):
    """The provider refused the request itself (400): repeating it unchanged is pointless."""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def is_loopback(host: str) -> bool:
    try:
        return host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        return False


class HttpModelClient:
    def __init__(
        self,
        label: str,
        base_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = 120.0,
        allow_http: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            raise ValueError("the model URL must be a plain http(s) URL")
        if (
            headers
            and parts.scheme == "http"
            and not allow_http
            and not is_loopback(parts.hostname)
        ):
            raise ValueError(
                "refusing to send the model API key over plain HTTP; use https or set "
                "COPILOT_LLM_ALLOW_HTTP=true for a trusted network"
            )
        self.label = label
        self.base = base_url.rstrip("/").removesuffix("/v1")
        self._headers = dict(headers or {})
        self._timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))
        self._transport = transport
        # One pool per event loop: a pool must not be used from another loop (tests, CLI).
        self._clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
            WeakKeyDictionary()
        )

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if loop not in self._clients:
            self._clients[loop] = httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport, headers=self._headers
            )
        return self._clients[loop]

    async def ping(self) -> bool:
        response = await self._client().get(f"{self.base}/v1/models", timeout=2)
        return response.status_code == 200

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(MAX_RETRIES + 1):
            wait = min(MAX_WAIT_S, 2.0**attempt) * random.uniform(0.5, 1.0)  # noqa: S311 - jitter
            try:
                # httpx limits each read; a server that keeps trickling bytes would never end.
                async with asyncio.timeout(self._timeout.read):
                    response = await self._client().post(f"{self.base}{path}", json=body)
            except (httpx.TimeoutException, TimeoutError) as exc:
                if not isinstance(exc, httpx.ConnectTimeout) or attempt == MAX_RETRIES:
                    raise ModelUnavailableError(f"{self.label} did not answer in time") from exc
            except httpx.HTTPError as exc:
                if attempt == MAX_RETRIES:
                    raise ModelUnavailableError(
                        f"{self.label} is unreachable ({type(exc).__name__})"
                    ) from exc
            else:
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError as exc:
                        raise ModelUnavailableError(f"{self.label} sent an invalid reply") from exc
                    if isinstance(data, dict):
                        return data
                    raise ModelUnavailableError(f"{self.label} sent an invalid reply")
                detail = redact_text(response.text[:2000])
                _log.warning("%s: HTTP %d %s", self.label, response.status_code, detail[:300])
                message = f"{self.label} returned HTTP {response.status_code}"
                if response.status_code == 400:
                    raise ModelRequestError(message, detail)
                if response.status_code not in RETRIED or attempt == MAX_RETRIES:
                    raise ModelUnavailableError(message)
                asked = response.headers.get("retry-after", "")
                if asked.replace(".", "", 1).isdigit():
                    if float(asked) > MAX_WAIT_S:
                        raise ModelUnavailableError(message)
                    wait = max(wait, float(asked))
            await asyncio.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover
