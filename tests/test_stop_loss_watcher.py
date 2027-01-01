"""Unit tests for StopLossTracker and StopLossWatcher."""

import asyncio
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from trading.dispatch import AccountDispatchResult, DispatchResult, TradeDispatcher
from trading.schema import SignalMessage
from trading.stop_loss_watcher import (
    StopLossTracker,
    StopLossWatcher,
    StopLossWatcherConfig,
    TrackedPosition,
)


def _quote(price):
    return {"current_price": price, "quoted_at": datetime.now(timezone.utc)}


def test_stop_loss_watcher_config_defaults():
    config = StopLossWatcherConfig.from_mapping(None)
    assert not config.enabled
    assert config.poll_seconds == 5.0
    assert config.request_interval_seconds == 0.2


def test_stop_loss_watcher_config_custom(tmp_path):
    custom_path = tmp_path / "custom_stop_loss.json"
    payload = {
        "enabled": True,
        "poll_seconds": 10.0,
        "request_interval_seconds": 0.5,
        "storage_path": str(custom_path),
    }
    config = StopLossWatcherConfig.from_mapping(payload)
    assert config.enabled
    assert config.poll_seconds == 10.0
    assert config.request_interval_seconds == 0.5
    assert config.storage_path == custom_path


def test_stop_loss_tracker_crud(tmp_path):
    tracker_file = tmp_path / "stop_loss_positions.json"
    tracker = StopLossTracker(tracker_file)

    assert tracker.get_positions() == []
    assert tracker.get_position("KR", "005930") is None

    # Record position
    tracker.record_position(
        market="KR",
        ticker="005930",
        stop_loss=70000.0,
        entry_price=73000.0,
        company_name="Samsung Electronics",
        target_price=80000.0,
    )

    pos = tracker.get_position("KR", "005930")
    assert pos is not None
    assert pos["market"] == "KR"
    assert pos["ticker"] == "005930"
    assert pos["stop_loss"] == 70000.0
    assert pos["entry_price"] == 73000.0
    assert pos["target_price"] == 80000.0
    assert pos["company_name"] == "Samsung Electronics"
    assert pos["created_at"] != ""

    # Filter by market
    assert len(tracker.get_positions("KR")) == 1
    assert len(tracker.get_positions("US")) == 0

    # Record US position
    tracker.record_position(
        market="US",
        ticker="AAPL",
        stop_loss=170.0,
        entry_price=180.0,
    )
    assert len(tracker.get_positions()) == 2
    assert len(tracker.get_positions("US")) == 1

    # Remove position
    removed = tracker.remove_position("KR", "005930")
    assert removed
    assert tracker.get_position("KR", "005930") is None
    assert len(tracker.get_positions()) == 1

    # Remove non-existent
    assert not tracker.remove_position("KR", "999999")

    # Clear
    tracker.clear()
    assert tracker.get_positions() == []


@pytest.mark.asyncio
async def test_dispatcher_registers_stop_loss_on_buy(tmp_path, monkeypatch):
    tracker_file = tmp_path / "stop_loss_test.json"
    dispatcher = TradeDispatcher(
        dry_run=True,
        strategy_config={"name": "balance_split", "split_count": 2},
    )
    dispatcher.stop_loss_tracker = StopLossTracker(tracker_file)

    signal = SignalMessage(
        raw={
            "signal_type": "BUY",
            "market": "KR",
            "ticker": "005930",
            "price": 72000,
            "stop_loss": 69000,
            "company_name": "삼성전자",
        },
        signal_type="BUY",
        market="KR",
        ticker="005930",
        price=72000.0,
        stop_loss=69000.0,
        company_name="삼성전자",
    )

    res = await dispatcher.dispatch(signal)
    assert res.status == "dry-run"

    # Dry-run BUY must not register a phantom position.
    assert dispatcher.stop_loss_tracker.get_position("KR", "005930") is None

    # An executed BUY registers the position.
    dispatcher._update_stop_loss_tracking(
        signal, DispatchResult("executed", "Order executed", "BUY", "KR")
    )
    pos = dispatcher.stop_loss_tracker.get_position("KR", "005930")
    assert pos is not None
    assert pos["stop_loss"] == 69000.0
    assert pos["entry_price"] == 72000.0

    # Now simulate a SELL signal execution
    sell_signal = SignalMessage(
        raw={
            "signal_type": "SELL",
            "market": "KR",
            "ticker": "005930",
            "price": 75000,
            "company_name": "삼성전자",
        },
        signal_type="SELL",
        market="KR",
        ticker="005930",
        price=75000.0,
        company_name="삼성전자",
    )
    res_sell = await dispatcher.dispatch(sell_signal)
    assert res_sell.status == "dry-run"

    # Dry-run SELL must not drop protection for a real position.
    assert dispatcher.stop_loss_tracker.get_position("KR", "005930") is not None

    # An accepted SELL is not proof of a fill; watcher must confirm flat.
    dispatcher._update_stop_loss_tracking(
        sell_signal, DispatchResult("executed", "Order accepted", "SELL", "KR")
    )
    assert dispatcher.stop_loss_tracker.get_position("KR", "005930") is not None


def test_stop_loss_watcher_skips_when_market_closed(tmp_path, monkeypatch):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "005930", 70000.0, entry_price=72000.0)

    config = StopLossWatcherConfig(enabled=True, storage_path=tracker_file)
    dispatcher = MagicMock()
    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=False):
        results = watcher.check_stop_loss_once()
        assert results == []
        dispatcher.dispatch.assert_not_called()


def test_stop_loss_watcher_triggers_sell_when_price_crosses_stop_loss(tmp_path, monkeypatch):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "005930", 70000.0, entry_price=73000.0)

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(69500)  # Below 70000
    mock_trader.get_holding_quantity.return_value = 10

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = False
    dispatcher.dispatch = AsyncMock(return_value=DispatchResult("executed", "Order executed", "SELL", "KR"))

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    assert len(results) == 1
    assert results[0]["market"] == "KR"
    assert results[0]["ticker"] == "005930"
    assert results[0]["current_price"] == 69500.0
    assert results[0]["status"] == "executed"

    # Verify dispatcher.dispatch was called with a SELL signal
    dispatcher.dispatch.assert_called_once()
    call_signal = dispatcher.dispatch.call_args[0][0]
    assert call_signal.signal_type == "SELL"
    assert call_signal.ticker == "005930"
    assert call_signal.price == 69500.0
    assert call_signal.sell_reason == "stop_loss"

    # An accepted order does not prove a fill: 10 shares remain.
    assert tracker.get_position("KR", "005930") is not None


def test_stop_loss_watcher_clears_zero_holding_position(tmp_path, monkeypatch):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("US", "AAPL", 170.0, entry_price=180.0)

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(165.0)
    mock_trader.get_holding_quantity.return_value = 0  # Already sold out!

    dispatcher = MagicMock()
    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    # Should not trigger sell because holding quantity is 0
    assert results == []
    dispatcher.dispatch.assert_not_called()

    # But should be cleared from tracker
    assert tracker.get_position("US", "AAPL") is None

def test_stop_loss_tracker_corruption_fails_closed(tmp_path):
    tracker_file = tmp_path / "stop_loss_positions.json"
    tracker_file.write_text("{not-json", encoding="utf-8")
    tracker = StopLossTracker(tracker_file)

    with pytest.raises(RuntimeError, match="unreadable"):
        tracker.get_positions()


def test_stop_loss_watcher_blocks_sell_when_holding_is_unknown(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "005930", 70000.0, entry_price=73000.0)

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )
    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(69000)
    mock_trader.get_holding_quantity.side_effect = RuntimeError("KIS balance unavailable")

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = False
    dispatcher.dispatch = AsyncMock()

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    assert results == []
    dispatcher.dispatch.assert_not_called()
    assert tracker.get_position("KR", "005930") is not None


def test_stop_loss_signal_id_is_stable_for_same_tracked_position(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("US", "AAPL", 170.0, entry_price=180.0)
    pos = tracker.get_position("US", "AAPL")
    assert pos is not None

    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock(
        return_value=DispatchResult(
            "unknown",
            "Broker outcome unknown",
            "SELL",
            "US",
        )
    )
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, storage_path=tracker_file),
        tracker=tracker,
    )

    trader = MagicMock()
    trader.get_current_price.return_value = _quote(169)
    trader.get_holding_quantity.return_value = 5
    watcher._get_cached_trader = MagicMock(return_value=trader)
    watcher._trigger_sell("US", "AAPL", 169.0, pos)
    watcher._trigger_sell("US", "AAPL", 168.0, pos)

    first_signal = dispatcher.dispatch.call_args_list[0].args[0]
    dispatcher.dispatch.assert_awaited_once()
    saved = tracker.get_position("US", "AAPL")["execution"]
    assert first_signal.raw["signal_id"] == f"stop_loss_US_AAPL_{saved['position_id']}"
    assert saved["fired"] is True


def test_stop_loss_watcher_skips_balance_inquiry_until_stop_hit_or_interval(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "005930", 70000.0, entry_price=73000.0)

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        holding_check_interval_seconds=60.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(72000)  # Above stop
    mock_trader.get_holding_quantity.return_value = 10

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = False
    dispatcher.dispatch = AsyncMock()

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        watcher.check_stop_loss_once()  # first cycle reconciles holdings
        watcher.check_stop_loss_once()
        watcher.check_stop_loss_once()

    # Trader is constructed once and reused; balance is queried only on the first cycle
    assert watcher._get_trader.call_count == 1
    assert mock_trader.get_current_price.call_count == 3
    assert mock_trader.get_holding_quantity.call_count == 1
    dispatcher.dispatch.assert_not_called()

    # Once the stop is hit, holdings are verified before selling
    mock_trader.get_current_price.return_value = _quote(69000)
    dispatcher.dispatch = AsyncMock(
        return_value=DispatchResult("executed", "Order executed", "SELL", "KR")
    )
    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    assert len(results) == 1
    assert mock_trader.get_holding_quantity.call_count == 3


def test_multi_account_stop_loss_retains_tracking_when_non_holding_account_fails(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "252990", 15000.0, entry_price=15780.0, company_name="샘씨엔에스")

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(14090.0)
    mock_trader.get_holding_quantity.return_value = 695

    # Multi-account dispatch outcome: Account A executed, Account B failed because stock was not in portfolio
    accounts_result = [
        AccountDispatchResult(
            account="고태경",
            account_id="id-a",
            status="executed",
            message="Sell completed: 695 shares",
        ),
        AccountDispatchResult(
            account="고정호",
            account_id="id-b",
            status="failed",
            message="Stock 252990 not found in portfolio",
        ),
    ]
    dispatch_res = DispatchResult(
        status="partial_success",
        message="Multi-account result: executed=1, failed=1",
        signal_type="SELL",
        market="KR",
        accounts=accounts_result,
    )

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = True
    dispatcher.dispatch = AsyncMock(return_value=dispatch_res)

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    assert len(results) == 1
    assert results[0]["status"] == "partial_success"
    # The order was accepted, but aggregate holdings still show 695 shares.
    assert tracker.get_position("KR", "252990") is not None


def test_multi_account_stop_loss_retains_tracking_when_duplicate_suppressed_behind_executed(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "252990", 15000.0, entry_price=15780.0, company_name="샘씨엔에스")

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(14090.0)
    mock_trader.get_holding_quantity.return_value = 695

    # On a subsequent check: Account A suppressed duplicate (previously executed), Account B not in portfolio
    accounts_result = [
        AccountDispatchResult(
            account="고태경",
            account_id="id-a",
            status="skipped",
            message="Duplicate execution suppressed",
            previous_status="executed",
        ),
        AccountDispatchResult(
            account="고정호",
            account_id="id-b",
            status="failed",
            message="Stock 252990 not found in portfolio",
        ),
    ]
    dispatch_res = DispatchResult(
        status="partial_success",
        message="Multi-account result: failed=1, skipped=1",
        signal_type="SELL",
        market="KR",
        accounts=accounts_result,
    )

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = True
    dispatcher.dispatch = AsyncMock(return_value=dispatch_res)

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        results = watcher.check_stop_loss_once()

    assert len(results) == 1
    # A deduplicated accepted order is not proof of liquidation.
    assert tracker.get_position("KR", "252990") is not None


@pytest.mark.asyncio
async def test_dispatcher_stop_loss_sell_signal_uses_market_order_in_legacy_trade(tmp_path, monkeypatch):
    captured_limit_prices: list[int | None] = []

    class FakeTrader:
        async def async_sell_stock(self, stock_code, limit_price=None):
            captured_limit_prices.append(limit_price)
            return {"success": True, "order_no": "999", "message": "sold"}

    class FakeContext:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return FakeTrader()
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    monkeypatch.setattr("trading.dispatch.AsyncTradingContext", FakeContext)

    dispatcher = TradeDispatcher(
        trading_mode="real",
        dry_run=False,
        execution_dedupe=False,
        queue_path=tmp_path / "queue.json",
        execution_ledger_path=tmp_path / "ledger.json",
    )

    # A stop loss signal that carries current_price in price field
    stop_loss_signal = SignalMessage(
        raw={
            "signal_type": "SELL",
            "market": "KR",
            "ticker": "252990",
            "price": 14090.0,
            "stop_loss": 15000.0,
            "sell_reason": "stop_loss",
        },
        signal_type="SELL",
        market="KR",
        ticker="252990",
        price=14090.0,
        stop_loss=15000.0,
        sell_reason="stop_loss",
    )

    result = await dispatcher._execute_legacy_trade(stop_loss_signal)
    assert result.status == "executed"
    # MUST be None so that it triggers a MARKET order (ORD_DVSN: "01"), not a limit order
    assert captured_limit_prices == [None]


def test_dispatcher_update_stop_loss_tracking_retains_with_non_holding_accounts(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "252990", 15000.0, entry_price=15780.0)

    dispatcher = TradeDispatcher(dry_run=False)
    dispatcher.stop_loss_tracker = tracker

    sell_signal = SignalMessage(
        raw={"signal_type": "SELL", "market": "KR", "ticker": "252990"},
        signal_type="SELL",
        market="KR",
        ticker="252990",
    )

    # Multi-account dispatch result where one account executed and one had no holdings
    dispatch_result = DispatchResult(
        status="partial_success",
        message="Multi-account result: executed=1, failed=1",
        signal_type="SELL",
        market="KR",
        accounts=[
            AccountDispatchResult(
                account="고태경",
                account_id="id-a",
                status="executed",
                message="Sell completed: 695 shares",
            ),
            AccountDispatchResult(
                account="고정호",
                account_id="id-b",
                status="failed",
                message="Stock 252990 not found in portfolio",
            ),
        ],
    )

    dispatcher._update_stop_loss_tracking(sell_signal, dispatch_result)
    assert tracker.get_position("KR", "252990") is not None


def test_stop_loss_watcher_failed_order_prevents_retrigger_storm(tmp_path):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "252990", 15000.0, entry_price=15780.0)

    config = StopLossWatcherConfig(
        enabled=True,
        request_interval_seconds=0.0,
        storage_path=tracker_file,
    )

    mock_trader = MagicMock()
    mock_trader.get_current_price.return_value = _quote(14090.0)
    mock_trader.get_holding_quantity.return_value = 100

    # The watcher cannot prove that this failure preceded submission.
    dispatch_res = DispatchResult("failed", "Broker busy", "SELL", "KR")

    dispatcher = MagicMock()
    dispatcher.trading_mode = "real"
    dispatcher.multi_account_enabled = False
    dispatcher.dispatch = AsyncMock(return_value=dispatch_res)

    watcher = StopLossWatcher(dispatcher, config, tracker=tracker)
    watcher._get_trader = MagicMock(return_value=mock_trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        # 1st cycle triggers sell
        res1 = watcher.check_stop_loss_once()
        assert len(res1) == 1
        assert dispatcher.dispatch.call_count == 1

        # The unknown result blocks subsequent cycles independently of elapsed time.
        res2 = watcher.check_stop_loss_once()
        assert len(res2) == 0
        assert dispatcher.dispatch.call_count == 1


@pytest.mark.parametrize("state", ["pending", "unknown", "unverified"])
@pytest.mark.parametrize("armed_count", [0, 2])
def test_unresolved_execution_does_not_block_other_positions(
    tmp_path, monkeypatch, caplog, state, armed_count
):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    tracker.record_position("KR", "111111", 90, entry_price=100)
    for ticker in ("222222", "333333")[:armed_count]:
        tracker.record_position("KR", ticker, 90, entry_price=100)

    unresolved = tracker.claim_sell(
        "KR", "111111", tracker.get_position("KR", "111111"),
        threading.Event(),
    )
    if state == "unknown":
        tracker.record_sell_result("KR", "111111", unresolved, [], accepted=False)
    elif state == "unverified":
        data = json.loads(path.read_text(encoding="utf-8"))
        data["KR:111111"]["execution"]["status"] = "corrupt"
        path.write_text(json.dumps(data), encoding="utf-8")
    before = tracker.get_position("KR", "111111")

    trader = MagicMock()
    trader.get_current_price.return_value = _quote(80)
    trader.get_holding_quantity.return_value = 10
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock(return_value=DispatchResult(
        "executed", "accepted", "SELL", "KR", order_no="order-1"
    ))
    watcher = StopLossWatcher(
        dispatcher, StopLossWatcherConfig(enabled=True, request_interval_seconds=0, storage_path=path),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda market: True)

    results = watcher.check_stop_loss_once()

    assert [result["ticker"] for result in results] == ["222222", "333333"][:armed_count]
    assert [call.args[0] for call in trader.get_current_price.call_args_list] == ["222222", "333333"][:armed_count]
    assert dispatcher.dispatch.call_count == armed_count
    assert tracker.get_position("KR", "111111") == before
    assert f"KR 111111 has unresolved execution state ({state})" in caplog.text
    assert not watcher._stop_event.is_set()


def test_all_unresolved_executions_are_reported(tmp_path, caplog):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    for ticker in ("111111", "222222"):
        tracker.record_position("KR", ticker, 90, entry_price=100)
        tracker.claim_sell("KR", ticker, tracker.get_position("KR", ticker), threading.Event())
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(dispatcher, StopLossWatcherConfig(enabled=True, storage_path=path), tracker=tracker)
    watcher._get_trader = MagicMock()

    assert watcher.check_stop_loss_once() == []
    for ticker in ("111111", "222222"):
        assert f"KR {ticker} has unresolved execution state (pending)" in caplog.text
        assert tracker.get_position("KR", ticker)["execution"]["status"] == "pending"
    watcher._get_trader.assert_not_called()
    dispatcher.dispatch.assert_not_called()



@pytest.mark.parametrize("remaining", [0, 2, None, float("nan"), -1])
def test_stop_loss_watcher_requires_terminal_order_even_with_flat_balance(
    tmp_path, remaining
):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("KR", "005930", 70000.0, entry_price=73000.0)
    pos = tracker.get_position("KR", "005930")

    dispatcher = MagicMock()
    dispatcher.trading_mode = "demo"
    dispatcher.strategy_config = None
    dispatcher.dispatch = AsyncMock(
        return_value=DispatchResult("executed", "order accepted", "SELL", "KR")
    )
    trader = MagicMock()
    trader.get_current_price.return_value = _quote(69000)
    trader.get_holding_quantity.side_effect = [10, remaining]
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, storage_path=tracker_file),
        tracker=tracker,
    )
    watcher._get_cached_trader = MagicMock(return_value=trader)

    result = watcher._trigger_sell("KR", "005930", 69000.0, pos)
    assert result["status"] == "executed"
    assert [call.args[0] for call in trader.get_holding_quantity.call_args_list] == ["005930"] * 2
    assert tracker.get_position("KR", "005930")["execution"]["fired"] is True


@pytest.mark.parametrize("quantity", [None, float("nan"), float("inf"), -1])
def test_stop_loss_watcher_invalid_pre_order_holdings_block_sell(
    tmp_path, quantity
):
    tracker_file = tmp_path / "stop_loss_test.json"
    tracker = StopLossTracker(tracker_file)
    tracker.record_position("US", "AAPL", 170.0, entry_price=180.0)

    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    trader = MagicMock()
    trader.get_current_price.return_value = _quote(165.0)
    trader.get_holding_quantity.return_value = quantity
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(
            enabled=True, request_interval_seconds=0.0, storage_path=tracker_file
        ),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        assert watcher.check_stop_loss_once() == []
    dispatcher.dispatch.assert_not_called()
    assert tracker.get_position("US", "AAPL") is not None


@pytest.mark.parametrize("invalid_price", [None, "", "NaN", "inf", "not-a-number"])
def test_invalid_quote_does_not_abort_other_stop_loss_positions(
    tmp_path, monkeypatch, invalid_price
):
    tracker = StopLossTracker(tmp_path / "tracker.json")
    tracker.record_position("KR", "111111", 90, entry_price=100)
    tracker.record_position("KR", "222222", 90, entry_price=100)

    trader = MagicMock()
    trader.get_current_price.side_effect = lambda ticker: _quote(invalid_price if ticker == "111111" else 80)
    trader.get_holding_quantity.return_value = 0
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(
            enabled=True,
            request_interval_seconds=0,
            storage_path=tmp_path / "tracker.json",
        ),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "KR")

    assert watcher.check_stop_loss_once() == []
    assert tracker.get_position("KR", "111111") is not None
    assert tracker.get_position("KR", "222222") is None
    dispatcher.dispatch.assert_not_called()


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("stop_loss", float("nan")),
        ("stop_loss", float("inf")),
        ("stop_loss", 10 ** 400),
        ("entry_price", float("nan")),
        ("entry_price", -1),
        ("target_price", float("-inf")),
        ("target_price", 10 ** 400),
    ],
)
def test_stop_loss_tracker_rejects_invalid_prices_without_losing_existing_protection(
    tmp_path, field, invalid
):
    tracker = StopLossTracker(tmp_path / "tracker.json")
    tracker.record_position("KR", "005930", 70000, entry_price=73000, target_price=80000)
    before = tracker.get_position("KR", "005930")
    kwargs = {"stop_loss": 69000, "entry_price": 73000, "target_price": 80000}
    kwargs[field] = invalid
    with pytest.raises(ValueError, match="price"):
        tracker.record_position("KR", "005930", **kwargs)
    assert tracker.get_position("KR", "005930") == before


def test_stop_loss_watcher_oversized_persisted_price_does_not_abort_other_positions(
    tmp_path, monkeypatch
):
    tracker_path = tmp_path / "tracker.json"
    tracker = StopLossTracker(tracker_path)
    tracker.record_position("KR", "222222", 90, entry_price=100)
    valid = tracker.get_position("KR", "222222")
    # Simulate a corrupted legacy record that overflows float conversion.
    malformed = {"market": "KR", "ticker": "111111", "stop_loss": 10 ** 400}
    tracker_path.write_text(
        json.dumps({"KR:111111": malformed, "KR:222222": valid}),
        encoding="utf-8",
    )
    trader = MagicMock()
    trader.get_current_price.return_value = _quote(80)
    trader.get_holding_quantity.return_value = 0
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(
            enabled=True, request_interval_seconds=0, storage_path=tracker_path
        ),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "KR")

    assert watcher.check_stop_loss_once() == []
    assert tracker.get_position("KR", "111111") is not None
    assert tracker.get_position("KR", "222222") is None
    dispatcher.dispatch.assert_not_called()


@pytest.mark.parametrize(
    "corrupt_record",
    [
        None,
        [],
        {"market": None, "ticker": "111111", "stop_loss": 90},
        {"market": 123, "ticker": "111111", "stop_loss": 90},
    ],
)
def test_malformed_persisted_market_record_does_not_block_other_stop_losses(
    tmp_path, monkeypatch, corrupt_record
):
    tracker_path = tmp_path / "tracker.json"
    tracker = StopLossTracker(tracker_path)
    tracker.record_position("KR", "222222", 90, entry_price=100)
    valid = tracker.get_position("KR", "222222")
    tracker_path.write_text(
        json.dumps({"KR:111111": corrupt_record, "KR:222222": valid}),
        encoding="utf-8",
    )
    trader = MagicMock()
    trader.get_current_price.return_value = _quote(80)
    trader.get_holding_quantity.return_value = 0
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(
            enabled=True, request_interval_seconds=0, storage_path=tracker_path
        ),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "KR")

    assert watcher.check_stop_loss_once() == []
    assert tracker.get_position("KR", "222222") is None
    assert json.loads(tracker_path.read_text(encoding="utf-8"))["KR:111111"] == corrupt_record
    dispatcher.dispatch.assert_not_called()


@pytest.mark.parametrize("invalid_market", [None, 123, []])
def test_malformed_legacy_list_market_does_not_hide_valid_positions(
    tmp_path, invalid_market
):
    tracker_path = tmp_path / "tracker.json"
    tracker = StopLossTracker(tracker_path)
    tracker.record_position("KR", "222222", 90, entry_price=100)
    valid = tracker.get_position("KR", "222222")
    tracker_path.write_text(
        json.dumps([
            {"market": invalid_market, "ticker": "111111", "stop_loss": 90},
            valid,
        ]),
        encoding="utf-8",
    )
    assert tracker.get_positions("KR") == [valid]
    assert tracker.get_positions() == [valid]


@pytest.mark.parametrize(
    "corrupt_record",
    [
        {"market": "KR", "ticker": 123, "stop_loss": 90},
        {"market": "KR", "ticker": "999999", "stop_loss": 90},
        {"market": "KR", "ticker": "", "stop_loss": 90},
    ],
)
def test_corrupt_stop_loss_ticker_cannot_redirect_order_or_block_valid_position(
    tmp_path, monkeypatch, corrupt_record
):
    tracker_path = tmp_path / "tracker.json"
    tracker = StopLossTracker(tracker_path)
    tracker.record_position("KR", "222222", 90, entry_price=100)
    valid = tracker.get_position("KR", "222222")
    tracker_path.write_text(
        json.dumps({"KR:111111": corrupt_record, "KR:222222": valid}),
        encoding="utf-8",
    )
    trader = MagicMock()
    trader.get_current_price.return_value = _quote(80)
    trader.get_holding_quantity.return_value = 0
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(
            enabled=True, request_interval_seconds=0, storage_path=tracker_path
        ),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "KR")

    assert tracker.get_positions("KR") == [valid]
    assert watcher.check_stop_loss_once() == []
    trader.get_current_price.assert_called_once_with("222222")
    assert tracker.get_position("KR", "222222") is None
    assert tracker.get_position("KR", "111111") == corrupt_record
    dispatcher.dispatch.assert_not_called()


def test_rearming_stop_loss_preserves_corrupt_same_key_record(tmp_path):
    tracker_path = tmp_path / "tracker.json"
    tracker = StopLossTracker(tracker_path)
    tracker_path.write_text(json.dumps({"KR:111111": None}), encoding="utf-8")

    tracker.record_position("KR", "111111", 90, entry_price=100)

    assert json.loads(tracker_path.read_text(encoding="utf-8")) == {"KR:111111": None}


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("poll_seconds", 5.0),
        ("request_interval_seconds", 0.2),
        ("holding_check_interval_seconds", 60.0),
    ],
)
def test_stop_loss_watcher_config_oversized_interval_is_safe(field, expected):
    # float(10**400) raises OverflowError; a corrupt config must not crash
    # watcher construction or leave its background safety thread unstarted.
    config = StopLossWatcherConfig.from_mapping({field: 10 ** 400})
    assert getattr(config, field) == expected


@pytest.mark.parametrize(
    ("market", "ticker"),
    [("", "005930"), ("  ", "005930"), ("KR", ""), ("KR", "   "),
     ("KR\n", "005930"), ("US", "AAPL\n")],
)
def test_stop_loss_tracker_rejects_malformed_instrument_without_writing(
    tmp_path, market, ticker
):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    with pytest.raises(ValueError, match="Stop-loss position"):
        tracker.record_position(market, ticker, 90, entry_price=100)
    assert not path.exists()


def test_stop_loss_tracker_normalizes_instrument_before_persisting(tmp_path):
    tracker = StopLossTracker(tmp_path / "positions.json")
    tracker.record_position(" us ", " AAPL ", 90, entry_price=100)
    assert tracker.get_position("US", "AAPL")["ticker"] == "AAPL"
    assert [p["ticker"] for p in tracker.get_positions("US")] == ["AAPL"]


@pytest.mark.parametrize("market", ["BTC", "XX", "us-east", "KRW"])
def test_stop_loss_tracker_rejects_unmonitored_market(tmp_path, market):
    tracker = StopLossTracker(tmp_path / "positions.json")
    with pytest.raises(ValueError, match="market"):
        tracker.record_position(market, "AAPL", 90)
    assert not (tmp_path / "positions.json").exists()


def test_stop_loss_tracker_does_not_dispatch_legacy_untrimmed_ticker(tmp_path):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    valid = {"market": "US", "ticker": "MSFT", "stop_loss": 80}
    malformed = {"market": "US", "ticker": "AAPL\n", "stop_loss": 90}
    path.write_text(json.dumps({"US:AAPL": malformed, "US:MSFT": valid}), encoding="utf-8")
    assert tracker.get_positions("US") == [valid]
    # Preserve the suspect record for manual reconciliation rather than
    # silently normalizing an untrusted persisted broker-facing identifier.
    assert tracker.get_position("US", "AAPL") == malformed


def test_stop_loss_tracker_retains_legacy_lowercase_market_record(tmp_path):
    path = tmp_path / "positions.json"
    tracker = StopLossTracker(path)
    legacy = {"market": "us", "ticker": "AAPL", "stop_loss": 90}
    path.write_text(json.dumps({"US:AAPL": legacy}), encoding="utf-8")
    assert tracker.get_positions("US") == [legacy]


def test_stop_loss_watcher_does_not_sell_against_replaced_stop_level(tmp_path):
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)

    trader = MagicMock()
    trader.get_current_price.return_value = _quote(85)

    def concurrent_stop_edit(_ticker):
        # The original stop is hit, but the operator changes the threshold
        # while the broker holding inquiry is in flight. A stale snapshot
        # must not submit an automatic SELL.
        tracker.record_position("US", "AAPL", 70, entry_price=100)
        return 10

    trader.get_holding_quantity.side_effect = concurrent_stop_edit
    dispatcher = MagicMock()
    dispatcher.trading_mode = "demo"
    dispatcher.multi_account_enabled = False
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, request_interval_seconds=0, storage_path=path),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)

    with patch("trading.stop_loss_watcher.is_market_open", return_value=True):
        assert watcher.check_stop_loss_once() == []
    dispatcher.dispatch.assert_not_called()
    assert tracker.get_position("US", "AAPL")["stop_loss"] == 70.0

def test_legacy_zero_holding_rearm_cannot_erase_new_stop(tmp_path, monkeypatch):
    """Legacy records lack updated_at: an in-flight balance check must not erase a new BUY."""
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)
    legacy = tracker.get_position("US", "AAPL")
    legacy.pop("updated_at")
    path.write_text(json.dumps({"US:AAPL": legacy}), encoding="utf-8")

    trader = MagicMock()
    trader.get_current_price.return_value = _quote(100)

    def rearm_during_holding_check(_ticker):
        tracker.record_position("US", "AAPL", 70, entry_price=100)
        return 0

    trader.get_holding_quantity.side_effect = rearm_during_holding_check
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, request_interval_seconds=0, storage_path=path),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "US")

    assert watcher.check_stop_loss_once() == []
    assert tracker.get_position("US", "AAPL")["stop_loss"] == 70
    dispatcher.dispatch.assert_not_called()


def test_legacy_post_sell_rearm_cannot_erase_new_stop(tmp_path):
    """A registration while an order might be open cannot reset or delete its claim."""
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)
    legacy = tracker.get_position("US", "AAPL")
    legacy.pop("updated_at")
    path.write_text(json.dumps({"US:AAPL": legacy}), encoding="utf-8")

    dispatcher = MagicMock()
    dispatcher.trading_mode = "demo"
    dispatcher.dispatch = AsyncMock(
        return_value=DispatchResult("executed", "order accepted", "SELL", "US")
    )
    trader = MagicMock()

    def rearm_after_order(_ticker):
        tracker.record_position("US", "AAPL", 70, entry_price=100)
        return 0

    trader.get_current_price.return_value = _quote(85)

    def holdings(ticker):
        if not dispatcher.dispatch.called:
            return 10
        return rearm_after_order(ticker)

    trader.get_holding_quantity.side_effect = holdings
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, storage_path=path),
        tracker=tracker,
    )
    watcher._get_cached_trader = MagicMock(return_value=trader)

    result = watcher._trigger_sell("US", "AAPL", 85, legacy)
    assert result["status"] == "executed"
    assert [call.args[0] for call in trader.get_holding_quantity.call_args_list] == ["AAPL"] * 2
    saved = tracker.get_position("US", "AAPL")
    assert saved["stop_loss"] == 90
    assert saved["execution"]["fired"] is True


def test_remove_legacy_record_cas_accepts_unchanged_snapshot(tmp_path):
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    legacy = {"market": "US", "ticker": "AAPL", "stop_loss": 90}
    path.write_text(json.dumps({"US:AAPL": legacy}), encoding="utf-8")

    assert tracker.remove_position("US", "AAPL", expected_record=legacy)
    assert tracker.get_position("US", "AAPL") is None


def test_remove_record_cas_detects_edit_even_with_same_timestamp(tmp_path):
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)
    original = tracker.get_position("US", "AAPL")
    edited = dict(original, stop_loss=70)
    path.write_text(json.dumps({"US:AAPL": edited}), encoding="utf-8")

    assert not tracker.remove_position("US", "AAPL", expected_record=original)
    assert tracker.get_position("US", "AAPL") == edited


def test_remove_malformed_record_does_not_crash_or_erase_evidence(tmp_path):
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    path.write_text('{"US:AAPL":[]}', encoding="utf-8")

    assert not tracker.remove_position("US", "AAPL", expected_updated_at="legacy")
    assert path.read_text(encoding="utf-8") == '{"US:AAPL":[]}'

def test_legacy_inflight_record_edit_blocks_stale_stop_loss_sell(tmp_path, monkeypatch):
    """A legacy record with no updated_at must be compared by full snapshot."""
    path = tmp_path / "stop_loss.json"
    tracker = StopLossTracker(path)
    tracker.record_position("US", "AAPL", 90, entry_price=100)
    legacy = tracker.get_position("US", "AAPL")
    legacy.pop("updated_at")
    path.write_text(json.dumps({"US:AAPL": legacy}), encoding="utf-8")

    trader = MagicMock()
    trader.get_current_price.return_value = _quote(85)

    def edit_during_balance_check(_ticker):
        # Stop threshold and updated_at stay identical; other persisted
        # order context changes while broker inquiry is in flight.
        edited = dict(legacy, entry_price=101)
        path.write_text(json.dumps({"US:AAPL": edited}), encoding="utf-8")
        return 10

    trader.get_holding_quantity.side_effect = edit_during_balance_check
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock()
    watcher = StopLossWatcher(
        dispatcher,
        StopLossWatcherConfig(enabled=True, request_interval_seconds=0, storage_path=path),
        tracker=tracker,
    )
    watcher._get_trader = MagicMock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "US")

    assert watcher.check_stop_loss_once() == []
    dispatcher.dispatch.assert_not_called()
    assert tracker.get_position("US", "AAPL")["entry_price"] == 101
