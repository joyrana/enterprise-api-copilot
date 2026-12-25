"""The Spring platform under many open event streams, its metrics port, and trace propagation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from tests.contract import spring_target

SKIP = spring_target.unavailable_reason()
STREAMS = 300
TRACE = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


@pytest.mark.skipif(SKIP is not None, reason=str(SKIP))
def test_open_streams_do_not_block_other_requests() -> None:
    finish = asyncio.Event()
    traces: list[str | None] = []

    async def run(request: Request) -> Response:
        traces.append(request.headers.get("traceparent"))
        return JSONResponse({"run_id": request.path_params["run_id"], "status": "RUNNING"})

    async def events(request: Request) -> Response:
        async def frames() -> AsyncIterator[str]:
            yield "event: started\ndata: {}\n\n"
            await finish.wait()
            yield "event: status\ndata: {}\n\n"

        return StreamingResponse(frames(), media_type="text/event-stream")

    async def release(request: Request) -> Response:
        finish.set()
        return JSONResponse({"skills": []})

    agent = Starlette(
        routes=[
            Route("/internal/v1/runs/{run_id}", run),
            Route("/internal/v1/runs/{run_id}/events", events),
            Route("/internal/v1/skills", release),
        ]
    )
    with spring_target.spring_stack(agent_app=agent) as (client, _):
        base = str(client.base_url)
        token = client.post("/api/v1/auth/dev-token", json={"subject": "alice"}).json()
        headers = {"Authorization": f"Bearer {token['access_token']}", "traceparent": TRACE}

        async def scenario() -> None:
            started = asyncio.Semaphore(0)
            limits = httpx.Limits(max_connections=None)
            async with httpx.AsyncClient(
                base_url=base, headers=headers, timeout=60, limits=limits
            ) as http:

                async def follow() -> str:
                    url = "/api/v1/runs/run_0123456789abcdef/events"
                    async with http.stream("GET", url) as response:
                        assert response.status_code == 200
                        text = ""
                        async for part in response.aiter_text():
                            if not text:
                                started.release()
                            text += part
                        return text

                followers = [asyncio.create_task(follow()) for _ in range(STREAMS)]
                delivered = 0  # every stream delivers while all the others are open
                while delivered < STREAMS:
                    waiting = asyncio.ensure_future(started.acquire())
                    done, _ = await asyncio.wait(
                        [waiting, *followers], timeout=30, return_when=asyncio.FIRST_COMPLETED
                    )
                    for ended in done - {waiting}:
                        pytest.fail(f"after {delivered} streams: {ended.exception()!r}")
                    if waiting not in done:
                        pytest.fail(f"only {delivered} of {STREAMS} streams delivered anything")
                    delivered += 1
                before = time.perf_counter()
                answer = await http.get("/api/v1/runs/run_0123456789abcdef")
                assert answer.status_code == 200 and time.perf_counter() - before < 2
                await http.get("/api/v1/skills")
                texts = await asyncio.gather(*followers)
                assert all("event: status" in t for t in texts)

        asyncio.run(scenario())
        assert set(traces) == {TRACE}
        for path in ("/livez", "/readyz"):
            assert client.get(path).json() == {"status": "UP"}
        management = base.rsplit(":", 1)[0] + ":" + client.headers["X-Test-Management-Port"]
        metrics = httpx.get(f"{management}/actuator/prometheus")
        assert metrics.status_code == 200 and "http_server_requests_seconds_count" in metrics.text
        assert client.get("/actuator/prometheus").status_code == 404
        assert httpx.get(f"{management}/api/v1/me").status_code in (401, 404)
