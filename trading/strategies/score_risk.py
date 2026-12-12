"""Score- and risk-adjusted BUY strategy."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ..schema import SignalMessage
from ..config_validation import numeric
from ..signal_sizing import scaled_buy_amount
from .common import (
    StrategyExecution,
    boolean_value,
    execute_order,
    execution_from_result,
    integer_value,
    market_base_amount,
    positive_number,
    strategy_name,
)

SCORE_RISK = "score_risk"


def _score_bands(payload: dict[str, Any]) -> dict[int, float]:
    raw_bands = payload.get("score_bands")
    if raw_bands is None:
        raw_bands = {0: 1.0}
    if not isinstance(raw_bands, dict):
        raise ValueError("signal_strategy.score_bands must be a mapping")
    parsed: dict[int, float] = {}
    for raw_score, raw_weight in raw_bands.items():
        if isinstance(raw_score, bool):
            raise ValueError("signal_strategy.score_bands keys must be integers between 0 and 100")
        score = numeric(raw_score, "signal_strategy.score_bands threshold", maximum=100)
        weight = numeric(raw_weight, "signal_strategy.score_bands weight", maximum=1)
        if (
            not math.isfinite(score)
            or not score.is_integer()
            or score < 0
            or score > 100
        ):
            raise ValueError(
                "signal_strategy.score_bands keys must be integers between 0 and 100"
            )
        if not math.isfinite(weight) or weight < 0 or weight > 1:
            raise ValueError(
                "signal_strategy.score_bands weights must be between 0 and 1"
            )
        normalized_score = int(score)
        if normalized_score in parsed:
            raise ValueError("signal_strategy.score_bands contains duplicate normalized score threshold")
        parsed[normalized_score] = weight
    if not parsed:
        raise ValueError("signal_strategy.score_bands must not be empty")
    return parsed


@dataclass(frozen=True, slots=True)
class ScoreRiskStrategyConfig:
    """Configuration for risk-budgeted BUY sizing with signal-quality gates."""

    risk_amount_krw: float = 0.0
    risk_amount_usd: float = 0.0
    max_position_amount_krw: float = 0.0
    max_position_amount_usd: float = 0.0
    min_score: int = 0
    score_bands: dict[int, float] | None = None
    min_reward_risk: float = 0.0
    require_stop_loss: bool = False
    require_target_price: bool = False

    @classmethod
    def from_mapping(
        cls, payload: dict[str, Any] | None
    ) -> "ScoreRiskStrategyConfig | None":
        if not payload or strategy_name(payload) != SCORE_RISK:
            return None
        return cls(
            risk_amount_krw=positive_number(payload, "risk_amount_krw"),
            risk_amount_usd=positive_number(payload, "risk_amount_usd"),
            max_position_amount_krw=positive_number(
                payload, "max_position_amount_krw"
            ),
            max_position_amount_usd=positive_number(
                payload, "max_position_amount_usd"
            ),
            min_score=integer_value(
                payload, "min_score", 0, minimum=0, maximum=100
            ),
            score_bands=_score_bands(payload),
            min_reward_risk=positive_number(payload, "min_reward_risk", 0.0),
            require_stop_loss=boolean_value(
                payload, "require_stop_loss", False
            ),
            require_target_price=boolean_value(
                payload, "require_target_price", False
            ),
        )


class ScoreRiskStrategy:
    """Buy only qualified signals and scale the loss budget by signal score."""

    def __init__(self, *, config: ScoreRiskStrategyConfig):
        self.config = config

    async def execute(
        self,
        signal: SignalMessage,
        *,
        trading_mode: str,
        trader_kwargs: dict[str, Any] | None = None,
    ) -> StrategyExecution:
        rejection = self._validate_signal(signal)
        if rejection is not None:
            return StrategyExecution(
                "rejected", rejection, signal.market, signal.ticker
            )

        entry_price = float(signal.price)
        score_weight = self._score_weight(signal.buy_score)

        base_risk = market_base_amount(
            signal,
            krw=self.config.risk_amount_krw,
            usd=self.config.risk_amount_usd,
        )
        risk_budget = base_risk * score_weight
        per_unit_risk = (
            entry_price - float(signal.stop_loss)
            if signal.stop_loss is not None
            else 0.0
        )
        if risk_budget > 0 and per_unit_risk > 0:
            risk_units = risk_budget / per_unit_risk
            if not math.isfinite(risk_units):
                return StrategyExecution(
                    "rejected", "Score-risk sizing overflow",
                    signal.market, signal.ticker,
                )
            units = int(risk_units)
        else:
            units = 0
        max_position = market_base_amount(
            signal,
            krw=self.config.max_position_amount_krw,
            usd=self.config.max_position_amount_usd,
        )
        if max_position > 0:
            cap_units = max_position / entry_price
            if not math.isfinite(cap_units):
                return StrategyExecution(
                    "rejected", "Score-risk position cap overflow",
                    signal.market, signal.ticker,
                )
            units = min(units, int(cap_units))

        constrained_sizing = (
            score_weight <= 0
            or max_position > 0
            or (base_risk > 0 and per_unit_risk > 0)
        )
        if constrained_sizing and units <= 0:
            return StrategyExecution(
                "rejected",
                "Score-risk constraints do not allow one whole share",
                signal.market,
                signal.ticker,
                {
                    "units": 0,
                    "risk_budget": risk_budget,
                    "score_weight": score_weight,
                    "max_position": max_position,
                },
            )

        if score_weight != 1.0 and units <= 0:
            # Without usable risk-derived units, the broker default would
            # silently discard the configured fractional score weight.
            return StrategyExecution(
                "rejected", "Score-risk weighting requires a usable risk budget and stop-loss distance",
                signal.market, signal.ticker,
            )

        try:
            buy_amount = units * entry_price if units > 0 else None
        except OverflowError:
            return StrategyExecution(
                "rejected", "Score-risk order notional overflow",
                signal.market, signal.ticker,
            )
        if buy_amount is not None and not math.isfinite(buy_amount):
            return StrategyExecution(
                "rejected", "Score-risk order notional overflow",
                signal.market, signal.ticker,
            )
        result = await execute_order(
            signal,
            trading_mode=trading_mode,
            trader_kwargs=trader_kwargs,
            buy_amount=buy_amount,
            limit_price=entry_price,
        )
        reward_risk = self._reward_risk(signal)
        submitted_amount = scaled_buy_amount(signal, buy_amount) if buy_amount is not None else None
        amount_label = (
            f"{submitted_amount:.2f}" if submitted_amount is not None
            else "broker-derived fraction" if signal.position_fraction != 1
            else "broker default"
        )
        return execution_from_result(
            signal,
            result,
            f"Score-risk buy {amount_label} at weight {score_weight:.2f}",
            buy_amount=submitted_amount,
            strategy_base_amount=buy_amount,
            position_fraction=signal.position_fraction,
            units=units,
            risk_budget=risk_budget,
            score_weight=score_weight,
            reward_risk=reward_risk,
        )

    def _validate_signal(self, signal: SignalMessage) -> str | None:
        if signal.signal_type != "BUY":
            return "Score-risk strategy only supports BUY signals"
        if signal.price in (None, 0):
            return "Score-risk strategy requires an entry price"
        if self.config.require_stop_loss and signal.stop_loss is None:
            return "Score-risk strategy requires stop_loss"
        if (
            self.config.require_stop_loss
            and signal.stop_loss is not None
            and float(signal.stop_loss) >= float(signal.price)
        ):
            return "stop_loss must be below entry price"
        if (signal.buy_score is None and self.config.min_score > 0) or (signal.buy_score is not None and signal.buy_score < self.config.min_score):
            return "BUY score is missing or below the configured threshold"
        if signal.target_price is None:
            # A configured reward/risk floor cannot be verified without a
            # target. Do not silently bypass it when require_target_price is
            # false; both paths must reject before any broker submission.
            if self.config.require_target_price or self.config.min_reward_risk > 0:
                return "Score-risk strategy requires target_price for enabled constraints"
            return None
        if (
            self.config.require_target_price
            and float(signal.target_price) <= float(signal.price)
        ):
            return "target_price must be above entry price"
        reward_risk = self._reward_risk(signal)
        if (
            self.config.min_reward_risk > 0
            and (reward_risk is None or reward_risk < self.config.min_reward_risk)
        ):
            return "Signal reward/risk ratio is below the configured threshold"
        return None

    def _score_weight(self, score: int | None) -> float:
        weight = 1.0
        if score is None:
            return weight
        bands = self.config.score_bands or {0: 1.0}
        weight = bands[min(bands)]
        for threshold, band_weight in sorted(bands.items()):
            if score >= threshold:
                weight = band_weight
        return weight

    @staticmethod
    def _reward_risk(signal: SignalMessage) -> float | None:
        if (
            signal.target_price is None
            or signal.stop_loss is None
            or float(signal.stop_loss) >= float(signal.price)
        ):
            return None
        risk = float(signal.price) - float(signal.stop_loss)
        reward = float(signal.target_price) - float(signal.price)
        return reward / risk
