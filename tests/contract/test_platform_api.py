"""Platform API behaviour + contract conformance (contracts/openapi/platform-api.yaml)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx
import jwt
import pytest
from starlette.testclient import TestClient

from ai.agent.orchestrator import InMemoryCheckpointStore
from ai.api.platform_app import (
    PLATFORM_AUDIENCE,
    PLATFORM_ISSUER,
    PlatformConfig,
    create_platform_app,
)
from tests.contract import spring_target
from tests.contract.openapi_contract import Contract
from tests.support import Harness, build_harness

CONTRACT = Contract("platform-api.yaml")
KEY = b"p" * 32
WRITE = "Create a payment of ₹750 for customer cust_acm0002"


_SPRING_SKIP = spring_target.unavailable_reason()
TARGETS = [
    "python",
    pytest.param(
        "spring",
        marks=pytest.mark.skipif(_SPRING_SKIP is not None, reason=_SPRING_SKIP or ""),
    ),
]


@pytest.fixture(scope="module", params=TARGETS)
def env(request: pytest.FixtureRequest) -> Iterator[tuple[TestClient, Harness]]:
    """The same contract tests run against each implementation of platform-api.yaml.

    ``python`` is the in-process reference facade; ``spring`` is the Spring Boot backend started
    as a real process with PostgreSQL and the agent service behind it.
    """
    CONTRACT.covered.clear()  # coverage is asserted per implementation
    if request.param == "python":
        h = build_harness()
        app = create_platform_app(
            h.services, PlatformConfig(token_key=KEY, run_store=InMemoryCheckpointStore())
        )
        with TestClient(app) as client:
            yield client, h
    else:
        with spring_target.spring_stack() as (client, h):
            yield client, h  # type: ignore[misc]


def call(
    client: TestClient, method: str, path: str, token: str | None = None, **kw: Any
) -> httpx.Response:
    headers = kw.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return CONTRACT.check(client.request(method, path, headers=headers, **kw))


def login(client: TestClient, subject: str) -> str:
    response = call(client, "POST", "/api/v1/auth/dev-token", json={"subject": subject})
    assert response.status_code == 200
    return str(response.json()["access_token"])


def test_sign_in_configuration_is_public(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    config = call(client, "GET", "/api/v1/auth/config").json()
    assert config["mode"] == "dev" and "sandbox" in config["environments"]


def test_health_and_identity(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    assert call(client, "GET", "/api/v1/health").json()["status"] == "UP"
    unauth = call(client, "GET", "/api/v1/me")
    assert unauth.status_code == 401 and unauth.headers["WWW-Authenticate"] == "Bearer"
    assert (
        call(client, "POST", "/api/v1/auth/dev-token", json={"subject": "mallory"}).status_code
        == 403
    )
    me = call(client, "GET", "/api/v1/me", login(client, "alice")).json()
    assert me == {"subject": "alice", "tenant_id": "acme", "roles": ["developer"]}


def test_request_id_is_echoed_or_generated(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    r = call(client, "GET", "/api/v1/health", headers={"X-Request-Id": "req-abcdef123"})
    assert r.headers["X-Request-Id"] == "req-abcdef123"
    bad = call(client, "GET", "/api/v1/me", headers={"X-Request-Id": "<script>"})
    assert (
        bad.headers["X-Request-Id"].startswith("req_")
        and bad.json()["requestId"] == bad.headers["X-Request-Id"]
    )


@pytest.mark.parametrize(
    "token_factory",
    [
        lambda: jwt.encode(
            {
                "sub": "alice",
                "tenant_id": "acme",
                "roles": ["admin"],
                "iss": PLATFORM_ISSUER,
                "aud": PLATFORM_AUDIENCE,
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            b"x" * 32,
            algorithm="HS256",
        ),
        lambda: jwt.encode(
            {
                "sub": "alice",
                "tenant_id": "acme",
                "roles": ["admin"],
                "iss": PLATFORM_ISSUER,
                "aud": PLATFORM_AUDIENCE,
                "iat": int(time.time()) - 7200,
                "exp": int(time.time()) - 3600,
            },
            KEY,
            algorithm="HS256",
        ),
        lambda: jwt.encode(
            {
                "sub": "alice",
                "tenant_id": "acme",
                "roles": ["admin"],
                "iss": PLATFORM_ISSUER,
                "aud": "copilot-agent",
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            KEY,
            algorithm="HS256",
        ),
        lambda: jwt.encode(
            {
                "sub": "alice",
                "tenant_id": "acme",
                "roles": ["admin"],
                "iss": PLATFORM_ISSUER,
                "aud": PLATFORM_AUDIENCE,
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            None,
            algorithm="none",
        ),
        lambda: jwt.encode(
            {
                "sub": "alice",
                "iss": PLATFORM_ISSUER,
                "aud": PLATFORM_AUDIENCE,
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            KEY,
            algorithm="HS256",
        ),
        lambda: jwt.encode(
            {
                "sub": "alice",
                "tenant_id": "acme",
                "roles": ["admin"],
                "iss": PLATFORM_ISSUER,
                "aud": PLATFORM_AUDIENCE,
                "iat": int(time.time()),
                "exp": int(time.time()) + 999_999,
            },
            KEY,
            algorithm="HS256",
        ),
    ],
    ids=[
        "forged-key",
        "expired",
        "wrong-audience",
        "alg-none",
        "missing-claims",
        "lifetime-too-long",
    ],
)
def test_bad_tokens_are_rejected(env: tuple[TestClient, Harness], token_factory: Any) -> None:
    client, _ = env
    assert call(client, "GET", "/api/v1/me", token_factory()).status_code == 401


def test_catalog_endpoints(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    token = login(client, "vic")  # viewer: catalog read is allowed
    skills = call(client, "GET", "/api/v1/skills", token).json()["skills"]
    assert {s["id"] for s in skills} >= {"api.search", "api.call.write"}
    hits = call(
        client, "GET", "/api/v1/apis/search", token, params={"q": "refund a payment", "limit": 3}
    ).json()
    assert hits["results"][0]["operation_id"] == "refundPayment"
    op = call(client, "GET", "/api/v1/apis/createPayment", token).json()
    assert op["required_scopes"] == ["payments:write"] and op["side_effect"] == "WRITE"
    assert call(client, "GET", "/api/v1/apis/doesNotExist", token).status_code == 404
    assert call(client, "GET", "/api/v1/apis/search", token, params={"q": ""}).status_code == 400


def test_validation_and_size_limits(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    token = login(client, "alice")
    assert (
        call(
            client,
            "POST",
            "/api/v1/runs",
            token,
            json={"query": "x", "principal": {"roles": ["admin"]}},
        ).status_code
        == 400
    )
    assert call(client, "POST", "/api/v1/runs", token, json={"query": ""}).status_code == 400
    big = call(
        client,
        "POST",
        "/api/v1/runs",
        token,
        content=b'{"query":"' + b"a" * 70_000 + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert big.status_code == 413


def test_run_approve_flow(env: tuple[TestClient, Harness]) -> None:
    client, h = env
    alice, priya = login(client, "alice"), login(client, "priya")
    before = len(h.app.state.sandbox.tenant("acme").payments)
    run = call(client, "POST", "/api/v1/runs", alice, json={"query": WRITE}).json()
    assert (
        run["status"] == "AWAITING_APPROVAL" and run["pending_approval"]["environment"] == "sandbox"
    )
    run_id, action = run["run_id"], run["pending_approval"]["action_hash"]

    pending = call(
        client, "GET", "/api/v1/runs", priya, params={"status": "AWAITING_APPROVAL"}
    ).json()["runs"]
    assert run_id in {r["run_id"] for r in pending}

    # The requester (developer) cannot approve; a mismatched hash is a conflict.
    assert (
        call(
            client, "POST", f"/api/v1/runs/{run_id}/approve", alice, json={"action_hash": action}
        ).status_code
        == 403
    )
    assert (
        call(
            client, "POST", f"/api/v1/runs/{run_id}/approve", priya, json={"action_hash": "0" * 64}
        ).status_code
        == 409
    )
    assert len(h.app.state.sandbox.tenant("acme").payments) == before

    done = call(
        client, "POST", f"/api/v1/runs/{run_id}/approve", priya, json={"action_hash": action}
    ).json()
    assert done["status"] == "COMPLETED" and "HTTP 201" in done["message"]
    assert {e["kind"] for e in done["timeline"]} >= {
        "created",
        "intent",
        "tool_call",
        "resumed",
        "approved",
    }
    assert len(h.app.state.sandbox.tenant("acme").payments) == before + 1
    assert (
        call(
            client, "POST", f"/api/v1/runs/{run_id}/approve", priya, json={"action_hash": action}
        ).status_code
        == 409
    )
    assert call(client, "GET", f"/api/v1/runs/{run_id}", alice).json()["status"] == "COMPLETED"


def test_reject_flow(env: tuple[TestClient, Harness]) -> None:
    client, h = env
    alice, priya, vic = login(client, "alice"), login(client, "priya"), login(client, "vic")
    before = len(h.app.state.sandbox.tenant("acme").payments)
    run = call(client, "POST", "/api/v1/runs", alice, json={"query": WRITE}).json()
    assert (
        call(client, "POST", f"/api/v1/runs/{run['run_id']}/reject", vic, json={}).status_code
        == 404  # a colleague's run is not visible to a viewer
    )
    rejected = call(
        client, "POST", f"/api/v1/runs/{run['run_id']}/reject", priya, json={"reason": "not today"}
    ).json()
    assert rejected["status"] == "REJECTED" and rejected["pending_approval"] is None
    assert len(h.app.state.sandbox.tenant("acme").payments) == before


def test_runs_are_visible_to_their_requester_and_to_approvers(
    env: tuple[TestClient, Harness],
) -> None:
    client, _ = env
    alice, priya, vic = login(client, "alice"), login(client, "priya"), login(client, "vic")
    run_id = call(client, "POST", "/api/v1/runs", alice, json={"query": WRITE}).json()["run_id"]
    for token, visible in ((alice, True), (priya, True), (vic, False)):
        got = call(client, "GET", f"/api/v1/runs/{run_id}", token)
        listed = call(client, "GET", "/api/v1/runs", token).json()["runs"]
        assert got.status_code == (200 if visible else 404)
        assert (run_id in {r["run_id"] for r in listed}) is visible
    with client.stream(
        "GET", f"/api/v1/runs/{run_id}/events", headers={"Authorization": f"Bearer {vic}"}
    ) as stream:
        stream.read()
    assert CONTRACT.check(stream).status_code == 404


SPEC = """
openapi: 3.1.0
info: {title: Billing API, version: "1.0"}
paths:
  /billing/invoices:
    get: {operationId: OPERATION, summary: List invoices, responses: {"200": {description: ok}}}
"""


def test_publishing_api_descriptions(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    admin, alice, gina = (login(client, u) for u in ("root", "alice", "gina"))
    base = "/api/v1/api-specs"

    def put(token: str, api: str, op: str, **kw: Any) -> httpx.Response:
        body = {"document": SPEC.replace("OPERATION", op)}
        return call(client, "PUT", f"{base}/{api}", token, json=body, **kw)

    assert put(alice, "billing", "listInvoices").status_code == 403
    assert put(admin, "billing", "createPayment").json()["code"] == "INVALID_SPEC"
    check = put(admin, "billing", "listInvoices", params={"dry_run": "true"}).json()
    assert (check["published"], check["revision"]) == (False, None)
    assert put(admin, "billing", "listInvoices").json()["revision"] == 1
    assert put(admin, "billing", "listAllInvoices").json()["revision"] == 2
    assert call(client, "GET", "/api/v1/apis/listAllInvoices", alice).status_code == 200
    assert call(client, "GET", "/api/v1/apis/listAllInvoices", gina).status_code == 404
    listed = call(client, "GET", base, alice).json()["specs"]
    assert {s["scope"] for s in listed} == {"tenant", "shared"}
    call(client, "POST", f"{base}/billing/restore", admin, json={"revision": 1})
    revisions = call(client, "GET", f"{base}/billing", admin).json()["revisions"]
    assert [r["active"] for r in revisions] == [False, True]
    assert call(client, "GET", f"{base}/unknown", admin).status_code == 404
    assert call(client, "DELETE", f"{base}/billing", admin).json()["removed"] is True
    # Larger than any other endpoint accepts.
    body = {"document": SPEC.replace("OPERATION", "listInvoices") + "# " + "x" * 200_000}
    assert call(client, "PUT", f"{base}/billing", admin, json=body).status_code == 200
    assert call(client, "DELETE", f"{base}/billing", admin).status_code == 200


def test_nobody_approves_their_own_write_and_the_audit_trail_shows_it(
    env: tuple[TestClient, Harness],
) -> None:
    client, h = env
    root, priya = login(client, "root"), login(client, "priya")
    before = len(h.app.state.sandbox.tenant("acme").payments)
    run = call(client, "POST", "/api/v1/runs", root, json={"query": WRITE}).json()
    path = f"/api/v1/runs/{run['run_id']}/approve"
    body = {"action_hash": run["pending_approval"]["action_hash"]}
    assert call(client, "POST", path, root, json=body).status_code == 403
    assert len(h.app.state.sandbox.tenant("acme").payments) == before
    assert call(client, "POST", path, priya, json=body).json()["status"] == "COMPLETED"

    assert call(client, "GET", "/api/v1/audit", priya).status_code == 403
    assert call(client, "GET", "/api/v1/audit", root, params={"limit": 0}).status_code == 400
    page = call(client, "GET", "/api/v1/audit", root, params={"run_id": run["run_id"]}).json()
    write = page["events"][0]
    assert write["outcome"] == "succeeded" and write["skill_id"] == "api.call.write"
    assert write["subject"] == "root" and write["approver"] == "priya"


def test_conversations_and_clarification(env: tuple[TestClient, Harness]) -> None:
    client, h = env
    alice, priya, gina = login(client, "alice"), login(client, "priya"), login(client, "gina")
    vic = login(client, "vic")  # same tenant as alice, viewer role
    conv = call(client, "POST", "/api/v1/conversations", alice).json()
    cid = conv["conversation_id"]
    assert conv["runs"] == []
    # Another tenant's conversation is indistinguishable from a missing one.
    assert call(client, "GET", f"/api/v1/conversations/{cid}", gina).status_code == 404
    assert (
        call(
            client,
            "POST",
            "/api/v1/runs",
            gina,
            json={"query": "list orders", "conversation_id": cid},
        ).status_code
        == 404
    )
    # Conversations are private to their creator, not just the tenant: earlier turns reach
    # the model and ground values, so a colleague can neither read nor post into one.
    assert call(client, "GET", f"/api/v1/conversations/{cid}", vic).status_code == 404
    assert (
        call(
            client,
            "POST",
            "/api/v1/runs",
            vic,
            json={"query": "list orders", "conversation_id": cid},
        ).status_code
        == 404
    )
    missing = "conv_" + "0" * 16
    assert call(client, "GET", f"/api/v1/conversations/{missing}", alice).status_code == 404

    asked = call(
        client,
        "POST",
        "/api/v1/runs",
        alice,
        json={"query": "Create a payment for customer cust_acm0002", "conversation_id": cid},
    ).json()
    assert asked["status"] == "NEEDS_CLARIFICATION" and asked["conversation_id"] == cid
    assert {"body.amount", "body.currency"} <= set(asked["missing_fields"])
    # Clarifying a run that is not waiting is a conflict; unknown/foreign runs are 404.
    assert (
        call(
            client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", gina, json={"message": "x"}
        ).status_code
        == 404
    )
    # Only the requester answers: the answer grounds values and the run keeps the
    # requester's permissions, so a viewer must not be able to supply an amount.
    assert (
        call(
            client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", vic, json={"message": "₹9"}
        ).status_code
        == 404
    )
    assert (  # an approver can see the run, but still not answer for the requester
        call(
            client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", priya, json={"message": "₹9"}
        ).status_code
        == 403
    )
    before = len(h.app.state.sandbox.tenant("acme").payments)
    paused = call(
        client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", alice, json={"message": "₹500"}
    ).json()
    assert paused["run_id"] == asked["run_id"] and paused["status"] == "AWAITING_APPROVAL"
    assert '"amount": 50000' in paused["pending_approval"]["summary"]
    assert len(h.app.state.sandbox.tenant("acme").payments) == before
    again = call(
        client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", alice, json={"message": "₹500"}
    )
    assert again.status_code == 409
    done = call(
        client,
        "POST",
        f"/api/v1/runs/{asked['run_id']}/approve",
        priya,
        json={"action_hash": paused["pending_approval"]["action_hash"]},
    ).json()
    assert done["status"] == "COMPLETED" and "HTTP 201" in done["message"]
    listed = call(client, "GET", f"/api/v1/conversations/{cid}", alice).json()
    assert [r["run_id"] for r in listed["runs"]] == [asked["run_id"]]
    assert (
        call(client, "POST", f"/api/v1/runs/{asked['run_id']}/clarify", alice, json={}).status_code
        == 400
    )


def test_async_run_and_event_stream(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    alice, gina = login(client, "alice"), login(client, "gina")
    headers = {"Authorization": f"Bearer {alice}"}
    accepted = call(
        client,
        "POST",
        "/api/v1/runs",
        alice,
        params={"mode": "async"},
        json={"query": "which API lists customers?"},
    )
    assert accepted.status_code == 202
    run_id = accepted.json()["run_id"]
    assert (
        call(
            client, "POST", "/api/v1/runs", alice, params={"mode": "bogus"}, json={"query": "x"}
        ).status_code
        == 400
    )

    def stream(token_headers: dict[str, str], **extra: str) -> httpx.Response:
        with client.stream(
            "GET", f"/api/v1/runs/{run_id}/events", headers={**token_headers, **extra}
        ) as r:
            r.read()
        return CONTRACT.check(r)

    full = stream(headers)
    assert full.status_code == 200 and full.headers["content-type"].startswith("text/event-stream")
    names = [ln.split(": ", 1)[1] for ln in full.text.splitlines() if ln.startswith("event: ")]
    assert names[0] == "created" and "intent" in names and names[-1] == "status"
    assert '"status": "COMPLETED"' in full.text
    after_two = stream(headers, **{"Last-Event-ID": "2"})
    assert after_two.text.startswith("id: 3\n") and after_two.text.endswith("\n\n")
    assert len(after_two.text.split("\n\n")) == len(full.text.split("\n\n")) - 2
    assert call(client, "GET", f"/api/v1/runs/{run_id}", alice).json()["status"] == "COMPLETED"
    foreign = stream({"Authorization": f"Bearer {gina}"})
    assert foreign.status_code == 404


def test_full_model_queue_is_429_with_retry_after() -> None:
    from ai.models.base import ScriptedModelProvider
    from ai.models.limiter import FairLimiter, LimitedProvider

    h = build_harness()
    limiter = FairLimiter(concurrency=1, max_queue=0, typical_call_s=5)
    limiter._active = 1  # the model is occupied by someone else
    h.services.llm = LimitedProvider(ScriptedModelProvider([]), limiter)
    app = create_platform_app(
        h.services, PlatformConfig(token_key=KEY, run_store=InMemoryCheckpointStore())
    )
    with TestClient(app) as client:
        token = login(client, "alice")
        for mode in ("sync", "async"):
            busy = call(
                client,
                "POST",
                "/api/v1/runs",
                token,
                params={"mode": mode},
                json={"query": "which API lists customers?"},
            )
            assert busy.status_code == 429 and busy.json()["code"] == "MODEL_BUSY"
            assert int(busy.headers["Retry-After"]) >= 5
        assert call(client, "GET", "/api/v1/runs", token).json()["runs"] == []


def test_tenant_isolation(env: tuple[TestClient, Harness]) -> None:
    client, _ = env
    alice, gina = login(client, "alice"), login(client, "gina")
    run = call(
        client, "POST", "/api/v1/runs", alice, json={"query": "which API lists customers?"}
    ).json()
    assert run["status"] == "COMPLETED"
    assert call(client, "GET", f"/api/v1/runs/{run['run_id']}", gina).status_code == 404
    assert run["run_id"] not in {
        r["run_id"] for r in call(client, "GET", "/api/v1/runs", gina).json()["runs"]
    }
    assert call(client, "GET", "/api/v1/runs/run_0000000000000000", alice).status_code == 404
    assert call(client, "GET", "/api/v1/runs", alice, params={"status": "BOGUS"}).status_code == 400


def test_every_documented_operation_was_exercised(env: tuple[TestClient, Harness]) -> None:
    # Runs last for each implementation (pytest preserves definition order within a param).
    assert CONTRACT.operations() - CONTRACT.covered == set()
