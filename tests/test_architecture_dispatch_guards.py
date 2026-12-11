"""Exercise the dispatcher with real gates and persistence, and fake brokers."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest

from trading import dispatch
from trading.off_hours_queue import QueuedSignal
from trading.schema import parse_signal_payload
from trading.signal_safety import SignalSafetyConfig, SignalSafetyGate
from trading.strategies import common


NOW = datetime(2026, 1, 5, 15, tzinfo=timezone.utc)


def buy(**overrides):
    return parse_signal_payload({
        "type": "BUY", "market": "US", "ticker": "AAPL", "price": 100,
        "signal_id": "fixture-buy", "position_fraction": 0.25, **overrides,
    })


def make_dispatcher(monkeypatch, tmp_path, *, strategy=None, multi=False, quote=None, **options):
    monkeypatch.setattr(dispatch, "is_market_open", lambda market: True)
    monkeypatch.setattr(dispatch, "is_off_hours_order_available", lambda market: False)
    monkeypatch.setattr(dispatch.TradeDispatcher, "_load_runtime_config", staticmethod(
        lambda: {"multi_account_trading": {"enabled": multi}}
    ))
    gate = SignalSafetyGate(
        config=SignalSafetyConfig(
            queued_max_age_seconds=60, fresh_quote_enabled=quote is not None, audit_enabled=False,
        ),
        quote_provider=quote,
    )
    evaluation = gate.evaluate_execution
    gate.evaluate_execution = Mock(side_effect=lambda signal, **kw: evaluation(signal, now=NOW, **kw))
    return dispatch.TradeDispatcher(
        trading_mode="demo", strategy_config=strategy or {}, signal_gate=gate,
        execution_ledger_path=tmp_path / "ledger.json", queue_path=tmp_path / "queue.json",
        **options,
    )


def patch_us_broker(monkeypatch, submit):
    class FakeBroker:
        buy_amount = 400

        def __init__(self, **context):
            self.context = context

        async def async_buy_stock(self, **order):
            return submit(self.context, order)

    monkeypatch.setattr(dispatch, "USStockTrading", FakeBroker)
    monkeypatch.setattr(common, "USStockTrading", FakeBroker)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy, limit", [(None, 100), ({"name": "limit_buffer"}, 105)])
async def test_signal_gate_blocks_unpriced_risk_and_sizing_caps_admitted_orders(
    monkeypatch, tmp_path, strategy, limit,
):
    quote = Mock()
    quote.get_current_price.return_value = 150
    dispatcher = make_dispatcher(monkeypatch, tmp_path, strategy=strategy, quote=quote)

    def submit(context, order):
        assert dispatcher.signal_gate.evaluate_execution.call_count == 2
        assert order == {"ticker": "AAPL", "buy_amount": 100, "limit_price": limit}
        return {"success": True, "order_no": "mock-receipt"}

    broker = Mock(side_effect=submit)
    patch_us_broker(monkeypatch, broker)
    assert (await dispatcher.dispatch(buy())).status == "rejected"
    broker.assert_not_called()
    quote.get_current_price.return_value = 100
    assert (await dispatcher.dispatch(buy())).status == "executed"
    broker.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("dedupe", [True, False])
async def test_order_ledger_surrounds_each_broker_call_and_preserves_account(
    monkeypatch, tmp_path, multi, dedupe,
):
    dispatcher = make_dispatcher(monkeypatch, tmp_path, multi=multi, execution_dedupe=dedupe)
    accounts = [
        {"account_key": "fixture-a", "name": "A", "product": "01"},
        {"account_key": "fixture-b", "name": "B", "product": "02"},
    ]
    monkeypatch.setattr(dispatch.ka, "get_configured_accounts", lambda **kwargs: accounts)
    ledger = dispatcher.execution_ledger.path
    observations = []

    def submit(context, order):
        entries = json.loads(ledger.read_text())
        active = [key for key, entry in entries.items() if entry["status"] == "in_progress"]
        assert len(active) == 1
        observations.append((context, active[0]))
        if context.get("account_key") == "fixture-b":
            return {"success": True}  # Acceptance without a receipt is ambiguous.
        return {"success": True, "order_no": "mock-receipt"}

    patch_us_broker(monkeypatch, submit)
    result = await dispatcher.dispatch(buy())
    expected_contexts = (
        [{"mode": "demo", "account_key": item["account_key"], "product_code": item["product"]}
         for item in accounts] if multi else [{"mode": "demo"}]
    )
    assert [context for context, _ in observations] == expected_contexts
    entries = json.loads(ledger.read_text())
    assert [entries[key]["status"] for _, key in observations] == (
        ["executed", "unknown"] if multi else ["executed"]
    )
    if multi:
        assert [(item.account, item.order_id) for item in result.accounts] == [
            ("A", "mock-receipt"), ("B", None),
        ]
    if dedupe:
        await dispatcher.dispatch(buy())
        assert len(observations) == len(expected_contexts)


@pytest.mark.parametrize("enqueue_age", [30, 120])
def test_queue_replay_uses_original_enqueue_time_and_current_safety_policy(
    monkeypatch, tmp_path, enqueue_age,
):
    dispatcher = make_dispatcher(monkeypatch, tmp_path)
    monkeypatch.setattr(dispatch.ka, "resolve_account", lambda **kwargs: {
        "account_key": "queue-fixture", "product": "01",
    })
    original_drain = dispatcher.queue.drain_due
    monkeypatch.setattr(dispatcher.queue, "drain_due", lambda executor: original_drain(executor, now=NOW))

    def recorded_queue_item(signal, context):
        return QueuedSignal(
            signal.raw, NOW.isoformat(), (NOW - timedelta(seconds=enqueue_age)).isoformat(),
            {**context, "enqueued_at": NOW.isoformat()},
        )

    monkeypatch.setattr(QueuedSignal, "from_signal", staticmethod(recorded_queue_item))
    monkeypatch.setattr(dispatch, "is_market_open", lambda market: False)
    assert asyncio.run(dispatcher.dispatch(buy())).status == "queued"
    monkeypatch.setattr(dispatch, "is_market_open", lambda market: True)
    broker = Mock(return_value={"success": True, "order_no": "mock-receipt"})
    patch_us_broker(monkeypatch, broker)
    dispatcher.drain_due_orders()
    dispatcher.signal_gate.evaluate_execution.assert_called_once()
    assert dispatcher.signal_gate.evaluate_execution.call_args.kwargs == {
        "queued": True, "enqueued_at": (NOW - timedelta(seconds=enqueue_age)).isoformat(),
    }
    assert broker.call_count == (1 if enqueue_age == 30 else 0)


@pytest.mark.asyncio
async def test_active_risk_off_applies_local_budget_before_untrusted_amount_cap(monkeypatch, tmp_path):
    dispatcher = make_dispatcher(monkeypatch, tmp_path, strategy={
        "name": "event_risk_off", "risk_off_event_types": ["RISK_OFF"],
        "buy_size_multiplier": 0.5, "runtime_path": str(tmp_path / "risk-off.json"),
    })
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(common, "datetime", FixedClock)
    event = parse_signal_payload({
        "type": "EVENT", "market": "US", "ticker": "AAPL", "event_type": "RISK_OFF",
        "timestamp": NOW.isoformat(),
    })
    broker = Mock(return_value={"success": True, "order_no": "mock-receipt"})
    patch_us_broker(monkeypatch, broker)
    assert (await dispatcher.dispatch(event)).status == "acknowledged"
    broker.assert_not_called()
    assert (await dispatcher.dispatch(buy(buy_amount=10_000))).status == "executed"
    broker.assert_called_once_with(
        {"mode": "demo"}, {"ticker": "AAPL", "buy_amount": 50, "limit_price": 100},
    )
