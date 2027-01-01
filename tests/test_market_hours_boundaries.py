"""Offline boundary checks for the modelled regular sessions and calendars."""
from datetime import datetime, timedelta, timezone, tzinfo

import pytest

from trading.market_hours import is_market_open, is_off_hours_order_available, next_market_open

UTC = timezone.utc
KST = timezone(timedelta(hours=9))


@pytest.mark.parametrize("market,opening,closing", [
    ("KR", "2026-04-08T00:00:00+00:00", "2026-04-08T06:30:00+00:00"),
    ("US", "2026-04-08T13:30:00+00:00", "2026-04-08T20:00:00+00:00"),
])
@pytest.mark.parametrize("edge,delta,expected", [
    ("open", -60, False), ("open", -1, False), ("open", 0, True),
    ("open", 1, True), ("open", 60, True),
    ("close", -60, True), ("close", -1, True), ("close", 0, False),
    ("close", 1, False), ("close", 60, False),
])
def test_session_edges(market, opening, closing, edge, delta, expected):
    boundary = datetime.fromisoformat(opening if edge == "open" else closing)
    assert is_market_open(market, now=boundary + timedelta(seconds=delta)) is expected


@pytest.mark.parametrize("day,us_open", [
    ("2026-03-06", "14:30"), ("2026-03-09", "13:30"),
    ("2026-10-30", "13:30"), ("2026-11-02", "14:30"),
])
def test_dst_changes_us_utc_boundary_but_not_kr(day, us_open):
    us = datetime.fromisoformat(f"{day}T{us_open}:00+00:00")
    kr = datetime.fromisoformat(f"{day}T00:00:00+00:00")
    for market, opening in (("US", us), ("KR", kr)):
        assert not is_market_open(market, now=opening - timedelta(seconds=1))
        assert is_market_open(market, now=opening)


@pytest.mark.parametrize("market,stamp", [
    ("KR", "2026-03-02T01:00:00+00:00"),  # Independence Movement Day observed
    ("US", "2026-07-03T15:00:00+00:00"),  # Independence Day observed
])
def test_modelled_holidays(market, stamp):
    assert not is_market_open(market, now=datetime.fromisoformat(stamp))


def test_us_early_close_boundary():
    close = datetime.fromisoformat("2026-11-27T18:00:00+00:00")
    assert is_market_open("US", now=close - timedelta(seconds=1))
    assert not is_market_open("US", now=close)
    assert not is_market_open("US", now=close + timedelta(minutes=1))


class NoOffset(tzinfo):
    def utcoffset(self, dt):
        return None


@pytest.mark.parametrize("function", [is_market_open, is_off_hours_order_available, next_market_open])
@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("tz", [None, NoOffset()])
def test_naive_inputs_fail_closed(function, market, tz):
    with pytest.raises(ValueError, match="timezone-aware"):
        function(market, now=datetime(2026, 4, 8, 10, tzinfo=tz))


def test_local_date_rollover_and_year_boundary():
    # 23:30 in Seoul is still the local trading date, despite the US being open.
    late = datetime(2026, 12, 31, 23, 30, tzinfo=KST)
    assert not is_market_open("KR", now=late)
    assert is_market_open("US", now=late)
    assert next_market_open("KR", now=late) == datetime(2027, 1, 4, 0, 5, tzinfo=UTC)
    # UTC is still Dec 31 while Seoul has reached the Jan 1 holiday.
    new_year = datetime(2027, 1, 1, 0, 30, tzinfo=KST)
    assert not is_market_open("KR", now=new_year)
    assert next_market_open("KR", now=new_year) == datetime(2027, 1, 4, 0, 5, tzinfo=UTC)


@pytest.mark.parametrize("market,cutoff,next_day", [
    ("KR", "2026-04-08T00:05:00+00:00", "2026-04-09T00:05:00+00:00"),
    ("US", "2026-04-08T13:35:00+00:00", "2026-04-09T13:35:00+00:00"),
])
def test_next_open_cutoff(market, cutoff, next_day):
    boundary = datetime.fromisoformat(cutoff)
    assert next_market_open(market, now=boundary - timedelta(seconds=1)) == boundary
    assert next_market_open(market, now=boundary) == datetime.fromisoformat(next_day)
    assert next_market_open(market, now=boundary + timedelta(seconds=1)) == datetime.fromisoformat(next_day)


@pytest.mark.parametrize("market,clock,before,at,after", [
    ("KR", "00:10", False, True, True),
    ("KR", "07:30", True, True, False),
    ("KR", "15:40", False, True, True),
    ("KR", "16:00", True, True, True),
    ("KR", "23:40", True, True, False),
    ("US", "10:00", False, True, True),
    ("US", "16:30", True, False, False),
    ("US", "16:45", False, False, True),
    ("US", "23:20", True, True, False),
])
def test_off_hours_window_edges(market, clock, before, at, after):
    boundary = datetime.fromisoformat(f"2026-04-08T{clock}:00+09:00")
    for delta, expected in ((-60, before), (-1, before), (0, at), (1, after), (60, after)):
        assert is_off_hours_order_available(market, now=boundary + timedelta(seconds=delta)) is expected


# Exercise the actual dispatcher and persisted queue with a controlled clock and
# mocked broker/account boundaries. No real order or network call is made.
@pytest.fixture
def order_harness(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import trading.dispatch as routing
    import trading.off_hours_queue as queue_module

    clock = [datetime(2026, 4, 8, 0, 0, tzinfo=UTC)]
    submitted = []
    monkeypatch.setattr(routing, "is_market_open", lambda market: is_market_open(market, now=clock[0]))
    monkeypatch.setattr(routing, "is_off_hours_order_available", lambda market: is_off_hours_order_available(market, now=clock[0]))
    monkeypatch.setattr(queue_module, "next_market_open", lambda market: next_market_open(market, now=clock[0]))
    monkeypatch.setattr(routing.ka, "resolve_account", lambda **kw: {"account_key": "vps:fixture:01"})
    monkeypatch.setattr(routing.TradeDispatcher, "_load_runtime_config", staticmethod(lambda: {}))
    monkeypatch.setattr(routing.TradeDispatcher, "_update_stop_loss_tracking", lambda *args: None)

    async def broker(self, signal, **kwargs):
        submitted.append(signal.raw["signal_id"])
        return routing.DispatchResult("executed", "accepted", signal.signal_type, signal.market)

    monkeypatch.setattr(routing.TradeDispatcher, "_execute_legacy_trade", broker)

    def make_dispatcher():
        dispatcher = routing.TradeDispatcher(
            trading_mode="demo", strategy_config={"name": ""},
            queue_path=tmp_path / "queue.json", execution_ledger_path=tmp_path / "ledger.json",
            fresh_quote_enabled=False,
        )
        monkeypatch.setattr(dispatcher.signal_gate, "evaluate_execution", lambda *a, **kw: SimpleNamespace(outcome="allow", fresh_quote=None))
        return dispatcher

    def signal(identity, market="KR"):
        from trading.schema import parse_signal_payload
        return parse_signal_payload({"signal_id": identity, "type": "BUY", "ticker": "005930" if market == "KR" else "AAPL", "market": market, "price": 100})

    return clock, submitted, make_dispatcher, signal


@pytest.mark.parametrize("market,opening", [
    ("KR", "2026-04-08T00:00:00+00:00"),
    ("US", "2026-04-08T13:30:00+00:00"),
])
@pytest.mark.parametrize("minute,expected", [(-1, "queued"), (0, "executed"), (1, "executed")])
def test_dispatch_admission_same_instant_utc_and_kst(order_harness, market, opening, minute, expected):
    import asyncio
    clock, submitted, make_dispatcher, signal = order_harness
    instant = datetime.fromisoformat(opening) + timedelta(minutes=minute)
    dispatcher = make_dispatcher()
    for index, tz in enumerate((UTC, KST)):
        clock[0] = instant.astimezone(tz)
        result = asyncio.run(dispatcher.dispatch(signal(f"{market}-{minute}-{index}", market)))
        assert result.status == expected
    assert dispatcher.queue.pending_count() == (2 if expected == "queued" else 0)
    assert len(submitted) == (0 if expected == "queued" else 2)


def test_queue_weekend_and_early_close_rollovers(order_harness):
    import asyncio
    clock, submitted, make_dispatcher, signal = order_harness
    dispatcher = make_dispatcher()
    clock[0] = datetime.fromisoformat("2026-11-27T18:00:00+00:00")  # NYSE half-day close
    assert asyncio.run(dispatcher.dispatch(signal("half-day", "US"))).status == "queued"
    item = dispatcher.queue._load()[0]
    assert item.execute_at == "2026-11-30T14:35:00+00:00"
    assert dispatcher.queue.drain_due(lambda payload: submitted.append(payload["signal_id"]), now=datetime.fromisoformat("2026-11-30T14:34:59+00:00")) == 0
    clock[0] = datetime.fromisoformat("2026-11-30T14:35:00+00:00")
    assert dispatcher.queue.drain_due(lambda payload: asyncio.run(dispatcher.execute_queued_signal(payload)).status == "executed", now=clock[0]) == 1
    assert submitted == ["half-day"]


def test_orders_straddling_close_keep_execution_order_after_restart(order_harness):
    import asyncio
    from trading.execution_ledger import execution_identities
    clock, submitted, make_dispatcher, signal = order_harness
    first, second = signal("before-close"), signal("after-close")
    dispatcher = make_dispatcher()
    clock[0] = datetime.fromisoformat("2026-04-08T06:29:00+00:00")
    assert asyncio.run(dispatcher.dispatch(first)).status == "executed"
    clock[0] = datetime.fromisoformat("2026-04-08T06:30:00+00:00")
    assert asyncio.run(dispatcher.dispatch(second)).status == "queued"
    restarted = make_dispatcher()
    assert [item.signal["signal_id"] for item in restarted.queue._load()] == ["after-close"]
    clock[0] = datetime.fromisoformat("2026-04-09T00:05:00+00:00")
    def execute(payload):
        return asyncio.run(restarted.execute_queued_signal(payload)).status == "executed"
    assert restarted.queue.drain_due(execute, now=clock[0]) == 1
    assert submitted == ["before-close", "after-close"]
    ledger = make_dispatcher().execution_ledger._load()
    keys = [execution_identities(s.raw, restarted._single_account_execution_selector(s))[0] for s in (first, second)]
    assert [ledger[key]["status"] for key in keys] == ["executed", "executed"]
    assert datetime.fromisoformat(ledger[keys[0]]["claimed_at"]) <= datetime.fromisoformat(ledger[keys[1]]["claimed_at"])


def test_queued_order_not_double_dispatched_after_clock_moves_back(order_harness):
    import asyncio
    clock, submitted, make_dispatcher, signal = order_harness
    dispatcher = make_dispatcher()
    order = signal("once")
    clock[0] = datetime.fromisoformat("2026-04-07T23:59:00+00:00")
    assert asyncio.run(dispatcher.dispatch(order)).status == "queued"
    clock[0] = datetime.fromisoformat("2026-04-08T00:05:00+00:00")
    assert dispatcher.queue.drain_due(lambda payload: asyncio.run(dispatcher.execute_queued_signal(payload)).status == "executed", now=clock[0]) == 1
    clock[0] = datetime.fromisoformat("2026-04-08T06:30:00+00:00")
    assert asyncio.run(dispatcher.dispatch(signal("at-close"))).status == "queued"
    clock[0] = datetime.fromisoformat("2026-04-08T06:29:00+00:00")
    assert asyncio.run(dispatcher.dispatch(order)).status == "skipped"
    assert submitted == ["once"]


@pytest.mark.xfail(strict=True, reason="No durable/shared wall-clock rollback guard at the dispatch boundary")
def test_backward_clock_does_not_reopen_closed_session(order_harness):
    import asyncio
    clock, submitted, make_dispatcher, signal = order_harness
    dispatcher = make_dispatcher()
    clock[0] = datetime.fromisoformat("2026-04-08T06:30:00+00:00")
    assert asyncio.run(dispatcher.dispatch(signal("close"))).status == "queued"
    clock[0] = datetime.fromisoformat("2026-04-08T06:29:00+00:00")
    assert asyncio.run(dispatcher.dispatch(signal("rollback"))).status in {"queued", "deferred"}
    assert submitted == []
