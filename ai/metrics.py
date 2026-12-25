"""Prometheus metrics of the agent service (``GET /metrics`` on its internal port).

Most come from the spans the code already records (:func:`observe_span`), so traces and metrics
cannot disagree. Labels are low-cardinality on purpose: no tenant, user, run or operation ids.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram
from prometheus_client import generate_latest as _generate

__all__ = ["CONTENT_TYPE_LATEST", "render", "watch"]

_SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)
HTTP = Histogram(
    "copilot_http_request_duration_seconds",
    "HTTP requests by route",
    ["method", "route", "status"],
    buckets=_SECONDS,
)
RUNS = Counter("copilot_run_segments_total", "Runs that stopped, by status", ["status"])
RUN_SECONDS = Histogram(
    "copilot_run_duration_seconds", "First segment of a run", ["mode"], buckets=_SECONDS
)
SKILLS = Histogram(
    "copilot_skill_duration_seconds",
    "Skill invocations",
    ["skill", "environment", "outcome"],
    buckets=_SECONDS,
)
SKILL_ERRORS = Counter("copilot_skill_errors_total", "Failed skill invocations", ["skill", "code"])
MODEL = Histogram(
    "copilot_model_duration_seconds",
    "Model calls",
    ["stage", "model", "outcome"],
    buckets=_SECONDS,
)
TOKENS = Counter("copilot_model_tokens_total", "Model tokens", ["model", "direction"])
REFUSED = Counter("copilot_requests_refused_total", "Requests refused with 429 or 503", ["code"])
MODEL_ACTIVE = Gauge("copilot_model_calls_active", "Model calls in flight in this process")
MODEL_QUEUED = Gauge("copilot_model_calls_queued", "Model calls waiting in this process")
OPEN_RUNS = Gauge(
    "copilot_open_runs", "Unfinished runs in the database (same in every replica)", ["status"]
)
DATABASE_UP = Gauge("copilot_database_up", "1 if the last query for copilot_open_runs worked")


def observe_span(name: str, seconds: float, attributes: Mapping[str, Any]) -> None:
    def text(key: str, default: str = "unknown") -> str:
        return str(attributes.get(key, default))

    if name == "skill.invoke":
        # An unknown skill id is whatever the model wrote: never a label.
        unknown = attributes.get("error.type") == "UNKNOWN_SKILL"
        skill = "unknown" if unknown else text("gen_ai.tool.name")
        SKILLS.labels(skill, text("copilot.environment"), text("copilot.outcome")).observe(seconds)
        if "error.type" in attributes:
            SKILL_ERRORS.labels(skill, text("error.type")).inc()
    elif name == "llm.generate":
        model = text("gen_ai.request.model")
        MODEL.labels(text("copilot.llm.stage"), model, text("copilot.llm.outcome")).observe(seconds)
        for direction in ("input", "output"):
            TOKENS.labels(model, direction).inc(
                attributes.get(f"gen_ai.usage.{direction}_tokens", 0)
            )
    elif name == "agent.run":
        RUN_SECONDS.labels(text("copilot.mode")).observe(seconds)


class _OpenRuns:
    """Asks the database when scraped, at most every ``ttl_s``."""

    def __init__(self, count: Callable[[], Mapping[str, int]], ttl_s: float = 15.0) -> None:
        self._count, self._ttl, self._next = count, ttl_s, 0.0

    def refresh(self) -> None:
        now = time.monotonic()
        if now < self._next:
            return
        self._next = now + self._ttl
        try:
            counts = self._count()
        except Exception:
            DATABASE_UP.set(0)
            return
        DATABASE_UP.set(1)
        for status in ("RUNNING", "AWAITING_APPROVAL", "NEEDS_CLARIFICATION", "OUTCOME_UNKNOWN"):
            OPEN_RUNS.labels(status).set(counts.get(status, 0))


_sources: list[Callable[[], None]] = []


def watch(count_open_runs: Callable[[], Mapping[str, int]] | None, limiter: Any) -> None:
    """What to read when Prometheus asks. Called once per service start."""
    _sources.clear()
    if count_open_runs is not None:
        _sources.append(_OpenRuns(count_open_runs).refresh)
    if limiter is not None:

        def model_load() -> None:
            MODEL_ACTIVE.set(limiter.active)
            MODEL_QUEUED.set(limiter.queued)

        _sources.append(model_load)


def render() -> bytes:
    for refresh in _sources:
        refresh()
    return _generate(REGISTRY)
