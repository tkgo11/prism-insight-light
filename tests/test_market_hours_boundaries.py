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
