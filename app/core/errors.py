"""Unified API error envelope and correlation IDs (AI-183).

Every error response keeps the legacy ``detail`` key so the current frontend
keeps working, and adds one stable envelope:

    {
      "detail": <unchanged legacy payload>,
      "error": {
        "code": "STABLE_MACHINE_CODE",
        "message": "human readable",
        "request_id": "<X-Request-ID>"
      }
    }

Handlers are registered for ``RequestValidationError``, ``HTTPException`` and
every other ``Exception``. The catch-all logs the full traceback together with
the request id and never returns the exception text to the client.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"

_STATUS_CODES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    502: "UPSTREAM_ERROR",
    503: "SERVICE_UNAVAILABLE",
    504: "UPSTREAM_TIMEOUT",
}

_DEFAULT_MESSAGES: dict[int, str] = {
    400: "The request is invalid.",
    401: "Authentication is required.",
    403: "You do not have permission to do that.",
    404: "The requested resource was not found.",
    405: "That method is not allowed on this endpoint.",
    409: "The request conflicts with the current state.",
    413: "The uploaded payload is too large.",
    415: "The uploaded file type is not supported.",
    422: "The request payload failed validation.",
    429: "Too many requests; please retry later.",
    500: "An unexpected error occurred.",
    502: "An upstream service returned an invalid response.",
    503: "A required service is temporarily unavailable.",
    504: "An upstream service timed out.",
}


class RequestIDMiddleware:
    """Attach a correlation id to every request and echo it in the response."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = None
        for key, value in scope.get("headers", []):
            if key == b"x-request-id":
                incoming = value.decode("latin-1")
                break
        request_id = incoming or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_request_id(message: dict) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        await self.app(scope, receive, send_with_request_id)


def _request_id(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    if not request_id:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.state.request_id = request_id
    return request_id


def _code_for(status_code: int) -> str:
    return _STATUS_CODES.get(status_code, f"HTTP_{status_code}")


def _message_for(detail: Any, status_code: int) -> str:
    if isinstance(detail, str) and detail.strip():
        return detail
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message.strip():
            return message
    return _DEFAULT_MESSAGES.get(status_code, "The request failed.")


def _response(
    *,
    status_code: int,
    detail: Any,
    message: str,
    request_id: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    response_headers = {REQUEST_ID_HEADER: request_id}
    if headers:
        response_headers.update(headers)
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": jsonable_encoder(detail),
            "error": {
                "code": _code_for(status_code),
                "message": message,
                "request_id": request_id,
            },
        },
        headers=response_headers,
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Keep ``detail`` untouched and add the stable envelope."""
    return _response(
        status_code=exc.status_code,
        detail=exc.detail,
        message=_message_for(exc.detail, exc.status_code),
        request_id=_request_id(request),
        headers=dict(exc.headers or {}),
    )


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Keep the legacy ``detail`` array and add a readable envelope message."""
    errors = jsonable_encoder(exc.errors())
    first = errors[0] if errors else {}
    location = ".".join(
        str(part)
        for part in first.get("loc", ())
        if part not in ("body", "query", "path", "header")
    )
    reason = first.get("msg") or _DEFAULT_MESSAGES[422]
    message = f"{location}: {reason}" if location else reason
    return _response(
        status_code=422,
        detail=errors,
        message=message,
        request_id=_request_id(request),
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Log the full traceback with the request id; never leak it to the client."""
    request_id = _request_id(request)
    logger.error(
        "Unhandled error [request_id=%s] %s %s",
        request_id,
        request.method,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return _response(
        status_code=500,
        detail="Internal Server Error",
        message=_DEFAULT_MESSAGES[500],
        request_id=request_id,
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register the three AI-183 handlers on the application."""
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)
