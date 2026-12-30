"""Safe account/config view models for the WebUI."""

from __future__ import annotations

import math
import hashlib
import hmac
import secrets as secret_tokens
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from trading import yaml_compat as yaml
from trading.config_paths import EXAMPLE_CONFIG_PATH, runtime_file_path, writable_kis_config_path
from trading.file_lock import FileLock
from trading.schema import infer_market
from trading.strategy_names import WEBUI_EDITABLE_STRATEGY_NAMES
from webui.services.masking import mask_secret_value, mask_dto, safe_path_label, is_sensitive_key

_SELECTOR_KEY = secret_tokens.token_bytes(32)

CONFIG_PATH = writable_kis_config_path()
_CONFIG_LOCK_PATH = runtime_file_path(Path("runtime") / "kis_config_webui.lock")
EDITABLE_TOP_LEVEL_FIELDS: dict[str, type] = {
    "default_mode": str,
    "multi_account_trading_enabled": bool,
    "auto_trading": bool,
    "default_unit_amount": int,
    "default_unit_amount_usd": float,
    "default_unit_asset_percent": float,
    "default_unit_asset_percent_usd": float,
    "auto_exchange_usd_on_buy": bool,
    "max_auto_exchange_krw": float,
    "auto_exchange_min_shortfall_usd": float,
}


def config_writable() -> bool:
    if os.environ.get("WEBUI_CONFIG_READ_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    target = CONFIG_PATH if CONFIG_PATH.exists() else CONFIG_PATH.parent
    return os.access(target, os.W_OK)


def active_config_path() -> Path:
    return CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH


def load_config() -> dict[str, Any]:
    path = active_config_path()
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ValueError("Unable to read the KIS configuration") from exc
    except Exception as exc:  # noqa: BLE001 - normalize parser-specific errors
        raise ValueError("Unable to parse the KIS configuration") from exc
    if not isinstance(data, dict):
        raise ValueError("KIS configuration must contain a YAML mapping")
    return data


def _load_config_for_view() -> tuple[dict[str, Any], str | None]:
    try:
        return load_config(), None
    except ValueError:
        return {}, "Configuration could not be loaded. Repair the YAML before saving changes."


def save_config(data: dict[str, Any]) -> Path:
    if not config_writable():
        raise PermissionError("KIS configuration is read-only in this deployment")
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, indent=2)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=CONFIG_PATH.parent,
            prefix=f".{CONFIG_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            os.chmod(temporary_path, 0o600)
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, CONFIG_PATH)
        os.chmod(CONFIG_PATH, 0o600)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
    return CONFIG_PATH


def _mask_account(account: str | None, product: str | None = None) -> str:
    if not account:
        return "missing"
    base = mask_secret_value(str(account), keep=2)
    return f"{base}-{mask_dto(product, os.environ)}" if product else base


def _safe_scalar(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool) and 10_000_000 <= value <= 9_999_999_999:
        return mask_secret_value(value, keep=2)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)



def _config_secrets(data: Any) -> dict[str, str]:
    values = dict(os.environ)
    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if is_sensitive_key(str(key)) and isinstance(item, (str, int)) and not isinstance(item, bool):
                    values[f"secret_{len(values)}"] = str(item)
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
    collect(data)
    return values

def _account_selector(index: int, name: str) -> str:
    return hmac.new(_SELECTOR_KEY, f"{index}:{name}".encode(), hashlib.sha256).hexdigest()


def resolve_account_selector(selector: str) -> str:
    if not selector:
        return ""
    if not re.fullmatch(r"[0-9a-f]{64}", selector):
        raise ValueError("Account selection is invalid or has changed; reload the page")
    data = load_config()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    for index, account in enumerate(accounts):
        if isinstance(account, dict):
            name = str(account.get("name") or account.get("id") or f"account-{index + 1}")
            if hmac.compare_digest(_account_selector(index, name), selector):
                return name
    raise ValueError("Account selection is invalid or has changed; reload the page")


def list_accounts() -> dict[str, Any]:
    data, config_error = _load_config_for_view()
    secrets = _config_secrets(data)
    accounts = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    safe_accounts: list[dict[str, Any]] = []
    for index, account in enumerate(accounts):
        if not isinstance(account, dict):
            continue
        market = str(account.get("market") or "all").lower()
        mode = str(account.get("mode") or data.get("default_mode") or "demo").lower()
        product = str(account.get("product") or data.get("default_product_code") or "01")
        account_number = str(account.get("account") or "")
        safe_accounts.append(
            {
                "index": index,
                "selector": _account_selector(index, str(account.get("name") or account.get("id") or f"account-{index + 1}")),
                "name": str(account.get("name") or account.get("id") or f"account-{index + 1}"),
                "mode": mode,
                "market": market,
                "market_label": "KR + US" if market in {"all", "both"} else market.upper(),
                "product": product,
                "account_masked": _mask_account(account_number, product),
                "primary": bool(account.get("primary")),
                "enabled": bool(account.get("enabled", True)),
                "buy_amount_krw": _safe_scalar(account.get("buy_amount_krw")),
                "buy_amount_usd": _safe_scalar(account.get("buy_amount_usd")),
                "buy_percent_krw": _safe_scalar(account.get("buy_percent_krw")),
                "buy_percent_usd": _safe_scalar(account.get("buy_percent_usd")),
                "auto_exchange_usd_on_buy": bool(account.get("auto_exchange_usd_on_buy", data.get("auto_exchange_usd_on_buy", True))),
                "has_account_key": bool(account.get("app_key") or account.get("app_secret")),
            }
        )
    return {
        "ok": config_error is None,
        "path_label": safe_path_label(str(active_config_path()), secrets),
        "using_example": active_config_path() == EXAMPLE_CONFIG_PATH,
        "writable": config_writable(),
        "default_mode": mask_dto(str(data.get("default_mode") or "demo"), secrets),
        "auto_trading": bool(data.get("auto_trading")),
        "multi_account_trading_enabled": bool(
            (data.get("multi_account_trading") or {}).get("enabled", False)
            if isinstance(data.get("multi_account_trading"), dict)
            else data.get("multi_account_trading", False)
        ),
        "accounts": [mask_dto({k: v for k, v in account.items() if k != "selector"}, secrets) | {"selector": account["selector"]} for account in safe_accounts],
        "count": len(safe_accounts),
        "error": config_error,
    }


def get_config_editor_model() -> dict[str, Any]:
    data, config_error = _load_config_for_view()
    secrets = _config_secrets(data)
    safe_fields = []
    for name, expected_type in EDITABLE_TOP_LEVEL_FIELDS.items():
        if name == "multi_account_trading_enabled":
            configured = data.get("multi_account_trading")
            value = configured.get("enabled", False) if isinstance(configured, dict) else configured
        else:
            value = data.get(name)
        try:
            validated = _coerce_value(name, str(value)) if value is not None else None
        except (TypeError, ValueError, OverflowError):
            validated = None
        safe_fields.append({"name": name, "value": "" if validated is None else str(validated), "type": expected_type.__name__})
    strategy = data.get("signal_strategy") if isinstance(data.get("signal_strategy"), dict) else {}
    current_strategy_name = str(strategy.get("name") or "")
    strategy_names = list(WEBUI_EDITABLE_STRATEGY_NAMES)
    if current_strategy_name and current_strategy_name not in strategy_names:
        strategy_names.append(current_strategy_name)
    return {
        "ok": config_error is None,
        "error": config_error,
        "path_label": safe_path_label(str(active_config_path()), secrets),
        "using_example": active_config_path() == EXAMPLE_CONFIG_PATH,
        "writable": config_writable(),
        "fields": safe_fields,
        "strategy": mask_dto({
            "name": current_strategy_name,
            "split_count": str(strategy.get("split_count") or "1"),
        }, secrets),
        "strategy_names": mask_dto(strategy_names, secrets),
        "editable_strategy_names": WEBUI_EDITABLE_STRATEGY_NAMES,
        "accounts": list_accounts()["accounts"],
    }


def _coerce_value(name: str, raw: str) -> Any:
    expected = EDITABLE_TOP_LEVEL_FIELDS[name]
    text = str(raw).strip()
    if text == "":
        return None
    if expected is bool:
        normalized = text.lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
        raise ValueError(f"{name} must be a boolean")
    if expected is int:
        value = int(text)
        if value < 0:
            raise ValueError(f"{name} must not be negative")
        return value
    if expected is float:
        value = float(text)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite non-negative number")
        if "percent" in name and value > 100:
            raise ValueError(f"{name} must be between 0 and 100")
        return value
    if name == "default_mode":
        normalized = text.lower()
        if normalized not in {"demo", "real"}:
            raise ValueError("default_mode must be demo or real")
        return normalized
    return text


def update_config_fields(fields: dict[str, str], strategy: dict[str, str] | None = None) -> dict[str, Any]:
    # Serialize the load/mutate/save cycle so concurrent WebUI saves cannot
    # silently drop each other's fields.
    with FileLock(_CONFIG_LOCK_PATH, timeout=30.0):
        return _update_config_fields_locked(fields, strategy)


def _update_config_fields_locked(fields: dict[str, str], strategy: dict[str, str] | None = None) -> dict[str, Any]:
    data = load_config()
    updates: dict[str, Any] = {}
    multi_account_enabled: bool | None = None
    for name, raw_value in fields.items():
        if name in EDITABLE_TOP_LEVEL_FIELDS:
            if str(raw_value).strip() == "":
                if name == "default_mode":
                    raise ValueError("default_mode is required")
                continue
            value = _coerce_value(name, raw_value)
            if name == "multi_account_trading_enabled":
                multi_account_enabled = value
            else:
                updates[name] = value
    next_strategy: dict[str, Any] | None = None
    if strategy is not None:
        current = data.get("signal_strategy") if isinstance(data.get("signal_strategy"), dict) else {}
        next_strategy = dict(current)
        current_name = str(current.get("name") or "")
        name = (
            str(strategy.get("name") or "").strip()
            if "name" in strategy
            else current_name
        )
        if name not in {"", current_name, *WEBUI_EDITABLE_STRATEGY_NAMES}:
            raise ValueError("this strategy cannot be configured safely in the WebUI")
        split_count = int(
            str(
                strategy.get("split_count")
                if "split_count" in strategy
                else current.get("split_count", 1)
            )
        )
        if split_count <= 0:
            raise ValueError("signal_strategy.split_count must be positive")
        next_strategy["name"] = name
        next_strategy["split_count"] = split_count
    data.update(updates)
    if multi_account_enabled is not None:
        current_multi = data.get("multi_account_trading")
        multi_config = dict(current_multi) if isinstance(current_multi, dict) else {}
        multi_config["enabled"] = multi_account_enabled
        data["multi_account_trading"] = multi_config
    if next_strategy is not None:
        data["signal_strategy"] = next_strategy
    mode = str(data.get("default_mode") or "").strip().lower()
    if mode not in {"demo", "real"}:
        raise ValueError("resulting default_mode must be demo or real")
    path = save_config(data)
    return {"ok": True, "path_label": safe_path_label(str(path)), "config": get_config_editor_model(), "error": None}


def build_manual_signal(*, action: str, ticker: str, price: float, company_name: str = "", market: str = "auto") -> dict[str, Any]:
    clean_ticker = ticker.strip().upper()
    resolved_market = infer_market(clean_ticker) if market.lower() == "auto" else market.strip().upper()
    return {
        "type": action.strip().upper(),
        "ticker": clean_ticker,
        "company_name": company_name.strip() or clean_ticker,
        "market": resolved_market,
        "price": price,
    }
