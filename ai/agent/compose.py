"""The reply without a model: a plain account of what the steps returned."""

from __future__ import annotations

import json

from ai.agent.contracts import Intent, RunState, RunStatus, active_seconds
from ai.agent.planner import CALL_SKILLS


def compose_reply(state: RunState) -> None:
    """Set ``state.message`` and ``state.evidence`` from the results of the run."""
    if state.intent is None:
        raise RuntimeError("cannot compose a response without an intent")
    intent = state.intent.intent
    out = {k: v.output for k, v in state.results.items() if v.ok and v.output is not None}
    evidence: list[str] = []
    lines: list[str] = []
    if "search" in out and intent is Intent.API_DISCOVERY:
        hits = out["search"].get("results", [])
        if not hits:
            lines.append("I couldn't find an API operation matching that request.")
        for hit in hits[:5]:
            lines.append(
                f"- {hit['operation_id']}: {hit['method']} {hit['path']} — {hit['summary']} "
                f"(scopes: {', '.join(hit['scopes']) or 'none'})"
            )
            evidence.append(hit["source_id"])
    if "describe" in out and intent in (Intent.API_EXPLANATION, Intent.API_EXECUTION):
        d = out["describe"]
        evidence.append(f"openapi:{d['operation_id']}")
        if intent is Intent.API_EXPLANATION:
            required = [p["name"] for p in d["parameters"] if p["required"]]
            lines += [
                f"{d['operation_id']} — {d['method']} {d['path']} ({d['api_title']} "
                f"{d['api_version']})",
                d["description"] or d["summary"],
                f"Authentication: {d['authentication']}.",
                f"Required parameters: {', '.join(required) or 'none'}.",
                f"Request body required: {'yes' if d['request_body_required'] else 'no'}"
                + (
                    f"; fields: {', '.join(d['request_body_schema'].get('required', []))}"
                    if d.get("request_body_schema")
                    else ""
                ),
                f"Responses: {', '.join(f'{c} {t}' for c, t in d['responses'].items())}.",
            ]
    if "codegen" in out:
        gen = out["codegen"]
        evidence.append(f"openapi:{gen['operation_id']}")
        for lang, snippet in gen["snippets"].items():
            lines.append(f"{lang}:\n{snippet}")
        lines += gen["notes"]
    if "call" in out:
        c = out["call"]
        evidence.append(f"correlation:{c['correlation_id']}")
        verdict = "succeeded" if c["ok"] else "was rejected by the API"
        lines.append(
            f"{c['method']} {c['path']} {verdict} with HTTP {c['status_code']} (correlation "
            f"id {c['correlation_id']})."
        )
        if c["ok"] and isinstance(c["response_body"], dict):
            summary = {
                k: c["response_body"][k]
                for k in ("id", "status", "amount", "currency", "count")
                if k in c["response_body"]
            }
            if summary:
                lines.append("Result: " + json.dumps(summary))
        if c.get("retry_after_s"):
            lines.append(f"Retry after {c['retry_after_s']} seconds.")
        lines.append("Equivalent cURL:\n" + c["curl"])
    for key in ("docs", "explain"):
        if key in out:
            answer = out[key]["answer"]
            lines.append(answer["text"])
            evidence += [cite["source_id"] for cite in answer.get("citations", [])]
    if "inspect" in out:
        t = out["inspect"]
        lines.append(
            f"Token: alg {t['algorithm']}, expires {t['expires_at'] or 'never'}, scopes "
            f"{', '.join(t['scopes']) or 'none'}."
        )
        lines += [f"- {issue}" for issue in t["issues"]] or ["- no problems detected"]
        lines.append(t["note"])
    if state.mode == "agentic":
        evidence = all_evidence(state)
    state.evidence = evidence
    finish(state, RunStatus.COMPLETED, "\n".join(line for line in lines if line))


def all_evidence(state: RunState) -> list[str]:
    evidence: list[str] = []
    for result in state.results.values():
        out = result.output or {}
        if not result.ok:
            continue
        if result.skill_id == "api.search":
            evidence += [hit["source_id"] for hit in out.get("results", [])[:5]]
        elif result.skill_id in ("api.describe", "code.generate"):
            evidence.append(f"openapi:{out['operation_id']}")
        elif result.skill_id in CALL_SKILLS and out.get("correlation_id"):
            evidence.append(f"correlation:{out['correlation_id']}")
        elif result.skill_id == "docs.search":
            evidence += [p["source_id"] for p in out.get("passages", [])]
    return list(dict.fromkeys(evidence))


def finish(state: RunState, status: RunStatus, message: str) -> RunState:
    state.status = status
    state.message = message
    state.elapsed_s = round(active_seconds(state), 4)
    return state
