"""Telemetry facade.

* Exports spans over OTLP when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (``configure_export``).
* Feeds the Prometheus metrics (``ai.metrics``).
* Optionally records spans in-process (``SpanRecorder``) for tests and evaluation.
* GenAI attribute names live here only, because the OTel GenAI conventions are still
  ``development`` stability (see docs/architecture/technology-baseline.md).
* Attributes must be scalars describing sizes, counts, ids and outcomes. Payloads,
  prompts and tokens are never recorded; ``set`` drops string values longer than
  ``MAX_ATTR_LEN`` as a guard against accidentally attaching content.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ai.metrics import observe_span

_otel_trace: Any
try:  # optional dependency
    from opentelemetry import trace as _otel_trace
    from opentelemetry.context import Context
except ImportError:  # pragma: no cover - exercised only without opentelemetry-api
    _otel_trace = None

_exporting = False  # set by configure_export


def configure_export(service_name: str = "copilot-agent") -> bool:
    """Send spans to the collector named by the standard ``OTEL_EXPORTER_OTLP_ENDPOINT``.

    Other ``OTEL_*`` variables work as the OpenTelemetry SDK documents them (sampling, headers,
    resource attributes). Without an endpoint nothing is exported.
    """
    global _exporting
    if not (
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    ):
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    _otel_trace.set_tracer_provider(provider)
    _exporting = True
    return True


MAX_ATTR_LEN = 256
_trace_log = logging.getLogger("copilot.trace")

# GenAI semantic convention names (development stability) — single place to rename.
GEN_AI_OPERATION = "gen_ai.operation.name"
GEN_AI_PROVIDER = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"

Scalar = str | int | float | bool


# ── W3C trace context ───────────────────────────────────────────────────────
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    sampled: bool = True

    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{'01' if self.sampled else '00'}"


_current: ContextVar[TraceContext | None] = ContextVar("copilot_trace", default=None)


def parse_traceparent(header: str | None) -> TraceContext | None:
    """Accept only well-formed W3C traceparent values (all-zero ids are invalid)."""
    m = _TRACEPARENT.match((header or "").strip().lower())
    if not m or m.group(1) == "0" * 32 or m.group(2) == "0" * 16:
        return None
    return TraceContext(m.group(1), m.group(2), sampled=bool(int(m.group(3), 16) & 1))


def current_trace() -> TraceContext | None:
    return _current.get()


def _otel_context(parent: TraceContext | None) -> Any:
    """The OpenTelemetry context whose current span is ``parent`` (empty: start a trace)."""
    if parent is None:
        return Context()
    span = _otel_trace.SpanContext(
        int(parent.trace_id, 16),
        int(parent.span_id, 16),
        is_remote=True,
        trace_flags=_otel_trace.TraceFlags(1 if parent.sampled else 0),
    )
    return _otel_trace.set_span_in_context(_otel_trace.NonRecordingSpan(span), Context())


@contextmanager
def _otel_span(name: str, parent: TraceContext | None, *, server: bool = False) -> Iterator[Any]:
    """An OpenTelemetry span below ``parent``, or None without a configured SDK."""
    if not _exporting or _otel_trace is None:
        yield None
        return
    kind = _otel_trace.SpanKind.SERVER if server else _otel_trace.SpanKind.INTERNAL
    tracer = _otel_trace.get_tracer("copilot")
    with tracer.start_as_current_span(name, context=_otel_context(parent), kind=kind) as span:
        yield span


def _context_of(span: Any, parent: TraceContext | None) -> TraceContext:
    """The ids of an exported span, so logs, headers and traces agree; otherwise new ones."""
    if span is not None and (sc := span.get_span_context()).is_valid:
        ids = f"{sc.trace_id:032x}", f"{sc.span_id:016x}"
        return TraceContext(*ids, sampled=sc.trace_flags.sampled)
    return TraceContext(
        parent.trace_id if parent else secrets.token_hex(16),
        secrets.token_hex(8),
        sampled=parent.sampled if parent else True,
    )


@contextmanager
def trace_scope(
    parent: TraceContext | None = None, name: str = "http.request", **attributes: Scalar
) -> Iterator[TraceContext]:
    """Start (or continue, from an incoming traceparent) a trace for one request."""
    with _otel_span(name, parent, server=True) as span:
        if span is not None:
            span.set_attributes(attributes)
        ctx = _context_of(span, parent)
        token = _current.set(ctx)
        try:
            yield ctx
        finally:
            _current.reset(token)


def outbound_traceparent() -> str | None:
    """Header value for an outbound call made inside the current span."""
    ctx = _current.get()
    return ctx.traceparent() if ctx else None


@dataclass
class RecordedSpan:
    name: str
    attributes: dict[str, Scalar] = field(default_factory=dict)
    start: float = 0.0
    end: float = 0.0
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str | None = None

    @property
    def duration_ms(self) -> float:
        return (self.end - self.start) * 1000

    def as_json(self) -> str:
        return json.dumps(
            {
                "name": self.name,
                "trace_id": self.trace_id,
                "span_id": self.span_id,
                "parent_span_id": self.parent_span_id,
                "duration_ms": round(self.duration_ms, 3),
                "attributes": self.attributes,
            },
            sort_keys=True,
        )


class SpanRecorder:
    def __init__(self) -> None:
        self.spans: list[RecordedSpan] = []

    def named(self, name: str) -> list[RecordedSpan]:
        return [s for s in self.spans if s.name == name]


class SpanHandle:
    def __init__(self, recorded: RecordedSpan, otel_span: Any) -> None:
        self._recorded = recorded
        self._otel = otel_span

    def set(self, key: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str) and len(value) > MAX_ATTR_LEN:
            return
        if not isinstance(value, str | int | float | bool):
            return
        self._recorded.attributes[key] = value
        if self._otel is not None:
            self._otel.set_attribute(key, value)


class Telemetry:
    """Spans with W3C ids; optional JSON-lines export on the ``copilot.trace`` logger
    (``json_export=True`` or ``COPILOT_TRACE_JSON=1``) for a local observability profile
    without an OpenTelemetry SDK. Exported spans carry ids, durations and the same
    scalar-only attributes as above — never payloads or tokens."""

    def __init__(
        self,
        recorder: SpanRecorder | None = None,
        *,
        json_export: bool | None = None,
    ) -> None:
        self.recorder = recorder
        self.json_export = (
            os.environ.get("COPILOT_TRACE_JSON") == "1" if json_export is None else json_export
        )

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[SpanHandle]:
        parent = _current.get()
        with _otel_span(name, parent) as otel_span:
            ctx = _context_of(otel_span, parent)
            recorded = RecordedSpan(
                name=name,
                start=time.perf_counter(),
                trace_id=ctx.trace_id,
                span_id=ctx.span_id,
                parent_span_id=parent.span_id if parent else None,
            )
            token = _current.set(ctx)
            handle = SpanHandle(recorded, otel_span)
            for key, value in attributes.items():
                handle.set(key, value)
            try:
                yield handle
            finally:
                _current.reset(token)
                recorded.end = time.perf_counter()
                observe_span(name, recorded.end - recorded.start, recorded.attributes)
                if self.recorder is not None:
                    self.recorder.spans.append(recorded)
                if self.json_export:
                    _trace_log.info(recorded.as_json())


class TraceLogFilter(logging.Filter):
    """Adds ``record.trace`` so that a log line can be found from a trace and back."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _current.get()
        record.trace = ctx.trace_id if ctx else "-"
        return True
