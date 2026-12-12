from pathlib import Path

import pytest

from trading.config_validation import load_config, validate_config
from trading.signal_safety import SignalSafetyConfig
from trading.stop_loss_watcher import StopLossWatcherConfig


def test_committed_config_loads_unchanged():
    from trading.yaml_compat import safe_load
    path = Path(__file__).resolve().parents[1] / 'trading/config/kis_devlp.yaml.example'
    with path.open(encoding='utf-8') as handle:
        assert load_config(path) == safe_load(handle)


@pytest.mark.parametrize(('config', 'field'), [
    ({'auto_trading': '0.5'}, 'auto_trading'),
    ({'default_unit_amount': '1,000'}, 'default_unit_amount'),
    ({'default_unit_amount': float('nan')}, 'default_unit_amount'),
    ({'default_unit_amount_usd': -1}, 'default_unit_amount_usd'),
    ({'accounts': [{'enabled': 'maybe'}]}, 'accounts\\[0\\].enabled'),
    ({'signal_strategy': {'sell_fraction': 1.1}}, 'signal_strategy.sell_fraction'),
])
def test_invalid_config_rejected(config, field):
    with pytest.raises(ValueError, match=field):
        validate_config(config)


def test_missing_config_rejected(tmp_path):
    with pytest.raises(ValueError, match='config path.*readable'):
        load_config(tmp_path / 'missing.yaml')


@pytest.mark.parametrize('value', ['0.5', '', None, float('nan')])
def test_invalid_safety_boolean_rejected(value):
    with pytest.raises(ValueError, match='signal_safety.enabled'):
        SignalSafetyConfig.resolve({'enabled': value}, env={})


def test_invalid_watcher_timing_rejected():
    with pytest.raises(ValueError, match='poll_seconds.*-1'):
        StopLossWatcherConfig.from_mapping({'poll_seconds': -1})
