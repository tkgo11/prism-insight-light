"""Helpers for resolving configured buy sizes."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


class SignalSizingError(ValueError):
    """Pre-submission sizing rejection: no broker order has been sent."""


@dataclass(frozen=True)
class BuySizingConfig:
    """Configured per-order buy sizing.

    ``fixed_amount`` is expressed in the market currency (KRW/USD).
    ``asset_percent`` is a percent of total account assets, including current holdings.
    """

    fixed_amount: float | None = None
    asset_percent: float | None = None

    @property
    def uses_asset_percent(self) -> bool:
        return self.asset_percent is not None


def normalize_amount(value: Any) -> float | None:
    if isinstance(value, bool):
        raise ValueError("buy amount must be a numeric value, not a boolean")
    if value is None or value == "":
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) and amount > 0 else None


def normalize_percent(value: Any) -> float | None:
    if isinstance(value, bool):
        raise ValueError("buy percent must be numeric, not a boolean")
    if value is None or value == "":
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("buy percent must be a finite number") from exc
    if not math.isfinite(percent) or percent <= 0 or percent > 100:
        raise ValueError("buy percent must be greater than 0 and less than or equal to 100")
    return percent


def build_buy_sizing(*, fixed_amount: Any = None, asset_percent: Any = None) -> BuySizingConfig:
    return BuySizingConfig(
        fixed_amount=normalize_amount(fixed_amount),
        asset_percent=normalize_percent(asset_percent),
    )


def resolve_buy_amount(
    config: BuySizingConfig,
    *,
    account_summary: dict[str, Any] | None,
    fallback_amount: float,
    currency: str,
) -> float:
    """Resolve an order amount from fixed or percent-based configuration.

    Percent sizing intentionally uses ``total_eval_amount`` so the base includes
    held stocks plus cash. The result is capped by available cash to avoid
    submitting an order larger than the current orderable balance.
    """

    if not config.uses_asset_percent:
        return float(config.fixed_amount if config.fixed_amount is not None else fallback_amount)

    summary = account_summary or {}
    try:
        percent = float(config.asset_percent or 0)
        raw_assets = summary.get("total_eval_amount") or 0
        raw_cash = summary.get("available_amount") or 0
        total_assets = float(raw_assets)
        available_amount = float(raw_cash)
        decimal_assets = Decimal(str(raw_assets))
        decimal_cash = Decimal(str(raw_cash))
    except (TypeError, ValueError, OverflowError, InvalidOperation) as exc:
        raise SignalSizingError(f"Asset-percent BUY requires verified {currency} balances") from exc
    if (
        not math.isfinite(total_assets) or total_assets <= 0
        or not math.isfinite(available_amount) or available_amount <= 0
        or not math.isfinite(percent) or not 0 < percent <= 100
    ):
        raise SignalSizingError(
            f"Asset-percent BUY requires verified {currency} assets and positive orderable cash"
        )
    percent_amount = decimal_assets * Decimal(str(percent)) / Decimal(100)
    capped = min(percent_amount, decimal_cash)
    amount = float(capped)
    # The adapters interpret floats by their decimal string; never round a cap up.
    if Decimal(str(amount)) > capped:
        amount = math.nextafter(amount, 0.0)
    return amount


def affordable_whole_shares(amount: float, price: float) -> int:
    """Floor the share count using the decimal values supplied for currency."""
    if not (math.isfinite(amount) and math.isfinite(price)) or amount <= 0 or price <= 0:
        return 0
    ratio = amount / price
    if not math.isfinite(ratio):
        return 0
    amount_num, amount_den = Decimal(str(amount)).as_integer_ratio()
    price_num, price_den = Decimal(str(price)).as_integer_ratio()
    return (amount_num * price_den) // (amount_den * price_num)
