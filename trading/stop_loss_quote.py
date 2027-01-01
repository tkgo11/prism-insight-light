"""Timestamped KIS prices for stop-loss decisions."""

from datetime import datetime, timedelta, timezone
import math
from zoneinfo import ZoneInfo

from .us import PRICE_EXCHANGE_CODES, cache_exchange_code, exchange_probe_order

_KST = ZoneInfo("Asia/Seoul")
# KIS timestamps its newest one-minute bar at the start of the bar.
_MAX_QUOTE_AGE_SECONDS = 90


def quote_expiry(quote: dict) -> datetime:
    return quote["quoted_at"] + timedelta(seconds=_MAX_QUOTE_AGE_SECONDS)


def fresh_quote(quote: object) -> float:
    if not isinstance(quote, dict):
        raise ValueError("Missing broker quote")
    timestamp = quote.get("quoted_at")
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
        raise ValueError("Missing broker quote timestamp")
    now = datetime.now(timezone.utc)
    if not timestamp <= now <= quote_expiry(quote):
        raise ValueError("Stale or future broker quote")
    value = quote.get("current_price")
    if isinstance(value, bool):
        raise ValueError("Boolean broker quote")
    try:
        price = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid broker quote") from exc
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Invalid broker quote")
    return price


class StopLossQuoteSource:
    """Use dated intraday prints instead of the untimestamped price summary."""

    def __init__(self, market, primary, get_holding_quantity):
        self.market = market
        self.primary = primary
        self.get_holding_quantity = get_holding_quantity

    def get_current_price(self, ticker):
        if self.market == "KR":
            return self._read(
                "domestic-stock", "FHKST03010200",
                {
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": ticker,
                    "FID_INPUT_HOUR_1": datetime.now(_KST).strftime("%H%M%S"),
                    "FID_PW_DATA_INCU_YN": "N",
                    "FID_ETC_CLS_CODE": "",
                },
                "stck_bsop_date", "stck_cntg_hour", "stck_prpr", "cntg_vol",
            )

        for exchange in exchange_probe_order(ticker):
            try:
                quote = self._read(
                    "overseas-price", "HHDFS76950200",
                    {
                        "AUTH": "", "EXCD": PRICE_EXCHANGE_CODES[exchange], "SYMB": ticker.upper(),
                        "NMIN": "1", "PINC": "0", "NEXT": "", "NREC": "1", "FILL": "", "KEYB": "",
                    },
                    "kymd", "khms", "last", "evol",
                )
                if quote is not None:
                    price = quote["current_price"]
                    if isinstance(price, bool):
                        continue
                    price = float(price)
                    if not math.isfinite(price) or price <= 0:
                        continue
            except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
                continue
            if quote is not None:
                cache_exchange_code(ticker, exchange)
                return quote
        return None

    def _read(self, segment, trans_id, params, date_key, time_key, price_key, volume_key):
        response = self.primary._request(
            f"/uapi/{segment}/v1/quotations/inquire-time-itemchartprice", trans_id, params,
        )
        if not response.isOK():
            return None
        rows = getattr(response.getBody(), "output2", None)
        if not isinstance(rows, list) or not rows:
            return None
        row = rows[0]
        if int(row[volume_key]) <= 0:
            return None
        timestamp = datetime.strptime(
            f"{row[date_key]}{row[time_key]}", "%Y%m%d%H%M%S",
        ).replace(tzinfo=_KST)
        return {"current_price": row[price_key], "quoted_at": timestamp}
