# -*- coding: utf-8 -*-
# ====|  Sample API calls for obtaining (REST) access token / (Websocket) connection key  |=====================
# ====|  Includes common API call functions                                  |=====================

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import tempfile
import time
import threading
import warnings
from collections import namedtuple
from datetime import datetime
from zoneinfo import ZoneInfo
import stat
import secrets
import importlib
import importlib.util
from pathlib import Path
from typing import Any, Optional, Tuple

from .buy_sizing import normalize_amount, normalize_percent
from .config_paths import active_kis_config_path, runtime_file_path
from .file_lock import FileLock, fsync_parent_directory

tenacity_spec = importlib.util.find_spec("tenacity")
if tenacity_spec is not None:
    _tenacity = importlib.import_module("tenacity")
    retry = _tenacity.retry
    stop_after_attempt = _tenacity.stop_after_attempt
    wait_exponential = _tenacity.wait_exponential
    retry_if_exception_type = _tenacity.retry_if_exception_type
else:  # pragma: no cover - minimal test environment fallback
    def retry(*args, **kwargs):
        def decorator(func):
            return func
        return decorator

    def stop_after_attempt(*args, **kwargs):
        return None

    def wait_exponential(*args, **kwargs):
        return None

    def retry_if_exception_type(*args, **kwargs):
        return None

# pip install requests (package installation)
requests_spec = importlib.util.find_spec("requests")
if requests_spec is not None:
    requests = importlib.import_module("requests")
else:  # pragma: no cover - minimal test environment fallback
    class _RequestsFallback:
        class RequestException(Exception):
            pass

        @staticmethod
        def get(*args, **kwargs):
            raise _RequestsFallback.RequestException("requests is required for HTTP GET calls")

        @staticmethod
        def post(*args, **kwargs):
            raise _RequestsFallback.RequestException("requests is required for HTTP POST calls")

    requests = _RequestsFallback()

# pip install PyYAML (package installation)
from . import yaml_compat as yaml

cryptography_spec = importlib.util.find_spec("cryptography")
fernet_spec = importlib.util.find_spec("cryptography.fernet") if cryptography_spec is not None else None
if fernet_spec is not None:
    Fernet = importlib.import_module("cryptography.fernet").Fernet
else:  # pragma: no cover - minimal test environment fallback
    class Fernet:
        @staticmethod
        def generate_key():
            raise RuntimeError("cryptography is required for encrypted KIS token storage")

        def __init__(self, key):
            raise RuntimeError("cryptography is required for encrypted KIS token storage")

        def encrypt(self, data: bytes) -> bytes:
            raise RuntimeError("cryptography is required for encrypted KIS token storage")

        def decrypt(self, token: bytes) -> bytes:
            raise RuntimeError("cryptography is required for encrypted KIS token storage")

class SecurityError(Exception):
    """Security-related errors"""
    pass


# ============== KIS Authentication Exception Classes ==============
class KISAuthError(Exception):
    """Base exception for KIS authentication errors"""
    pass


class TokenFileError(KISAuthError):
    """Token file read/write errors"""
    pass


class CredentialMismatchError(KISAuthError):
    """Credential and mode mismatch detected (e.g., demo key with real mode)"""
    pass


class TokenRequestError(KISAuthError):
    """Failed to request new token from KIS API"""
    def __init__(self, message, status_code=None, response_text=None):
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text


KIS_RATE_LIMIT_ERROR_CODE = "EGW00201"
KIS_LEDGER_RATE_LIMIT_ERROR_CODE = "EGW00215"
KIS_RATE_LIMIT_ERROR_CODES = frozenset(
    {KIS_RATE_LIMIT_ERROR_CODE, KIS_LEDGER_RATE_LIMIT_ERROR_CODE}
)
KIS_EXPIRED_TOKEN_ERROR_CODE = "EGW00123"
KIS_TOKEN_EXPIRY_TZ = ZoneInfo("Asia/Seoul")


TOKEN_REFRESH_MARGIN_SECONDS = 300
TOKEN_REFRESH_RETRY_SECONDS = 5
TOKEN_MAX_LIFETIME_SECONDS = 24 * 60 * 60


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None


_TOKEN_BOOT_ID = _boot_id()


def _token_clock() -> tuple[float, float]:
    return datetime.now(KIS_TOKEN_EXPIRY_TZ).timestamp(), time.monotonic()


class _TokenRefreshCooldown(TokenRequestError):
    """A token refresh was recently attempted without a usable result."""


def _nonnegative_int_env(name: str, default: int) -> int:
    raw_value = os.environ.get(name, str(default))
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a non-negative integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _finite_float_env(name: str, default: float, *, positive: bool) -> float:
    raw_value = os.environ.get(name, str(default))
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        qualifier = "positive" if positive else "non-negative"
        raise ValueError(f"{name} must be a finite {qualifier} number")
    return value


KIS_RATE_LIMIT_RETRY_ATTEMPTS = _nonnegative_int_env("KIS_RATE_LIMIT_RETRY_ATTEMPTS", 10)
KIS_RATE_LIMIT_RETRY_BASE_SECONDS = _finite_float_env(
    "KIS_RATE_LIMIT_RETRY_BASE_SECONDS", 1.0, positive=False
)
KIS_RATE_LIMIT_RETRY_MAX_SECONDS = _finite_float_env(
    "KIS_RATE_LIMIT_RETRY_MAX_SECONDS", 5.0, positive=False
)
KIS_HTTP_CONNECT_TIMEOUT_SECONDS = _finite_float_env(
    "KIS_HTTP_CONNECT_TIMEOUT_SECONDS", 5.0, positive=True
)
KIS_HTTP_READ_TIMEOUT_SECONDS = _finite_float_env(
    "KIS_HTTP_READ_TIMEOUT_SECONDS", 30.0, positive=True
)
KIS_HTTP_TIMEOUT = (KIS_HTTP_CONNECT_TIMEOUT_SECONDS, KIS_HTTP_READ_TIMEOUT_SECONDS)


key_bytes = 32
# Find config folder based on kis_auth.py file directory.  When
# PRISM_RUNTIME_DIR is configured, token/key files live under its "config"
# subdirectory so isolated runs never share broker credentials state.
current_dir = os.path.dirname(os.path.abspath(__file__))
config_root = str(runtime_file_path(Path(current_dir) / "config"))
# config_root = "$HOME/KIS/config/"  # Folder where token files are stored, set path to be difficult for third parties to find
# token_tmp = config_root + 'KIS000000'  # Specify file name for local token storage, avoid file names that can infer token value
# token_tmp = config_root + 'KIS' + datetime.today().strftime("%Y%m%d%H%M%S")  # Token local storage filename YYYYMMDDHHMMSS
# Create directory if it doesn't exist
os.makedirs(config_root, exist_ok=True)

# Set directory permissions on Unix/Linux (owner only access)
if os.name != 'nt':
    try:
        os.chmod(config_root, stat.S_IRWXU)  # 700 permission
    except Exception:
        pass  # Ignore permission change failure

# Generate security-enhanced token filename
def get_token_filename():
    """Generate unpredictable token filename"""
    # Default: Date-based (compatible with existing method)
    date_str = datetime.today().strftime('%Y%m%d')

    # Security enhancement: Add random suffix (optional)
    # Control security level via environment variable
    if os.environ.get('KIS_SECURE_TOKEN', 'false').lower() == 'true':
        random_suffix = secrets.token_hex(4)
        return os.path.join(config_root, f"KIS_{date_str}_{random_suffix}.token")
    else:
        # Maintain existing method (compatibility)
        return os.path.join(config_root, f"KIS{date_str}")

token_tmp = get_token_filename()

# NOTE: Removed empty file creation at module import time (Bug #1)
# Empty token files cause authentication failures and should only be created
# when saving a valid token via save_token()

# Store and manage app key, app secret, token, account number, etc., set to your own path and filename.
# pip install PyYAML (package installation)
config_file = str(active_kis_config_path())
with open(config_file, encoding="UTF-8") as f:
    _cfg = yaml.safe_load(f)


def _reject_boolean_buy_default(value: Any, key: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be numeric, not a boolean")
    return value


DEFAULT_PRODUCT_CODE = str(_cfg.get("default_product_code", "01"))
DEFAULT_BUY_AMOUNT_KRW = int(
    _reject_boolean_buy_default(_cfg.get("default_unit_amount", 1_000_000), "default_unit_amount")
    or 1_000_000
)
DEFAULT_BUY_AMOUNT_USD = float(
    _reject_boolean_buy_default(_cfg.get("default_unit_amount_usd", 2_000), "default_unit_amount_usd")
    or 2_000
)
DEFAULT_BUY_PERCENT_KRW = normalize_percent(_cfg.get("default_unit_asset_percent", 100))
DEFAULT_BUY_PERCENT_USD = normalize_percent(_cfg.get("default_unit_asset_percent_usd", 100))
MAX_CONFIGURED_ACCOUNTS = 10


def mask_account_number(account_number: str | None) -> str:
    """Mask an account number for safe logging."""
    if not account_number:
        return ""
    account_str = str(account_number)
    if len(account_str) <= 4:
        return "*" * len(account_str)
    return f"{account_str[:2]}{'*' * (len(account_str) - 4)}{account_str[-2:]}"


def _normalize_market(market: str | None) -> str | None:
    if market is None:
        return None
    normalized = str(market).strip().lower()
    aliases = {
        "kr": "kr",
        "korea": "kr",
        "domestic": "kr",
        "kor": "kr",
        "us": "us",
        "usa": "us",
        "america": "us",
        "overseas": "us",
        "all": "all",
        "both": "all",
    }
    if normalized not in aliases:
        raise ValueError(f"Unknown market '{market}'. Expected one of: kr, us, all.")
    return aliases[normalized]


def _normalize_server_mode(mode: str | None) -> str | None:
    """Normalize mode aliases to KIS server identifiers."""
    if mode is None:
        return None

    normalized = str(mode).strip().lower()
    if normalized in {"real", "prod", "live"}:
        return "prod"
    if normalized in {"demo", "paper", "vps", "mock"}:
        return "vps"
    raise ValueError(f"Unknown server mode '{mode}'. Expected one of: real/prod/live or demo/paper/vps/mock.")


def _to_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _normalize_buy_amount(value: Any) -> float | None:
    return normalize_amount(value)


def _normalize_buy_percent(value: Any) -> float | None:
    return normalize_percent(value)


def _build_normalized_account(
    index: int,
    item: dict[str, Any],
    *,
    primary_default: bool = False,
    include_disabled: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    enabled = _to_bool(item.get("enabled"), default=True)
    if not enabled and not include_disabled:
        return None

    account_number = item.get("account") or item.get("account_number") or item.get("cano")
    if not account_number:
        return None

    account_mode = _normalize_server_mode(item.get("mode") or item.get("svr") or item.get("environment"))
    product = str(item.get("product") or item.get("product_code") or DEFAULT_PRODUCT_CODE)
    market = _normalize_market(item.get("market") or "all") or "all"
    account_name = str(item.get("name") or item.get("id") or f"account-{index + 1}")

    normalized = {
        "name": account_name,
        "svr": account_mode,
        "product": product,
        "account": str(account_number),
        "market": market,
        "enabled": enabled,
        "primary": _to_bool(item.get("primary"), default=primary_default),
        "buy_amount_krw": _normalize_buy_amount(
            item.get("buy_amount_krw")
            if item.get("buy_amount_krw") not in (None, "")
            else item.get("buy_amount")
        ),
        "buy_amount_usd": _normalize_buy_amount(item.get("buy_amount_usd")),
        "buy_percent_krw": _normalize_buy_percent(
            item.get("buy_percent_krw")
            if item.get("buy_percent_krw") is not None
            else item.get("buy_asset_percent_krw", DEFAULT_BUY_PERCENT_KRW)
        ),
        "buy_percent_usd": _normalize_buy_percent(
            item.get("buy_percent_usd")
            if item.get("buy_percent_usd") is not None
            else item.get("buy_asset_percent_usd", DEFAULT_BUY_PERCENT_USD)
        ),
        # Per-account API credentials (optional; fall back to global my_app/my_sec if absent)
        "app_key": item.get("app_key") or item.get("appkey") or None,
        "app_secret": item.get("app_secret") or item.get("appsecret") or None,
    }
    normalized["account_key"] = f"{normalized['svr']}:{normalized['account']}:{normalized['product']}"
    return normalized


def _build_legacy_accounts() -> list[dict[str, Any]]:
    """Build normalized accounts from legacy config keys."""
    legacy_accounts: list[dict[str, Any]] = []
    legacy_candidates = [
        ("my_acct_stock", "prod", "legacy-real-stock", True, "all"),
        ("my_paper_stock", "vps", "legacy-demo-stock", True, "all"),
        ("my_acct_future", "prod", "legacy-real-future", False, "kr"),
        ("my_paper_future", "vps", "legacy-demo-future", False, "kr"),
    ]

    for key, svr, name, primary, market in legacy_candidates:
        account_number = _cfg.get(key)
        if not account_number:
            continue
        # Skip placeholder values (must be a numeric 8-digit account number)
        if not str(account_number).strip().isdigit():
            continue
        legacy_accounts.append(
            _build_normalized_account(
                len(legacy_accounts),
                {
                    "name": name,
                    "mode": svr,
                    "account": str(account_number),
                    "product": str(_cfg.get("my_prod", DEFAULT_PRODUCT_CODE)),
                    "market": market,
                    "primary": primary,
                    "buy_amount_krw": DEFAULT_BUY_AMOUNT_KRW,
                    "buy_amount_usd": DEFAULT_BUY_AMOUNT_USD,
                    "buy_percent_krw": DEFAULT_BUY_PERCENT_KRW,
                    "buy_percent_usd": DEFAULT_BUY_PERCENT_USD,
                },
                primary_default=primary,
            )
        )

    if legacy_accounts:
        warnings.warn(
            "Legacy KIS account config is deprecated. Migrate to the 'accounts' list format in kis_devlp.yaml.",
            DeprecationWarning,
            stacklevel=2,
        )
    return [account for account in legacy_accounts if account]


def get_configured_accounts(
    svr: str | None = None,
    product: str | None = None,
    market: str | None = None,
    primary_only: bool = False,
    include_disabled: bool = False,
) -> list[dict]:
    """
    Return normalized account definitions from config.

    Requires the multi-account `accounts` list in kis_devlp.yaml.
    """
    requested_svr = _normalize_server_mode(svr) if svr is not None else None
    requested_product = str(product) if product is not None else None
    requested_market = _normalize_market(market) if market else None

    raw_accounts = _cfg.get("accounts")
    normalized_accounts: list[dict] = []

    if isinstance(raw_accounts, list):
        for index, item in enumerate(raw_accounts):
            normalized = _build_normalized_account(
                index, item, include_disabled=include_disabled
            )
            if normalized:
                normalized_accounts.append(normalized)

    if not normalized_accounts:
        normalized_accounts = _build_legacy_accounts()

    if not normalized_accounts:
        raise ValueError(
            "No accounts configured. Define at least one entry in 'accounts' inside kis_devlp.yaml "
            "or provide legacy account fields."
        )

    if len(normalized_accounts) > MAX_CONFIGURED_ACCOUNTS:
        raise ValueError(
            f"Too many accounts configured ({len(normalized_accounts)}). Maximum supported accounts: {MAX_CONFIGURED_ACCOUNTS}."
        )

    filtered_accounts = []
    for account in normalized_accounts:
        if requested_svr and account["svr"] != requested_svr:
            continue
        if requested_product and account["product"] != requested_product:
            continue
        if requested_market and account["market"] not in {requested_market, "all", "both"}:
            continue
        if primary_only and not account.get("primary", False):
            continue
        filtered_accounts.append(account)

    if primary_only and not filtered_accounts and normalized_accounts:
        filtered_accounts = [
            account for account in normalized_accounts
            if (not requested_svr or account["svr"] == requested_svr)
            and (not requested_product or account["product"] == requested_product)
            and (not requested_market or account["market"] in {requested_market, "all", "both"})
        ]
        filtered_accounts = filtered_accounts[:1]

    return filtered_accounts


def resolve_account(
    svr: str,
    product: str | None = None,
    account_name: str | None = None,
    account_index: int | None = None,
    market: str | None = None,
    account_key: str | None = None,
) -> dict:
    """Resolve a single account from config for the requested server/product."""
    requested_svr = _normalize_server_mode(svr)
    requested_product = str(product) if product is not None else None
    accounts = get_configured_accounts(svr=requested_svr, market=market)

    if account_key:
        matched = [account for account in accounts if account["account_key"] == account_key]
        if not matched:
            raise ValueError(f"Account key '{account_key}' not found for mode '{requested_svr}'")
        if len(matched) > 1:
            raise ValueError(
                f"Account key '{account_key}' is ambiguous for mode '{requested_svr}'"
            )
        if requested_product and matched[0]["product"] != requested_product:
            raise ValueError(
                f"Account '{account_key}' does not support product '{requested_product or DEFAULT_PRODUCT_CODE}'"
            )
        return matched[0]

    if account_name:
        matched = [account for account in accounts if account["name"] == account_name]
        if not matched:
            raise ValueError(f"Account '{account_name}' not found for mode '{requested_svr}'")
        if requested_product:
            matched = [account for account in matched if account["product"] == requested_product]
        if not matched:
            raise ValueError(
                f"Account '{account_name}' does not support product '{requested_product or DEFAULT_PRODUCT_CODE}'"
            )
        if len(matched) > 1:
            raise ValueError(
                f"Account name '{account_name}' is ambiguous for mode '{requested_svr}'; "
                "use unique account names"
            )
        return matched[0]

    if requested_product:
        product_accounts = [account for account in accounts if account["product"] == requested_product]
        if not product_accounts:
            raise ValueError(
                f"No accounts configured for mode '{requested_svr}' and product '{requested_product}'"
            )
        accounts = product_accounts

    if account_index is not None:
        if account_index < 0 or account_index >= len(accounts):
            raise ValueError(
                f"Account index {account_index} is out of range for mode '{requested_svr}' ({len(accounts)} accounts)"
            )
        return accounts[account_index]

    if not accounts:
        raise ValueError(
            f"No accounts configured for mode '{requested_svr}'"
            + (f" and product '{requested_product}'" if requested_product else "")
        )

    for account in accounts:
        if account.get("primary"):
            return account

    return accounts[0]

_KISEnv = namedtuple(
    "KISEnv", "my_app my_sec my_acct my_prod my_htsid my_token my_url my_url_ws"
)
_TRENV = None
_TRENV_LOCK = threading.RLock()
_autoReAuth = False
_DEBUG = False
_isPaper = False
_smartSleep = 0.1
_CURRENT_AUTH_CONTEXT: dict[str, Any] = {}


def _mask_account_key(account_key: str | None) -> str:
    """Mask account key values that include brokerage account numbers."""
    if not account_key:
        return ""
    parts = str(account_key).split(":")
    if len(parts) >= 2:
        parts[1] = mask_account_number(parts[1])
        return ":".join(parts)
    return mask_account_number(str(account_key))


# Define default header values
_base_headers = {
    "Content-Type": "application/json",
    "Accept": "text/plain",
    "charset": "UTF-8",
    "User-Agent": _cfg["my_agent"],
}

# Fields that must never appear in debug dumps or logs.
_SENSITIVE_HEADER_KEYS = {"authorization", "appkey", "appsecret", "hashkey"}
_SENSITIVE_FIELD_FRAGMENTS = (
    "cano",
    "acnt",
    "appkey",
    "appsecret",
    "app_key",
    "app_secret",
    "authorization",
    "hashkey",
    "token",
    "secret",
    "password",
)


def _is_sensitive_field(name: Any) -> bool:
    text = str(name).casefold()
    return any(fragment in text for fragment in _SENSITIVE_FIELD_FRAGMENTS)


def _redact_mapping(mapping: dict) -> dict:
    return {
        key: ("***" if _is_sensitive_field(key) else value)
        for key, value in mapping.items()
    }

def _get_or_create_encryption_key():
    """Generate or load encryption key"""
    key_file = os.path.join(config_root, ".token_key")

    # Only token writers call this helper, under the issuance lock. Atomic
    # publication avoids leaving an empty key if the process dies during creation.
    try:
        key = Path(key_file).read_bytes()
        Fernet(key)
        return key
    except (FileNotFoundError, ValueError):
        key = Fernet.generate_key()
        _atomic_write(key_file, key)

    if os.name == 'nt':
        # Windows: Set file hidden attribute (mode is ignored by os.open)
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(key_file, 2)  # FILE_ATTRIBUTE_HIDDEN
        except Exception:
            pass

    return key

def _token_write_lock() -> FileLock:
    """Exclusive cross-process lock guarding token issuance and file writes.

    The timeout must exceed the worst-case token request: the issuance call
    retries with exponential backoff inside the lock, which can take ~2
    minutes when the KIS token endpoint is slow.
    """
    return FileLock(Path(config_root) / ".token_write.lock", timeout=150.0)


# Obtain and save token (token value, token validity time 1 day, same token value if applied within 6 hours, notification sent when issued)
def save_token(my_token: str, my_expired: str, account_key: Optional[str] = None):
    """
    Save token securely with encryption and atomic write.

    Improvements:
    - Validates token data before saving (prevents empty token files)
    - Uses atomic write (temp file + rename) to prevent corruption
    - File locking prevents race conditions in multi-process scenarios
    - Cross-platform compatible (Windows and Unix)
    - Per-account token file isolation via account_key

    Args:
        my_token: The access token string
        my_expired: Token expiry datetime string (format: "YYYY-MM-DD HH:MM:SS")
        account_key: Optional account key for per-account token file isolation

    Raises:
        TokenFileError: If token data is invalid, the write fails, or the
            token-write lock cannot be acquired within its timeout.
    """
    try:
        with _token_write_lock():
            _save_token_inner(my_token, my_expired, account_key=account_key)
    except TimeoutError as lock_timeout:
        raise TokenFileError(
            "Timed out waiting for the KIS token write lock"
        ) from lock_timeout


def _save_token_inner(my_token: str, my_expired: str, account_key: Optional[str] = None):
    """save_token body without locking; callers may already hold the lock."""
    # Validate token data BEFORE any file operations
    if not my_token or len(my_token) < 10:
        raise TokenFileError("Cannot save empty or invalid token")

    if not my_expired:
        raise TokenFileError("Cannot save token without expiry date")

    try:
        valid_date = datetime.strptime(my_expired, "%Y-%m-%d %H:%M:%S")
    except ValueError as e:
        raise TokenFileError(f"Invalid expiry date format: {my_expired}") from e

    issued_wall, issued_monotonic = _token_clock()
    token_data = {
        "token": my_token,
        "valid_date": valid_date.strftime("%Y-%m-%d %H:%M:%S"),
        "created_at": datetime.now().isoformat(),
        "pid": os.getpid(),
        "issued_wall": issued_wall,
        "issued_monotonic": issued_monotonic,
        "boot_id": _TOKEN_BOOT_ID,
    }

    target_token_file = _write_token_record(token_data, account_key)

    try:
        # Set secure file permissions
        _set_secure_file_permissions(target_token_file)

        # Clean up old token files
        cleanup_old_tokens()

        logging.info(f"✅ Encrypted token saved atomically: {target_token_file}")

    except TokenFileError:
        raise
    except Exception as e:
        raise TokenFileError(f"Failed to save token: {e}") from e



def _write_token_record(data: dict[str, Any], account_key: str | None) -> str:
    target = _token_file_for_account(account_key) or Path(token_tmp)
    try:
        encrypted = Fernet(_get_or_create_encryption_key()).encrypt(json.dumps(data).encode("utf-8"))
        _atomic_write(str(target), encrypted)
    except TokenFileError:
        raise
    except Exception as exc:
        raise TokenFileError("Failed to secure KIS token cache") from exc
    return str(target)


def _write_refresh_marker(account_key: str) -> None:
    _, monotonic = _token_clock()
    _write_token_record(
        {"retry_after": monotonic + TOKEN_REFRESH_RETRY_SECONDS, "boot_id": _TOKEN_BOOT_ID},
        account_key,
    )


# Check token (token value, token validity 1 day, same token value if applied within 6 hours, notification sent when issued)
def read_token(
    account_key: Optional[str] = None, *, _for_auth: bool = False, _cleanup: bool = False
) -> Optional[str]:
    """
    Read and validate token with auto-recovery.

    Improvements:
    - Removes invalid files when authentication holds the write lock
    - Sorted by modification time (newest first)
    - Cross-platform compatible file deletion
    - Per-account token file isolation via account_key

    Args:
        account_key: Optional account key to look up a per-account token file only

    Returns:
        Valid token string or None if no valid token found
    """
    try:
        if account_key:
            # Per-account mode: only look for the specific account's token file
            acct_token_path = _token_file_for_account(account_key)
            token_files = [acct_token_path] if acct_token_path.exists() else []
        else:
            # Global mode: find all non-account-scoped token files
            token_files = _global_token_files()

        if not token_files:
            logging.debug("No token files found")
            return None

        # Sort by modification time (newest first); files may vanish mid-scan
        token_files = sorted(token_files, key=_safe_mtime, reverse=True)

        # Try each token file, clean up invalid ones
        for token_file in token_files:
            # Initialize per-file so a stat() failure cannot reuse a stale or
            # unbound signature from a previous iteration.
            signature = None
            try:
                file_stat = token_file.stat()
                file_size = file_stat.st_size
                # Remember the inspected inode's signature: a file replaced by a
                # concurrent save must never be deleted by this scan.
                signature = (file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_size)

                # AUTO-RECOVERY: Delete empty files (Issue #137 fix)
                if file_size == 0:
                    logging.warning(f"⚠️  Found empty token file, deleting: {token_file}")
                    if _cleanup:
                        _delete_token_if_unchanged(token_file, signature)
                    continue

                # Try to read and decrypt
                token_data = None
                valid_date_str = None
                token = None

                # Try encrypted format first
                try:
                    with open(token_file, 'rb') as f:
                        encrypted_data = f.read()
                        if not encrypted_data:
                            logging.warning(f"⚠️  Empty token data, deleting: {token_file}")
                            if _cleanup:
                                _delete_token_if_unchanged(token_file, signature)
                            continue
                        key = (Path(config_root) / ".token_key").read_bytes()
                        decrypted_data = Fernet(key).decrypt(encrypted_data)
                        token_data = json.loads(decrypted_data.decode('utf-8'))

                    if token_data and 'valid_date' in token_data and 'token' in token_data:
                        valid_date_str = token_data['valid_date']
                        token = token_data['token']

                except Exception as decrypt_error:
                    # Try legacy JSON format
                    logging.debug(f"Trying legacy format for {token_file}: {decrypt_error}")
                    try:
                        with open(token_file, 'r', encoding='utf-8') as f:
                            content = f.read().strip()
                            if not content:
                                logging.warning(f"⚠️  Empty legacy token, deleting: {token_file}")
                                if _cleanup:
                                    _delete_token_if_unchanged(token_file, signature)
                                continue
                            token_data = json.loads(content)

                            if token_data and 'valid_date' in token_data and 'token' in token_data:
                                valid_date_str = token_data['valid_date']
                                token = token_data['token']
                    except Exception:
                        # Try YAML format (oldest format)
                        try:
                            with open(token_file, 'r', encoding='UTF-8') as f:
                                content = f.read().strip()
                                if not content:
                                    logging.warning(f"⚠️  Empty YAML token, deleting: {token_file}")
                                    if _cleanup:
                                        _delete_token_if_unchanged(token_file, signature)
                                    continue
                                tkg_tmp = yaml.safe_load(content)

                                if tkg_tmp and 'valid-date' in tkg_tmp and 'token' in tkg_tmp:
                                    valid_date_str = datetime.strftime(tkg_tmp['valid-date'], "%Y-%m-%d %H:%M:%S")
                                    token = tkg_tmp['token']
                        except Exception as yaml_error:
                            # AUTO-RECOVERY: Delete corrupted files
                            logging.warning(f"⚠️  Corrupted token file, deleting: {token_file} ({yaml_error})")
                            if _cleanup:
                                _delete_token_if_unchanged(token_file, signature)
                            continue

                if token_data and "retry_after" in token_data:
                    _, monotonic = _token_clock()
                    remaining = token_data["retry_after"] - monotonic
                    if (
                        _for_auth and token_data.get("boot_id") == _TOKEN_BOOT_ID
                        and 0 < remaining <= TOKEN_REFRESH_RETRY_SECONDS
                    ):
                        raise _TokenRefreshCooldown("KIS token refresh is cooling down after an unsuccessful attempt")
                    continue

                # Validate token data
                if not valid_date_str or not token:
                    logging.warning(f"⚠️  Invalid token data (missing fields), deleting: {token_file}")
                    if _cleanup:
                        _delete_token_if_unchanged(token_file, signature)
                    continue

                # Check expiry
                try:
                    valid_date = datetime.strptime(valid_date_str, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    logging.warning(f"⚠️  Invalid date format in token, deleting: {token_file}")
                    if _cleanup:
                        _delete_token_if_unchanged(token_file, signature)
                    continue

                wall, monotonic = _token_clock()
                expiry = valid_date.replace(tzinfo=KIS_TOKEN_EXPIRY_TZ).timestamp()
                issued_wall = (token_data or {}).get("issued_wall")
                issued_monotonic = (token_data or {}).get("issued_monotonic")
                if issued_wall is not None and issued_monotonic is not None:
                    elapsed = monotonic - issued_monotonic
                    if elapsed < 0 or token_data.get("boot_id") != _TOKEN_BOOT_ID:
                        continue  # The issuing monotonic clock is no longer available.
                    now = max(wall, issued_wall + elapsed)
                    expiry = min(expiry, issued_wall + TOKEN_MAX_LIFETIME_SECONDS)
                else:
                    now = wall
                    # Replace legacy cache entries on first authenticated use.
                    # They have no rollback-safe lifetime.
                    if _for_auth:
                        continue

                if expiry - now > TOKEN_REFRESH_MARGIN_SECONDS:
                    logging.info(f"✅ Valid token found (expires: {valid_date})")
                    return token

            except _TokenRefreshCooldown:
                raise
            except Exception as file_error:
                # AUTO-RECOVERY: Delete unreadable files
                logging.warning(f"⚠️  Error reading token file, deleting: {token_file} ({file_error})")
                if _cleanup:
                    _delete_token_if_unchanged(token_file, signature)
                continue

        # No valid token found after checking all files
        logging.info("No valid token found after checking all files")
        return None

    except _TokenRefreshCooldown:
        raise
    except Exception as e:
        logging.error(f"Error in read_token: {e}")
        return None


def _is_token_expired(valid_date: datetime, *, now: datetime | None = None) -> bool:
    """Return whether a KIS token expiry timestamp has passed.

    KIS returns ``access_token_token_expired`` as a timezone-less timestamp in
    Korean local time.  Treating that value as the server's local timezone (for
    example UTC inside a container) can keep an already-expired token alive for
    hours.  Naive expiry values are therefore interpreted as Asia/Seoul time.
    """
    if valid_date.tzinfo is None:
        valid_date = valid_date.replace(tzinfo=KIS_TOKEN_EXPIRY_TZ)

    if now is None:
        now = datetime.now(KIS_TOKEN_EXPIRY_TZ)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=KIS_TOKEN_EXPIRY_TZ)

    return valid_date <= now.astimezone(KIS_TOKEN_EXPIRY_TZ)

def _set_secure_file_permissions(file_path):
    """Set secure file permissions on all OS"""
    try:
        if os.name == 'nt':  # Windows
            # Set ACL on Windows so only owner can access
            try:
                import win32security
                import win32api
                import ntsecuritycon as con

                # Get current user SID
                username = win32api.GetUserName()
                domain = win32api.GetComputerName()
                user_sid, domain, type = win32security.LookupAccountName(domain, username)

                # Create new ACL - owner access only
                sd = win32security.GetFileSecurity(file_path, win32security.DACL_SECURITY_INFORMATION)
                dacl = win32security.ACL()
                dacl.AddAccessAllowedAce(win32security.ACL_REVISION,
                                         con.FILE_ALL_ACCESS, user_sid)
                sd.SetSecurityDescriptorDacl(1, dacl, 0)
                win32security.SetFileSecurity(file_path, win32security.DACL_SECURITY_INFORMATION, sd)

                logging.info(f"Windows ACL set for: {file_path}")
            except ImportError:
                # If pywin32 is not available, set basic hidden attribute only
                try:
                    import ctypes
                    ctypes.windll.kernel32.SetFileAttributesW(file_path, 2)  # FILE_ATTRIBUTE_HIDDEN
                    logging.warning(f"Set hidden attribute for: {file_path} (install pywin32 for better security)")
                except Exception:
                    logging.warning(f"Could not set Windows file attributes for: {file_path}")
        else:  # Unix/Linux/Mac
            # 600 permissions (owner read/write only)
            os.chmod(file_path, stat.S_IRUSR | stat.S_IWUSR)
            logging.info(f"Unix permissions set to 600 for: {file_path}")

    except Exception as e:
        logging.error(f"Failed to set secure file permissions for {file_path}: {e}")
        # Treat permission setting failure as a fatal error
        raise SecurityError(f"Cannot secure file permissions: {e}")

def _safe_mtime(path: Path) -> float:
    """Return a file's mtime, tolerating mid-scan deletion."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _delete_token_if_unchanged(token_file: Path, signature: tuple | None) -> bool:
    """Delete a token file only when it still matches the inspected inode.

    A concurrent save may have replaced a stale file with a fresh valid token
    between the scan and the delete; never remove a file whose signature moved.
    A ``None`` signature means the file could not be inspected at all — the
    name may already resolve to a different inode (unlink → recreate gap), so
    deleting blindly could remove a just-minted token. Refuse instead; the
    next ``read_token`` scan re-inspects whatever is there.
    """
    if signature is None:
        return False
    try:
        current = token_file.stat()
    except OSError:
        return True  # Already gone
    if (current.st_ino, current.st_mtime_ns, current.st_size) != signature:
        logging.info(f"Token file replaced since scan, keeping: {token_file}")
        return False
    return _safe_delete(token_file)


def _global_token_files() -> list[Path]:
    """Return global token files, excluding per-account KIS_acct_* files."""
    token_files = [
        path
        for path in Path(config_root).glob("KIS*.token")
        if not path.name.startswith("KIS_acct_")
    ]
    token_files.extend(Path(config_root).glob("KIS20*"))

    # Also check current token_tmp path
    if os.path.exists(token_tmp) and Path(token_tmp) not in token_files:
        token_files.append(Path(token_tmp))
    return token_files


# Clean up old token files
def cleanup_old_tokens():
    """Auto-delete token files older than 1 day"""
    try:
        token_files = _global_token_files()

        now = datetime.now()
        for token_file in token_files:
            # Check file modification time
            file_stat = token_file.stat()
            file_mtime = datetime.fromtimestamp(file_stat.st_mtime)
            age_days = (now - file_mtime).days

            # Delete files older than 1 day
            if age_days > 1:
                if _delete_token_if_unchanged(
                    token_file,
                    (file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_size),
                ):
                    logging.info(f"Cleaned up old token: {token_file}")

    except Exception as e:
        logging.error(f"Error during token cleanup: {e}")


# ============== Credential Validation ==============
def validate_credentials(app_key: str, mode: str) -> Tuple[bool, str]:
    """
    Validate app key matches the trading mode to prevent credential mismatch errors.

    - Real mode (prod): App key should start with 'PS' but NOT 'PSVT'
    - Demo mode (vps): App key should start with 'PSVT'

    Args:
        app_key: The KIS app key
        mode: 'prod' for real trading, 'vps' for paper trading

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not app_key or len(app_key) < 10:
        return False, "App key is empty or too short"

    is_demo_key = app_key.startswith('PSVT')

    if mode == 'prod' and is_demo_key:
        return False, (
            "CREDENTIAL MISMATCH! Using DEMO app key (PSVT*) in REAL mode.\n"
            "Check kis_devlp.yaml - 'my_app' should be your real trading key (PS*, not PSVT*).\n"
            "This is the most common cause of 'Error Code: 500' authentication failures."
        )

    if mode == 'vps' and not is_demo_key and app_key.startswith('PS'):
        return False, (
            "CREDENTIAL MISMATCH! Using REAL app key (PS*) in DEMO mode.\n"
            "Check kis_devlp.yaml - 'paper_app' should be your demo key (PSVT*).\n"
            "Using real credentials in demo mode may cause unexpected behavior."
        )

    return True, ""


# ============== Retry Logic for Token Request ==============
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=5, max=60),
    retry=retry_if_exception_type((requests.RequestException,)),
    reraise=True
)
def _request_token_with_retry(url: str, params: dict, headers: dict) -> dict:
    """
    Request token from KIS API with retry logic for transient failures.

    - Retries up to 3 times with exponential backoff (5s, 10s, 20s)
    - Does NOT retry on 401/403 (authentication failures)
    - Raises TokenRequestError on failure
    """
    try:
        res = requests.post(
            url,
            data=json.dumps(params),
            headers=headers,
            timeout=KIS_HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        logging.warning(f"Token request network error (will retry): {e}")
        raise

    if res.status_code == 200:
        return res.json()

    # Non-retryable authentication errors
    if res.status_code in (401, 403):
        error_msg = f"Authentication failed: HTTP {res.status_code}"
        logging.error(f"{error_msg} - {res.text}")
        raise TokenRequestError(error_msg, res.status_code, res.text)

    # Retryable server errors (500, 502, 503, 504)
    if res.status_code >= 500:
        error_msg = f"Server error: HTTP {res.status_code}"
        logging.warning(f"{error_msg} (will retry) - {res.text}")
        # Raise requests exception to trigger retry
        raise requests.RequestException(error_msg)

    # Other client errors - don't retry
    error_msg = f"Token request failed: HTTP {res.status_code}"
    logging.error(f"{error_msg} - {res.text}")
    raise TokenRequestError(error_msg, res.status_code, res.text)


# ============== Safe File Delete (Windows compatible) ==============
def _safe_delete(file_path: Path, max_retries: int = 3) -> bool:
    """Safely delete a file with retries (handles Windows locked files).

    Never raises: callers use this as best-effort cleanup while scanning, so a
    single stubborn file must not abort the whole operation.
    """
    for attempt in range(max_retries):
        try:
            file_path.unlink()
            return True
        except FileNotFoundError:
            return True  # Already deleted
        except PermissionError:
            if os.name == 'nt':
                # Windows: File may be locked by another process
                time.sleep(0.2 * (attempt + 1))
                continue
            break
        except OSError:
            break

    logging.warning(f"Could not delete file (may be in use): {file_path}")
    return False


def _token_file_for_account(account_key: str | None) -> Path | None:
    if not account_key:
        return None
    acct_hash = hashlib.sha256(account_key.encode()).hexdigest()[:8]
    return Path(config_root) / f"KIS_acct_{acct_hash}.token"


def _discard_saved_token(account_key: str | None = None) -> None:
    """Delete saved token files so the next auth call must request a new token.

    Deletes are signature-guarded: a sibling process may have just minted and
    atomically installed a fresh token under the same name, and removing it
    would force a redundant issuance (KIS penalizes rapid minting).
    """
    if account_key:
        token_file = _token_file_for_account(account_key)
        if token_file and token_file.exists():
            logging.info("Deleting expired KIS token file for account %s: %s", _mask_account_key(account_key), token_file)
            _discard_token_file(token_file)
        return

    for token_file in _global_token_files():
        logging.info("Deleting expired KIS token file: %s", token_file)
        _discard_token_file(token_file)


def _discard_token_file(token_file: Path) -> None:
    """Delete a token file only if it is still the inode we just inspected."""
    try:
        file_stat = token_file.stat()
    except OSError:
        return  # Already gone (or uninspectable); nothing safe to remove.
    _delete_token_if_unchanged(
        token_file, (file_stat.st_ino, file_stat.st_mtime_ns, file_stat.st_size)
    )


# ============== Atomic Write (Cross-platform) ==============
def _atomic_write(file_path_str: str, data: bytes) -> bool:
    """
    Write data to file atomically (write to temp, then rename).
    Works on both Windows and Unix.
    """
    file_path = Path(file_path_str)
    temp_path = None

    try:
        # Write to temp file first
        fd, temp_path = tempfile.mkstemp(
            dir=str(file_path.parent),
            prefix=".tmp_token_"
        )
        try:
            os.write(fd, data)
            os.fsync(fd)  # Ensure data is written to disk
        finally:
            os.close(fd)

        # Set Unix permissions (ignored on Windows)
        if os.name != 'nt':
            os.chmod(temp_path, 0o600)

        os.replace(temp_path, file_path)
        fsync_parent_directory(file_path)
        return True

    except Exception as e:
        # Clean up temp file on failure
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass
        raise TokenFileError(f"Atomic write failed: {e}")


# Check token validity time and reissue if expired
def _getBaseHeader():
    if _autoReAuth or isinstance(_TRENV, _KISEnv):
        # Re-authenticate with the account that established the current
        # context; a hardcoded account would silently switch credentials
        # mid-request (and recurse through auth -> _getBaseHeader -> reAuth).
        ctx = dict(_CURRENT_AUTH_CONTEXT)
        reAuth(
            ctx.get("svr", "prod"),
            ctx.get("product", DEFAULT_PRODUCT_CODE),
            account_name=ctx.get("account_name"),
            account_index=ctx.get("account_index"),
            account_key=ctx.get("account_key"),
        )
    headers = copy.deepcopy(_base_headers)  # static fields only (Content-Type, User-Agent, etc.)
    if _TRENV is not None:
        headers["authorization"] = f"Bearer {_TRENV.my_token}"
        headers["appkey"] = _TRENV.my_app
        headers["appsecret"] = _TRENV.my_sec
    return headers


def get_trading_env_lock():
    return _TRENV_LOCK


def authenticate_and_get_env(**kwargs):
    """Atomically authenticate and capture the matching shared KIS environment."""

    with _TRENV_LOCK:
        auth(**kwargs)
        return getTREnv()


# Get: App key, App secret, Account number (8 digits), Account product code (2 digits), Token, Domain
def _setTRENV(cfg):
    d = {
        "my_app": cfg["my_app"],  # App key
        "my_sec": cfg["my_sec"],  # App secret
        "my_acct": cfg["my_acct"],  # Account number (8 digits)
        "my_prod": cfg["my_prod"],  # Account product code (2 digits)
        "my_htsid": cfg["my_htsid"],  # HTS ID
        "my_token": cfg["my_token"],  # Token
        "my_url": cfg[
            "my_url"
        ],  # Live domain (https://openapi.koreainvestment.com:9443)
        "my_url_ws": cfg["my_url_ws"],
    }  # Demo domain (https://openapivts.koreainvestment.com:29443)

    # print(cfg['my_app'])
    global _TRENV
    _TRENV = _KISEnv(**d)


def isPaperTrading():  # Paper trading
    return _isPaper


# Set 'prod' for live trading, 'vps' for paper trading
def changeTREnv(
    token_key,
    svr="prod",
    product=DEFAULT_PRODUCT_CODE,
    account_name=None,
    account_index=None,
    account_key=None,
):
    cfg = dict()

    global _isPaper, _smartSleep, _CURRENT_AUTH_CONTEXT
    # Resolve the account before mutating shared mode state so a resolution
    # failure cannot leave _isPaper/_smartSleep half-switched.
    account = resolve_account(
        svr=svr,
        product=product,
        account_name=account_name,
        account_index=account_index,
        account_key=account_key,
    )

    if svr == "prod":  # Live trading
        ak1 = "my_app"  # App key for live trading
        ak2 = "my_sec"  # App secret for live trading
        _isPaper = False
        _smartSleep = 0.05
    elif svr == "vps":  # Paper trading
        ak1 = "paper_app"  # App key for paper trading
        ak2 = "paper_sec"  # App secret for paper trading
        _isPaper = True
        _smartSleep = 0.5
    else:
        raise ValueError(f"Invalid server type: {svr}. Must be 'prod' or 'vps'")

    # Use per-account credentials if configured, fall back to global keys
    cfg["my_app"] = account.get("app_key") or _cfg[ak1]
    cfg["my_sec"] = account.get("app_secret") or _cfg[ak2]

    cfg["my_acct"] = account["account"]
    cfg["my_prod"] = account["product"]
    cfg["my_htsid"] = _cfg["my_htsid"]
    cfg["my_url"] = _cfg[svr]

    try:
        my_token = _TRENV.my_token if _TRENV is not None else ""
    except (AttributeError, TypeError):
        my_token = ""
    cfg["my_token"] = token_key or my_token
    cfg["my_url_ws"] = _cfg.get("ops" if svr == "prod" else "vops", "")

    # print(cfg)
    _setTRENV(cfg)
    _CURRENT_AUTH_CONTEXT = {
        "svr": svr,
        "product": cfg["my_prod"],
        "account_name": account_name,
        "account_index": account_index,
        "account_key": account.get("account_key") or account_key,
        "token_account_key": account.get("account_key") or account_key,
    }


# Token issuance, validity 1 day, maintains existing token if issued within 6 hours, notification sent on issuance
# For paper trading use svr='vps', if not investment account(01) change product='XX' (last 2 digits of account number)
def auth(
    svr="prod",
    product=DEFAULT_PRODUCT_CODE,
    url=None,
    account_name=None,
    account_index=None,
    account_key=None,
    *,
    _rejected_token: str | None = None,
):
    """
    Authenticate with KIS API and obtain access token.

    Improvements in this version:
    - Credential validation (detects demo/real key mismatch)
    - Retry logic for transient network failures
    - Raises exceptions instead of silent failure
    - Auto-cleanup of empty/corrupted token files

    Args:
        svr: 'prod' for real trading, 'vps' for paper trading
        product: Account product code (default from config)
        url: API URL (optional, auto-generated from svr)

    Raises:
        CredentialMismatchError: App key doesn't match trading mode
        TokenRequestError: Failed to obtain token from KIS API
        TokenFileError: Failed to save token to file
    """
    p = {
        "grant_type": "client_credentials",
    }

    # Determine global fallback keys based on server type
    if svr == "prod":  # Live trading
        ak1 = "my_app"
        ak2 = "my_sec"
    elif svr == "vps":  # Paper trading
        ak1 = "paper_app"
        ak2 = "paper_sec"
    else:
        raise ValueError(f"Invalid server type: {svr}. Must be 'prod' or 'vps'")

    # Resolve account early to pick up per-account app_key/app_secret if configured.
    # A resolution failure is fatal (changeTREnv resolves the same way), so failing
    # fast here avoids minting a token under mismatched credentials.
    _auth_account = resolve_account(
        svr=svr,
        product=product,
        account_name=account_name,
        account_index=account_index,
        account_key=account_key,
    )
    app_key = _auth_account.get("app_key") or _cfg.get(ak1)
    app_secret = _auth_account.get("app_secret") or _cfg.get(ak2)
    # Tokens are always keyed by the resolved account so a caller that selects
    # by name/index cannot leak another account's token through the global file.
    token_account_key = _auth_account["account_key"]

    if not app_key or not app_secret:
        raise CredentialMismatchError(
            f"Missing credentials in kis_devlp.yaml: {ak1}={app_key is not None}, {ak2}={app_secret is not None}"
        )

    # CRITICAL: Validate credential/mode match (Issue #137 root cause)
    is_valid, error_msg = validate_credentials(app_key, svr)
    if not is_valid:
        logging.error(f"❌ {error_msg}")
        raise CredentialMismatchError(error_msg)

    p["appkey"] = app_key
    p["appsecret"] = app_secret

    with _TRENV_LOCK:
        try:
            with _token_write_lock():
                # Compare the rejected bearer against the current file under
                # the same lock that covers token issuance and publication.
                saved_token = read_token(account_key=token_account_key, _for_auth=True, _cleanup=True)

                if saved_token is None or saved_token == _rejected_token:
                    # Publish the attempt before calling KIS, including when a
                    # still-time-valid token was explicitly rejected. A sibling
                    # or a restarted worker will see the same cooldown.
                    _write_refresh_marker(token_account_key)
                    try:
                        token_url = f"{_cfg[svr]}/oauth2/tokenP"
                        result = _request_token_with_retry(token_url, p, copy.deepcopy(_base_headers))
                        minted_token = result.get("access_token")
                        my_expired = result.get("access_token_token_expired")
                        if not minted_token or not my_expired:
                            raise TokenRequestError("KIS token response is missing a token or expiry")
                        if minted_token == _rejected_token:
                            raise TokenRequestError("KIS returned the rejected token")
                        expiry = datetime.strptime(my_expired, "%Y-%m-%d %H:%M:%S")
                        wall, _ = _token_clock()
                        if expiry.replace(tzinfo=KIS_TOKEN_EXPIRY_TZ).timestamp() - wall <= TOKEN_REFRESH_MARGIN_SECONDS:
                            raise TokenRequestError("KIS token has insufficient remaining lifetime")
                        _save_token_inner(minted_token, my_expired, account_key=token_account_key)
                        saved_token = read_token(account_key=token_account_key, _for_auth=True, _cleanup=True)
                        if saved_token is None:
                            raise TokenRequestError("KIS token became unusable during refresh")
                    except Exception as exc:
                        # A slow failure may outlast the pre-request marker.
                        # Renew the cooldown without masking the original error.
                        try:
                            _write_refresh_marker(token_account_key)
                        except TokenFileError:
                            logging.exception("Unable to persist KIS refresh cooldown")
                        if isinstance(exc, (TokenRequestError, TokenFileError)):
                            raise
                        raise TokenRequestError("Unexpected error during KIS token request") from exc
        except TimeoutError as lock_timeout:
            # A sibling may have completed issuance while we waited.
            saved_token = read_token(account_key=token_account_key, _for_auth=True)
            if saved_token is None or saved_token == _rejected_token:
                raise TokenRequestError(
                    "Timed out waiting for the KIS token issuance lock"
                ) from lock_timeout

        changeTREnv(
            saved_token,
            svr,
            product,
            account_name=account_name,
            account_index=account_index,
            account_key=account_key,
        )


def reAuth(svr="prod", product=DEFAULT_PRODUCT_CODE, account_name=None, account_index=None, account_key=None):
    auth(svr, product, account_name=account_name, account_index=account_index, account_key=account_key)


def getTREnv():
    if _TRENV is None:
        raise RuntimeError("Authentication not completed. Call auth() function first.")
    return _TRENV


# Common function for processing API call responses
class APIResp:
    def __init__(self, resp):
        self._rescode = resp.status_code
        self._resp = resp
        self._header = self._setHeader()
        self._body = self._setBody()
        self._err_code = getattr(self._body, "msg_cd", "")
        self._err_message = getattr(self._body, "msg1", "")

    def getResCode(self):
        return self._rescode

    def _setHeader(self):
        fld = dict()
        for x in self._resp.headers.keys():
            if x.islower():
                fld[x] = self._resp.headers.get(x)
        _th_ = namedtuple("header", fld.keys())

        return _th_(**fld)

    def _setBody(self):
        payload = self._resp.json()
        if not isinstance(payload, dict):
            payload = {}
        _tb_ = namedtuple("body", payload.keys())

        return _tb_(**payload)

    def getHeader(self):
        return self._header

    def getBody(self):
        return self._body

    def getResponse(self):
        return self._resp

    def isOK(self):
        try:
            if self.getBody().rt_cd == "0":
                return True
            else:
                return False
        except Exception:
            return False

    def getErrorCode(self):
        return self._err_code

    def getErrorMessage(self):
        return self._err_message

    def printAll(self):
        # Response dumps must not disclose credentials or account numbers.
        print("<Header>")
        for x in self.getHeader()._fields:
            value = getattr(self.getHeader(), x)
            print(f"\t-{x}: {'***' if _is_sensitive_field(x) else value}")
        print("<Body>")
        for x in self.getBody()._fields:
            value = getattr(self.getBody(), x)
            print(f"\t-{x}: {'***' if _is_sensitive_field(x) else value}")

    # end of class APIResp


class APIRespError(APIResp):
    def __init__(self, status_code, error_text):
        # Initialize directly without calling parent constructor, but keep the
        # parent's attribute contract so inherited accessors do not raise.
        self.status_code = status_code
        self.error_text = error_text
        self._rescode = status_code
        self._resp = None
        self._header = None
        self._body = None
        self._error_code = str(status_code)
        self._error_message = error_text
        try:
            payload = json.loads(error_text) if isinstance(error_text, str) else {}
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            self._error_code = str(payload.get("msg_cd") or payload.get("code") or status_code)
            self._error_message = str(payload.get("msg1") or payload.get("message") or error_text)

    def isOK(self):
        return False

    def getErrorCode(self):
        return self._error_code

    def getErrorMessage(self):
        return self._error_message

    def getBody(self):
        # Return empty object (prevents AttributeError on attribute access)
        class EmptyBody:
            def __getattr__(self, name):
                return None

        return EmptyBody()

    def getHeader(self):
        # Return empty object
        class EmptyHeader:
            tr_cont = ""

            def __getattr__(self, name):
                return ""

        return EmptyHeader()

    def printAll(self):
        print(f"=== ERROR RESPONSE ===")
        print(f"Status Code: {self.status_code}")
        print(f"Error Message: {self.error_text}")
        print(f"======================")


def _is_kis_rate_limit_response(res) -> bool:
    """Return whether KIS rejected a request for either supported rate-limit condition."""
    try:
        return res.getErrorCode() in KIS_RATE_LIMIT_ERROR_CODES
    except Exception:
        return False


def _is_kis_expired_token_response(res) -> bool:
    try:
        return res.getErrorCode() == KIS_EXPIRED_TOKEN_ERROR_CODE
    except Exception:
        return False


def _refresh_after_expired_token_response(context: dict[str, Any], authorization: str | None) -> None:
    """Refresh the account and bearer used by the rejected request."""
    rejected_token = authorization.removeprefix("Bearer ") if authorization else None
    auth(
        svr=context.get("svr", "prod"),
        product=context.get("product", DEFAULT_PRODUCT_CODE),
        account_name=context.get("account_name"),
        account_index=context.get("account_index"),
        account_key=context.get("account_key"),
        _rejected_token=rejected_token,
    )


def _kis_retry_delay_seconds(attempt_index: int) -> float:
    base_seconds = max(0.0, KIS_RATE_LIMIT_RETRY_BASE_SECONDS)
    max_seconds = max(base_seconds, KIS_RATE_LIMIT_RETRY_MAX_SECONDS)
    return min(max_seconds, base_seconds * (2 ** max(0, attempt_index - 1)))


def _request_once(url: str, headers: dict[str, Any], params: dict[str, Any], *, postFlag: bool):
    if postFlag:
        return requests.post(
            url,
            headers=headers,
            data=json.dumps(params),
            timeout=KIS_HTTP_TIMEOUT,
        )
    return requests.get(url, headers=headers, params=params, timeout=KIS_HTTP_TIMEOUT)



########### API call wrapping : Common API call


def _url_fetch(
        api_url, ptr_id, tr_cont, params, appendHeaders=None, postFlag=False, hashFlag=True
):
    global _TRENV, _CURRENT_AUTH_CONTEXT, _isPaper, _smartSleep
    with _TRENV_LOCK:
        url = f"{getTREnv().my_url}{api_url}"
        headers = _getBaseHeader()
        auth_context = dict(_CURRENT_AUTH_CONTEXT)
        paper_trading = isPaperTrading()

    # Set additional Headers
    tr_id = ptr_id
    if ptr_id and ptr_id[0] in ("T", "J", "C"):  # Check TR id for live trading
        if paper_trading:  # Identify TR id for paper trading
            tr_id = "V" + ptr_id[1:]

    headers["tr_id"] = tr_id  # Transaction TR id
    headers["custtype"] = "P"  # General (individual/corporate customer) "P", affiliate "B"
    headers["tr_cont"] = tr_cont  # Transaction TR id

    if appendHeaders is not None:
        if len(appendHeaders) > 0:
            for x in appendHeaders.keys():
                headers[x] = appendHeaders.get(x)

    if _DEBUG:
        # Debug dumps must never disclose credentials or account numbers.
        safe_headers = {
            key: (
                "***"
                if str(key).casefold() in _SENSITIVE_HEADER_KEYS
                else value
            )
            for key, value in headers.items()
        }
        safe_params = _redact_mapping(params)
        print("< Sending Info >")
        print(f"URL: {url}, TR: {tr_id}")
        print(f"<header>\n{safe_headers}")
        print(f"<body>\n{safe_params}")

    attempts = max(1, KIS_RATE_LIMIT_RETRY_ATTEMPTS)
    expired_token_retry_used = False
    rate_limit_attempt = 1
    while rate_limit_attempt <= attempts:
        res = _request_once(url, headers, params, postFlag=postFlag)
        response = APIResp(res) if res.status_code == 200 else APIRespError(res.status_code, res.text)

        if response.isOK():
            if _DEBUG:
                response.printAll()
            return response

        # KIS business failures are conveyed in the JSON response body. Handle
        # them consistently whether the HTTP transport returned 200 or an error.
        if _is_kis_expired_token_response(response) and not expired_token_retry_used:
            expired_token_retry_used = True
            logging.warning(
                "KIS API reported expired token %s from %s (TR %s); refreshing token and retrying once",
                KIS_EXPIRED_TOKEN_ERROR_CODE,
                api_url,
                tr_id,
            )
            try:
                with _TRENV_LOCK:
                    active = (_TRENV, _CURRENT_AUTH_CONTEXT, _isPaper, _smartSleep)
                    different_account = auth_context.get("account_key") != _CURRENT_AUTH_CONTEXT.get("account_key")
                    try:
                        _refresh_after_expired_token_response(auth_context, headers.get("authorization"))
                        headers = _getBaseHeader()
                    finally:
                        if different_account:
                            _TRENV, _CURRENT_AUTH_CONTEXT, _isPaper, _smartSleep = active
            except Exception as refresh_error:
                logging.error(
                    "Failed to refresh KIS token after %s for %s (TR %s): %s",
                    KIS_EXPIRED_TOKEN_ERROR_CODE,
                    api_url,
                    tr_id,
                    refresh_error,
                )
                return response
            headers["tr_id"] = tr_id
            headers["custtype"] = "P"
            headers["tr_cont"] = tr_cont
            if appendHeaders is not None:
                for x in appendHeaders.keys():
                    headers[x] = appendHeaders.get(x)
            continue

        if not _is_kis_rate_limit_response(response) or rate_limit_attempt >= attempts:
            logging.error(
                "KIS API request failed for %s (TR %s, HTTP %s, KIS %s): %s",
                api_url,
                tr_id,
                res.status_code,
                response.getErrorCode(),
                response.getErrorMessage(),
            )
            return response

        delay_seconds = _kis_retry_delay_seconds(rate_limit_attempt)
        logging.warning(
            "KIS API rate limit %s from %s (TR %s); retrying attempt %s/%s after %.2fs",
            response.getErrorCode(),
            api_url,
            tr_id,
            rate_limit_attempt + 1,
            attempts,
            delay_seconds,
        )
        rate_limit_attempt += 1
        time.sleep(delay_seconds)


