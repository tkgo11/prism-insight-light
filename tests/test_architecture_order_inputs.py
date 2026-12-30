"""Guard sizing against fabricated balances and precision loss at the order boundary."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from trading import domestic, us
from trading.buy_sizing import build_buy_sizing, resolve_buy_amount
from trading.schema import SignalValidationError, parse_signal_bytes, parse_signal_payload
from trading.signal_sizing import adjusted_sell_fraction, partial_sell_quantity
from trading.strategies import common
from trading.strategies.stop_loss_sell import StopLossSellStrategy, StopLossSellStrategyConfig


@pytest.mark.parametrize("summary", [
    None, {}, {"total_eval_amount": 5000}, {"available_amount": 300},
    {"total_eval_amount": 5000, "available_amount": 0},
])
def test_percentage_budget_never_substitutes_a_default_for_missing_balance(summary):
    with pytest.raises(ValueError, match="verified"):
        resolve_buy_amount(
            build_buy_sizing(fixed_amount=100, asset_percent=10),
            account_summary=summary, fallback_amount=100, currency="USD",
        )


@pytest.mark.parametrize("auto_exchange", [False, True])
def test_us_orderable_budget_never_defaults_to_requested_when_balance_unavailable(auto_exchange):
    trader = object.__new__(us.USStockTrading)
    trader.trenv = SimpleNamespace()
    trader.auto_exchange = us.AutoExchangeConfig(enabled=auto_exchange)
    trader.get_account_summary = Mock(return_value=None)
    trader.get_overseas_buyable_amount = Mock(return_value={})
    amount, _ = trader._resolve_orderable_usd("AAPL", 500, 100, "NASD")
    assert amount == 0


def test_asset_budget_rejects_partial_us_exchange_balance(monkeypatch):
    trader = object.__new__(us.USStockTrading)
    trader.mode = "demo"
    trader.account_key = "fixture-account"
    trader.trenv = SimpleNamespace(my_acct="fixture-account", my_prod="01")
    cash = Mock()
    cash.isOK.return_value = True
    cash.getBody.return_value = SimpleNamespace(
        output2=[{"crcy_cd": "USD", "frcr_dncl_amt_2": "300"}],
    )
    holdings = Mock()
    holdings.isOK.return_value = True
    holdings.getBody.return_value = SimpleNamespace(output1=[{
        "ovrs_pdno": "AAPL", "ovrs_cblc_qty": "5", "ovrs_stck_evlu_amt": "500",
    }])
    failed = Mock()
    failed.isOK.return_value = False
    trader._request = Mock(side_effect=[cash, holdings, failed, holdings])
    monkeypatch.setattr(us.time, "sleep", Mock())
    assert trader.get_account_summary() is None


@pytest.mark.parametrize("invalid_field", [
    b'"sell_denominator":2.0000000000000001', b'"sell_denominator":true',
    b'"buy_score":9007199254740993',
])
def test_order_sizing_integers_reject_fraction_boolean_and_precision_loss(invalid_field):
    with pytest.raises(SignalValidationError):
        parse_signal_bytes(b'{"type":"SELL","market":"KR","ticker":"005930","price":82000,'
                           + invalid_field + b'}')


@pytest.mark.asyncio
@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("held,fraction,expected", [
    (1, 0.5, 0), (7, 0.6, 4), (2**53 + 3, 1.0, 2**53 + 3),
    (3, None, 1), (6, None, 2),
])
async def test_stop_loss_partial_exit_is_exact_and_never_exceeds_holdings(
    monkeypatch, market, held, fraction, expected,
):
    cls = domestic.DomesticStockTrading if market == "KR" else us.USStockTrading
    symbol_field, ticker = ("stock_code", "005930") if market == "KR" else ("ticker", "AAPL")
    trader = object.__new__(cls)
    trader._semaphore = asyncio.Semaphore(1)
    trader._global_lock = asyncio.Lock()
    trader._get_stock_lock = AsyncMock(return_value=asyncio.Lock())
    trader.get_portfolio = Mock(return_value=[{
        symbol_field: ticker, "quantity": held, "exchange": "NASD",
        "avg_price": 80, "profit_amount": 0, "profit_rate": 0,
    }])
    trader.get_current_price = Mock(return_value={"current_price": 100, "exchange": "NASD"})
    submissions = []

    def submit(*args):
        quantity = args[-1]
        submissions.append(quantity)
        return {"success": True, "quantity": quantity, "order_no": "mock-receipt"}

    trader.smart_sell_all = submit
    if market == "US":
        monkeypatch.setattr(common, "USStockTrading", lambda **kwargs: trader)
    else:
        class FakeContext:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return trader

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(common, "AsyncTradingContext", FakeContext)
    strategy = StopLossSellStrategy(config=StopLossSellStrategyConfig())
    payload = {
        "type": "SELL", "market": market, "ticker": ticker, "price": 100,
        "stop_loss": 90, "sell_reason": "stop_loss",
    }
    payload.update({"sell_denominator": 3} if fraction is None else {"sell_fraction": fraction})
    signal = parse_signal_payload(payload)
    result = await strategy.execute(signal, trading_mode="demo")
    if expected:
        assert result.status == "executed"
        assert submissions == [expected]
        assert type(submissions[0]) is int and submissions[0] <= held
    else:
        assert result.status != "executed"
        assert submissions == []


def test_kr_buy_tick_rounding_keeps_order_price_integral_and_below_cap():
    assert domestic.align_krx_tick_price(82_049.9, method="floor") == 82_000
    assert type(domestic.align_krx_tick_price(2_003, method="floor")) is int


@pytest.mark.parametrize("market, price, budget, expected_price, expected_qty", [
    ("KR", 82_049, 170_000, "82000", "2"),
    ("US", 1.006, 2.012, "1.00", "2"),
    ("US", 100.25, 300.74, "100.25", "2"),
])
def test_limit_order_wire_price_and_whole_quantity_obey_budget(
    market, price, budget, expected_price, expected_qty,
):
    if market == "KR":
        trader = object.__new__(domestic.DomesticStockTrading)
        ticker, price_key = "005930", "ORD_UNPR"
    else:
        trader = object.__new__(us.USStockTrading)
        ticker, price_key = "AAPL", "OVRS_ORD_UNPR"
        trader.get_account_summary = Mock(return_value={"available_amount": budget})
        trader.get_overseas_buyable_amount = Mock(return_value={"ord_psbl_frcr_amt": budget})
        trader._resolve_exchange_code = Mock(return_value="NASD")
    trader.mode = "demo"
    trader.auto_trading = True
    trader.trenv = SimpleNamespace(my_acct="fixture-account", my_prod="01")
    receipt = Mock()
    receipt.isOK.return_value = True
    receipt.getBody.return_value = SimpleNamespace(output={"ODNO": "mock-receipt"})
    trader._request = Mock(return_value=receipt)
    assert trader.buy_limit_price(ticker, price, buy_amount=budget)["success"]
    trader._request.assert_called_once()
    order = trader._request.call_args.args[2]
    assert order[price_key] == expected_price
    assert order["ORD_QTY"] == expected_qty
    assert Decimal(order[price_key]) * int(order["ORD_QTY"]) <= Decimal(str(budget))


@pytest.mark.parametrize("market", ["KR", "US"])
def test_partial_balance_page_cannot_be_used_as_complete_holdings(market):
    module, cls = (domestic, domestic.DomesticStockTrading) if market == "KR" else (
        us, us.USStockTrading,
    )
    trader = object.__new__(cls)
    trader.mode = "demo"
    trader.trenv = SimpleNamespace(my_acct="fixture-account", my_prod="01")
    response = Mock()
    response.isOK.return_value = True
    response.getBody.return_value = SimpleNamespace(output1=[], output2=[{}])
    response.getHeader.return_value = SimpleNamespace(tr_cont="M")
    trader._request = Mock(return_value=response)
    with pytest.raises(module.PortfolioInquiryError, match="partial page"):
        trader.get_portfolio(raise_on_error=True)


@pytest.mark.parametrize("serialized, expected", [
    ("9007199254740995", 9007199254740995), ("7.0", 7), ("7.5", 0),
])
def test_us_balance_order_quantities_are_parsed_without_float_rounding(serialized, expected):
    assert us._safe_int(serialized, exact=True) == expected


@pytest.mark.parametrize("held,expected", [(3, 1), (6, 2)])
def test_denominator_preserves_exact_ratio_in_sizing(held, expected):
    signal = parse_signal_payload({"type": "SELL", "market": "US", "ticker": "AAPL",
                                   "price": 100, "sell_denominator": 3})
    assert partial_sell_quantity(held, adjusted_sell_fraction(signal)) == expected
    assert partial_sell_quantity(held, adjusted_sell_fraction(signal, 1.0)) == expected
    assert partial_sell_quantity(held, 0.3333333333333333) == expected - 1


def test_explicit_fraction_and_strategy_use_decimal_product():
    signal = parse_signal_payload({"type": "SELL", "market": "US", "ticker": "AAPL",
                                   "price": 100, "sell_fraction": 0.58})
    assert partial_sell_quantity(500, adjusted_sell_fraction(signal, 0.7)) == 203
