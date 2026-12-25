"""Metrics of the agent service, exported traces, and the files that use them."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.testclient import TestClient

from ai import telemetry
from ai.agent.contracts import RunState, RunStatus
from ai.api.agent_app import create_agent_app, service_authority
from ai.metrics import render
from ai.telemetry import Telemetry, parse_traceparent, trace_scope
from skills.runtime.contracts import Principal
from tests.conftest import OpenStore
from tests.support import build_harness

ROOT = Path(__file__).resolve().parents[2]
KEY = b"s" * 40
ALICE = Principal(subject="alice", tenant_id="acme", roles=frozenset({"developer"}))
PARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_metrics_cover_a_run_and_name_no_tenant_or_user(open_store: OpenStore) -> None:
    h = build_harness()
    store = open_store()
    h.services.state = store
    for i, status in enumerate((RunStatus.OUTCOME_UNKNOWN, RunStatus.COMPLETED)):
        store.save(
            RunState(
                run_id=f"run_{i:016x}",
                query="q",
                principal=ALICE,
                environment="sandbox",
                status=status,
            )
        )
    app = create_agent_app(h.services, service_key=KEY, store=store)
    token = service_authority(KEY).issue(ALICE)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        body = {"query": "List customers", "environment": "sandbox"}
        assert client.post("/internal/v1/runs", headers=headers, json=body).status_code == 201
        assert client.get("/internal/v1/runs/run_zzz", headers=headers).status_code == 404
        text = client.get("/metrics").text
    assert 'copilot_run_segments_total{status="COMPLETED"}' in text
    assert re.search(r'copilot_skill_duration_seconds_count\{.*skill="api.call.read"\} [1-9]', text)
    assert 'route="/internal/v1/runs/{run_id}",status="404"' in text
    assert 'copilot_open_runs{status="OUTCOME_UNKNOWN"} 1.0' in text
    assert "copilot_database_up 1.0" in text
    assert not re.search(r'"(alice|acme|run_[0-9a-f]+)"', text)


def test_exported_spans_continue_the_callers_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry._otel_trace, "get_tracer", provider.get_tracer)
    monkeypatch.setattr(telemetry, "_exporting", True)
    parent = parse_traceparent(PARENT)
    assert parent
    with trace_scope(parent, "GET /x") as request:
        with Telemetry().span("skill.invoke") as span:
            span.set("copilot.outcome", "succeeded")
            outbound = telemetry.outbound_traceparent()
    skill, server = exporter.get_finished_spans()
    assert f"{server.parent.span_id:016x}" == parent.span_id  # type: ignore[union-attr]
    assert skill.parent.span_id == server.context.span_id  # type: ignore[union-attr]
    assert f"{server.context.span_id:016x}" == request.span_id
    assert outbound == f"00-{parent.trace_id}-{skill.context.span_id:016x}-01"


def test_a_callers_decision_not_to_sample_is_passed_on() -> None:
    with trace_scope(parse_traceparent(PARENT[:-2] + "00")) as ctx:
        assert ctx.traceparent().endswith("-00")


def _expressions() -> list[str]:
    rules = yaml.safe_load((ROOT / "observability/prometheus/alerts.yml").read_text())
    board: dict[str, Any] = json.loads(
        (ROOT / "observability/grafana/dashboards/copilot.json").read_text()
    )
    return [r["expr"] for g in rules["groups"] for r in g["rules"]] + [
        t["expr"] for p in board["panels"] for t in p.get("targets", [])
    ]


def test_alerts_and_dashboard_only_use_metrics_that_exist() -> None:
    exported = set(re.findall(r"^# TYPE (copilot_\w+)", render().decode(), re.MULTILINE))
    used = {n for e in _expressions() for n in re.findall(r"\bcopilot_\w+", e)}
    assert used and not {n for n in used if re.sub(r"_(bucket|count|sum)$", "", n) not in exported}
