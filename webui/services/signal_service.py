"""Signal validation adapters that reuse the existing trading schema."""

from __future__ import annotations

import json
import os

from .masking import mask_dto, mask_text
from dataclasses import asdict
from typing import Any


def _signal_to_dto(signal) -> dict[str, Any]:
    payload = asdict(signal)
    payload.pop("raw", None)
    # An absent exact fraction must remain absent when the validated DTO is
    # handed back to the parser by the simulator. Explicit null is invalid.
    if signal.sell_fraction is None:
        payload.pop("sell_fraction", None)
    payload["is_trade"] = signal.is_trade
    payload["is_event"] = signal.is_event
    return mask_dto(payload, os.environ)


def parse_signal_input(payload: dict[str, Any] | str) -> dict[str, Any]:
    from trading.schema import SignalValidationError, load_signal_json, parse_signal_payload

    try:
        if isinstance(payload, str):
            parsed_payload = load_signal_json(payload)
        else:
            parsed_payload = payload
        if not isinstance(parsed_payload, dict):
            raise SignalValidationError("Signal payload must be a JSON object")
        signal = parse_signal_payload(parsed_payload)
        return {"ok": True, "signal": _signal_to_dto(signal), "error": None}
    except (json.JSONDecodeError, SignalValidationError, TypeError, ValueError) as exc:
        message = mask_text(str(exc), os.environ)
        if "Unsupported signal type" in message or "Unsupported market" in message:
            message = "Unsupported signal type or market"
        return {"ok": False, "signal": None, "error": message}
    except Exception:  # noqa: BLE001 - safe UI boundary
        return {"ok": False, "signal": None, "error": "Signal validation unavailable"}


def parse_signal_text(text: str) -> dict[str, Any]:
    """Parse JSON first, then fall back to the existing Telegram labeled-text parser."""
    json_result = parse_signal_input(text)
    if json_result["ok"]:
        return json_result

    try:
        from trading.telegram_fetch import parse_signal_text as parse_telegram_text

        payload = parse_telegram_text(text)
        if payload is None:
            return json_result
        return parse_signal_input(payload)
    except Exception:  # noqa: BLE001 - safe UI boundary
        return json_result
