"""Deterministic sizing invariants; all broker boundaries are mocked."""
import math
import random
from types import SimpleNamespace
from unittest.mock import Mock
from decimal import Decimal

import pytest

from trading.buy_sizing import SignalSizingError, affordable_whole_shares, build_buy_sizing, resolve_buy_amount
from trading.domestic import DomesticStockTrading, align_krx_tick_price, get_krx_tick_size
from trading.schema import SignalValidationError, parse_signal_payload
from trading.us import USStockTrading


def test_percent_budget_never_exceeds_verified_cash():
    rng = random.Random(18271)
    sizing = build_buy_sizing(asset_percent=37)
    for cash in [0, -1, None] + [rng.uniform(0, 1e6) for _ in range(100)]:
        if not cash or cash < 0:
            with pytest.raises(SignalSizingError):
                resolve_buy_amount(sizing, account_summary={"total_eval_amount": 1e6, "available_amount": cash}, fallback_amount=100, currency="USD")
        else:
            result = resolve_buy_amount(sizing, account_summary={"total_eval_amount": 1e6, "available_amount": cash}, fallback_amount=100, currency="USD")
            assert 0 <= result <= cash


@pytest.mark.parametrize("market,ticker", [("KR", "005930"), ("US", "AAPL")])
@pytest.mark.parametrize("price", [None, 0, -1])
def test_missing_or_nonpositive_signal_price_fails_closed(market, ticker, price):
    with pytest.raises(SignalValidationError):
        parse_signal_payload({"type": "BUY", "market": market, "ticker": ticker, "price": price})


def test_kr_ticks_floor_to_valid_price():
    rng = random.Random(857)
    for price in [1, 1999, 2000, 4999, 5000, 19999, 20000, 49999, 50000, 199999, 200000, 499999, 500000] + [rng.uniform(1, 1e6) for _ in range(200)]:
        aligned = align_krx_tick_price(price, method="floor")
        assert 0 <= aligned <= price
        assert aligned % get_krx_tick_size(aligned) == 0


@pytest.mark.parametrize("price", [None, 0, -1, float('nan'), float('inf')])
def test_us_unusable_quote_fails_closed(price):
    trader = object.__new__(USStockTrading)
    trader._resolve_buy_amount = lambda amount: 100
    trader.get_current_price = lambda *args: {"current_price": price, "exchange": "NASD"}
    assert trader.calculate_buy_quantity("AAPL") == 0


def test_integer_shares_do_not_exceed_budget():
    rng = random.Random(958)
    trader = object.__new__(DomesticStockTrading)
    for _ in range(200):
        price = rng.randint(1, 1_000_000)
        cash = rng.randint(0, 100_000_000)
        trader._resolve_buy_amount = lambda amount, cash=cash: cash
        trader.get_current_price = lambda code, price=price: {"current_price": price}
        quantity = trader.calculate_buy_quantity("005930")
        assert 0 <= quantity and quantity * price <= cash

@pytest.mark.parametrize("method", ["buy_limit_price", "buy_reserved_order"])
def test_us_quantity_uses_submitted_cent_price(method):
    trader = object.__new__(USStockTrading)
    trader.auto_trading = True
    trader._resolve_exchange_code = lambda *args: "NASD"
    trader._resolve_buy_amount = lambda amount: amount
    trader._resolve_orderable_usd = lambda ticker, amount, price, exchange: (amount, {})
    trader.is_reserved_order_available = lambda: True
    trader.mode = "demo"
    trader.trenv = SimpleNamespace(my_acct="fixture", my_prod="01")
    receipt = Mock()
    receipt.isOK.return_value = True
    receipt.getBody.return_value = SimpleNamespace(output={"ODNO": "fixture"})
    trader._request = Mock(return_value=receipt)
    result = getattr(trader, method)("AAPL", limit_price=1.006, buy_amount=1.006)
    assert result["success"]
    params = trader._request.call_args.args[2]
    price_key, qty_key = (("OVRS_ORD_UNPR", "ORD_QTY") if method == "buy_limit_price"
                          else ("FT_ORD_UNPR3", "FT_ORD_QTY"))
    assert Decimal(params[price_key]) == Decimal("1.00")
    assert Decimal(params[price_key]) * int(params[qty_key]) <= Decimal("1.006")


def test_share_count_does_not_round_up_at_float_boundary():
    amount, price = 665399061.2946488, 9354.557946530329
    quantity = affordable_whole_shares(amount, price)
    assert quantity * Decimal(str(price)) <= Decimal(str(amount))
    assert quantity == 71130


def test_share_count_overflow_fails_closed():
    assert affordable_whole_shares(1e308, 1e-308) == 0


@pytest.mark.parametrize("amount,price,expected", [
    (500.2, 100.04, 5),
    (0.3, 0.1, 3),
    (10000, 2000, 5),
    (500.19, 100.04, 4),
    (0, 100.04, 0),
    (-1, 100.04, 0),
    (100, 0, 0),
    (100, -1, 0),
    (float("nan"), 1, 0),
    (100, float("inf"), 0),
])
def test_share_count_decimal_boundaries(amount, price, expected):
    assert affordable_whole_shares(amount, price) == expected
