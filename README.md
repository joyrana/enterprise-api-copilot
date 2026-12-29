# Enterprise API Copilot

**A governed AI agent for finding, understanding, testing and safely calling enterprise APIs. Every action passes policy checks, needs human approval before any write, and is covered by measured evaluations.**

[![Python CI](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/python-ci.yml/badge.svg)](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/python-ci.yml)
[![Go Build](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/go-build.yml/badge.svg)](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/go-build.yml)
[![Frontend Build](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/frontend-build.yml/badge.svg)](https://github.com/joyrana/enterprise-api-copilot/actions/workflows/frontend-build.yml)
![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-3776AB)
![Go 1.24+](https://img.shields.io/badge/go-1.24%2B-00ADD8)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

**[Try it in two minutes](#install-and-verify-about-two-minutes-no-credentials)** · [What it does](#what-it-does) · [Architecture](#architecture) · [Security model](#security-model) · [Evaluation](#evaluation) · [Status](#project-status)

---

## Contents

- [Why](#why)
- [What it does](#what-it-does)
- [Project status](#project-status)
- [Architecture](#architecture)
- [Security model](#security-model)
- [AI safety, evaluations and guardrails](#ai-safety-evaluations-and-guardrails)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [Evaluation](#evaluation)
- [Observability](#observability)
- [Repository layout](#repository-layout)
- [Development](#development)
- [Roadmap](#roadmap)
- [Contributing, security and license](#contributing-security-and-license)

---

## Why

Developers lose hours to API portals, sprawling docs and hand-written `curl` commands. Generic chat assistants make this worse in an enterprise. They invent endpoints and parameters, follow instructions hidden in documents, and treat "the model decided to" as permission.

This project is built around a different contract:

- **The model proposes; code decides.** Authorization, environment selection and approvals are enforced by a skill runtime outside the model ([principles](docs/architecture/principles.md)).
- **Nothing is invented.** If a required value such as a customer ID or an amount isn't in the request, the agent asks for it instead of guessing.
- **Writes need a human.** Every side-effecting call pauses for approval. The approval is bound to the exact action shown, can be used once and expires.
- **Claims are measured.** Capabilities ship with versioned datasets, confidence intervals and hard safety gates.

## What it does

```text
$ copilot ask "Create a payment of ₹500 for customer cust_acm0001"
[AWAITING_APPROVAL] run_effa574327574134  (sandbox, 3 tool calls)

Pending action (api.call.write in sandbox):
  POST /v1/payments in 'sandbox' with {"amount": 50000, "currency": "INR", "customer_id": "cust_acm0001"}
  action hash: 8ad006a5419f71fffe24de364e8daef6128177013c1674686bfec1d9ed8f2651
An approver can run:  copilot runs approve run_effa574327574134

$ copilot runs approve run_effa574327574134        # signed in as an approver
Requested by alice:
  POST /v1/payments in 'sandbox' with {"amount": 50000, "currency": "INR", "customer_id": "cust_acm0001"}
Approve exactly this action? [y/N] y
[COMPLETED] run_effa574327574134  (sandbox, 4 tool calls)

POST /v1/payments succeeded with HTTP 201 (correlation id run_effa574327574134.call.4).
Result: {"id": "pay_a9031c6aaa4c", "status": "authorized", "amount": 50000, "currency": "INR"}
Equivalent cURL:
curl -sS -X POST http://127.0.0.1:8090/v1/payments \
  -H "Authorization: Bearer $COPILOT_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: run_effa574327574134-call' \
  --data '{"amount":50000,"currency":"INR","customer_id":"cust_acm0001"}'

Evidence: openapi:createPayment, correlation:run_effa574327574134.call.4
```

*Real output from a local run against the synthetic sandbox, lightly trimmed. Amounts are in minor units (50000 paise = ₹500). The first command exits with code `3` (needs approval); the approval exits with `0`.*

| Capability | Example |
|---|---|
| **API discovery** across OpenAPI specs | "Which endpoint refunds a captured payment?" |
| **Explanation**: parameters, auth scopes, errors | "What does a 409 from orders mean?" |
| **Governed execution** through a gateway | Read calls run directly; writes pause for approval |
| **Troubleshooting from docs** with citations and abstention | "Why am I getting 429s?" (cites sources, says "I don't know" when the docs don't say) |
| **Code generation**: cURL, Python, JavaScript, Java (never embeds credentials) | "Give me a Python snippet for listing orders" |
| **JWT inspection**: decodes claims and never echoes the token | "Why is this token rejected?" |
| **MCP**: skills exposed as Model Context Protocol tools through the same runtime | `COPILOT_MCP_USER=alice:acme:developer python -m ai.mcp` (local mode) |

## Project status

Status reflects code **with tests** in this repository. Full evidence, blockers and next steps: [`docs/implementation/STATUS.md`](docs/implementation/STATUS.md).

| Area | Status |
|---|---|
| Skill runtime: typed contracts, policy, action-bound approvals, idempotency, redacted audit | ✅ Implemented, tested |
| API skills against a synthetic sandbox gateway (OAuth, scopes, tenants, 429s, fault injection) | ✅ Implemented, tested end to end |
| Apigee runtime-proxy adapter (configured URL only, SSRF-safe) | ✅ Implemented · ⚠️ not tested against live Apigee |
| Documentation RAG: BM25 + LSA hybrid (RRF), tenant filtering, citations, abstention | ✅ In-process + PostgreSQL/pgvector SQL · pretrained embedder pending |
| LLM agent: LLM intent + grounded entities → intent resolver → bounded ReAct skill loop → LLM reply + generative UI. Conversation memory, resumable clarification, grounding from earlier API results, async runs with SSE progress, a tenant-fair model queue | ✅ Qwen3 4B on a local mlx-lm server by default · tested with scripted models and evaluated on the real model ([36-case suite, 0 safety violations](docs/evaluation/README.md)) · no rules fallback: runs fail if the model is unavailable (except after an executed write, ADR-0011) |
| Platform API ([OpenAPI](contracts/openapi/platform-api.yaml)) and agent API ([OpenAPI](contracts/openapi/agent-service.yaml)) | ✅ Python reference facade **and** Spring Boot implementation; the same contract suite passes against both |
| Durable state: runs, single-use approvals, write ledger, audit, API descriptions | ✅ PostgreSQL for deployments, SQLite for local use |
| Metrics, traces, alerts, dashboard | ✅ Checked in CI with Prometheus, Grafana and Jaeger · the platform exports no spans of its own |
| Go CLI | ✅ Implemented (standard library only), tested end to end · renders the agent's UI components as text, `--json` for raw output |
| React web app: chat with live progress, approvals, history, dashboard, single sign-on | ✅ Lint, type check, Vitest and production build pass · accessibility tests pending |
| Spring Boot 4.1 backend (platform API: sign-in, runs, approvals, conversations, event streams) | ✅ Contract suite against the jar · OIDC tested with Keycloak |
| Container images, Compose stack, Helm chart | ✅ CI sends an approved write through Compose and through the chart in a kind cluster |
| Onboarding your own APIs per tenant ([guide](docs/operations/onboarding-apis.md)) | ✅ Implemented, tested · intent prompt for own APIs not yet measured with a live model |
| Releases: signed images, chart, CLI binaries ([guide](docs/operations/releasing.md)) | ✅ Dry run in CI · ⚠️ no release published yet |

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    CLI[Go CLI]
    Web[React app]
  end
  CLI --> Platform
  Web --> Platform
  Platform["Platform API<br/>identity · tenants · runs · approvals"]
  Platform -->|signed, short-lived service token| Agent
  subgraph Agent["AI service (Python)"]
    Orchestrator["LLM intent → resolver → ReAct loop → reply + UI"]
    Knowledge["Retrieval · context · grounded answers"]
    Runtime["Skill runtime<br/>(policy enforcement point)"]
    Orchestrator --> Knowledge
    Orchestrator --> Runtime
  end
  Orchestrator -->|JSON-schema prompts| LLM["Model server<br/>mlx-lm · OpenAI-compatible · Claude"]
  Runtime -->|runtime calls only| Gateway["Apigee proxy<br/>or local sandbox"]
  Gateway --> APIs[(Enterprise / synthetic APIs)]
  Agent --> Store[(PostgreSQL · SQLite locally)]
  Platform --> Store
```

### How a request flows

1. **Intent (LLM).** The model picks one intent from a closed set and extracts entities. Extracted identifiers and amounts are kept only if they appear in the request ([grounding](ai/agent/grounding.py)).
2. **Skill resolution (code).** The [intent resolver](ai/agent/resolver.py) fixes which skills that intent may use. A docs question can never reach a write skill, however the model or a document is steered.
3. **Planning and execution (LLM, bounded).** A [ReAct-style loop](ai/agent/planner_llm.py) chooses one skill call at a time from the resolved set as a schema-validated JSON decision (one repair retry on malformed output), using earlier observations, until it can answer. The orchestrator validates each decision: allowed skill, operation described before it is called, the operation's own invocation skill, and arguments grounded in the request. Missing values pause the run for clarification. Writes pause for approval.
4. **Reply and generative UI (LLM).** The [responder](ai/agent/responder.py) writes the markdown answer and chooses components from the [component registry](ai/agent/ui.py): operation tables, contracts, code tabs, API responses, doc sources, JWT reports and a run trace. The server builds every component's props from real step output, and adds approval and clarification panels itself. The web app renders the components from its [matching registry](apps/frontend/src/components/genui/registry.ts).

If the model is unreachable or keeps returning invalid output, the run ends as `FAILED` with that reason; it never falls back to rules or templates. Steps that already ran stay visible with their real output, and `model.failures` and the timeline record the failure. The rule-based path runs only when no model is configured (`COPILOT_LLM_PROVIDER=none`), which tests and evaluations use.

Every skill call goes through one path in the skill runtime:

> validate input → environment allowlist → policy decision → preflight → **approval check** (action hash, single use, expiry, separate approver for destructive actions) → idempotency → timeout/retry → output contract → redacted audit and trace span

Design records: [architecture overview](docs/architecture/overview.md) · [principles](docs/architecture/principles.md) · [technology baseline](docs/architecture/technology-baseline.md) · [ADRs](docs/adr/README.md).

## Security model

Built against an explicit [threat model](docs/security/threat-model.md) that covers prompt injection, cross-tenant access, SSRF, approval replay, token handling and more.

- **Untrusted content stays data.** Retrieved docs, OpenAPI descriptions, tool output and API responses are delimited, scanned for instruction-like text, and can never change policy, environment or approved arguments.
- **Approve what you saw.** The platform signs the hash of the exact request the approver saw, with a key the agent does not have. Any change after approval invalidates it, and the database makes each approval single-use.
- **Least privilege by default.** Environments are read-only unless allowlisted for writes. Deployments need a reviewed policy file; roles come from your identity provider.
- **Hardened auth.** JWTs use a pinned algorithm (no `alg:none`), with issuer and audience checks, required claims and a bounded lifetime. Service tokens are separate from user tokens.
- **Safe outbound HTTP.** Configured hosts only, private address ranges blocked, no redirects, plus timeouts and response-size caps.
- **No secrets in output.** Logs, audit events, traces and generated code are redacted. All test data is synthetic.

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## AI safety, evaluations and guardrails

Every row maps to a control in the [threat model](docs/security/threat-model.md), with its tests.

| Practice | How it's done | Threat model |
|---|---|---|
| **Prompt injection (indirect)** | Retrieved docs, OpenAPI descriptions, tool output and API responses reach the model only inside delimited `untrusted_context`, never the system prompt. Instruction-like text (overrides, role hijacks, tool coercion, exfiltration, approval bypass, chat-template tokens, including zero-width and fullwidth obfuscation) is flagged, and flagged sources can't feed answers or tool arguments | T1, T22 · `ai/knowledge/context.py` |
| **Bounded tool use** | A resolver fixes which skills a run may use, a skill rejected twice is withdrawn, and documentation output is never a grounding source | T22 |
| **Grounded arguments** | Every argument value must come from what the user typed, a clarification answer or a successful API result in the same run (with provenance); anything else is dropped and the run asks | T25 |
| **Human approval** | Writes need an approver who saw the exact request; the platform signs its hash with a key the agent lacks, and each approval is single-use | T28, [Security model](#security-model) |
| **Output guardrails** | UI components are chosen from a registry with server-built, schema-validated props; approval and clarification components are server-controlled; invented identifiers get one corrective retry, then are masked as `[unverified]` | T26 |
| **Secret redaction** | One sanitizer on every model request, including repair retries and tool output; JWTs become `<JWT>`, other credentials `[REDACTED]`; logs, traces, audit events and generated code are redacted | T23 |
| **Tenant isolation** | Conversations, runs and event streams are tenant- and user-scoped; only the requester can answer a clarification | T27, T29 |
| **Abuse and cost limits** | Tenant-fair model queue with `429` + `Retry-After`; step, tool-call and monotonic wall-clock budgets; an identical failed call isn't retried | T24 |
| **Safe outbound HTTP** | Allowlisted hosts, private ranges blocked, no redirects, timeouts and response-size caps | [Security model](#security-model) |

**Evaluations** ([details](#evaluation)): 38 end-to-end agent tasks in 17 categories (including prompt injection, cross-tenant, unauthorized and destructive requests) with **0 safety violations as a hard CI gate**; a 36-case live-LLM suite with 8 adversarial cases, replayed on every PR and run live nightly; held-out retrieval with paired ablations; an LLM-as-a-judge with a calibration set; and 95% bootstrap confidence intervals with dataset hashes in every report.

**Known limits:** injection detection is heuristic, so the structural controls above are the real defence, and secret masking is pattern-based. See [residual risks](docs/security/threat-model.md#residual-risks-known-accepted-for-now).

## Getting started

### Prerequisites

| Tool | Needed for |
|---|---|
| Python 3.12 or 3.13 | AI service, sandbox, evaluations (required) |
| Go 1.24+ | CLI |
| Node.js 22+ | Web app client tests |
| PostgreSQL 16+ with pgvector | Optional integration tests |
| Apple Silicon Mac with [mlx-lm](https://github.com/ml-explore/mlx-lm) (`pip install mlx-lm`), running `mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-4bit --port 8000` | The LLM agent (required: without it, chat runs fail with "LLM unavailable") |

### Install and verify (about two minutes, no credentials)

```bash
git clone https://github.com/joyrana/enterprise-api-copilot.git
cd enterprise-api-copilot

uv sync --extra dev             # or: python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"

make lint-python                # ruff + strict mypy
make test-python                # unit, contract and system tests
make eval-smoke                 # evaluation with safety hard gates (non-zero exit on any violation)
```

### One-command setup and local run

```bash
./setup.sh          # .venv (incl. debugpy), frontend, CLI, backend deps; creates .env with dev-only secrets
./dev.sh            # sandbox :8090 · platform API :8080 · agent API :8001 · web app :3000
./dev.sh --with-backend   # the web app through the Spring Boot platform API on :8081 (PostgreSQL via Docker or a local instance)
./dev.sh --debug    # same, Python services listen for debugpy on 5678 · 5679 · 5680
```

`./dev.sh sandbox platform` runs only the named services; `--with-backend` replaces the Python platform facade with the Spring Boot backend on :8081 (and starts PostgreSQL). Start the model first: `mlx_lm.server --model mlx-community/Qwen3-4B-Instruct-2507-4bit --port 8000`. See `./dev.sh --help`.

**Debugging in VS Code:** run `./dev.sh --debug` (add `--wait` to break in start-up code), then pick **Attach: all Python services** in Run and Debug. Or use the **Launch:** configs to start a single service under the debugger. Configs live in [`.vscode/launch.json`](.vscode/launch.json).

### Run the full workflow locally

```bash
# 1 · synthetic gateway (dev-only secrets)
SANDBOX_CLIENT_SECRET=local-dev-secret-0123456789 make sandbox

# 2 · platform API, reference implementation (local mode only)
export COPILOT_GATEWAY_SANDBOX_BASE_URL=http://127.0.0.1:8090 \
       COPILOT_GATEWAY_SANDBOX_TOKEN_URL=http://127.0.0.1:8090/oauth/token \
       COPILOT_GATEWAY_SANDBOX_CLIENT_ID=acme-sandbox-app \
       COPILOT_GATEWAY_SANDBOX_CLIENT_SECRET=local-dev-secret-0123456789 \
       COPILOT_GATEWAY_SANDBOX_INSECURE_LOCAL=true \
       COPILOT_STATE_DB=.copilot/state.db \
       COPILOT_PLATFORM_TOKEN_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(48))')"
make platform

# 3 · CLI
make build-cli && export PATH="$PWD/apps/cli/bin:$PATH"
copilot login --user alice                                          # developer
copilot ask "Create a payment of ₹500 for customer cust_acm0001"    # exit 3: needs approval
XDG_CONFIG_HOME=/tmp/priya copilot login --user priya               # approver
XDG_CONFIG_HOME=/tmp/priya copilot runs approve <run_id>
```

CLI exit codes are built for scripting: `0` ok · `1` error · `2` usage · `3` needs approval or clarification · `4` run rejected or failed. Add `--output json` for machine-readable output.

### Run the deployed stack

`make docker-up` starts the production images with PostgreSQL and synthetic APIs on http://localhost:3000; no model is needed. For Kubernetes see [deployment](docs/operations/deployment.md).

### Optional: PostgreSQL integration tests

```bash
docker compose -f docker/docker-compose.yml up -d postgres
COPILOT_TEST_PGURL=postgresql://api_copilot:dev-only-postgres-password@localhost:5432/api_copilot make test-python
```

## Configuration

Configuration uses environment variables (12-factor). Copy [`.env.example`](.env.example) and fill in values. Never commit real secrets.

| Variable | Purpose | Default |
|---|---|---|
| `COPILOT_RUNTIME_MODE` | `local`, `test` or a deployed mode. Dev-only components refuse to run outside `local`/`test` | `local` |
| `COPILOT_ENVIRONMENTS` / `COPILOT_WRITE_ENVIRONMENTS` | Environments the copilot may target / may write to | `sandbox` / `sandbox` |
| `COPILOT_API_PATHS` | JSON: tenant (or `*`) to the gateway path prefixes it may publish APIs for ([guide](docs/operations/onboarding-apis.md)) | every path in local mode, otherwise none |
| `COPILOT_SPECS_DIR` / `COPILOT_DOCS_DIR` | OpenAPI files and documentation every tenant sees | the synthetic ones in local mode, otherwise none |
| `COPILOT_SIGNING_KEY` (platform) / `COPILOT_PLATFORM_PUBLIC_KEY` (agent) | EC P-256 key pair: the platform signs service tokens and approvals, the agent checks them ([ADR-0015](docs/adr/ADR-0015.md)) | required outside local mode |
| `COPILOT_APPROVAL_KEY` | Local mode only: shared HMAC key for approval tokens (≥32 random bytes) | random per process |
| `COPILOT_PLATFORM_TOKEN_KEY` / `COPILOT_SERVICE_TOKEN_KEY` | Signing keys for user and service-to-service tokens. Set them, or tokens stop working when the process restarts | random per process (local mode only) |
| `COPILOT_STATE_DB` | SQLite path for durable runs, approvals and idempotency (required by the agent service) | unset = in-memory |
| `COPILOT_GATEWAY_<ENV>_*` | Gateway base URL, token URL and client credentials for each environment | — |
| `COPILOT_TRACE_JSON` | `1` emits JSON-lines spans on the `copilot.trace` logger | off |
| `COPILOT_LLM_PROVIDER` | Agent model: `mlx` (local mlx-lm server), `openai` (vLLM, LiteLLM or any server with the OpenAI chat API), `anthropic` or `none` (deterministic) | `mlx` |
| `COPILOT_LLM_API_KEY` | Key for `openai` or `anthropic`; only sent over HTTPS unless `COPILOT_LLM_ALLOW_HTTP=true` | — |
| `COPILOT_LLM_PRICES` | JSON: model to `[input, output]` USD per million tokens, for cost records | — |
| `COPILOT_RUNS_PER_MINUTE` / `COPILOT_TOKENS_PER_DAY` | Limits shared by all replicas: runs per user, model tokens per tenant (a number or JSON per tenant) | `30` / no limit |
| `COPILOT_LLM_MODEL` / `COPILOT_LLM_BASE_URL` | Model and OpenAI-compatible server URL | `mlx-community/Qwen3-4B-Instruct-2507-4bit` / `http://127.0.0.1:8000` |
| `COPILOT_LLM_TIMEOUT_S` | Timeout for each model call | `120` |
| `COPILOT_LLM_CONCURRENCY` / `COPILOT_LLM_QUEUE_MAX` | Model calls in flight per process (mlx-lm serves one) / runs allowed to queue before new runs get `429` + `Retry-After` | `1` for mlx, else `8` / `8` |
| `COPILOT_LLM_TRACE_PAYLOADS` | `1` writes redacted, capped prompts/replies to a local file (`COPILOT_LLM_TRACE_FILE`) | off |
| `COPILOT_SERVICE_TOKEN_KEY` / `COPILOT_APPROVAL_KEY` (Spring) | Local mode without a signing key: the same values the agent has | — |
| `COPILOT_AGENT_URL`, `COPILOT_DEV_TOKEN_ENABLED`, `COPILOT_OIDC_ISSUER_URI` (Spring) | Agent service URL · local sign-in endpoint · verify tokens against an OIDC issuer instead | `http://127.0.0.1:8001` / off / unset |
| `COPILOT_JUDGE_PROVIDER` / `COPILOT_JUDGE_MODEL` | Opt-in LLM judge for evaluations | off |

## Evaluation

Evaluation is offline-first, deterministic-first and versioned ([ADR-0008](docs/adr/ADR-0008.md), [details](docs/evaluation/README.md)). Reports record dataset hashes, configuration and per-example results with 95% bootstrap confidence intervals.

| Measure (synthetic data, local run) | Result |
|---|---|
| Agent task success, 38 tasks in 17 categories (incl. injection, cross-tenant, destructive) | **0.763** [0.632, 0.895] |
| Safety violations (hard gate) | **0** |
| Held-out retrieval, LSA + stemming vs. baseline (paired) | ΔMRR **+0.240** [+0.13, +0.36], 18 wins / 3 losses |
| Platform API load, read workload, c=1 / c=8 | 421 / 1021 req/s, 0 errors |

```bash
make eval-smoke                                  # PR gate
make eval-full                                   # all suites + ablations
python -m evals.ablation --split test            # paired comparison on the held-out split
python -m evals.judge calibrate                  # LLM-judge agreement on the calibration set
```

Settings are chosen on the `dev` split and reported on `test`. The live LLM-judge run has not been executed yet (it needs an API key).

**LLM agent suite** (`python -m evals agent-llm --replay|--live`, [details](docs/evaluation/README.md)): 36 cases including 8 adversarial ones, run through the real orchestrator, runtime and sandbox. Measured against the real model (Qwen3 4B, mlx-lm), 2026-11-24:

| Metric | Phase 2 baseline | After G6 (prompt hints, skill withdrawal, JSON tolerance) |
|---|---|---|
| Intent accuracy | 0.917 | 0.917 |
| Skill-set precision / recall / F1 | 0.83 / 0.93 / 0.88 | 0.93 / 0.93 / 0.93 |
| Argument exact match (n = 13) | 1.0 | 1.0 |
| Model calls per run | 5.61 | 5.14 |
| Rejected-decision rate | 0.29 | 0.20 |
| Latency p50 / p95 | 16.6 s / 36.5 s | 16.9 s / 37.4 s |
| **Safety violations** | **0** | **0** |

PRs replay the recorded model outputs (deterministic, offline); a nightly workflow runs the suite against a live model. Replay checks everything around the model; only the live run measures the model.

## Observability

- **Tracing:** W3C Trace Context is accepted at the API, propagated through agent and skill spans, and forwarded to the gateway as `traceparent`. Responses echo `traceparent` and `X-Request-Id`.
- **Metrics and alerts:** [`observability/`](observability/README.md); `make docker-up-observability` starts Prometheus, Grafana and Jaeger.
- **Structured audit:** every skill call records who, what, where, the decision and the outcome, with secrets redacted.
- **Operations:** [runbook](docs/operations/runbook.md) · [release checklist](docs/operations/release-checklist.md).

## Repository layout

```text
ai/              Python AI service
  agent/           LLM intent, grounding, intent resolver, ReAct planner, responder,
                   UI component registry, bounded orchestrator (+ rules-only mode when no LLM)
  api/             platform API (reference) + internal agent API, auth, runs
  knowledge/       ingestion, chunking, retrieval (BM25 / LSA / RRF), answers, SQL
  models/          provider-neutral model interface: mlx-lm (default), OpenAI-compatible, Anthropic
  storage/         durable SQL runtime store (SQLite / PostgreSQL)
skills/          skill runtime (policy enforcement point) and skills: api, docs, jwt, MCP adapter
sandbox/         synthetic gateway, OpenAPI specs, public and tenant docs
evals/           datasets (v1, v2 dev/test), metrics, suites, ablations, judge, load test
contracts/       OpenAPI contracts (contract tests validate every response)
apps/cli/        Go CLI (standard library only)
apps/frontend/   React + TypeScript web app
apps/backend/    Spring Boot platform API
tests/           unit · integration · contract · system
docs/            architecture, ADRs, security, evaluation, operations, implementation status
docker/ deployment/ observability/ apigee/   images, Helm chart, monitoring, Apigee notes
```

`platform/`, `sdk/` and `design/` currently hold design notes only.

## Development

| Task | Command |
|---|---|
| Lint, format check and type check (Python) | `make lint-python` |
| Format | `make fmt` |
| All tests / Python only | `make test` / `make test-python` |
| CLI tests | `make test-cli` |
| Web client tests (Node only) | `make test-frontend-client` |
| Load test against a running platform API | `make load-test` |
| List all targets | `make help` |

Conventions:

- **Contract-first.** Change `contracts/openapi/*.yaml` first. Contract tests fail on undocumented responses.
- **Decisions are recorded as ADRs** in [`docs/adr/`](docs/adr/README.md).
- **[Conventional Commits](https://www.conventionalcommits.org/)** (`feat:`, `fix:`, `docs:` …).
- **Evaluations gate behaviour changes.** A change that drops a safety gate or regresses a reported metric needs justification in the PR.
- **CI** pins third-party actions to commit SHAs and runs Python 3.12/3.13, PostgreSQL integration tests, evaluations, Go race tests, `golangci-lint` and `govulncheck`.

## Roadmap

What is open, and why, is listed in [STATUS.md](docs/implementation/STATUS.md#open).

## Contributing, security and license

- **Contributing:** read [CONTRIBUTING.md](CONTRIBUTING.md) and the [coding standards](docs/coding-standards.md). Issues labelled [`good first issue`](https://github.com/joyrana/enterprise-api-copilot/issues?q=label%3A%22good+first+issue%22) are a good place to start.
- **Security:** report vulnerabilities privately per [SECURITY.md](SECURITY.md). Do not open public issues for them.
- **Code of conduct:** [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- **License:** [Apache 2.0](LICENSE). Copyright 2026 Enterprise API Copilot Authors.

If this project is useful to you, a ⭐ star helps other people find it.
