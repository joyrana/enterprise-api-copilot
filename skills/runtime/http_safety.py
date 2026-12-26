"""Outbound HTTP with SSRF defences, timeouts and response-size limits.

Rules (threat model T8):

* Only ``https``, or ``http`` for hosts explicitly listed in ``insecure_http_hosts``.
* No userinfo in URLs; host must be on the allowlist; port must be allowed.
* Every resolved address must be globally routable unless the host is explicitly
  listed in ``private_network_hosts`` (e.g. a local sandbox). Cloud metadata addresses
  are blocked unconditionally.
* Redirects are never followed; responses are streamed and capped.

Residual risk: the address is validated before httpx resolves it again (DNS rebinding
window). Production deployments should also restrict egress at the network layer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import certifi
import httpx
from pydantic import BaseModel, ConfigDict, Field

from skills.runtime.errors import SkillError, SkillErrorCode

Resolver = Callable[[str, int], Awaitable[list[str]]]

_METADATA_ADDRESSES = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)

RESPONSE_HEADER_ALLOWLIST = frozenset(
    {
        "content-type",
        "location",
        "retry-after",
        "x-correlation-id",
        "x-request-id",
        "idempotency-replayed",
        "ratelimit-limit",
        "ratelimit-remaining",
        "ratelimit-reset",
        "www-authenticate",
    }
)


class OutboundPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed_hosts: frozenset[str]
    allowed_ports: frozenset[int] = frozenset({443})
    insecure_http_hosts: frozenset[str] = frozenset()
    private_network_hosts: frozenset[str] = frozenset()
    max_response_bytes: int = Field(default=1_000_000, gt=0)
    timeout_s: float = Field(default=10.0, gt=0)
    use_env_proxy: bool = False


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def _blocked(message: str) -> SkillError:
    return SkillError(SkillErrorCode.DESTINATION_BLOCKED, message)


async def resolve_destination(
    url: str, policy: OutboundPolicy, resolver: Resolver = system_resolver
) -> tuple[httpx.URL, list[str]]:
    """The checked URL and the checked addresses of its host.

    Connect to one of these addresses, not to the name: a second lookup could answer with an
    address that was never checked (DNS rebinding).
    """
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError) as exc:
        raise _blocked("invalid URL") from exc
    host = (parsed.host or "").lower().rstrip(".")
    if not host:
        raise _blocked("URL has no host")
    if parsed.userinfo:
        raise _blocked("credentials in URL are not allowed")
    if parsed.scheme == "http":
        if host not in policy.insecure_http_hosts:
            raise _blocked("plain HTTP is only allowed for explicitly configured local hosts")
    elif parsed.scheme != "https":
        raise _blocked(f"scheme '{parsed.scheme}' is not allowed")
    if host not in policy.allowed_hosts:
        raise _blocked(f"host '{host}' is not on the outbound allowlist")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in policy.allowed_ports:
        raise _blocked(f"port {port} is not allowed")

    try:
        addresses = await resolver(host, port)
    except OSError as exc:
        raise SkillError(SkillErrorCode.UPSTREAM_UNAVAILABLE, f"cannot resolve '{host}'") from exc
    if not addresses:
        raise SkillError(SkillErrorCode.UPSTREAM_UNAVAILABLE, f"cannot resolve '{host}'")
    checked = [raw.split("%", 1)[0] for raw in addresses]
    for raw in checked:
        ip = ipaddress.ip_address(raw)
        if ip in _METADATA_ADDRESSES:
            raise _blocked("cloud metadata endpoints are never reachable")
        if not ip.is_global and host not in policy.private_network_hosts:
            raise _blocked(f"host '{host}' resolves to a non-public address")
    return parsed, checked


async def validate_destination(
    url: str, policy: OutboundPolicy, resolver: Resolver = system_resolver
) -> httpx.URL:
    return (await resolve_destination(url, policy, resolver))[0]


class SafeResponse(BaseModel):
    status_code: int
    headers: dict[str, str]
    body: Any
    body_bytes: int
    elapsed_ms: float

    @property
    def correlation_id(self) -> str | None:
        return self.headers.get("x-correlation-id") or self.headers.get("x-request-id")


class _Progress:
    """Whether any part of the request may have left this process (httpcore trace events)."""

    def __init__(self, *, sent: bool = False) -> None:
        self.sent = sent

    async def trace(self, event: str, _info: Mapping[str, Any]) -> None:
        if event.endswith("send_request_headers.started"):
            self.sent = True


class SafeHttpClient:
    def __init__(
        self,
        policy: OutboundPolicy,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ) -> None:
        self._policy = policy
        self._transport = transport
        self._resolver = resolver
        self._ssl: ssl.SSLContext | None = (
            None  # loading the CA bundle takes ~10 ms: once, not per request
        )

    @property
    def policy(self) -> OutboundPolicy:
        return self._policy

    def _client(self) -> httpx.AsyncClient:
        if self._ssl is None:
            # SSL_CERT_FILE: a bundle that also has the private CA of an internal gateway.
            bundle = os.environ.get("SSL_CERT_FILE") or certifi.where()
            self._ssl = ssl.create_default_context(cafile=bundle)
        return httpx.AsyncClient(
            transport=self._transport,
            verify=self._ssl,
            timeout=self._policy.timeout_s,
            follow_redirects=False,
            trust_env=self._policy.use_env_proxy,
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Any = None,
        form: Mapping[str, str] | None = None,
    ) -> SafeResponse:
        """One request, bounded by ``timeout_s`` from the lookup to the last byte."""
        started = time.perf_counter()
        progress = _Progress(sent=self._transport is not None)
        try:
            async with asyncio.timeout(self._policy.timeout_s):
                status, resp_headers, raw = await self._send(
                    progress,
                    method,
                    url,
                    headers=dict(headers or {}),
                    params=dict(params) if params else None,  # {} would drop the URL's query
                    json=json_body,
                    data=dict(form) if form is not None else None,
                )
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:  # nothing was sent
            raise SkillError(SkillErrorCode.TIMEOUT, "upstream connection timed out") from exc
        except httpx.ConnectError as exc:  # nothing was sent
            raise SkillError(SkillErrorCode.UPSTREAM_UNAVAILABLE, "upstream unreachable") from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise SkillError(
                SkillErrorCode.TIMEOUT, "upstream request timed out", maybe_executed=progress.sent
            ) from exc
        except httpx.TransportError as exc:
            raise SkillError(
                SkillErrorCode.UPSTREAM_UNAVAILABLE,
                "upstream connection was lost",
                maybe_executed=True,
            ) from exc

        body: Any
        if "json" in resp_headers.get("content-type", ""):
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw.decode("utf-8", errors="replace")
        else:
            body = raw.decode("utf-8", errors="replace")
        return SafeResponse(
            status_code=status,
            headers=resp_headers,
            body=body,
            body_bytes=len(raw),
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    async def _send(
        self, progress: _Progress, method: str, url: str, *, headers: dict[str, str], **content: Any
    ) -> tuple[int, dict[str, str], bytes]:
        target, addresses = await resolve_destination(url, self._policy, self._resolver)
        async with self._client() as client:
            if self._transport is not None or self._policy.use_env_proxy:
                # A proxy looks the name up itself: it has to enforce the address rules then.
                return await self._exchange(client, method, target, headers, {}, content)
            pinned = {**headers, "Host": target.netloc.decode("ascii")}
            # TLS still verifies the certificate against the name, not the address.
            extensions = {"trace": progress.trace, "sni_hostname": target.host}
            for address in addresses[:-1]:
                try:
                    return await self._exchange(
                        client, method, target.copy_with(host=address), pinned, extensions, content
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    continue  # nothing was sent: try the next address of the host
            return await self._exchange(
                client, method, target.copy_with(host=addresses[-1]), pinned, extensions, content
            )

    async def _exchange(
        self,
        client: httpx.AsyncClient,
        method: str,
        target: httpx.URL,
        headers: dict[str, str],
        extensions: dict[str, Any],
        content: dict[str, Any],
    ) -> tuple[int, dict[str, str], bytes]:
        async with client.stream(
            method.upper(), target, headers=headers, extensions=extensions, **content
        ) as response:
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self._policy.max_response_bytes:
                    raise SkillError(
                        SkillErrorCode.RESPONSE_TOO_LARGE,
                        f"response exceeded {self._policy.max_response_bytes} bytes",
                        maybe_executed=True,
                    )
                chunks.append(chunk)
            allowed = {
                k.lower(): v
                for k, v in response.headers.items()
                if k.lower() in RESPONSE_HEADER_ALLOWLIST
            }
            return response.status_code, allowed, b"".join(chunks)
