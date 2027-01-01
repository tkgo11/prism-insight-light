"""Watcher-only regressions; the broker and dispatcher never place live orders."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from trading.stop_loss_watcher import StopLossTracker, StopLossWatcher, StopLossWatcherConfig


@pytest.fixture
def build_watcher(tmp_path, monkeypatch):
    path = tmp_path / "positions.json"
    StopLossTracker(path).record_position("KR", "005930", 90, entry_price=100)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda m: m == "KR")

    def build(dispatch=None):
        dispatcher = SimpleNamespace(
            dispatch=dispatch if dispatch is not None else AsyncMock(
                return_value=SimpleNamespace(
                    status="executed", message="accepted", accounts=[], order_no="KIS-42"
                )
            ),
        )
        trader = Mock()
        trader.get_current_price.return_value = {"current_price": 80, "quoted_at": datetime.now(timezone.utc)}
        trader.get_holding_quantity.return_value = 10
        watcher = StopLossWatcher(
            dispatcher, StopLossWatcherConfig(enabled=True, request_interval_seconds=0),
            tracker=StopLossTracker(path),
        )
        watcher._get_trader = Mock(return_value=trader)
        return watcher, dispatcher.dispatch, trader

    return build


def test_manual_and_poll_share_one_claim(build_watcher):
    manual, dispatch, _ = build_watcher()
    poll, _, _ = build_watcher(dispatch)
    position = manual.tracker.get_position("KR", "005930")
    entered, release = Event(), Event()

    async def submit(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(status="executed", message="accepted", accounts=[], order_no="KIS-42")

    dispatch.side_effect = submit
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(manual._trigger_sell, "KR", "005930", 80, position)
        try:
            assert entered.wait(5)
            assert executor.submit(poll.check_stop_loss_once).result(timeout=2) == []
        finally:
            release.set()
        assert pending.result(timeout=2)["status"] == "executed"
    assert dispatch.await_count == 1


def test_reregistration_preserves_fired_stop_across_restart(build_watcher):
    first, dispatch, _ = build_watcher()
    assert first.check_stop_loss_once()[0]["status"] == "executed"
    second, _, _ = build_watcher(dispatch)
    second.tracker.record_position("KR", "005930", 85, entry_price=101)
    assert second.tracker.get_position("KR", "005930")["stop_loss"] == 90
    assert second.check_stop_loss_once() == []
    assert dispatch.await_count == 1


def test_crash_after_send_preserves_claim_and_blocks_retrigger(build_watcher, caplog):
    watcher, dispatch, _ = build_watcher()

    class SimulatedPowerLoss(BaseException):
        pass

    async def send_then_crash(signal, **kwargs):
        raise SimulatedPowerLoss

    dispatch.side_effect = send_then_crash
    with pytest.raises(SimulatedPowerLoss):
        watcher.check_stop_loss_once()
    replacement, new_dispatch, _ = build_watcher()
    assert replacement._stop_event.wait(0) is False
    replacement.check_stop_loss_once()
    new_dispatch.assert_not_called()
    assert not replacement._stop_event.is_set()
    assert "reconciliation" in caplog.text.lower()
    record = replacement.tracker.get_position("KR", "005930")
    execution = record["execution"]
    assert execution["fired"] is True
    assert execution["broker_order_ids"] == []
    assert execution["triggered_at"]
    assert execution["position_id"] in dispatch.call_args.args[0].raw["signal_id"]


def test_stale_quote_is_rejected_and_reported(build_watcher, caplog):
    watcher, dispatch, trader = build_watcher()
    trader.get_current_price.return_value = {
        "current_price": 80,
        "quoted_at": datetime.now(timezone.utc) - timedelta(minutes=15),
    }
    assert watcher.check_stop_loss_once() == []
    dispatch.assert_not_called()
    assert "stale" in caplog.text.lower()


def test_unknown_broker_outcome_stops_watcher(build_watcher, caplog):
    watcher, dispatch, _ = build_watcher()
    dispatch.side_effect = TimeoutError("ack lost")
    assert watcher.check_stop_loss_once()[0]["status"] == "failed"
    assert watcher._stop_event.is_set()
    assert "reconciliation" in caplog.text.lower()


def test_shutdown_during_holdings_read_blocks_new_submission(build_watcher):
    watcher, dispatch, trader = build_watcher()
    entered, release = Event(), Event()

    def holding_quantity(ticker):
        entered.set()
        assert release.wait(5)
        return 10

    trader.get_holding_quantity.side_effect = holding_quantity
    with ThreadPoolExecutor(max_workers=2) as executor:
        cycle = executor.submit(watcher.check_stop_loss_once)
        try:
            assert entered.wait(5)
            executor.submit(watcher.request_stop).result(timeout=2)
        finally:
            release.set()
        assert cycle.result(timeout=2) == []
    dispatch.assert_not_called()


def test_unpersisted_claim_never_reaches_dispatcher(build_watcher, monkeypatch, caplog):
    watcher, dispatch, _ = build_watcher()

    def disk_error(records):
        raise OSError("disk unavailable")

    monkeypatch.setattr(watcher.tracker, "_save", disk_error)
    assert watcher.check_stop_loss_once() == []
    dispatch.assert_not_called()
    assert watcher._stop_event.is_set()
    assert "durable claim failed" in caplog.text


def test_result_write_failure_keeps_presend_claim(build_watcher, monkeypatch):
    watcher, dispatch, _ = build_watcher()
    monkeypatch.setattr(
        watcher.tracker, "record_sell_result", Mock(side_effect=OSError("disk unavailable")),
    )
    assert watcher.check_stop_loss_once()[0]["status"] == "failed"
    dispatch.assert_awaited_once()
    restarted, next_dispatch, _ = build_watcher()
    assert restarted.check_stop_loss_once() == []
    assert not restarted._stop_event.is_set()
    next_dispatch.assert_not_called()


def test_accepted_order_and_flat_snapshot_survive_restart(build_watcher):
    first, dispatch, trader = build_watcher()
    trader.get_holding_quantity.side_effect = [10, 0]
    assert first.check_stop_loss_once()[0]["status"] == "executed"
    restarted, _, _ = build_watcher(dispatch)
    record = restarted.tracker.get_position("KR", "005930")
    assert record["execution"]["broker_order_ids"] == ["KIS-42"]
    assert record["execution"]["status"] == "accepted"
    assert restarted.check_stop_loss_once() == []
    assert not restarted.tracker.remove_position("KR", "005930")
    dispatch.assert_awaited_once()


@pytest.mark.parametrize("failure", ["missing_price", "unknown_holdings"])
def test_persistent_read_failure_reports_and_stops(build_watcher, caplog, failure):
    watcher, dispatch, trader = build_watcher()
    if failure == "missing_price":
        trader.get_current_price.return_value = None
    else:
        trader.get_holding_quantity.return_value = None
    for _ in range(3):
        assert watcher.check_stop_loss_once() == []
    dispatch.assert_not_called()
    assert watcher._stop_event.is_set()
    assert "three consecutive reads" in caplog.text


def test_missing_ledger_cannot_be_silently_recreated(build_watcher, caplog):
    watcher, dispatch, _ = build_watcher()
    watcher.tracker.path.unlink()
    with pytest.raises(RuntimeError, match="ledger is missing"):
        watcher.tracker.record_position("KR", "005930", 85)
    assert watcher.check_stop_loss_once() == []
    assert watcher._stop_event.is_set()
    assert "ledger is missing" in caplog.text
    dispatch.assert_not_called()


def test_partial_execution_is_skipped_before_market_hours_or_dispatch(build_watcher, monkeypatch, caplog):
    watcher, dispatch, trader = build_watcher()
    path = watcher.tracker.path
    data = json.loads(path.read_text())
    data["KR:005930"]["execution"].pop("status")
    path.write_text(json.dumps(data))
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda market: False)
    assert watcher.check_stop_loss_once() == []
    assert not watcher._stop_event.is_set()
    assert "unresolved execution state" in caplog.text
    trader.get_current_price.assert_not_called()
    dispatch.assert_not_called()


@pytest.mark.parametrize(
    "market, ticker, trans_id, date_key, time_key, price_key, volume_key",
    [
        ("KR", "005930", "FHKST03010200", "stck_bsop_date", "stck_cntg_hour", "stck_prpr", "cntg_vol"),
        ("US", "AAPL", "HHDFS76950200", "kymd", "khms", "last", "evol"),
    ],
)
def test_quote_adapter_uses_dated_broker_trades(
    market, ticker, trans_id, date_key, time_key, price_key, volume_key,
):
    from trading.stop_loss_quote import StopLossQuoteSource, fresh_quote

    traded_at = datetime.now(ZoneInfo("Asia/Seoul")) - timedelta(seconds=1)
    broker = Mock()
    body = broker._request.return_value.getBody.return_value
    body.output2 = [{
        date_key: traded_at.strftime("%Y%m%d"),
        time_key: traded_at.strftime("%H%M%S"),
        price_key: "80",
        volume_key: "10",
    }]
    source = StopLossQuoteSource(market, broker, Mock())
    assert fresh_quote(source.get_current_price(ticker)) == 80
    assert broker._request.call_args.args[1] == trans_id
    body.output2[0][volume_key] = "0"
    assert source.get_current_price(ticker) is None


def test_shutdown_does_not_wait_for_inflight_dispatch_lock(build_watcher):
    watcher, dispatch, _ = build_watcher()
    entered, release = Event(), Event()

    async def submit(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(status="executed", message="accepted", accounts=[], order_no="KIS-42")

    dispatch.side_effect = submit
    with ThreadPoolExecutor(max_workers=2) as executor:
        cycle = executor.submit(watcher.check_stop_loss_once)
        try:
            assert entered.wait(5)
            assert executor.submit(watcher.check_stop_loss_once).result(timeout=2) == []
            executor.submit(watcher.request_stop).result(timeout=2)
        finally:
            release.set()
        assert cycle.result(timeout=2)[0]["status"] == "executed"
    assert watcher.tracker.get_position("KR", "005930")["execution"]["broker_order_ids"] == ["KIS-42"]
    dispatch.assert_awaited_once()


def test_fresh_ledger_poll_then_new_position_is_monitored(tmp_path, monkeypatch):
    tracker = StopLossTracker(tmp_path / "fresh.json")
    dispatch = AsyncMock(return_value=SimpleNamespace(status="executed", message="ok", accounts=[], order_no="KIS-42"))
    watcher = StopLossWatcher(SimpleNamespace(dispatch=dispatch), StopLossWatcherConfig(enabled=True, request_interval_seconds=0), tracker=tracker)
    trader = Mock()
    trader.get_current_price.return_value = {"current_price": 80, "quoted_at": datetime.now(timezone.utc)}
    trader.get_holding_quantity.return_value = 10
    watcher._get_trader = Mock(return_value=trader)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda market: market == "KR")
    assert watcher.check_stop_loss_once() == []
    assert not watcher._stop_event.is_set()
    assert tracker.path.exists() and tracker.initialized_path.exists()
    tracker.record_position("KR", "005930", 90)
    assert watcher.check_stop_loss_once()[0]["status"] == "executed"
    dispatch.assert_awaited_once()


def test_corrupt_initialized_ledger_stops_watcher(build_watcher):
    watcher, dispatch, _ = build_watcher()
    watcher.tracker.path.write_text("{broken")
    assert watcher.check_stop_loss_once() == []
    assert watcher._stop_event.is_set()
    dispatch.assert_not_called()


@pytest.mark.parametrize("multi", [False, True])
def test_strategy_receipts_reach_watcher_and_other_positions(tmp_path, monkeypatch, multi):
    from trading.dispatch import TradeDispatcher

    monkeypatch.setattr(TradeDispatcher, "_load_runtime_config", staticmethod(lambda: {"multi_account_trading": {"enabled": multi}}))
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    monkeypatch.setattr("trading.stop_loss_watcher.is_market_open", lambda market: market == "US")
    accounts = [{"name": name, "account_key": name, "product": "01", "market": "us", "svr": "vps"} for name in ("one", "two")]
    monkeypatch.setattr("trading.dispatch.ka.get_configured_accounts", lambda **kwargs: accounts)

    class Broker:
        def __init__(self, **kwargs):
            self.account = kwargs.get("account_key", "single")

        async def async_sell_stock(self, **kwargs):
            return {"success": True, "order_no": "order-" + self.account}

    monkeypatch.setattr("trading.strategies.common.USStockTrading", Broker)
    dispatcher = TradeDispatcher(trading_mode="demo", strategy_config={"name": "stop_loss_sell"}, queue_path=tmp_path / "queue.json", execution_ledger_path=tmp_path / "execution.json", fresh_quote_enabled=False)
    actual_dispatch = dispatcher.dispatch
    seen = []
    async def capture(*args, **kwargs):
        result = await actual_dispatch(*args, **kwargs)
        seen.append(result)
        return result
    dispatcher.dispatch = capture
    tracker = StopLossTracker(tmp_path / "positions.json")
    tracker.record_position("US", "AAA", 90)
    tracker.record_position("US", "BBB", 90)
    watcher = StopLossWatcher(dispatcher, StopLossWatcherConfig(enabled=True, request_interval_seconds=0), tracker=tracker)
    trader = Mock()
    trader.get_current_price.return_value = {"current_price": 80, "quoted_at": datetime.now(timezone.utc)}
    trader.get_holding_quantity.return_value = 10
    watcher._get_trader = Mock(return_value=trader)
    assert len(watcher.check_stop_loss_once()) == 2
    assert not watcher._stop_event.is_set()
    expected = ["order-one", "order-two"] if multi else ["order-single"]
    for ticker, result in zip(("AAA", "BBB"), seen):
        assert ([a.order_id for a in result.accounts] if multi else [result.order_no]) == expected
        assert tracker.get_position("US", ticker)["execution"]["broker_order_ids"] == expected
