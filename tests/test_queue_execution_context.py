"""Off-hours queue scope cannot silently switch broker environment or account.

All broker calls are mocked; never access a real or demo KIS account.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone

import pytest

from trading.dispatch import DispatchResult, TradeDispatcher
from trading.schema import parse_signal_payload


def signal():
    return parse_signal_payload({
        "type": "BUY", "ticker": "005930", "market": "KR", "price": 82000,
    })


def dispatcher(monkeypatch, tmp_path, *, mode="demo", account_name=None, multi=False):
    monkeypatch.setattr(
        "trading.dispatch.ka.resolve_account",
        lambda **kwargs: {"account_key": f"{kwargs['svr']}:{kwargs.get('account_name') or ('index-' + str(kwargs['account_index']) if kwargs.get('account_index') is not None else 'primary')}:01"},
    )
    monkeypatch.setattr(
        TradeDispatcher, "_load_runtime_config",
        staticmethod(lambda: {"multi_account_trading": {"enabled": multi}}),
    )
    return TradeDispatcher(
        trading_mode=mode, account_name=account_name,
        queue_path=tmp_path / "queue.json",
        execution_ledger_path=tmp_path / "ledger.json",
        strategy_config={"name": ""},
        execution_dedupe=False, fresh_quote_enabled=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("original_mode,replay_mode", [
    ("demo", "real"), ("real", "demo"),
])
async def test_queued_single_account_never_switches_trading_mode(
    monkeypatch, tmp_path, original_mode, replay_mode,
):
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    monkeypatch.setattr("trading.dispatch.is_off_hours_order_available", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path, mode=original_mode)
    queued = await first.dispatch(signal())
    assert queued.status == "queued"
    persisted = first.queue._load()[0]
    assert persisted.execution_context["trading_mode"] == original_mode

    replay = dispatcher(monkeypatch, tmp_path, mode=replay_mode)
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append((self.trading_mode, account))
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    payload = {**persisted.signal, "__prism_queue_context": persisted.execution_context}
    result = await replay.execute_queued_signal(payload)
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_queued_single_account_cannot_change_named_account(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path, account_name="account-A")
    assert (await first.dispatch(signal())).status == "queued"
    persisted = first.queue._load()[0]
    assert "account-A" not in str(persisted.execution_context)

    replay = dispatcher(monkeypatch, tmp_path, account_name="account-B")
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append(1)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [
    {}, {"multi_account": False}, {"multi_account": False, "trading_mode": "demo"},
    {"multi_account": False, "trading_mode": "demo", "account_scope": "tampered"},
])
async def test_legacy_or_corrupt_scope_never_submits(monkeypatch, tmp_path, context):
    replay = dispatcher(monkeypatch, tmp_path)
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append(1)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **signal().raw, "__prism_queue_context": context,
    })
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_valid_pinned_single_account_queue_still_executes_mock(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path)
    assert (await first.dispatch(signal())).status == "queued"
    persisted = first.queue._load()[0]
    assert persisted.execution_context["account_scope"] == hashlib.sha256(
        first._single_account_execution_selector(signal()).encode("utf-8")
    ).hexdigest()
    assert persisted.execution_context["account_id"] == first._resolved_single_account_id(signal())
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append(self.trading_mode)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    result = await first.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "executed"
    assert calls == ["demo"]


def test_queue_does_not_collapse_distinct_mode_or_account_scope(tmp_path):
    from trading.off_hours_queue import OffHoursOrderQueue
    queue = OffHoursOrderQueue(tmp_path / "queue.json")
    order = signal()
    contexts = [
        {"multi_account": False, "trading_mode": "demo", "account_scope": "a"},
        {"multi_account": False, "trading_mode": "real", "account_scope": "a"},
        {"multi_account": False, "trading_mode": "demo", "account_scope": "b"},
    ]
    ids = [queue.enqueue(order, context).execution_context["queue_id"] for context in contexts]
    assert len(set(ids)) == 3
    assert queue.pending_count() == 3


@pytest.mark.asyncio
async def test_queued_multi_account_cannot_switch_demo_to_real(monkeypatch, tmp_path):
    from trading.dispatch import _account_id
    accounts = [{
        "name": "A", "account_key": "vps:11111111:01",
        "svr": "vps", "market": "kr", "product": "01",
        "enabled": True,
    }]
    monkeypatch.setattr("trading.dispatch.ka.get_configured_accounts", lambda **kwargs: accounts)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    monkeypatch.setattr("trading.dispatch.is_off_hours_order_available", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path, multi=True)
    assert (await first.dispatch(signal())).status == "queued"
    persisted = first.queue._load()[0]
    assert persisted.execution_context["account_ids"] == [_account_id(accounts[0]["account_key"])]
    assert persisted.execution_context["trading_mode"] == "demo"
    replay = dispatcher(monkeypatch, tmp_path, mode="real", multi=True)
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append(1)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_primary_account_reassignment_never_replays_to_new_account(
    monkeypatch, tmp_path,
):
    """Even unchanged 'primary' selector must pin the underlying account key."""
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path)
    assert (await first.dispatch(signal())).status == "queued"
    persisted = first.queue._load()[0]
    monkeypatch.setattr(
        "trading.dispatch.ka.resolve_account",
        lambda **kwargs: {"account_key": "vps:changed-primary:01"},
    )
    calls = []
    async def fake_trade(self, order, *, account=None):
        calls.append(1)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await first.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_unresolvable_original_account_cannot_be_queued(monkeypatch, tmp_path):
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    first = dispatcher(monkeypatch, tmp_path)
    def missing(**kwargs):
        raise ValueError("no account configured")
    monkeypatch.setattr("trading.dispatch.ka.resolve_account", missing)
    with pytest.raises(ValueError, match="no account configured"):
        await first.dispatch(signal())
    assert first.queue.pending_count() == 0


@pytest.mark.asyncio
async def test_queued_single_account_rechecks_identity_after_scope_check(
    monkeypatch, tmp_path,
):
    """A config change between precheck and order creation cannot redirect an order."""
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    replay = dispatcher(monkeypatch, tmp_path)
    assert (await replay.dispatch(signal())).status == "queued"
    persisted = replay.queue._load()[0]
    calls = []
    original = {"account_key": "vps:primary:01", "name": "primary", "product": "01"}
    changed = {"account_key": "vps:other:01", "name": "other", "product": "01"}
    resolutions = iter([original, changed])
    monkeypatch.setattr(
        "trading.dispatch.ka.resolve_account", lambda **kwargs: next(resolutions),
    )
    async def fake_trade(self, order, *, account=None):
        calls.append(account)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_queued_single_account_pins_broker_account_without_losing_dedupe(
    monkeypatch, tmp_path,
):
    """A validated account object is forwarded to the broker and ledger still claims."""
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    replay = dispatcher(monkeypatch, tmp_path)
    assert (await replay.dispatch(signal())).status == "queued"
    persisted = replay.queue._load()[0]
    resolved = {"account_key": "vps:primary:01", "name": "primary", "product": "01"}
    monkeypatch.setattr("trading.dispatch.ka.resolve_account", lambda **kwargs: resolved)
    calls = []
    claims = []
    finals = []
    replay.execution_dedupe = True
    monkeypatch.setattr(
        replay.execution_ledger, "claim",
        lambda identity, *, aliases=(): (claims.append(identity) or True, None),
    )
    monkeypatch.setattr(
        replay.execution_ledger, "finalize",
        lambda identity, status: finals.append((identity, status)),
    )
    async def fake_trade(self, order, *, account=None):
        calls.append(account)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)
    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", fake_trade)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "executed"
    assert calls == [resolved]
    assert len(claims) == 1
    assert finals == [(claims[0], "executed")]


@pytest.mark.asyncio
async def test_queued_single_account_strategy_uses_pinned_account(
    monkeypatch, tmp_path,
):
    """Strategy broker kwargs must also use the verified KIS account key."""
    from types import SimpleNamespace

    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    replay = dispatcher(monkeypatch, tmp_path)
    resolved = {"account_key": "vps:primary:01", "name": "primary", "product": "01"}
    monkeypatch.setattr("trading.dispatch.ka.resolve_account", lambda **kwargs: resolved)
    captured = []
    class FakeStrategy:
        async def execute(self, order, *, trading_mode, trader_kwargs):
            captured.append((trading_mode, trader_kwargs))
            return SimpleNamespace(status="executed", message="mock accepted")
    monkeypatch.setattr(replay, "_resolve_strategy", lambda order: FakeStrategy())
    assert (await replay.dispatch(signal())).status == "queued"
    persisted = replay.queue._load()[0]
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await replay.execute_queued_signal({
        **persisted.signal, "__prism_queue_context": persisted.execution_context,
    })
    assert result.status == "executed"
    assert captured == [("demo", {"account_key": resolved["account_key"], "product_code": "01"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("multi", [False, True])
async def test_queued_order_reports_removed_strategy(monkeypatch, tmp_path, multi):
    from trading.strategies.cooldown import CooldownStrategyConfig

    original = dispatcher(monkeypatch, tmp_path, multi=multi)
    original.cooldown_config = CooldownStrategyConfig()
    monkeypatch.setattr(
        "trading.dispatch.ka.get_configured_accounts",
        lambda **kwargs: [{"name": "test", "account_key": "vps:primary:01"}],
    )
    monkeypatch.setattr(
        "trading.off_hours_queue.next_market_open",
        lambda market: datetime(2000, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    assert (await original.dispatch(signal())).status == "queued"

    replay = dispatcher(monkeypatch, tmp_path, multi=multi)
    calls = []

    async def execute(self, order, *, account=None):
        calls.append(order)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)

    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", execute)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    assert await asyncio.to_thread(replay.drain_due_orders) == 0
    assert calls == []
    assert replay.queue.failed_count() == 1
    assert "strategy" in replay.queue._load()[0].failure_message.lower()


@pytest.mark.asyncio
async def test_partial_queue_drain_fences_completed_legs_with_live_dedupe_disabled(monkeypatch, tmp_path):
    runtime = dispatcher(monkeypatch, tmp_path, multi=True)
    monkeypatch.setattr(
        "trading.dispatch.ka.get_configured_accounts",
        lambda **kwargs: [
            {"name": "first", "account_key": "vps:first:01"},
            {"name": "second", "account_key": "vps:second:01"},
        ],
    )
    monkeypatch.setattr(
        "trading.off_hours_queue.next_market_open",
        lambda market: datetime(2000, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    assert (await runtime.dispatch(signal())).status == "queued"

    attempts = []
    accepted = []

    async def execute(order, *, account, **kwargs):
        attempts.append(account["name"])
        if account["name"] == "second" and attempts.count("second") == 1:
            return DispatchResult("deferred", "no submission", order.signal_type, order.market)
        accepted.append(account["name"])
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)

    monkeypatch.setattr(runtime, "_dispatch_serialized", execute)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    assert await asyncio.to_thread(runtime.drain_due_orders) == 0
    assert await asyncio.to_thread(runtime.drain_due_orders) == 1
    assert attempts == ["first", "second", "second"]
    assert accepted == ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("drained_before_redelivery", [False, True])
@pytest.mark.parametrize("multi", [False, True])
async def test_enqueue_ack_loss_cannot_resubmit_through_open_market_dispatch(
    monkeypatch, tmp_path, drained_before_redelivery, multi,
):
    runtime = dispatcher(monkeypatch, tmp_path, multi=multi)
    monkeypatch.setattr(
        "trading.dispatch.ka.get_configured_accounts",
        lambda **kwargs: [{"name": "test", "account_key": "vps:primary:01"}],
    )
    monkeypatch.setattr(
        "trading.off_hours_queue.next_market_open",
        lambda market: datetime(2000, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    assert (await runtime.dispatch(signal())).status == "queued"
    calls = []

    async def execute(self, order, *, account=None):
        calls.append(order.ticker)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)

    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", execute)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    if drained_before_redelivery:
        assert await asyncio.to_thread(runtime.drain_due_orders) == 1

    replay = await runtime.dispatch(signal())
    assert replay.status == ("skipped" if drained_before_redelivery else "queued")
    assert await asyncio.to_thread(runtime.drain_due_orders) == (0 if drained_before_redelivery else 1)
    assert calls == ["005930"]


@pytest.mark.asyncio
async def test_queue_reports_legacy_entry_without_a_strategy_pin(monkeypatch, tmp_path):
    runtime = dispatcher(monkeypatch, tmp_path)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: False)
    assert (await runtime.dispatch(signal())).status == "queued"
    path = runtime.queue.storage_path
    data = json.loads(path.read_text(encoding="utf-8"))
    data[0]["execution_context"].pop("strategy", None)
    data[0]["execution_context"]["version"] = 2
    path.write_text(json.dumps(data), encoding="utf-8")

    calls = []

    async def execute(self, order, *, account=None):
        calls.append(order.ticker)
        return DispatchResult("executed", "mock accepted", order.signal_type, order.market)

    monkeypatch.setattr(TradeDispatcher, "_execute_legacy_trade", execute)
    monkeypatch.setattr("trading.dispatch.is_market_open", lambda market: True)
    result = await runtime.execute_queued_signal({
        **signal().raw, "__prism_queue_context": data[0]["execution_context"],
    })
    assert result.status == "failed"
    assert "strategy was not recorded" in result.message
    assert calls == []
