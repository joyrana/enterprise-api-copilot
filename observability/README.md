# Observability

| What | Where |
|---|---|
| Agent metrics | `GET :8001/metrics` (`ai/metrics.py`): runs, skills, model calls and tokens, queue, open runs |
| Platform metrics | `GET :8082/actuator/prometheus` (Spring Boot): HTTP, JVM, database pool |
| Traces | The agent exports OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. The platform passes the caller's `traceparent` on, and starts a trace if there is none |
| Logs | Both services write the trace id into every line of a request |
| Alerts | `prometheus/alerts.yml`; what to do is in `docs/operations/runbook.md` |
| Dashboard | `grafana/dashboards/copilot.json` |

Try it: `make docker-up-observability`, then Grafana on http://localhost:3001 (admin, password in
`.env` or `dev-only-grafana-password`), Prometheus on :9090 and Jaeger on :16686.

Both metrics ports are internal: the web server does not proxy them. Metrics carry no tenant,
user or run ids. Spans carry the tenant id, and never prompts, arguments or API responses.
The Spring platform does not export spans of its own.
