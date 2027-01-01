"""Bounded, masked log tail service."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from .masking import mask_text, safe_path_label

_APP_ROOT = Path(__file__).resolve().parents[2]
_PERMITTED_DIRS = {"logs", "runtime"}

_ALLOWED_LOGS = {
    "subscriber": Path("logs") / "subscriber.log",
    "raw_pubsub": Path("logs") / "raw_pubsub.log",
    "runtime": Path("runtime") / "subscriber.log",
}


def get_known_log_paths() -> dict[str, str]:
    return {name: safe_path_label(str(path)) for name, path in _ALLOWED_LOGS.items()}



def _open_log(path: Path):
    """Open an allowlisted regular file without following any path symlinks."""
    # Restrict the mapping too: an absolute path, nested path, or traversal must
    # never turn a future allowlist change into access outside these directories.
    parts = path.parts
    if path.is_absolute() or len(parts) != 2 or parts[0] not in _PERMITTED_DIRS or parts[1] in {".", ".."}:
        raise ValueError("Unsafe log path")
    if not all(hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY")) or os.open not in os.supports_dir_fd:
        raise OSError("Safe log opening is unavailable")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(_APP_ROOT, flags)
    try:
        directory_fd = os.open(parts[0], flags, dir_fd=root_fd)
        try:
            fd = os.open(parts[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Log is not a regular file")
                return os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
        finally:
            os.close(directory_fd)
    finally:
        os.close(root_fd)


def tail_log(name: str = "subscriber", *, max_lines: int = 100, max_bytes: int = 64_000) -> dict[str, Any]:
    path = _ALLOWED_LOGS.get(name)
    if path is None:
        return {"ok": False, "name": mask_text(name, os.environ), "lines": [], "error": "Unknown log name"}
    try:
        with _open_log(path) as fh:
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
    except FileNotFoundError:
        return {"ok": True, "name": name, "path_label": safe_path_label(str(path)), "lines": [], "error": None}
    except Exception:  # noqa: BLE001 - safe UI diagnostic
        return {"ok": False, "name": mask_text(name, os.environ), "path_label": safe_path_label(str(path)), "lines": [], "error": "Log unavailable"}
