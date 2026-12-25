"""End-to-end check of a deployed stack through its web server (standard library only).

    python deployment/ci/smoke.py http://127.0.0.1:3000

Signs in as development users, runs one approved write, and checks what must not be reachable.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any

BASE = sys.argv[1].rstrip("/")


def call(method: str, path: str, token: str = "", body: Any = None) -> tuple[int, Any, Any]:
    request = urllib.request.Request(  # noqa: S310 - fixed http(s) base from the command line
        BASE + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}
        | ({"Authorization": f"Bearer {token}"} if token else {}),
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            raw, status, headers = response.read(), response.status, response.headers
    except urllib.error.HTTPError as exc:
        raw, status, headers = exc.read(), exc.code, exc.headers
    try:
        return status, json.loads(raw), headers
    except ValueError:
        return status, raw.decode(errors="replace"), headers


def login(user: str) -> str:
    status, body, _ = call("POST", "/api/v1/auth/dev-token", body={"subject": user})
    check(status == 200, f"{user} signs in", body)
    return str(body["access_token"])


def check(ok: bool, what: str, detail: Any = "") -> None:
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        print(detail)
        raise SystemExit(1)


status, page, headers = call("GET", "/chat")
check(status == 200 and '<div id="root">' in page, "web app is served", page)
csp = headers.get("Content-Security-Policy", "")
check("unsafe-inline" not in csp and "frame-ancestors 'none'" in csp, "strict CSP", csp)
check(call("GET", "/actuator/prometheus")[0] == 404, "actuator is not public")
check(call("GET", "/internal/v1/runs")[1].startswith("<!doctype"), "agent API is not public")

alice, priya = login("alice"), login("priya")
status, run, _ = call(
    "POST",
    "/api/v1/runs",
    alice,
    {"query": "Create a payment of ₹750 for customer cust_acm0002"},
)
check(run.get("status") == "AWAITING_APPROVAL", "a write waits for approval", run)
path = f"/api/v1/runs/{run['run_id']}/approve"
decision = {"action_hash": run["pending_approval"]["action_hash"]}
check(call("POST", path, alice, decision)[0] == 403, "the requester cannot approve")
status, done, _ = call("POST", path, priya, decision)
check(status == 200 and done["status"] == "COMPLETED", "the approved write is executed", done)
events = urllib.request.Request(  # noqa: S310
    f"{BASE}/api/v1/runs/{run['run_id']}/events", headers={"Authorization": f"Bearer {alice}"}
)
with urllib.request.urlopen(events, timeout=30) as stream:  # noqa: S310
    check("event: status" in stream.read().decode(), "events are streamed")

document = {
    "openapi": "3.1.0",
    "info": {"title": "Ledger API", "version": "1"},
    "paths": {"/ledger/entries": {"get": {"operationId": "listEntries", "responses": {}}}},
}
root, gina = login("root"), login("gina")
status, report, _ = call(
    "PUT", "/api/v1/api-specs/ledger", root, {"document": json.dumps(document)}
)
check(status == 200 and report["revision"] >= 1, "an API is published", report)
check(call("GET", "/api/v1/apis/listEntries", gina)[0] == 404, "another tenant cannot see it")
