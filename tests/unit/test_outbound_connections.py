"""The real transport of ``SafeHttpClient``: which address it connects to, and for how long."""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from ai.models.base import ModelUnavailableError
from ai.models.http import HttpModelClient
from skills.runtime.errors import SkillError, SkillErrorCode
from skills.runtime.http_safety import OutboundPolicy, SafeHttpClient

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
OK = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok"


@asynccontextmanager
async def serving(handler: Handler, tls: ssl.SSLContext | None = None) -> AsyncIterator[int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=tls)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


def policy(host: str, port: int, timeout_s: float = 5.0) -> OutboundPolicy:
    return OutboundPolicy(
        allowed_hosts=frozenset({host}),
        allowed_ports=frozenset({port}),
        insecure_http_hosts=frozenset({host}),
        private_network_hosts=frozenset({host}),
        timeout_s=timeout_s,
    )


def answering(*addresses: str) -> Callable[[str, int], Awaitable[list[str]]]:
    async def resolver(_host: str, _port: int) -> list[str]:
        return list(addresses)

    return resolver


def recorder(seen: list[bytes]) -> Handler:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(OK)
        await writer.drain()
        writer.close()

    return handle


async def test_the_connection_goes_to_the_address_that_was_checked() -> None:
    # The name does not exist in DNS, so only the checked address can be the one connected to.
    seen: list[bytes] = []
    async with serving(recorder(seen)) as port:
        client = SafeHttpClient(policy("api.invalid", port), resolver=answering("127.0.0.1"))
        response = await client.request("GET", f"http://api.invalid:{port}/v1/x?a=1")
    assert response.status_code == 200 and response.body == "ok"
    assert seen[0].startswith(b"GET /v1/x?a=1 ")
    assert f"host: api.invalid:{port}".encode() in seen[0].lower()


async def test_a_host_with_an_unreachable_address_is_tried_at_the_next() -> None:
    seen: list[bytes] = []
    async with serving(recorder(seen)) as port:
        client = SafeHttpClient(
            policy("api.invalid", port), resolver=answering("127.0.0.2", "127.0.0.1")
        )
        assert (await client.request("POST", f"http://api.invalid:{port}/")).status_code == 200
    assert len(seen) == 1


async def test_tls_checks_the_certificate_against_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        (
            "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=api.invalid "
            f"-addext subjectAltName=DNS:api.invalid -keyout {key} -out {cert}"
        ).split(),
        check=True,
        capture_output=True,
    )
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(cert, key)
    async with serving(recorder([]), server) as port:

        async def status(host: str) -> int:
            client = SafeHttpClient(policy(host, port), resolver=answering("127.0.0.1"))
            return (await client.request("GET", f"https://{host}:{port}/")).status_code

        with pytest.raises(SkillError):  # a private CA nobody trusts yet
            await status("api.invalid")
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        assert await status("api.invalid") == 200
        with pytest.raises(SkillError) as info:
            await status("other.invalid")
    assert info.value.code is SkillErrorCode.UPSTREAM_UNAVAILABLE
    assert not info.value.maybe_executed


async def trickle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Never silent long enough for a read timeout, never done."""
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
    try:
        while True:
            writer.write(b" ")
            await writer.drain()
            await asyncio.sleep(0.05)
    except ConnectionError:
        writer.close()


async def test_a_trickling_api_is_cut_off_and_may_have_executed_the_call() -> None:
    async with serving(trickle) as port:
        client = SafeHttpClient(
            policy("api.invalid", port, timeout_s=0.3), resolver=answering("127.0.0.1")
        )
        started = time.monotonic()
        with pytest.raises(SkillError) as info:
            await client.request("POST", f"http://api.invalid:{port}/")
    assert time.monotonic() - started < 2
    assert info.value.code is SkillErrorCode.TIMEOUT and info.value.maybe_executed


async def test_a_slow_name_lookup_counts_and_sends_nothing() -> None:
    async def slow(_host: str, _port: int) -> list[str]:
        await asyncio.sleep(5)
        return ["127.0.0.1"]

    client = SafeHttpClient(policy("api.invalid", 80, timeout_s=0.1), resolver=slow)
    with pytest.raises(SkillError) as info:
        await client.request("POST", "http://api.invalid/")
    assert info.value.code is SkillErrorCode.TIMEOUT and not info.value.maybe_executed


async def test_a_trickling_model_server_is_cut_off() -> None:
    async with serving(trickle) as port:
        http = HttpModelClient("the model server", f"http://127.0.0.1:{port}", timeout_s=0.3)
        started = time.monotonic()
        with pytest.raises(ModelUnavailableError, match="in time"):
            await http.post("/v1/chat/completions", {})
    assert time.monotonic() - started < 2
