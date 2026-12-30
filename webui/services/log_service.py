"""Bounded, masked log tail service."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .masking import mask_text, safe_path_label

_ALLOWED_LOGS = {
    "subscriber": Path("logs") / "subscriber.log",
    "raw_pubsub": Path("logs") / "raw_pubsub.log",
    "runtime": Path("runtime") / "subscriber.log",
}


def get_known_log_paths() -> dict[str, str]:
    return {name: safe_path_label(str(path)) for name, path in _ALLOWED_LOGS.items()}


def tail_log(name: str = "subscriber", *, max_lines: int = 100, max_bytes: int = 64_000) -> dict[str, Any]:
    path = _ALLOWED_LOGS.get(name)
    if path is None:
        return {"ok": False, "name": mask_text(name, os.environ), "lines": [], "error": "Unknown log name"}
    try:
        if not path.exists():
            return {"ok": True, "name": name, "path_label": safe_path_label(str(path)), "lines": [], "error": None}
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes), 0)
            text = fh.read(max_bytes).decode("utf-8", errors="replace")
            if size > max_bytes:
                text = text.partition("\n")[2]
            if "-----END " in text and "PRIVATE KEY-----" in text and "-----BEGIN " not in text:
                text = "[MASKED_PRIVATE_KEY]" + text.split("PRIVATE KEY-----", 1)[1]
        masked = mask_text(text, os.environ).splitlines()[-max_lines:]
        return {"ok": True, "name": name, "path_label": safe_path_label(str(path)), "lines": masked, "error": None}
    except Exception:  # noqa: BLE001 - safe UI diagnostic
        return {"ok": False, "name": mask_text(name, os.environ), "path_label": safe_path_label(str(path)), "lines": [], "error": "Log unavailable"}
