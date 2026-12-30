"""Allowlist-first DTO helpers and defense-in-depth text masking."""

from __future__ import annotations

import html
import os
import re
from pathlib import Path
from typing import Mapping

_SECRET_KEYWORDS = ("secret", "token", "key", "password", "credential", "private")
_SAFE_PUBLIC_KEYS = {
    "GCP_PROJECT_ID",
    "GCP_PUBSUB_SUBSCRIPTION_ID",
    "TELEGRAM_SIGNAL_CHANNEL_URL",
    "TELEGRAM_FETCH_PAGES",
    "WEBUI_HOST",
    "WEBUI_PORT",
    "WEBUI_ALLOW_NON_LOOPBACK",
}

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----.*?-----END (?:RSA |EC |OPENSSH |)PRIVATE KEY-----",
    re.DOTALL,
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:private_key|private_key_id|client_secret|token|access_token|refresh_token|app_key|app_secret|my_app|my_sec|password|credential)"\s*:\s*")([^"]+)(")'
)
_ENV_SECRET_RE = re.compile(r"(?im)^([A-Z0-9_]+)([ \t]*=[ \t]*)([^\n]+)$")
_YAML_SECRET_RE = re.compile(r"(?m)^([ \t]*)([A-Za-z0-9_-]+)([ \t]*:[ \t]*)([^\n]+)$")
_BLOCK_SECRET_RE = re.compile(r"^([ \t]*)([\w-]+)([ \t]*:[ \t]*[|>][ \t]*\n)$")
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{24,}\b")
_ACCOUNT_RE = re.compile(r"\b\d{8}(?:[- ]?\d{2})?\b")
_HOME_PATH_RE = re.compile(r"(?<![\w])(?:/home/[^/\s]+|/Users/[^/\s]+|/root)(?:/[^\s\"\']*)?")
_INLINE_SECRET_RE = re.compile(r"(?<![\w-])([\w-]+)([ \t]*[=:][ \t]*)([^\s,;]+)")


def is_sensitive_key(key: str) -> bool:
    normalized = key.lower()
    if key in _SAFE_PUBLIC_KEYS:
        return False
    return any(word in normalized for word in _SECRET_KEYWORDS) or normalized in {"my_app", "my_sec", "account", "account_id", "cano"}


def mask_secret_value(value: object, *, keep: int = 4) -> str:
    if value is None:
        return "missing"
    text = str(value)
    if not text:
        return "missing"
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}{'*' * 8}{text[-keep:]}"


def safe_path_label(path_value: str | None, extra_values: Mapping[str, str] | None = None) -> str:
    if not path_value:
        return "missing"
    try:
        return mask_text(Path(path_value).name, extra_values or os.environ) or "configured"
    except Exception:  # noqa: BLE001 - defensive display only
        return "configured"


def config_item(name: str, value: object | None, extra_values: Mapping[str, str] | None = None) -> dict[str, object]:
    configured = value is not None and (
        not isinstance(value, str) or bool(value.strip())
    )
    item: dict[str, object] = {"name": name, "configured": configured}
    if not configured:
        item["value"] = "missing"
    elif name.endswith("PATH"):
        item["value"] = safe_path_label(str(value), extra_values)
    elif is_sensitive_key(name):
        item["value"] = mask_secret_value(value)
    else:
        item["value"] = mask_text(value, extra_values or os.environ)
    return item


def allowlisted_env_status(env: Mapping[str, str] | None = None) -> list[dict[str, object]]:
    source = env if env is not None else os.environ
    names = [
        "GCP_PROJECT_ID",
        "GCP_PUBSUB_SUBSCRIPTION_ID",
        "GCP_CREDENTIALS_PATH",
        "TELEGRAM_SIGNAL_CHANNEL_URL",
        "TELEGRAM_FETCH_PAGES",
        "WEBUI_HOST",
        "WEBUI_PORT",
        "WEBUI_ALLOW_NON_LOOPBACK",
    ]
    return [config_item(name, source.get(name), {**os.environ, **source}) for name in names]


def mask_text(text: object, extra_values: Mapping[str, str] | None = None) -> str:
    """Best-effort masking for logs/errors; config DTOs must still be allowlisted."""
    masked = "" if text is None else str(text)
    lines = masked.splitlines(keepends=True)
    output = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _BLOCK_SECRET_RE.match(line)
        output.append(line)
        index += 1
        if match and is_sensitive_key(match.group(2)) and index < len(lines) and lines[index].startswith((" ", "\t")):
            output.append("[MASKED]\n")
            while index < len(lines) and lines[index].startswith((" ", "\t")):
                index += 1
    masked = "".join(output)
    masked = _HOME_PATH_RE.sub("[MASKED_PATH]", masked)
    masked = _PRIVATE_KEY_RE.sub("[MASKED_PRIVATE_KEY]", masked)
    masked = _BEARER_RE.sub("Bearer [MASKED_TOKEN]", masked)
    masked = _JSON_SECRET_RE.sub(lambda m: f"{m.group(1)}[MASKED]{m.group(3)}", masked)
    masked = _YAML_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}[MASKED]" if is_sensitive_key(m.group(2)) else m.group(0), masked)
    masked = _ENV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[MASKED]" if is_sensitive_key(m.group(1)) else m.group(0), masked)

    masked = _INLINE_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[MASKED]" if is_sensitive_key(m.group(1)) else m.group(0), masked)

    if extra_values:
        for key, value in extra_values.items():
            if not value or not is_sensitive_key(key):
                continue
            masked = masked.replace(str(value), mask_secret_value(value))

    masked = _ACCOUNT_RE.sub(lambda m: mask_secret_value(m.group(0), keep=2), masked)
    masked = _LONG_TOKEN_RE.sub(lambda m: mask_secret_value(m.group(0)), masked)
    return masked


def escape_masked_text(text: object, extra_values: Mapping[str, str] | None = None) -> str:
    return html.escape(mask_text(text, extra_values=extra_values))


def mask_dto(value: object, extra_values: Mapping[str, str] | None = None) -> object:
    """Mask untrusted display fields without changing numeric DTO values."""
    if isinstance(value, dict):
        return {key: (mask_secret_value(item) if is_sensitive_key(str(key)) and isinstance(item, str)
                      else mask_dto(item, extra_values)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_dto(item, extra_values) for item in value]
    if isinstance(value, str):
        return mask_text(value, extra_values)[:4096]
    return value
