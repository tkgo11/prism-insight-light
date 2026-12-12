"""Shared HTTP error responses for the web UI."""

import logging
import uuid

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("webui.errors")


def error_response(message, status_code, *, headers=None, field=None):
    body = {"error": message}
    if field:
        body["field"] = field
    return JSONResponse(body, status_code=status_code, headers=headers)


def install_error_handlers(app):
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error_response(str(exc.detail), exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        error = exc.errors()[0]
        location = error.get("loc", ())
        parts = [str(part) for part in location if part not in ("body", "query", "path")]
        field = "body" if error.get("type") == "json_invalid" else (parts[0] if parts else "body")
        return error_response(f"Invalid {field}", 400, field=field)

    @app.exception_handler(Exception)
    async def internal_error(request, exc):
        correlation_id = uuid.uuid4().hex
        logger.error("WebUI error %s", correlation_id, exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse({"error": "Internal server error", "correlation_id": correlation_id}, status_code=500, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'"})


def require_success(result, *, status_code=400):
    if not result.get("ok", True):
        raise HTTPException(status_code=status_code, detail=result.get("error") or "Request failed")
    return result
