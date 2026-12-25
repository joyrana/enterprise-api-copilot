"""Publishing a tenant's API descriptions (``…/api-specs``).

Anyone with ``catalog:read`` may list them; ``apis:manage`` publishes, restores and removes
them. Every change is a new, audited revision. The database holds the documents; each process
keeps them parsed and looks for changes every few seconds, so a replica may answer from the
previous revision for that long. An approved call is safe from this: approval covers the exact
request, which is validated again when it is sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ai.api.auth import TokenAuthority
from ai.api.http import ApiProblemError, endpoint, json, parse_body, require_principal
from ai.bootstrap import Services
from ai.knowledge.openapi import (
    API_ID,
    MAX_SPEC_BYTES,
    ApiSpec,
    SpecError,
    load_spec,
    review_spec,
)
from ai.storage.sql_store import SpecRecord, SqlRuntimeStore
from skills.runtime.audit import AuditEvent
from skills.runtime.contracts import Principal
from skills.runtime.policy import APIS_MANAGE, CATALOG_READ

_log = logging.getLogger("copilot.specs")
REFRESH_INTERVAL_S = 3.0
MAX_TENANT_SPECS = 50
MAX_TENANT_OPERATIONS = 5000
# The document travels inside a JSON string, which escapes quotes and line breaks.
MAX_PUBLISH_BYTES = MAX_SPEC_BYTES * 3 // 2


class _Publish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: str = Field(min_length=1, max_length=MAX_SPEC_BYTES)


class _Restore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


class SpecRegistry:
    def __init__(self, services: Services) -> None:
        self._services = services
        self._catalog = services.catalog
        self._store = services.state or SqlRuntimeStore.open(":memory:")
        self._loaded: dict[tuple[str, str], tuple[int, ApiSpec]] = {}
        self._changes = -1
        self._mutex = threading.Lock()
        self.refresh()

    # ── keeping the catalog current ──────────────────────────────────────────
    def refresh(self) -> None:
        """Load what changed since the last call. Cheap when nothing did."""
        with self._mutex:
            changes = self._store.spec_changes()
            if changes == self._changes:
                return
            active = {(r.tenant_id, r.api_id): r for r in self._store.active_specs()}
            touched = {key[0] for key in self._loaded.keys() - active.keys()}
            loaded = {k: v for k, v in self._loaded.items() if k in active}
            for key, record in active.items():
                if key in loaded and loaded[key][0] == record.revision:
                    continue
                touched.add(record.tenant_id)
                loaded.pop(key, None)
                document = self._store.spec_document(*key, record.revision) or ""
                try:
                    spec = load_spec(document, api_id=record.api_id)
                    problems, _ = review_spec(spec, allowed_paths=self._paths(record.tenant_id))
                    if problems:
                        raise SpecError(problems[0])
                except SpecError as exc:
                    # Checked when it was published, so the configuration has changed since.
                    _log.error("API %s of tenant %s is not available: %s", key[1], key[0], exc)
                    continue
                loaded[key] = (record.revision, spec)
            for tenant_id in touched:
                own = [spec for (t, _), (_, spec) in sorted(loaded.items()) if t == tenant_id]
                self._catalog.set_tenant(tenant_id, own)
            self._loaded, self._changes = loaded, changes

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async def loop() -> None:
            while True:
                await asyncio.sleep(REFRESH_INTERVAL_S)
                try:
                    await asyncio.to_thread(self.refresh)
                except Exception:
                    _log.exception("could not refresh API descriptions")

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()

    # ── reading ──────────────────────────────────────────────────────────────
    def available(self, tenant_id: str) -> list[dict[str, Any]]:
        shared = [
            {
                "api_id": s.api_id,
                "title": s.title,
                "version": s.version,
                "operations": len(s.operations),
                "scope": "shared",
            }
            for s in self._catalog.shared_specs()
        ]
        own = [_record_json(r) for r in self._store.active_specs() if r.tenant_id == tenant_id]
        return [*own, *shared]

    def describe(self, tenant_id: str, api_id: str) -> dict[str, Any]:
        revisions = self._store.spec_revisions(tenant_id, api_id)
        if not revisions:
            raise ApiProblemError(404, "RESOURCE_NOT_FOUND", "no such API description")
        return {"api_id": api_id, "revisions": [_record_json(r) for r in revisions]}

    # ── changing ─────────────────────────────────────────────────────────────
    def _paths(self, tenant_id: str) -> list[str]:
        paths = self._services.settings.api_paths
        return paths.get(tenant_id, paths.get("*", []))

    def check(self, tenant_id: str, api_id: str, document: str) -> tuple[ApiSpec, list[str]]:
        """The parsed description and its warnings; refuses what must not be published."""
        if not API_ID.match(api_id):
            raise ApiProblemError(
                400, "VALIDATION_ERROR", "the API id needs lower-case letters, digits and '-'"
            )
        allowed = self._paths(tenant_id)
        if not allowed:
            raise ApiProblemError(
                403,
                "ACCESS_DENIED",
                "your organisation has no gateway paths to publish (COPILOT_API_PATHS)",
            )
        try:
            spec = load_spec(document, api_id=api_id)
            problems, warnings = review_spec(spec, allowed_paths=allowed)
        except SpecError as exc:
            raise ApiProblemError(400, "INVALID_SPEC", str(exc)) from exc
        except (AttributeError, TypeError, ValueError) as exc:
            raise ApiProblemError(
                400, "INVALID_SPEC", "the document does not follow the OpenAPI structure"
            ) from exc
        others = [s for s in self._catalog.tenant_specs(tenant_id) if s.api_id != api_id]
        taken = {
            op.operation_id: s.api_id
            for s in [*self._catalog.shared_specs(), *others]
            for op in s.operations
        }
        problems += [
            f"operationId '{op.operation_id}' is already used by {taken[op.operation_id]}"
            for op in spec.operations
            if op.operation_id in taken
        ]
        if len(others) >= MAX_TENANT_SPECS:
            problems.append(f"an organisation can publish {MAX_TENANT_SPECS} APIs")
        if sum(len(s.operations) for s in [*others, spec]) > MAX_TENANT_OPERATIONS:
            problems.append(f"an organisation can publish {MAX_TENANT_OPERATIONS} operations")
        if problems:
            more = f"; and {len(problems) - 8} more" if len(problems) > 8 else ""
            raise ApiProblemError(400, "INVALID_SPEC", "; ".join(problems[:8]) + more)
        return spec, warnings[:50]

    def publish(
        self, principal: Principal, api_id: str, document: str, *, dry_run: bool
    ) -> dict[str, Any]:
        self.refresh()
        spec, warnings = self.check(principal.tenant_id, api_id, document)
        digest = hashlib.sha256(document.encode()).hexdigest()
        revisions = self._store.spec_revisions(principal.tenant_id, api_id)
        current = next((r for r in revisions if r.active), None)
        published = not dry_run and (current is None or current.content_hash != digest)
        if published:
            self._store.publish_spec(
                principal.tenant_id,
                api_id,
                title=spec.title,
                api_version=spec.version,
                operations=len(spec.operations),
                content_hash=digest,
                document=document,
                created_by=principal.subject,
            )
            self.refresh()
            current = self._active(principal.tenant_id, api_id)
        return {
            "api_id": api_id,
            "title": spec.title,
            "version": spec.version,
            "operations": len(spec.operations),
            "revision": current.revision if current and not dry_run else None,
            "published": published,
            "warnings": warnings,
        }

    def restore(self, principal: Principal, api_id: str, revision: int) -> dict[str, Any]:
        self.refresh()
        document = self._store.spec_document(principal.tenant_id, api_id, revision)
        if document is None:
            raise ApiProblemError(404, "RESOURCE_NOT_FOUND", "no such revision")
        self.check(principal.tenant_id, api_id, document)  # against today's rules
        self._store.activate_spec(principal.tenant_id, api_id, revision)
        self.refresh()
        return self.describe(principal.tenant_id, api_id)

    def remove(self, principal: Principal, api_id: str) -> dict[str, Any]:
        if not self._store.activate_spec(principal.tenant_id, api_id, None):
            raise ApiProblemError(404, "RESOURCE_NOT_FOUND", "no such API description")
        self.refresh()
        return {"api_id": api_id, "removed": True}

    def _active(self, tenant_id: str, api_id: str) -> SpecRecord | None:
        return next((r for r in self._store.spec_revisions(tenant_id, api_id) if r.active), None)


def _record_json(r: SpecRecord) -> dict[str, Any]:
    return {
        "api_id": r.api_id,
        "title": r.title,
        "version": r.api_version,
        "operations": r.operations,
        "scope": "tenant",
        "revision": r.revision,
        "active": r.active,
        "sha256": r.content_hash,
        "created_by": r.created_by,
        "created_at": datetime.fromtimestamp(r.created_at, UTC).isoformat(),
    }


def spec_routes(
    services: Services, registry: SpecRegistry, authority: TokenAuthority, prefix: str
) -> list[Route]:
    async def authorize(principal: Principal | None, permission: str) -> Principal:
        p = require_principal(principal)
        decision = await services.policy.decide(p, frozenset({permission}), "*")
        if not decision.allowed:
            raise ApiProblemError(403, "ACCESS_DENIED", f"this needs {permission}")
        return p

    async def audited(
        p: Principal, action: str, arguments: dict[str, Any], change: Any
    ) -> dict[str, Any]:
        """Run ``change`` off the event loop (parsing takes time) and record how it ended."""
        outcome, code = "failed", "INTERNAL_ERROR"
        try:
            result: dict[str, Any] = await asyncio.to_thread(change)
            outcome, code = "succeeded", ""
            return result
        except ApiProblemError as exc:
            outcome, code = "denied" if exc.status == 403 else "failed", exc.code
            raise
        finally:
            await services.audit.emit(
                AuditEvent.build(
                    event_type="api_spec.change",
                    skill_id=f"apis.{action}",
                    skill_version="1",
                    side_effect="WRITE",
                    tenant_id=p.tenant_id,
                    subject=p.subject,
                    environment="*",
                    correlation_id=f"api_{uuid.uuid4().hex[:16]}",
                    outcome=outcome,
                    error_code=code or None,
                    arguments=arguments,
                )
            )

    async def list_specs(request: Request, principal: Principal | None) -> Response:
        p = await authorize(principal, CATALOG_READ)
        return json({"specs": registry.available(p.tenant_id)})

    async def get_spec(request: Request, principal: Principal | None) -> Response:
        p = await authorize(principal, CATALOG_READ)
        return json(registry.describe(p.tenant_id, request.path_params["api_id"]))

    async def publish(request: Request, principal: Principal | None) -> Response:
        p = await authorize(principal, APIS_MANAGE)
        body = await parse_body(request, _Publish, limit=MAX_PUBLISH_BYTES)
        api_id = request.path_params["api_id"]
        dry_run = request.query_params.get("dry_run") == "true"

        def change() -> dict[str, Any]:
            return registry.publish(p, api_id, body.document, dry_run=dry_run)

        if dry_run:
            return json(await asyncio.to_thread(change))
        digest = hashlib.sha256(body.document.encode()).hexdigest()
        return json(await audited(p, "publish", {"api_id": api_id, "sha256": digest}, change))

    async def restore(request: Request, principal: Principal | None) -> Response:
        p = await authorize(principal, APIS_MANAGE)
        revision = (await parse_body(request, _Restore)).revision
        api_id = request.path_params["api_id"]
        return json(
            await audited(
                p,
                "restore",
                {"api_id": api_id, "revision": revision},
                lambda: registry.restore(p, api_id, revision),
            )
        )

    async def remove(request: Request, principal: Principal | None) -> Response:
        p = await authorize(principal, APIS_MANAGE)
        api_id = request.path_params["api_id"]
        return json(
            await audited(p, "remove", {"api_id": api_id}, lambda: registry.remove(p, api_id))
        )

    one = f"{prefix}/api-specs/{{api_id}}"
    return [
        Route(path, endpoint(handler, authority=authority), methods=[method])
        for path, handler, method in (
            (f"{prefix}/api-specs", list_specs, "GET"),
            (one, get_spec, "GET"),
            (one, publish, "PUT"),
            (one, remove, "DELETE"),
            (f"{one}/restore", restore, "POST"),
        )
    ]


@asynccontextmanager
async def combined_lifespan(runs: Any, registry: SpecRegistry) -> AsyncIterator[None]:
    async with registry.lifespan(), runs.lifespan():
        yield
