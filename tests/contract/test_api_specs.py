"""Publishing API descriptions: isolation between tenants, validation, revisions, use."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from ai.api.platform_app import PlatformConfig, create_platform_app
from ai.api.specs import SpecRegistry
from ai.bootstrap import Settings
from ai.knowledge.openapi import SpecError, load_spec, review_spec
from ai.storage.sql_store import SqlRuntimeStore
from tests.contract.openapi_contract import Contract
from tests.support import Harness, build_harness

CONTRACT = Contract("platform-api.yaml")


def document(**changes: Any) -> dict[str, Any]:
    """A small billing API. The sandbox gateway answers 404 for it, which is an answer."""
    doc: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Billing API", "version": "2024-01-01"},
        "paths": {
            "/billing/invoices/{invoice_id}": {
                "get": {
                    "operationId": "getInvoice",
                    "summary": "Get an invoice",
                    "parameters": [
                        {
                            "name": "invoice_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {"200": {"description": "The invoice"}},
                }
            },
            "/billing/invoices": {
                "post": {
                    "operationId": "issueInvoice",
                    "summary": "Issue an invoice",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["account", "lines"],
                                    "properties": {
                                        "account": {"type": "string"},
                                        "lines": {"type": "integer", "minimum": 1},
                                        "note": {"type": "string", "nullable": True},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"201": {"description": "Issued"}},
                }
            },
        },
    }
    return {**doc, **changes}


@pytest.fixture
def harness() -> Harness:
    return build_harness()


@pytest.fixture
def client(harness: Harness) -> TestClient:
    return TestClient(create_platform_app(harness.services, PlatformConfig(token_key=b"p" * 32)))


def call(client: TestClient, user: str, method: str, path: str, **kw: Any) -> Any:
    token = client.post("/api/v1/auth/dev-token", json={"subject": user}).json()["access_token"]
    response = client.request(
        method, f"/api/v1{path}", headers={"Authorization": f"Bearer {token}"}, **kw
    )
    return CONTRACT.check(response)


def publish(client: TestClient, user: str = "root", doc: Any = None, **kw: Any) -> Any:
    body = {"document": json.dumps(doc or document())}
    return call(client, user, "PUT", "/api-specs/billing", json=body, **kw)


def test_a_published_api_is_found_and_called_by_its_own_tenant_only(client: TestClient) -> None:
    assert publish(client).json()["revision"] == 1
    assert call(client, "alice", "GET", "/apis/getInvoice").status_code == 200
    hits = call(client, "alice", "GET", "/apis/search", params={"q": "get an invoice"}).json()
    assert hits["results"][0]["operation_id"] == "getInvoice"
    # globex sees neither the operation nor that it exists.
    assert call(client, "gina", "GET", "/apis/getInvoice").status_code == 404
    other = call(client, "gina", "GET", "/apis/search", params={"q": "get an invoice"}).json()
    assert "getInvoice" not in json.dumps(other)
    assert "billing" not in json.dumps(call(client, "gina", "GET", "/api-specs").json())
    assert call(client, "gina", "GET", "/api-specs/billing").status_code == 404


def test_requests_on_an_onboarded_api_bind_the_values_the_user_names(client: TestClient) -> None:
    publish(client)
    ask = {"query": "Issue an invoice", "environment": "sandbox"}
    run = call(client, "alice", "POST", "/runs", json=ask).json()
    assert run["status"] == "NEEDS_CLARIFICATION"
    assert run["missing_fields"] == ["body.account", "body.lines"]
    answer = {"message": 'account = "ACC 7", lines = 3'}
    run = call(client, "alice", "POST", f"/runs/{run['run_id']}/clarify", json=answer).json()
    assert run["status"] == "AWAITING_APPROVAL"
    assert "/billing/invoices" in run["pending_approval"]["summary"]
    done = call(
        client,
        "alice",
        "POST",
        "/runs",
        json={"query": "Get the invoice with invoice_id: INV-9.", "environment": "sandbox"},
    ).json()
    assert "/billing/invoices/INV-9" in json.dumps(done)


def test_only_apis_manage_may_change_and_every_change_is_audited(client: TestClient) -> None:
    assert publish(client, "alice").status_code == 403
    publish(client)
    assert call(client, "alice", "DELETE", "/api-specs/billing").status_code == 403
    publish(client, doc=document(paths={}))
    events = call(client, "root", "GET", "/audit").json()["events"]
    changes = [(e["skill_id"], e["outcome"]) for e in events if e["skill_id"].startswith("apis.")]
    assert changes == [("apis.publish", "failed"), ("apis.publish", "succeeded")]


def test_revisions_restore_and_remove(client: TestClient) -> None:
    publish(client)
    assert publish(client).json()["published"] is False  # the same document
    smaller = document()
    del smaller["paths"]["/billing/invoices"]
    assert publish(client, doc=smaller).json()["revision"] == 2
    assert call(client, "alice", "GET", "/apis/issueInvoice").status_code == 404
    restored = call(
        client, "root", "POST", "/api-specs/billing/restore", json={"revision": 1}
    ).json()
    assert [(r["revision"], r["active"]) for r in restored["revisions"]] == [(2, False), (1, True)]
    assert call(client, "alice", "GET", "/apis/issueInvoice").status_code == 200
    missing = call(client, "root", "POST", "/api-specs/billing/restore", json={"revision": 9})
    assert missing.status_code == 404
    assert call(client, "root", "DELETE", "/api-specs/billing").json()["removed"] is True
    assert call(client, "alice", "GET", "/apis/issueInvoice").status_code == 404
    assert call(client, "root", "DELETE", "/api-specs/billing").status_code == 404


def test_a_dry_run_checks_without_publishing(client: TestClient) -> None:
    report = publish(client, params={"dry_run": "true"}).json()
    assert report["published"] is False
    assert any("Idempotency-Key" in w for w in report["warnings"])
    assert call(client, "alice", "GET", "/apis/getInvoice").status_code == 404


def _with_path(path: str) -> dict[str, Any]:
    return document(paths={path: {"get": {"operationId": "x", "responses": {}}}})


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        (document(openapi="2.0"), "OpenAPI 3"),
        (document(paths={}), "no operations"),
        (_with_path("/billing/../admin"), "not a plain path"),
        (_with_path("/billing/%2e%2e/admin"), "not a plain path"),
        (_with_path("//evil.example"), "not a plain path"),
        (_with_path("/billing/{id}"), "undeclared path parameters"),
        (document(paths={"/a": {"get": {"operationId": "createPayment"}}}), "already used"),
        (document(paths={"/a": {"get": {"operationId": "a/b"}}}), "needs an operationId"),
        (document(paths=[1]), "OpenAPI structure"),
    ],
)
def test_unsafe_or_broken_documents_are_refused(client: TestClient, doc: Any, message: str) -> None:
    response = publish(client, doc=doc)
    assert response.status_code == 400
    assert message in response.json()["message"]


def test_a_tenant_publishes_only_below_its_own_gateway_paths(harness: Harness) -> None:
    harness.services.settings.api_paths = {"acme": ["/billing/"], "globex": ["/ledger/"]}
    client = TestClient(create_platform_app(harness.services, PlatformConfig(token_key=b"p" * 32)))
    assert publish(client).status_code == 200
    registry = SpecRegistry(harness.services)
    for tenant in ("globex", "initech"):
        with pytest.raises(Exception, match=r"may only publish /ledger/|no gateway paths"):
            registry.check(tenant, "billing", json.dumps(document()))


def test_another_process_notices_changes_and_restarts_keep_them(tmp_path: Path) -> None:
    def process() -> tuple[Harness, SpecRegistry]:
        h = build_harness()
        h.services.state = SqlRuntimeStore.open(str(tmp_path / "state.db"))
        return h, SpecRegistry(h.services)

    a, publisher = process()
    b, reader = process()
    publisher.publish(
        a.ctx(subject="root").principal, "billing", json.dumps(document()), dry_run=False
    )
    assert b.services.catalog.get("getInvoice", tenant_id="acme") is None
    reader.refresh()
    assert b.services.catalog.get("getInvoice", tenant_id="acme")
    c, _ = process()
    assert c.services.catalog.get("getInvoice", tenant_id="acme")


def test_references_cannot_multiply_into_a_huge_document() -> None:
    schemas: dict[str, Any] = {"s0": {"type": "string"}}
    for i in range(1, 8):
        ref = {"$ref": f"#/components/schemas/s{i - 1}"}
        schemas[f"s{i}"] = {"properties": {f"p{n}": ref for n in range(30)}}
    body = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/s7"}}}}
    doc = document(paths={"/a": {"post": {"operationId": "a", "requestBody": body}}})
    with pytest.raises(SpecError, match="too large"):
        load_spec({**doc, "components": {"schemas": schemas}}, api_id="bomb")


def test_schemas_are_checked_and_3_0_is_translated() -> None:
    spec = load_spec(document(), api_id="billing")
    issue = next(o for o in spec.operations if o.operation_id == "issueInvoice")
    assert issue.request_body_schema
    assert issue.request_body_schema["properties"]["note"]["type"] == ["string", "null"]
    for bad, why in (({"type": "sting"}, "not valid"), ({"pattern": "(a+)+$"}, "too long")):
        doc = document()
        doc["paths"]["/billing/invoices/{invoice_id}"]["get"]["parameters"][0]["schema"] = bad
        problems, _ = review_spec(load_spec(doc, api_id="b"), allowed_paths=["/"])
        assert why in problems[0]


def test_production_has_no_bundled_apis_or_docs_and_no_open_paths() -> None:
    settings = Settings.from_env({"COPILOT_RUNTIME_MODE": "production"})
    assert (settings.spec_paths, settings.public_docs_dir, settings.api_paths) == ([], None, {})
    paths = Settings.from_env({"COPILOT_API_PATHS": '{"acme": ["/billing/"]}'}).api_paths
    assert paths == {"acme": ["/billing/"]}
    with pytest.raises(ValueError, match="COPILOT_API_PATHS"):
        Settings.from_env({"COPILOT_API_PATHS": '{"acme": ["/billing"]}'})
