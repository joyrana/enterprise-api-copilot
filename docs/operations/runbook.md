# Operations Runbook

Scope: the Python AI service (`python -m ai.api agent`), the platform API (the Spring Boot
backend, or the local Python facade `python -m ai.api platform`, development only), the
LLM server (mlx-lm) and the sandbox gateway.

## Components and health

| Component | Health check | State |
|---|---|---|
| Platform (Spring) | `GET /api/v1/health` (`"service":"copilot-platform-spring"`), `/livez`, `/readyz`; metrics on `:8082/actuator/prometheus` | PostgreSQL: approval decisions + audit log (Flyway) |
| Platform facade (dev) | `GET /api/v1/health` | runs/approvals/idempotency in `COPILOT_STATE_DB` (SQLite) |
| LLM server (mlx-lm) | `curl :8000/v1/models` | none (model weights in `~/.cache/huggingface`) |
| Agent service | live: `GET /internal/v1/health`; ready: `GET /internal/v1/ready` (database, model) | same store (required) |
| Sandbox gateway | `GET /healthz` | in memory (synthetic data, resets on restart) |
| CLI | `copilot doctor` | config + backend health + login |

## Correlating a request

Every API response carries `X-Request-Id` and `traceparent`. Error bodies repeat the
request id. With `COPILOT_TRACE_JSON=1`, spans are written as JSON lines to the
`copilot.trace` logger with `trace_id`, `span_id` and `parent_span_id`:

```bash
grep '"trace_id": "<id>"' service.log | jq -s 'sort_by(.parent_span_id)'
```

Upstream calls carry `X-Correlation-Id: <run_id>.<step>.<n>` and the same `traceparent`,
so gateway logs join on either value. Audit events (`copilot.audit` logger) carry
`correlation_id`, `run_id`, outcome and redacted arguments.

## Operating the LLM (mlx-lm)

```bash
pip install mlx-lm   # Apple Silicon
mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-4bit --port 8000
```

`--port` is required (the server's default, 8080, is the platform's). `COPILOT_LLM_MODEL` must
equal `--model`, or the server downloads and loads a second model on the first request.

**Capacity.** The server handles one request at a time and prompt processing dominates:
a run is typically 13–25 s and 4–7 model calls (p50 ≈ 17 s, p95 ≈ 37 s in the evaluation).
The agent therefore admits one model call at a time (`COPILOT_LLM_CONCURRENCY=1`) and queues
up to `COPILOT_LLM_QUEUE_MAX` (8) runs, served round-robin across tenants. At roughly 8 s
per call, a full queue means a new run waits about a minute: it is refused instead with `429
MODEL_BUSY` and `Retry-After`. Time in the queue is recorded as `model.queue_wait_s` on the
run and is not counted against its 240 s budget. Raise concurrency only for a server that
batches requests; several agent replicas multiply the limit because it is per process.

**Failure modes.**

| Symptom | Meaning | Action |
|---|---|---|
| Run `FAILED`: "language model … is unavailable" | mlx-lm unreachable or HTTP error (`model_failed` event, stage given) | Start/restart the server; retry. There is no rules fallback by design. |
| Run `FAILED`: "returned output I couldn't use" | Two invalid JSON replies in a row (the model ignores `response_format`; the agent validates and repairs once) | Retry; if frequent, check the model name and `repair_rate` in the evaluation |
| Run `COMPLETED` with "The action succeeded, but the summary could not be generated" | A write executed, then a later model call failed (`summary_unavailable` event) | The action happened; read the API response component or `copilot runs get`; do **not** repeat it |
| `429 MODEL_BUSY` | The model queue is full | Retry after `Retry-After`; look at `model_call` event latencies |
| Many `plan_rejected` / `skill_withdrawn` events | The model keeps proposing steps the validator refuses | Inspect the prompt version in `model_call` events; run the live evaluation |

**Tracing the model.** Each call is an `llm.generate` span under the run span (stage, provider,
model, prompt version, tokens, latency, outcome `ok|repaired|invalid_json|unavailable`) and a
`model_call` run event. To see prompts and replies locally set `COPILOT_LLM_TRACE_PAYLOADS=1`
(optionally `COPILOT_LLM_TRACE_FILE`, default `.copilot/llm-payloads.jsonl`): redacted,
capped at 6000 characters per field, local file only, off by default.

## Watching a run

`POST /api/v1/runs?mode=async` returns 202 immediately; `GET /api/v1/runs/{id}/events` streams
the timeline (SSE, `Last-Event-ID` resumes). The stream ends after a `status` event once the
run has settled (a `settled` timeline event). Behind a proxy, disable response buffering
(`X-Accel-Buffering: no` is sent).

## Restarts and crashes

On SIGTERM the agent refuses new runs (`503 SHUTTING_DOWN`), gives running ones 25 seconds, then
stops. Give the container at least 40 seconds to terminate. Each running run holds a 60-second
database lease that its process renews. When a lease expires, any agent process settles the run:

- not started yet: it starts again, once;
- waiting on an approved write that was never sent: back to `AWAITING_APPROVAL`;
- interrupted while sending a write: `OUTCOME_UNKNOWN` (see below);
- the write had completed: `COMPLETED`, with its stored result;
- anything else: `FAILED`, stating that nothing was changed.

## Alerts

Rules: `observability/prometheus/alerts.yml`. Dashboard: `observability/grafana/dashboards/copilot.json`.

| Alert | What it means | What to do |
|---|---|---|
| `CopilotDown` | A service does not answer its metrics port | Look at the pod: `kubectl describe`, then its log. The agent exits at start-up when required configuration is missing and says which |
| `CopilotDatabaseDown` | The agent cannot query PostgreSQL | Check the database and its connection limit (10 per agent process). Nothing is executed meanwhile; runs continue or are recovered afterwards |
| `CopilotWriteOutcomeUnknown` | An approved write got no answer | See `OUTCOME_UNKNOWN` below. Check at the target API whether it happened, then decide |
| `CopilotRunsStuck` | Runs are RUNNING and none ends | Look for a slow model (`copilot_model_duration_seconds`) or gateway. Restarting an agent is safe: another process recovers its runs |
| `CopilotModelFailing` | Over 10% of model calls fail | The log line `the model server: HTTP …` has the reason: key, quota, overload |
| `CopilotRefusingRequests` | Users get 429 | `MODEL_BUSY`: more model capacity or `COPILOT_LLM_CONCURRENCY`. `RATE_LIMITED`, `TOKEN_BUDGET_EXHAUSTED`: a limit you set |
| `CopilotGatewayErrors` | Over 5% of API calls fail upstream | Check the API gateway of that environment |
| `CopilotPlatformErrors` | Over 2% of platform requests answer 5xx | Search the platform log for the trace id in the response's `traceparent` |

## Common incidents

**Runs stuck in `AWAITING_APPROVAL`.** Expected until an approver acts. List the queue
with `copilot approvals` (as a user with `approval:grant`). Approval tokens expire after
≤15 minutes; an expired one fails with `APPROVAL_INVALID`, so approve again from the queue.

**`409 action hash does not match`.** The pending action changed (or the client showed a
stale one). Re-fetch the run (`copilot runs get <id>`) and approve what is displayed.

**`APPROVAL_INVALID: approval was already used`.** Single-use enforcement working as
designed (a replayed or double-submitted approval). Nothing was executed twice; check the
audit log for the original `approval_id`.

**`UPSTREAM_UNAVAILABLE` / runs `FAILED` after retries.** The gateway returned 502/503/504
or was unreachable for all attempts (3, with backoff). Check the gateway health and the
`X-Correlation-Id` in its logs. Read calls can simply be repeated. A **write** that may have
been sent ends as `OUTCOME_UNKNOWN` instead (next entry).

**`OUTCOME_UNKNOWN`.** A write was sent but its response never arrived (timeout, lost
connection, 5xx). It may have been executed. Do not ask for it again: an identical request is
refused until this run is resolved. Look up the `outcome_unknown` event's `correlation_id` at
the gateway, then either approve the run again, which resends the identical request with the
same idempotency key, or reject it to close it without resending. If the message says the API
does not declare idempotency-key support, only resend after confirming nothing happened.

**`DESTINATION_BLOCKED`.** The outbound allowlist rejected a host. Gateway hosts come only
from `COPILOT_GATEWAY_<ENV>_*`; never widen the allowlist to make a model-chosen URL work.

**`503 STATE_UNAVAILABLE`.** PostgreSQL did not answer within the session limits the agent sets
(5 s to connect or to get a lock, 10 s per statement, 30 s idle in a transaction). Look for a lock
(`SELECT * FROM pg_stat_activity WHERE wait_event_type = 'Lock'`), a failover or a full disk.
Platform queries stop after 10 s, and a silent connection after 60 s.

**`ENVIRONMENT_NOT_ALLOWED`.** The environment is not in `COPILOT_ENVIRONMENTS`, or the
action writes and the environment is not in `COPILOT_WRITE_ENVIRONMENTS`. Enabling
production writes is a change-managed decision, not an incident fix.

**`401 invalid or expired token` between platform and agent.** Service tokens live ≤5
minutes. The agent's `COPILOT_PLATFORM_PUBLIC_KEY` must belong to the platform's
`COPILOT_SIGNING_KEY`; check clock skew too (>30 s is rejected).

**Platform ↔ agent (Spring).** `502 AGENT_UNAVAILABLE` from the platform: the agent service is
down or `COPILOT_AGENT_URL` is wrong. `401` on every agent call, or `APPROVAL_INVALID` right
after an approve: the two keys are not a pair.

## Routine tasks

**Rotate the platform's signing key** without downtime:

1. Make a new pair (`docs/operations/deployment.md`, step 1).
2. Give the agent both public keys (two PEM blocks in `signing-public-key`) and restart it.
3. Give the platform the new private key and restart it.
4. After ten minutes, when no approval signed with the old key can still be valid, remove the
   old public key and restart the agent.

If the private key leaked, do steps 2 to 4 at once with the new public key only. Approvals and
requests under way then fail and are repeated; no executed action is affected.

**Back up state:** PostgreSQL: your usual base backups with point-in-time recovery; the agent's
tables are in the `copilot_agent` schema. SQLite: `sqlite3 "$COPILOT_STATE_DB" ".backup state-$(date +%F).db"` (safe
while running, WAL mode). Restoring an old backup re-enables approvals consumed after the
backup only if they are still unexpired (≤15 minutes) — restore with services stopped and
wait 15 minutes before restarting if that matters.

**Retention:** consumed approvals are purged after expiry automatically. Runs and
idempotency records, writes and conversations are removed by `python -m ai.maintenance purge --days 90`
(add `--dry-run` to count first); schedule it daily. Runs waiting for a person and writes with
an unknown outcome are never removed.

## Evaluation and benchmarks

```bash
python -m evals run --suite smoke          # PR gate (safety gates fail the run)
python -m evals run --suite full           # weekly
python -m evals.ablation --split test      # retrieval ablation (held-out)
python -m evals.judge calibrate            # judge harness (offline)
python -m evals.load --base-url http://127.0.0.1:8080
```
