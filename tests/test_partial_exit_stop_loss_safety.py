"""Stop-loss tracking regressions when partial liquidation strategies are enabled."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading.dispatch import DispatchResult
from trading.stop_loss_watcher import StopLossTracker, StopLossWatcher, StopLossWatcherConfig


@pytest.mark.parametrize(
    "remaining",
    [3, 0],
)
def test_watcher_strategy_partial_execution_retains_claim_until_terminal(
    tmp_path, monkeypatch, remaining
):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)
    snapshot = tracker.get_position("US", "AAPL")
    assert snapshot is not None

    class FakeDispatcher:
        trading_mode = "demo"
        strategy_config = {"name": "profit_ladder"}
        async def dispatch(self, signal, *, allow_queue=True):
            return DispatchResult("executed", "accepted", "SELL", "US")

    watcher = StopLossWatcher(
        dispatcher=FakeDispatcher(),
        config=StopLossWatcherConfig(storage_path=path),
        tracker=tracker,
    )

    trader = Mock()
    trader.get_current_price.return_value = {"current_price": 80, "quoted_at": datetime.now(timezone.utc)}
    trader.get_holding_quantity.side_effect = [10, remaining]
    monkeypatch.setattr(watcher, "_get_cached_trader", lambda market: trader)
    outcome = watcher._trigger_sell("US", "AAPL", 80, snapshot)
    assert outcome["status"] == "executed"
    assert [call.args[0] for call in trader.get_holding_quantity.call_args_list] == ["AAPL"] * 2
    assert tracker.get_position("US", "AAPL")["execution"]["fired"] is True


def test_watcher_preserves_protection_when_balance_query_fails(
    tmp_path, monkeypatch
):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    tracker.record_position("KR", "005930", 90, entry_price=100)
    snapshot = tracker.get_position("KR", "005930")

    class FakeDispatcher:
        trading_mode = "demo"
        strategy_config = {"name": "score_max_capital"}
        async def dispatch(self, signal, *, allow_queue=True):
            return DispatchResult("executed", "accepted", "SELL", "KR")

    watcher = StopLossWatcher(
        dispatcher=FakeDispatcher(),
        config=StopLossWatcherConfig(storage_path=path),
        tracker=tracker,
    )

    trader = Mock()
    trader.get_current_price.return_value = {"current_price": 80, "quoted_at": datetime.now(timezone.utc)}
    trader.get_holding_quantity.side_effect = [10, TimeoutError("balance unavailable")]
    monkeypatch.setattr(watcher, "_get_cached_trader", lambda market: trader)
    outcome = watcher._trigger_sell("KR", "005930", 80, snapshot)
    assert outcome["status"] == "executed"
    assert tracker.get_position("KR", "005930") is not None
