from __future__ import annotations

import json

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from webui.errors import require_success
from pydantic import BaseModel

from trading.schema import SignalValidationError, load_signal_json
from webui.routes.guards import get_urlencoded_form, require_csrf_token
from webui.services.signal_service import parse_signal_input, parse_signal_text

router = APIRouter(prefix="/signals")


class SignalRequest(BaseModel):
    payload: dict[str, Any] | str


def _page_context(
    request: Request,
    *,
    payload: str = "",
    validation_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "request": request,
        "csrf_token": request.app.state.settings.csrf_token,
        "payload": payload,
        "validation_result": validation_result,
    }


@router.get("")
def signals_page(request: Request):
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "signals.html", _page_context(request))


@router.post("/validate-form", dependencies=[Depends(require_csrf_token)])
async def validate_signal_form(request: Request):
    """Render an operator-friendly validation result for JSON or Telegram text."""

    templates = request.app.state.templates
    form = await get_urlencoded_form(request)
    payload = form.get("payload", "").strip()
    if not payload:
        validation_result = {
            "ok": False,
            "signal": None,
            "error": "Paste a JSON signal or Telegram-style message before validating.",
        }
    else:
        validation_result = parse_signal_text(payload)
    require_success(validation_result)
    return templates.TemplateResponse(
        request,
        "signals.html",
        _page_context(
            request,
            payload=payload,
            validation_result=validation_result,
        ),
    )


@router.post("/validate", dependencies=[Depends(require_csrf_token)])
async def validate_signal(request: Request, body: SignalRequest):
    """Validate JSON without allowing FastAPI's decoder to discard duplicate keys."""

    try:
        load_signal_json((await request.body()).decode("utf-8"))
    except (SignalValidationError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if isinstance(body.payload, str):
        return require_success(parse_signal_text(body.payload))
    return require_success(parse_signal_input(body.payload))
