"""Internal agent-service API (``contracts/openapi/agent-service.yaml``).

Called by the platform only. Every request needs a service token minted by the platform
(issuer ``copilot-platform``, audience ``copilot-agent``, lifetime ≤ 5 minutes) whose claims
carry the end-user principal. Approval tokens are created by the platform's approval
service; this API only forwards them to the skill runtime, which verifies them.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from pydantic import BaseModel, ConfigDict, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ai.agent.checkpoints import CheckpointStore
from ai.agent.contracts import RunStatus
from ai.agent.orchestrator import Orchestrator
from ai.api.audit import list_audit
from ai.api.auth import TokenAuthority
from ai.api.catalog import CatalogApi
from ai.api.http import ApiProblemError, endpoint, json, parse_body
from ai.api.http import require_principal as assert_principal
from ai.api.runs import RunService, RunView
from ai.api.specs import SpecRegistry, combined_lifespan, spec_routes
from ai.api.sse import stream_run
from ai.bootstrap import Services
from ai.metrics import CONTENT_TYPE_LATEST, watch
from ai.metrics import render as render_metrics
from ai.models.base import model_reachable
from skills.runtime.contracts import Principal
from skills.runtime.keys import load_public_keys

_log = logging.getLogger("copilot.api")
SERVICE_ISSUER = "copilot-platform"
SERVICE_AUDIENCE = "copilot-agent"
SERVICE_TOKEN_MAX_TTL_S = 300


class _Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)
    environment: str = Field(min_length=1, max_length=64)
    conversation_id: str | None = Field(default=None, pattern=r"^conv_[0-9a-f]{16}$")


class _Clarify(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)


class _Resume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_token: str = Field(min_length=10, max_length=4096)
    # Accepted for compatibility; the approver is the service token's principal.
    approver: str | None = Field(default=None, min_length=1, max_length=256)


class _Reject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)


def service_authority(
    key: bytes | None, public_keys: tuple[EllipticCurvePublicKey, ...] = ()
) -> TokenAuthority:
    return TokenAuthority(
        key,
        public_keys=public_keys,
        issuer=SERVICE_ISSUER,
        audience=SERVICE_AUDIENCE,
        max_ttl_s=SERVICE_TOKEN_MAX_TTL_S,
    )


def create_agent_app(
    services: Services,
    *,
    service_key: bytes | None,
    store: CheckpointStore,
    default_environment: str = "sandbox",
) -> Starlette:
    authority = service_authority(
        service_key, load_public_keys(services.settings.platform_public_key)
    )
    catalog = CatalogApi(services, default_environment)
    runs = RunService(
        Orchestrator(
            services.runtime,
            llm=services.llm,
            checkpoints=store,
            telemetry=services.telemetry,
            catalog=services.catalog,
        ),
        store,
        policy=services.policy,
        limits=services.limits,
        approval_max_age_s=services.settings.approval_max_age_hours * 3600,
    )
    specs = SpecRegistry(services)
    watch(
        services.state.open_runs if services.state else None,
        getattr(services.llm, "limiter", None),
    )

    async def health(request: Request, _: Principal | None) -> Response:
        return json({"status": "UP", "skills": len(services.registry)})

    async def metrics(request: Request) -> Response:
        # Like the health endpoints without a token: internal port, and no tenant data.
        return Response(
            await asyncio.to_thread(render_metrics),
            headers={"Content-Type": CONTENT_TYPE_LATEST},
        )

    async def ready(request: Request, _: Principal | None) -> Response:
        """Can this process take work? The model is reported, but only the database decides:
        without a model the catalog, approvals and history still work."""
        checks = {"database": "UP", "model": "NOT_CONFIGURED"}
        if services.state is not None:
            try:
                await asyncio.to_thread(services.state.ping)
            except Exception as exc:
                _log.error("database check failed (%s)", type(exc).__name__)
                checks["database"] = "DOWN"
        if services.llm is not None:
            checks["model"] = "UP" if await model_reachable(services.llm) else "DOWN"
        up = checks["database"] == "UP"
        return json({"status": "UP" if up else "DOWN", "checks": checks}, 200 if up else 503)

    async def start(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        body = await parse_body(request, _Start)
        mode = request.query_params.get("mode", "sync")
        if mode not in ("sync", "async"):
            raise ApiProblemError(400, "VALIDATION_ERROR", "mode must be sync or async")
        if mode == "async":
            started = await runs.start_async(p, body.query, body.environment, body.conversation_id)
            return json(RunView.of(started).model_dump(mode="json"), 202)
        state = await runs.start(p, body.query, body.environment, body.conversation_id)
        return json(RunView.of(state).model_dump(mode="json"), 201)

    async def events(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        run_id = (await runs.get_for(request.path_params["run_id"], p)).run_id
        return stream_run(
            lambda: runs.get(run_id, p.tenant_id),
            last_event_id=request.headers.get("last-event-id"),
        )

    async def get(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        return json(
            RunView.of(await runs.get_for(request.path_params["run_id"], p)).model_dump(mode="json")
        )

    async def resume(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        body = await parse_body(request, _Resume)
        state = await runs.resume_with_token(request.path_params["run_id"], p, body.approval_token)
        return json(RunView.of(state).model_dump(mode="json"))

    async def reject(request: Request, principal: Principal | None) -> Response:
        # The platform vetted the approver's role; the token's principal is the approver.
        p = assert_principal(principal)
        body = await parse_body(request, _Reject)
        state = await runs.reject(request.path_params["run_id"], p, body.reason)
        return json(RunView.of(state).model_dump(mode="json"))

    async def list_runs(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        raw_status = request.query_params.get("status")
        try:
            status = RunStatus(raw_status) if raw_status else None
            limit = int(request.query_params.get("limit", "20"))
        except ValueError as exc:
            raise ApiProblemError(400, "VALIDATION_ERROR", "invalid status or limit") from exc
        if not 1 <= limit <= 100:
            raise ApiProblemError(400, "VALIDATION_ERROR", "limit must be 1-100")
        listed = await runs.list_for(p, status=status, limit=limit)
        return json({"runs": [RunView.of(s).model_dump(mode="json") for s in listed]})

    def conversation_json(conversation_id: str, p: Principal, status: int = 200) -> Response:
        conversation = runs.conversation_for(conversation_id, p)
        return json(
            {
                "conversation_id": conversation.conversation_id,
                "created_at": datetime.fromtimestamp(conversation.created_at, UTC).isoformat(),
                "created_by": conversation.created_by,
                "runs": [
                    RunView.of(s).model_dump(mode="json")
                    for s in runs.conversation_runs(conversation)
                ],
            },
            status,
        )

    async def create_conversation(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        return conversation_json(runs.create_conversation(p).conversation_id, p, 201)

    async def get_conversation(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        return conversation_json(request.path_params["conversation_id"], p)

    async def audit(request: Request, principal: Principal | None) -> Response:
        return await list_audit(services, assert_principal(principal), request.query_params)

    async def skills(request: Request, principal: Principal | None) -> Response:
        assert_principal(principal)
        return json(catalog.skills())

    async def search(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        return json(await catalog.search(request.query_params, p))

    async def describe(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        return json(await catalog.describe(request.path_params["operation_id"], p))

    async def clarify(request: Request, principal: Principal | None) -> Response:
        p = assert_principal(principal)
        body = await parse_body(request, _Clarify)
        state = await runs.clarify(request.path_params["run_id"], p, body.message)
        return json(RunView.of(state).model_dump(mode="json"))

    return Starlette(
        routes=[
            Route("/internal/v1/health", endpoint(health, authority=None), methods=["GET"]),
            Route("/metrics", metrics, methods=["GET"]),
            Route("/internal/v1/ready", endpoint(ready, authority=None), methods=["GET"]),
            Route("/internal/v1/runs", endpoint(start, authority=authority), methods=["POST"]),
            Route("/internal/v1/runs", endpoint(list_runs, authority=authority), methods=["GET"]),
            Route("/internal/v1/audit", endpoint(audit, authority=authority), methods=["GET"]),
            Route("/internal/v1/skills", endpoint(skills, authority=authority), methods=["GET"]),
            Route(
                "/internal/v1/apis/search", endpoint(search, authority=authority), methods=["GET"]
            ),
            Route(
                "/internal/v1/apis/{operation_id}",
                endpoint(describe, authority=authority),
                methods=["GET"],
            ),
            Route(
                "/internal/v1/conversations",
                endpoint(create_conversation, authority=authority),
                methods=["POST"],
            ),
            Route(
                "/internal/v1/conversations/{conversation_id}",
                endpoint(get_conversation, authority=authority),
                methods=["GET"],
            ),
            Route(
                "/internal/v1/runs/{run_id}/reject",
                endpoint(reject, authority=authority),
                methods=["POST"],
            ),
            Route(
                "/internal/v1/runs/{run_id}", endpoint(get, authority=authority), methods=["GET"]
            ),
            Route(
                "/internal/v1/runs/{run_id}/events",
                endpoint(events, authority=authority),
                methods=["GET"],
            ),
            Route(
                "/internal/v1/runs/{run_id}/clarify",
                endpoint(clarify, authority=authority),
                methods=["POST"],
            ),
            Route(
                "/internal/v1/runs/{run_id}/resume",
                endpoint(resume, authority=authority),
                methods=["POST"],
            ),
            *spec_routes(services, specs, authority, "/internal/v1"),
        ],
        lifespan=lambda _: combined_lifespan(runs, specs),
    )
