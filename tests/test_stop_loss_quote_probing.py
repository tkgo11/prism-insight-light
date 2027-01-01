"""Offline regressions for malformed US intraday quote responses."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trading.stop_loss_quote import StopLossQuoteSource


@pytest.mark.parametrize("bad_row", [
    {"kymd": "bad", "khms": "120000", "last": "80", "evol": "1"},
    {"kymd": "20260101", "khms": "120000", "last": "80"},
    None,
    {"kymd": "20260101", "khms": "120000", "last": "80", "evol": "0"},
    {"kymd": "20260101", "khms": "120000", "last": "bad", "evol": "1"},
    {"kymd": "20260101", "khms": "120000", "evol": "1"},
])
def test_us_quote_probes_next_exchange_after_bad_row(monkeypatch, bad_row):
    monkeypatch.setattr("trading.stop_loss_quote.exchange_probe_order", lambda ticker: ("NASD", "NYSE"))
    cache = Mock()
    monkeypatch.setattr("trading.stop_loss_quote.cache_exchange_code", cache)
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    valid = {"kymd": now.strftime("%Y%m%d"), "khms": now.strftime("%H%M%S"), "last": "80", "evol": "1"}
    broker = Mock()
    broker._request.side_effect = [
        Mock(isOK=Mock(return_value=True), getBody=Mock(return_value=SimpleNamespace(output2=[row])))
        for row in (bad_row, valid)
    ]
    source = StopLossQuoteSource("US", broker, Mock())

    assert source.get_current_price("AAPL")["current_price"] == "80"
    assert broker._request.call_count == 2
    cache.assert_called_once_with("AAPL", "NYSE")


def test_us_quote_returns_none_when_all_exchanges_are_malformed(monkeypatch):
    monkeypatch.setattr("trading.stop_loss_quote.exchange_probe_order", lambda ticker: ("NASD", "NYSE"))
    cache = Mock()
    monkeypatch.setattr("trading.stop_loss_quote.cache_exchange_code", cache)
    broker = Mock()
    broker._request.return_value.getBody.return_value.output2 = [None]
    source = StopLossQuoteSource("US", broker, Mock())

    assert source.get_current_price("AAPL") is None
    assert broker._request.call_count == 2
    cache.assert_not_called()


@pytest.mark.parametrize("error", [ValueError("bad timestamp"), KeyError("last"), TypeError("bad row")])
def test_us_quote_probes_next_exchange_after_read_error(monkeypatch, error):
    monkeypatch.setattr("trading.stop_loss_quote.exchange_probe_order", lambda ticker: ("NASD", "NYSE"))
    cache = Mock()
    monkeypatch.setattr("trading.stop_loss_quote.cache_exchange_code", cache)
    source = StopLossQuoteSource("US", Mock(), Mock())
    valid = {"current_price": "80", "quoted_at": datetime.now(ZoneInfo("Asia/Seoul"))}
    source._read = Mock(side_effect=[error, valid])

    assert source.get_current_price("AAPL") == valid
    assert source._read.call_count == 2
    cache.assert_called_once_with("AAPL", "NYSE")
