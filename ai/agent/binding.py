"""Deterministic argument binding from extracted entities to an operation's contract.

Only values the user actually supplied (parsed entities) are bound. Required fields that
cannot be bound are reported as missing so the run asks for clarification instead of
guessing — the model never invents identifiers or amounts. Text from retrieved documents
is never a source of arguments (threat model T1).
"""

from __future__ import annotations

from typing import Any

from ai.agent.contracts import Entities
from skills.runtime.redaction import REDACTED, redact

_ENTITY_FIELDS = {
    "payment_id": "payment_id",
    "customer_id": "customer_id",
    "order_id": "order_id",
    "amount": "amount_minor",
    "currency": "currency",
    "status": "status_filter",
    "reason": "refund_reason",
}


def _entity(entities: Entities, field: str, schema: dict[str, Any] | None = None) -> Any:
    attr = _ENTITY_FIELDS.get(field)
    value = getattr(entities, attr) if attr else None
    return value if value is not None else _named(entities, field, schema or {})


def _named(entities: Entities, field: str, schema: dict[str, Any]) -> Any:
    """What the user wrote for exactly this field, in the type the contract asks for."""
    value = entities.named.get(field)
    # Never a credential, nor the mask of one that storage removed.
    if value == REDACTED or redact({field: value}) != {field: value}:
        return None
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if value is None or not isinstance(value, str) or "string" in kinds:
        return value
    try:
        if "integer" in kinds:
            return int(value)
        if "number" in kinds:
            return float(value)
    except ValueError:
        return None
    if "boolean" in kinds:
        return {"true": True, "false": False}.get(value.lower())
    return None if "array" in kinds or "object" in kinds else value


def bind_call_arguments(
    describe: dict[str, Any], entities: Entities
) -> tuple[dict[str, Any], list[str]]:
    args: dict[str, Any] = {"operation_id": describe["operation_id"]}
    missing: list[str] = []
    path_params: dict[str, str] = {}
    query: dict[str, Any] = {}
    for param in describe.get("parameters", []):
        value = _entity(entities, param["name"], param.get("schema"))
        if param["location"] == "path":
            if value is None:
                missing.append(f"path.{param['name']}")
            else:
                path_params[param["name"]] = str(value)
        elif param["location"] == "query" and value is not None:
            allowed = (param.get("schema") or {}).get("enum")
            if allowed is None or value in allowed:
                query[param["name"]] = value
    if path_params:
        args["path_params"] = path_params
    if query:
        args["query"] = query

    schema = describe.get("request_body_schema")
    if schema:
        body: dict[str, Any] = {}
        properties = schema.get("properties", {})
        for name, prop in properties.items():
            value = _entity(entities, name, prop)
            if value is None:
                continue
            allowed = (prop or {}).get("enum")
            if allowed is not None and value not in allowed:
                continue
            body[name] = value
        for name in schema.get("required", []):
            if name not in body:
                missing.append(f"body.{name}")
        if body or describe.get("request_body_required"):
            args["body"] = body
    return args, missing
