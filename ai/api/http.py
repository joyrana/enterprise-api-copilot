"""HTTP plumbing shared by both APIs: errors, request IDs, auth, body limits.

Error bodies use the platform ``ApiError`` shape (``code``, ``message``, ``requestId``,
``path``, ``timestamp``) — the same fields as the backend's ``ApiErrorResponse``.
Unexpected exceptions return a generic 500 and are logged by type only.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ai.api.auth import AuthError, TokenAuthority, bearer
from ai.api.runs import (
    ConversationNotFoundError,
    RunConflictError,
    RunForbiddenError,
    RunNotFoundError,
    ShuttingDownError,
)
from ai.metrics import HTTP, REFUSED
from ai.models.limiter import ModelBusyError
from ai.storage.limits import QuotaExceededError
from ai.storage.sql_store import database_unavailable
from ai.telemetry import parse_traceparent, trace_scope
from skills.runtime.contracts import Principal

_log = logging.getLogger("copilot.api")
MAX_BODY_BYTES = 64 * 1024
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
M = TypeVar("M", bound=BaseModel)


class ApiProblemError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def request_id(request: Request) -> str:
    supplied = request.headers.get("x-request-id", "")
    return supplied if _REQUEST_ID.match(supplied) else f"req_{uuid.uuid4().hex[:16]}"


def error(request: Request, rid: str, status: int, code: str, message: str) -> JSONResponse:
    body = {
        "code": code,
        "message": message,
        "requestId": rid,
        "path": request.url.path,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    return JSONResponse(body, status_code=status, headers={"X-Request-Id": rid})


def require_principal(principal: Principal | None) -> Principal:
    if principal is None:  # endpoint() guarantees this for secured routes
        raise ApiProblemError(401, "UNAUTHENTICATED", "authentication required")
    return principal


async def parse_body(request: Request, model: type[M], *, limit: int = MAX_BODY_BYTES) -> M:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        raise ApiProblemError(413, "PAYLOAD_TOO_LARGE", "request body too large")
    raw = b""
    async for chunk in request.stream():  # chunked bodies have no declared length
        raw += chunk
        if len(raw) > limit:
            raise ApiProblemError(413, "PAYLOAD_TOO_LARGE", "request body too large")
    try:
        return model.model_validate_json(raw or b"{}")
    except ValidationError as exc:
        fields = ", ".join(".".join(str(p) for p in e["loc"]) or "(body)" for e in exc.errors()[:5])
        raise ApiProblemError(400, "VALIDATION_ERROR", f"invalid request body: {fields}") from exc


Handler = Callable[[Request, Principal | None], Awaitable[Response]]


def endpoint(
    handler: Handler, *, authority: TokenAuthority | None
) -> Callable[[Request], Awaitable[Response]]:
    """Wrap a handler with request IDs, optional bearer auth and error mapping."""

    async def wrapped(request: Request) -> Response:
        path = getattr(request.scope.get("route"), "path", "unknown")
        started = time.perf_counter()
        parent = parse_traceparent(request.headers.get("traceparent"))
        attributes = {"http.request.method": request.method, "http.route": path}
        with trace_scope(parent, f"{request.method} {path}", **attributes) as trace:
            response = await _handle(request)
            response.headers["traceparent"] = trace.traceparent()
        # For an event stream this is the time to the first byte.
        HTTP.labels(request.method, path, str(response.status_code)).observe(
            time.perf_counter() - started
        )
        return response

    async def _handle(request: Request) -> Response:
        rid = request_id(request)
        try:
            principal = None
            if authority is not None:
                try:
                    principal = authority.verify(bearer(request.headers.get("authorization")))
                except AuthError as exc:
                    denied = error(request, rid, 401, "UNAUTHENTICATED", str(exc))
                    denied.headers["WWW-Authenticate"] = "Bearer"
                    return denied
            response = await handler(request, principal)
        except ApiProblemError as exc:
            return error(request, rid, exc.status, exc.code, exc.message)
        except ModelBusyError as exc:
            REFUSED.labels("MODEL_BUSY").inc()
            busy = error(request, rid, 429, "MODEL_BUSY", str(exc))
            busy.headers["Retry-After"] = str(exc.retry_after_s)
            return busy
        except QuotaExceededError as exc:
            REFUSED.labels(exc.code).inc()
            refused = error(request, rid, 429, exc.code, str(exc))
            refused.headers["Retry-After"] = str(exc.retry_after_s)
            return refused
        except ShuttingDownError as exc:
            REFUSED.labels("SHUTTING_DOWN").inc()
            restarting = error(request, rid, 503, "SHUTTING_DOWN", str(exc))
            restarting.headers["Retry-After"] = "5"
            return restarting
        except ConversationNotFoundError:
            return error(request, rid, 404, "RESOURCE_NOT_FOUND", "conversation not found")
        except RunNotFoundError:
            return error(request, rid, 404, "RESOURCE_NOT_FOUND", "run not found")
        except RunConflictError as exc:
            return error(request, rid, 409, "CONFLICT", str(exc))
        except RunForbiddenError as exc:
            return error(request, rid, 403, "ACCESS_DENIED", str(exc))
        except Exception as exc:
            _log.exception(
                "unhandled error on %s %s (%s)",
                request.method,
                request.url.path,
                type(exc).__name__,
            )
            if database_unavailable(exc):
                down = error(
                    request, rid, 503, "STATE_UNAVAILABLE", "The run store is unavailable."
                )
                down.headers["Retry-After"] = "5"
                return down
            return error(request, rid, 500, "INTERNAL_ERROR", "An unexpected error occurred.")
        response.headers["X-Request-Id"] = rid
        return response

    return wrapped


def json(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status)
