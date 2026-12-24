"""OpenAPI 3.x ingestion into a typed operation catalog.

Untrusted-input rules (threat model T2):

* size limit before parsing; ``yaml.safe_load`` only;
* a budget on resolved nodes: nested references cannot multiply into a huge document;
* only local ``#/...`` references are resolved, with a depth bound; external references
  are not fetched;
* the spec's ``servers`` block is recorded for information but **never used** to build
  execution URLs — the gateway base URL comes from configuration only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

import jsonschema
import yaml
from pydantic import BaseModel, Field

from ai.knowledge.documents import PUBLIC_TENANT, Document, SourceType

MAX_SPEC_BYTES = 2_000_000
MAX_REF_DEPTH = 8
MAX_OPERATIONS = 2000
MAX_NODES = 1_000_000
HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


API_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_OPERATION_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_PATH = re.compile(r"^(/[A-Za-z0-9_.~:@-]*(\{[A-Za-z0-9_.-]+\}[A-Za-z0-9_.~:@-]*)*)+$")
_PLACEHOLDER = re.compile(r"\{([^}]+)\}")
# A quantified group that itself contains a quantifier, as in (a+)+: exponential to match.
_SLOW_PATTERN = re.compile(r"\([^)]*[+*}][^)]*\)[+*{]")


class SpecError(ValueError):
    pass


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """``safe_load`` without dates: ``2024-01-01`` stays the string that JSON would have."""


_Loader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if not tag.endswith(":timestamp")]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class ApiParameter(BaseModel):
    name: str
    location: str  # path | query | header | cookie
    required: bool = False
    description: str = ""
    schema_: dict[str, Any] = Field(default_factory=dict, alias="schema")

    model_config = {"populate_by_name": True}


class ApiOperation(BaseModel):
    api_id: str
    api_version: str
    api_title: str
    operation_id: str
    method: str
    path: str
    summary: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    parameters: list[ApiParameter] = Field(default_factory=list)
    request_body_schema: dict[str, Any] | None = None
    request_body_required: bool = False
    responses: dict[str, str] = Field(default_factory=dict)
    scopes: list[str] = Field(default_factory=list)
    security_schemes: list[str] = Field(default_factory=list)
    deprecated: bool = False

    @property
    def requires_idempotency_key(self) -> bool:
        return any(
            p.location == "header" and p.name.lower() == "idempotency-key" and p.required
            for p in self.parameters
        )

    def index_text(self) -> str:
        params = " ".join(f"{p.name} {p.description}" for p in self.parameters)
        responses = " ".join(f"{code} {desc}" for code, desc in self.responses.items())
        body_fields = ""
        if self.request_body_schema:
            body_fields = " ".join(self.request_body_schema.get("properties", {}).keys())
        return " ".join(
            [
                self.operation_id,
                self.method.upper(),
                self.path,
                self.summary,
                self.description,
                " ".join(self.tags),
                self.api_title,
                params,
                body_fields,
                " ".join(self.scopes),
                responses,
            ]
        )


class ApiSpec(BaseModel):
    api_id: str
    title: str
    version: str
    operations: list[ApiOperation]
    declared_servers: list[str] = Field(default_factory=list)  # informational only
    token_urls: list[str] = Field(default_factory=list)  # informational only


MAX_NESTING = 64


def _resolve(
    node: Any, root: dict[str, Any], budget: list[int], hops: int = 0, nesting: int = 0
) -> Any:
    """Inline local ``$ref``s. ``hops`` bounds reference chains (and cycles); ``nesting``
    bounds structural depth so hostile documents cannot exhaust the stack."""
    if nesting > MAX_NESTING:
        raise SpecError("spec nesting too deep")
    budget[0] -= 1
    if budget[0] < 0:
        raise SpecError("spec is too large once its references are resolved")
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if not ref.startswith("#/"):
                return {"x-unresolved": "external reference not fetched"}
            if hops >= MAX_REF_DEPTH:
                return {"x-unresolved": "max reference depth exceeded"}
            target: Any = root
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    raise SpecError(f"unresolvable reference {ref}")
                target = target[part]
            return _resolve(target, root, budget, hops + 1, nesting + 1)
        return {str(k): _resolve(v, root, budget, hops, nesting + 1) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, root, budget, hops, nesting + 1) for v in node]
    return node


def _schema_3_0(node: Any) -> Any:
    """OpenAPI 3.0 schemas in JSON Schema 2020-12 terms (3.1 schemas already are)."""
    if isinstance(node, list):
        return [_schema_3_0(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {k: _schema_3_0(v) for k, v in node.items()}
    if out.get("nullable") is True and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
        if isinstance(out.get("enum"), list) and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
    for bound, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
        if isinstance(out.get(exclusive), bool):
            if out.pop(exclusive) and bound in out:
                out[exclusive] = out.pop(bound)
    return out


def _parse(raw: str | bytes) -> Any:
    try:
        if raw.lstrip()[:1] in ("{", b"{"):
            return json.loads(raw)
        return yaml.load(raw, Loader=_Loader)  # noqa: S506 - derived from the safe loader
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        where = getattr(exc, "problem_mark", None)
        line = f" (line {where.line + 1})" if where else ""
        raise SpecError(f"not valid YAML or JSON{line}") from exc


def load_spec(raw: str | bytes | dict[str, Any], *, api_id: str) -> ApiSpec:
    if isinstance(raw, str | bytes):
        if len(raw) > MAX_SPEC_BYTES:
            raise SpecError("spec exceeds size limit")
        data = _parse(raw)
    else:
        data = raw
    if not isinstance(data, dict) or not str(data.get("openapi", "")).startswith("3."):
        raise SpecError("only OpenAPI 3.x documents are supported")
    info = data.get("info") or {}
    title = str(info.get("title", api_id))
    version = str(info.get("version", "0"))
    schemes = (data.get("components") or {}).get("securitySchemes") or {}
    global_security = data.get("security") or []
    token_urls: list[str] = []
    for scheme in schemes.values():
        for flow in ((scheme or {}).get("flows") or {}).values():
            if isinstance(flow, dict) and "tokenUrl" in flow:
                token_urls.append(str(flow["tokenUrl"]))

    budget = [MAX_NODES]
    schema_of = _schema_3_0 if str(data["openapi"]).startswith("3.0") else (lambda s: s)
    operations: list[ApiOperation] = []
    for path, item in (data.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters") or []
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            if len(operations) >= MAX_OPERATIONS:
                raise SpecError("too many operations")
            # Response schemas are not used, and are usually the largest part.
            wanted = {
                k: v for k, v in op.items() if k not in ("responses", "callbacks", "x-codeSamples")
            }
            responses = {
                str(code): _resolve(_without_content(resp, data), data, budget)
                for code, resp in (op.get("responses") or {}).items()
            }
            op = _resolve(wanted, data, budget)
            own = op.get("parameters") or []
            overridden = {(p.get("name"), p.get("in")) for p in own if isinstance(p, dict)}
            params_raw = [
                p
                for p in _resolve(shared_params, data, budget)
                if isinstance(p, dict) and (p.get("name"), p.get("in")) not in overridden
            ] + own
            params = [
                ApiParameter(
                    name=str(p.get("name", "")),
                    location=str(p.get("in", "")),
                    required=bool(p.get("required", p.get("in") == "path")),
                    description=str(p.get("description", "")),
                    schema=schema_of(p.get("schema") or {}),
                )
                for p in params_raw
                if isinstance(p, dict)
            ]
            body = op.get("requestBody") or {}
            body_schema = None
            content = body.get("content") or {}
            if "application/json" in content:
                body_schema = schema_of((content["application/json"] or {}).get("schema"))
            security = op.get("security", global_security) or []
            scopes: list[str] = []
            scheme_names: list[str] = []
            for requirement in security:
                for name, req_scopes in (requirement or {}).items():
                    scheme_names.append(str(name))
                    scopes.extend(str(s) for s in req_scopes or [])
            operations.append(
                ApiOperation(
                    api_id=api_id,
                    api_version=version,
                    api_title=title,
                    operation_id=str(op.get("operationId") or f"{method}_{path}"),
                    method=method.upper(),
                    path=str(path),
                    summary=str(op.get("summary", "")),
                    description=str(op.get("description", "")),
                    tags=[str(t) for t in op.get("tags") or []],
                    parameters=params,
                    request_body_schema=body_schema,
                    request_body_required=bool(body.get("required", False)),
                    responses={
                        code: str((resp or {}).get("description", ""))
                        for code, resp in responses.items()
                    },
                    scopes=sorted(set(scopes)),
                    security_schemes=sorted(set(scheme_names)),
                    deprecated=bool(op.get("deprecated", False)),
                )
            )
    return ApiSpec(
        api_id=api_id,
        title=title,
        version=version,
        operations=operations,
        declared_servers=[
            str(s.get("url", "")) for s in data.get("servers") or [] if isinstance(s, dict)
        ],
        token_urls=token_urls,
    )


def _without_content(response: Any, root: dict[str, Any]) -> Any:
    if isinstance(response, dict) and isinstance(ref := response.get("$ref"), str):
        name = ref.removeprefix("#/components/responses/")
        response = ((root.get("components") or {}).get("responses") or {}).get(name)
    if not isinstance(response, dict):
        return {}
    return {"description": response.get("description", "")}


def review_spec(spec: ApiSpec, *, allowed_paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """(problems, warnings) of a description somebody wants to publish.

    A problem prevents publishing. ``allowed_paths`` are the gateway path prefixes the tenant
    may describe: one gateway credential serves all tenants, so without them a tenant could
    describe, and then call, another tenant's API.
    """
    problems: list[str] = []
    warnings: list[str] = []
    if not spec.operations:
        problems.append("the document describes no operations")
    if len(spec.version) > 64 or len(spec.title) > 200:
        problems.append("info.title is limited to 200 and info.version to 64 characters")
    seen: set[str] = set()
    for op in spec.operations:
        at = f"{op.method} {op.path}"
        if op.operation_id in seen:
            problems.append(f"{at}: operationId '{op.operation_id}' is used twice")
        seen.add(op.operation_id)
        if not _OPERATION_ID.match(op.operation_id):
            problems.append(f"{at}: needs an operationId of letters, digits, '.', '_' and '-'")
        if not _PATH.match(op.path) or "//" in op.path or "/." in op.path:
            problems.append(f"{at}: the path is not a plain path")
        elif not any(op.path.startswith(prefix) for prefix in allowed_paths):
            problems.append(f"{at}: your organisation may only publish {', '.join(allowed_paths)}")
        declared = {p.name for p in op.parameters if p.location == "path"}
        if missing := set(_PLACEHOLDER.findall(op.path)) - declared:
            problems.append(f"{at}: undeclared path parameters {sorted(missing)}")
        for what, schema in [
            *((f"parameter '{p.name}'", p.schema_) for p in op.parameters),
            ("the request body", op.request_body_schema or {}),
        ]:
            if reason := _schema_problem(schema):
                problems.append(f"{at}: the schema of {what} {reason}")
        for p in op.parameters:
            if p.required and p.location in ("header", "cookie"):
                if p.name.lower() not in ("idempotency-key", "authorization"):
                    warnings.append(f"{at}: requires {p.location} '{p.name}', which is never sent")
        if op.request_body_required and op.request_body_schema is None:
            warnings.append(f"{at}: takes a body that is not JSON, so it cannot be called")
        if op.method in ("POST", "PATCH") and not op.requires_idempotency_key:
            warnings.append(
                f"{at}: does not require an Idempotency-Key, so an unanswered call is not repeated"
            )
    if spec.declared_servers:
        warnings.append("'servers' is ignored: calls go to the configured gateway")
    return problems, warnings


def _schema_problem(schema: Any) -> str | None:
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        return f"is not valid: {exc.message[:120]}"
    todo = [schema]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            todo.extend(node)
        elif isinstance(node, dict):
            todo.extend(node.values())
            pattern = node.get("pattern")
            if isinstance(pattern, str):
                if len(pattern) > 500 or _SLOW_PATTERN.search(pattern):
                    return "has a pattern that may take too long to check"
                try:
                    re.compile(pattern)
                except re.error:
                    return "has a pattern that is not supported"
    return None


def operation_documents(spec: ApiSpec, *, tenant_id: str) -> list[Document]:
    """One knowledge document per operation, so retrieval can cite an operation directly."""
    return [
        Document(
            # Shared descriptions keep the short id that evaluations refer to.
            doc_id=f"{spec.api_id}:{op.operation_id}"
            if tenant_id == PUBLIC_TENANT
            else f"{tenant_id}/{spec.api_id}:{op.operation_id}"[:256],
            version=spec.version,
            tenant_id=tenant_id,
            source_type=SourceType.OPENAPI_OPERATION,
            title=f"{op.method} {op.path}",
            uri=f"openapi://{spec.api_id}/{op.operation_id}",
            text=op.index_text(),
            metadata={"api_id": spec.api_id, "operation_id": op.operation_id},
        )
        for op in spec.operations
    ]
