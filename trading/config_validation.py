"""Validation at the KIS configuration boundary."""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

from . import yaml_compat


def numeric(value: Any, field: str, *, minimum: float = 0, maximum: float | None = None, exclusive: bool = False) -> float:
    allowed = (f"between {minimum} and {maximum}" if maximum is not None and not exclusive else f"{'greater than' if exclusive else 'at least'} {minimum}" + (f" and at most {maximum}" if maximum is not None else ""))
    if minimum == 0 and maximum is None and not exclusive:
        allowed = "non-negative (at least 0)"
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)) or not str(value).strip():
            raise ValueError
        number = float(value)
        if not math.isfinite(number) or number < minimum or (exclusive and number == minimum) or (maximum is not None and number > maximum):
            raise ValueError
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{field}: {value!r}; allowed: finite number {allowed}") from exc
    return number


def boolean(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {'true', 'false', 'yes', 'no', 'on', 'off', 'y', 'n', '1', '0'}:
        return value.strip().lower() in {'true', 'yes', 'on', 'y', '1'}
    raise ValueError(f"{field}: {value!r}; allowed: boolean")


def output_path(value: Any, field: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError(f"{field}: {value!r}; allowed: usable file path")
    path = Path(value).expanduser()
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.R_OK | os.W_OK | os.X_OK) or (path.exists() and (not path.is_file() or not os.access(path, os.R_OK | os.W_OK))):
        raise ValueError(f"{field}: {value!r}; allowed: readable/writable file in existing directory")
    return path


def validate_config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError(f"config: {config!r}; allowed: mapping")
    def validate(section: dict, prefix: str) -> None:
        for key in ('auto_trading', 'auto_exchange_usd_on_buy', 'enabled', 'primary'):
            if key in section:
                if key == "auto_trading" and not isinstance(section[key], bool):
                    raise ValueError(f"{prefix + key}: {section[key]!r}; allowed: true or false")
                boolean(section[key], prefix + key)
        for key in ('default_unit_amount', 'default_unit_amount_usd', 'buy_amount', 'buy_amount_krw', 'buy_amount_usd', 'auto_exchange_buffer_percent', 'max_auto_exchange_krw', 'auto_exchange_min_shortfall_usd'):
            if key in section and not (key == 'max_auto_exchange_krw' and section[key] is None):
                numeric(section[key], prefix + key, exclusive=key != 'auto_exchange_min_shortfall_usd')
        for key in ('default_unit_asset_percent', 'default_unit_asset_percent_usd', 'buy_percent_krw', 'buy_percent_usd', 'buy_asset_percent_krw', 'buy_asset_percent_usd'):
            if key in section and section[key] != '':
                numeric(section[key], prefix + key, maximum=100, exclusive=True)
    validate(config, '')
    if 'multi_account_trading' in config:
        section = config['multi_account_trading']
        if not isinstance(section, dict):
            raise ValueError(f"multi_account_trading: {section!r}; allowed: mapping")
        validate(section, 'multi_account_trading.')
    if 'accounts' in config:
        accounts = config['accounts']
        if not isinstance(accounts, list):
            raise ValueError(f"accounts: {accounts!r}; allowed: list")
        for index, account in enumerate(accounts):
            if not isinstance(account, dict):
                raise ValueError(f"accounts[{index}]: {account!r}; allowed: mapping")
            validate(account, f'accounts[{index}].')
    strategy = config.get('signal_strategy', {})
    if not isinstance(strategy, dict):
        raise ValueError(f"signal_strategy: {strategy!r}; allowed: mapping")
    fractions = {'buy_size_multiplier', 'target_sell_percent', 'stop_loss_sell_percent', 'fallback_sell_percent', 'default_sell_percent', 'missing_buy_score_ratio', 'missing_sell_score_ratio', 'sell_fraction'}
    quantities = {'split_count', 'window_minutes', 'risk_off_window_minutes', 'base_amount_krw', 'base_amount_usd', 'risk_amount_krw', 'risk_amount_usd', 'max_position_amount_krw', 'max_position_amount_usd', 'min_score', 'min_reward_risk', 'buy_buffer_percent', 'sell_buffer_percent', 'us_price_decimals', 'kr_tick_rounding', 'trail_percent'}
    flags = {'require_stop_loss', 'require_target_price', 'require_tracked_entry', 'fallback_to_signal_price', 'use_bracket_limit_price', 'use_stop_loss_price'}
    for key in fractions | quantities:
        if key in strategy:
            maximum = 1 if key in fractions else (100 if key == 'min_score' else None)
            value = numeric(strategy[key], f'signal_strategy.{key}', maximum=maximum)
            if key in {'split_count', 'window_minutes', 'risk_off_window_minutes', 'min_score', 'us_price_decimals', 'kr_tick_rounding'} and (not value.is_integer() or (key in {'split_count', 'window_minutes', 'risk_off_window_minutes', 'kr_tick_rounding'} and value < 1)):
                raise ValueError(f"signal_strategy.{key}: {strategy[key]!r}; allowed: integer in range")
    for key in flags:
        if key in strategy:
            boolean(strategy[key], f'signal_strategy.{key}')
    for band in ('profit_bands', 'score_bands', 'buy_score_bands', 'sell_score_bands'):
        if band in strategy:
            values = strategy[band]
            if not isinstance(values, dict):
                raise ValueError(f"signal_strategy.{band}: {values!r}; allowed: mapping")
            for threshold, ratio in values.items():
                numeric(threshold, f'signal_strategy.{band} threshold', minimum=-float('inf') if band == 'profit_bands' else 0)
                numeric(ratio, f'signal_strategy.{band}[{threshold!r}]', maximum=None if band == 'score_bands' and strategy.get('name') == 'score_weighted' else 1)
    for key in ('runtime_path', 'metadata_path'):
        if key in strategy:
            output_path(strategy[key], f'signal_strategy.{key}')
    for section_name, path_key in (('stop_loss_watcher', 'storage_path'), ('signal_safety', 'audit_path')):
        if section_name in config:
            section = config[section_name]
            if not isinstance(section, dict):
                raise ValueError(f"{section_name}: {section!r}; allowed: mapping")
            bool_fields = {'enabled'} if section_name == 'stop_loss_watcher' else {'enabled', 'require_timestamp', 'fresh_quote_enabled', 'audit_enabled'}
            number_fields = {'poll_seconds', 'request_interval_seconds', 'holding_check_interval_seconds'} if section_name == 'stop_loss_watcher' else {'max_age_buy_seconds', 'max_age_sell_seconds', 'max_age_event_seconds', 'queued_max_age_seconds', 'max_future_skew_seconds', 'quote_cache_seconds', 'buy_price_deviation', 'sell_price_deviation', 'audit_max_entries'}
            for key in bool_fields:
                if key in section:
                    boolean(section[key], f'{section_name}.{key}')
            for key in number_fields:
                if key in section:
                    numeric(section[key], f'{section_name}.{key}', maximum=1 if key in {'buy_price_deviation', 'sell_price_deviation'} else None, exclusive=key not in {'request_interval_seconds', 'holding_check_interval_seconds'})
            if path_key in section:
                output_path(section[path_key], f'{section_name}.{path_key}')
    return config


def load_config(path: Path | str) -> dict[str, Any]:
    try:
        with open(path, encoding='utf-8') as handle:
            return validate_config(yaml_compat.safe_load(handle))
    except OSError as exc:
        raise ValueError(f"config path: {str(path)!r}; allowed: readable existing file") from exc
