"""Fetch and parse trading signals from public Telegram channel pages."""

from __future__ import annotations

import json
import re
import math
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass
from html import unescape
from typing import Any
from urllib.parse import urlparse

import requests

from .schema import MAX_SIGNAL_BYTES, SignalMessage, SignalValidationError, load_signal_json, parse_signal_payload
from .telegram_channels import DEFAULT_TELEGRAM_CHANNEL_URL

_TELEGRAM_PREVIEW_BASE = "https://t.me/s/"
_MESSAGE_BLOCK_RE = re.compile(
    r'<div class="tgme_widget_message_wrap[^>]*>(?P<body>.*?)</div>\s*</div>',
    re.DOTALL,
)
_MESSAGE_TEXT_RE = re.compile(
    r'<div class="tgme_widget_message_text[^>]*>(?P<text>.*?)</div>',
    re.DOTALL,
)
_MESSAGE_LINK_RE = re.compile(r'data-post="(?P<post>[^"]+)"')
_MESSAGE_DATE_RE = re.compile(
    r'<a class="tgme_widget_message_date[^>]*href="(?P<href>[^"]+)"[^>]*>\s*<time[^>]*datetime="(?P<datetime>[^"]+)"',
    re.DOTALL,
)
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_LINE_RE = re.compile(r"^(?P<label>[A-Za-z][A-Za-z /-]+):\s*(?P<value>.+)$")
_HEADER_RE = re.compile(
    r"^[^A-Za-z\n]*?(?P<kind>NEW BUY|BUY|SELL|EVENT)\s*:\s*(?P<company>.+?)\((?P<ticker>[A-Z0-9._-]+)\)\s*$",
    re.IGNORECASE,
)
_KOREAN_HEADER_RE = re.compile(
    r"^[^\w\n]*(?P<kind>신규 매수|매수|매도)\s*[:|]\s*"
    r"(?P<company>.+?)\s*\((?P<ticker>[A-Z0-9._-]+)\)\s*$",
    re.IGNORECASE,
)
_KOREAN_FIELDS = {
    "매수가": "buy price", "매도가": "sell price", "목표가": "target price",
    "손절가": "stop loss", "매수 점수": "buy score", "수익률": "profit rate",
    "수익률(전략 기준)": "profit rate", "매도이유": "sell reason", "매도 이유": "sell reason",
}
_KOREAN_FIELD_RE = re.compile(
    r"^(?P<label>" + "|".join(re.escape(label) for label in _KOREAN_FIELDS)
    + r")(?:\s*:\s*|\s+)(?P<value>.+)$"
)
_KOREAN_ALLOCATION_RE = re.compile(r"^분할 매수\s*:\s*1슬롯의\s*(\d+(?:\.\d+)?)\s*%로\s*시작(?:\s|\(|$)")
_NUMBER_RE = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


class TelegramFetchError(RuntimeError):
    """Raised when a Telegram channel cannot be fetched."""


@dataclass(slots=True)
class TelegramChannelPost:
    channel: str
    message_id: str
    url: str
    published_at: str | None
    text: str


@dataclass(slots=True)
class ParsedTelegramSignal:
    post: TelegramChannelPost
    payload: dict[str, Any]
    signal: SignalMessage


def normalize_channel_handle(channel: str) -> str:
    value = channel.strip()
    if not value:
        raise ValueError("Telegram channel is required")

    if value.startswith("@"):
        value = value[1:]
    elif value.startswith(("https://", "http://")):
        parsed = urlparse(value)
        path = parsed.path.strip("/")
        if path.startswith("s/"):
            path = path[2:]
        value = path

    if not value:
        raise ValueError(f"Unable to determine Telegram channel from '{channel}'")
    return value


def build_channel_preview_url(channel: str = DEFAULT_TELEGRAM_CHANNEL_URL) -> str:
    handle = normalize_channel_handle(channel)
    return f"{_TELEGRAM_PREVIEW_BASE}{handle}"


def _build_preview_request_url(channel: str, before: str | None = None) -> str:
    preview_url = build_channel_preview_url(channel)
    if before:
        return f"{preview_url}?before={before}"
    return preview_url


def fetch_channel_posts(
    channel: str = DEFAULT_TELEGRAM_CHANNEL_URL,
    *,
    limit: int = 20,
    pages: int = 1,
    session: requests.Session | None = None,
    timeout: float = 10.0,
) -> list[TelegramChannelPost]:
    """Read public previews, falling back to a configured Telegram account."""
    if limit <= 0:
        return []
    try:
        return _fetch_public_channel_posts(
            channel, limit=limit, pages=pages, session=session, timeout=timeout,
        )
    except TelegramFetchError:
        from .telegram_history import authenticated_history_configured, fetch_authenticated_history

        if not authenticated_history_configured():
            raise
        return fetch_authenticated_history(channel, limit=limit, timeout=timeout)


def _fetch_public_channel_posts(
    channel: str,
    *,
    limit: int,
    pages: int,
    session: requests.Session | None,
    timeout: float,
) -> list[TelegramChannelPost]:
    client = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
    }
    handle = normalize_channel_handle(channel)
    collected: list[TelegramChannelPost] = []
    seen_ids: set[str] = set()
    before: str | None = None

    for _ in range(max(pages, 1)):
        request_url = _build_preview_request_url(handle, before=before)
        try:
            response = client.get(
                request_url,
                timeout=timeout,
                headers=headers,
                stream=True,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise TelegramFetchError(f"Failed to fetch Telegram channel preview: {request_url}") from exc

        try:
            body = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                body.extend(chunk)
                if len(body) > MAX_SIGNAL_BYTES:
                    raise TelegramFetchError("Telegram preview exceeds size limit")
            page_text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TelegramFetchError("Telegram preview must be valid UTF-8") from exc
        except requests.RequestException as exc:
            raise TelegramFetchError("Failed to read Telegram preview") from exc
        finally:
            response.close()
        page_posts = extract_channel_posts(page_text, channel=handle)
        if not page_posts:
            if not collected:
                raise TelegramFetchError(
                    "No readable public posts were returned by Telegram. "
                    "The channel may still exist but not expose its history on the web. "
                    "Configure authenticated history with python -m trading.telegram_login "
                    "to read it through a Telegram account."
                )
            break

        for post in page_posts:
            if post.message_id and post.message_id not in seen_ids:
                seen_ids.add(post.message_id)
                collected.append(post)
        if len(collected) >= limit:
            break

        oldest_id = min((post.message_id for post in page_posts), key=int)
        if before is not None and int(oldest_id) >= int(before):
            break
        before = oldest_id

    # Telegram renders each page oldest first; pages themselves arrive newest first.
    # Keep the latest bounded window, processed in chronological order.
    return sorted(collected, key=lambda post: int(post.message_id))[-limit:]


def extract_channel_posts(html: str, *, channel: str) -> list[TelegramChannelPost]:
    posts: list[TelegramChannelPost] = []
    for block in _MESSAGE_BLOCK_RE.finditer(html):
        body = block.group("body")
        text_match = _MESSAGE_TEXT_RE.search(body)
        if not text_match:
            continue

        raw_text = text_match.group("text")
        text = _html_to_text(raw_text)
        if not text:
            continue

        link_match = _MESSAGE_LINK_RE.search(body)
        date_match = _MESSAGE_DATE_RE.search(body)
        href = date_match.group("href") if date_match else ""
        published_at = date_match.group("datetime") if date_match else None
        post_ref = link_match.group("post") if link_match else ""
        message_id = post_ref.rsplit("/", 1)[-1] if post_ref else href.rstrip("/").rsplit("/", 1)[-1]
        if not message_id.isascii() or not message_id.isdigit() or len(message_id) > 20:
            continue
        url = href if href.startswith("http") else f"https://t.me{href}" if href else build_channel_preview_url(channel)
        posts.append(
            TelegramChannelPost(
                channel=channel,
                message_id=message_id,
                url=url,
                published_at=published_at,
                text=text,
            )
        )
    return posts


def fetch_signal_messages(
    channel: str = DEFAULT_TELEGRAM_CHANNEL_URL,
    *,
    limit: int | None = None,
    pages: int = 1,
    session: requests.Session | None = None,
    timeout: float = 10.0,
) -> list[ParsedTelegramSignal]:
    max_limit = limit if limit is not None else max(20, max(1, pages) * 25)
    parsed: list[ParsedTelegramSignal] = []
    seen_payloads: set[str] = set()
    for post in fetch_channel_posts(channel, limit=max_limit, pages=pages, session=session, timeout=timeout):
        try:
            signal = parse_signal_post(post)
        except SignalValidationError:
            continue
        if signal is not None:
            # Post and publisher IDs are transport identities, not order content.
            identity = {k: v for k, v in signal.payload.items()
                        if k not in {"id", "signal_id", "event_id", "source", "published_at"}}
            fingerprint = json.dumps(identity, sort_keys=True, ensure_ascii=True)
            if fingerprint not in seen_payloads:
                seen_payloads.add(fingerprint)
                parsed.append(signal)
    return parsed


def parse_signal_post(post: TelegramChannelPost) -> ParsedTelegramSignal | None:
    payload = parse_signal_text(post.text)
    if payload is None:
        return None

    if "source" in payload and payload["source"] != post.url:
        payload["content_source"] = payload["source"]
    payload["source"] = post.url
    if post.published_at and "published_at" not in payload and "timestamp" not in payload:
        payload["published_at"] = post.published_at
    signal = parse_signal_payload(payload)
    return ParsedTelegramSignal(post=post, payload=payload, signal=signal)


def parse_signal_text(text: str) -> dict[str, Any] | None:
    try:
        if len(text) > MAX_SIGNAL_BYTES or len(text.encode("utf-8")) > MAX_SIGNAL_BYTES:
            raise SignalValidationError("Signal text exceeds size limit")
    except UnicodeEncodeError as exc:
        raise SignalValidationError("Signal text must be valid Unicode") from exc
    normalized = text.strip()
    if not normalized:
        return None

    payload = _parse_json_signal(normalized)
    if payload is not None:
        return payload

    payload = _parse_labeled_signal(normalized)
    if payload is not None:
        return payload

    return None


def _parse_json_signal(text: str) -> dict[str, Any] | None:
    candidates = [text]
    fenced = _JSON_BLOCK_RE.search(text)
    if fenced:
        candidates.insert(0, fenced.group(1))

    inline_start = text.find("{")
    inline_end = text.rfind("}")
    if 0 <= inline_start < inline_end:
        candidates.append(text[inline_start : inline_end + 1])

    for candidate in candidates:
        try:
            payload = load_signal_json(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and str(payload.get("type", "")).strip():
            return payload
    return None


def _parse_labeled_signal(text: str) -> dict[str, Any] | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None

    header = _HEADER_RE.match(lines[0])
    if not header:
        return _parse_korean_signal(lines)

    kind = header.group("kind").upper()
    company_name = header.group("company").strip()
    ticker = header.group("ticker").strip().upper()
    payload: dict[str, Any] = {
        "type": "BUY" if kind == "NEW BUY" else kind,
        "ticker": ticker,
        "company_name": company_name,
        "market": _infer_market(ticker),
    }

    for line in lines[1:]:
        match = _LINE_RE.match(line)
        if not match:
            continue
        label = _normalize_label(match.group("label"))
        value = match.group("value").strip()
        _apply_labeled_field(payload, label, value)

    return payload if payload.get("type") else None


def _parse_korean_signal(lines: list[str]) -> dict[str, Any] | None:
    header = _KOREAN_HEADER_RE.fullmatch(lines[0])
    if not header:
        return None
    kind = header.group("kind")
    ticker = header.group("ticker").upper()
    payload: dict[str, Any] = {
        "type": "SELL" if kind == "매도" else "BUY",
        "ticker": ticker,
        "company_name": header.group("company").strip(),
        "market": _infer_market(ticker),
    }
    for index, line in enumerate(lines[1:], start=1):
        clean = re.sub(r"^[^\w]+", "", line)
        field = _KOREAN_FIELD_RE.fullmatch(clean)
        if field:
            _apply_labeled_field(payload, _KOREAN_FIELDS[field.group("label")], field.group("value"))
        elif clean.startswith("분할 매수") and payload["type"] == "BUY":
            allocation = _KOREAN_ALLOCATION_RE.match(clean)
            if allocation is None or "position_fraction" in payload:
                raise SignalValidationError("Unsupported or duplicate Korean position allocation")
            fraction = Decimal(allocation.group(1)) / 100
            if not 0 < fraction <= 1:
                raise SignalValidationError("Korean position allocation must be within (0, 100] percent")
            payload["position_fraction"] = float(fraction)
        elif clean == "매수 근거":
            payload["rationale"] = "\n".join(lines[index + 1:])
            break
    if kind == "신규 매수" and "position_fraction" not in payload:
        raise SignalValidationError("Korean new buys require an explicit initial slot allocation")
    return payload


def _apply_labeled_field(payload: dict[str, Any], label: str, value: str) -> None:
    if label in {"buy price", "entry price"}:
        if payload.get("type") == "SELL":
            payload["buy_price"] = _parse_number(value)
        else:
            payload["price"] = _parse_number(value)
    elif label in {"price", "sell price"}:
        payload["price"] = _parse_number(value)
    elif label == "target price":
        payload["target_price"] = _parse_number(value)
    elif label in {"stop loss", "stop-loss"}:
        payload["stop_loss"] = _parse_number(value)
    elif label == "buy score":
        score = _parse_number(value)
        token = _NUMBER_RE.search(value.replace("%", ""))
        if token is not None and score is not None:
            # Labeled Telegram numbers must not round a fractional score
            # into an integer before the schema validates it.
            try:
                exact = Decimal(token.group(0).replace(",", ""))
            except InvalidOperation as exc:
                raise SignalValidationError("Invalid integer value for 'buy_score'") from exc
            if not math.isfinite(score) or exact != Decimal(str(score)):
                raise SignalValidationError("Invalid integer value for 'buy_score'")
        payload["buy_score"] = score
    elif label == "rationale":
        payload["rationale"] = value
    elif label == "profit rate":
        payload["profit_rate"] = _parse_number(value, allow_percent=True)
    elif label == "sell reason":
        payload["sell_reason"] = value
    elif label == "event type":
        payload["event_type"] = value.upper()
    elif label in {"description", "event description"}:
        payload["event_description"] = value
    elif label == "source":
        payload["source"] = value
    elif label == "market":
        market = value.strip().upper()
        payload["market"] = market


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", " ", label.strip().lower())


def _parse_number(value: str, *, allow_percent: bool = False) -> float:
    value = re.sub(r"^[⬇⬆️\s$]+", "", value)
    match = _NUMBER_RE.match(value)
    if not match:
        raise SignalValidationError("Invalid labeled numeric value")
    remainder = value[match.end():]
    if remainder and (remainder[0] in ",.0123456789" or remainder[0] in "eE" or (remainder[0] == "%" and not allow_percent)):
        raise SignalValidationError("Invalid labeled numeric value")
    return float(match.group(0).replace(",", ""))


def _infer_market(ticker: str) -> str:
    return "KR" if ticker.isdigit() else "US"


def _html_to_text(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*<p[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line.strip()).strip()


__all__ = [
    "DEFAULT_TELEGRAM_CHANNEL_URL",
    "ParsedTelegramSignal",
    "TelegramChannelPost",
    "TelegramFetchError",
    "build_channel_preview_url",
    "extract_channel_posts",
    "fetch_channel_posts",
    "fetch_signal_messages",
    "normalize_channel_handle",
    "parse_signal_post",
    "parse_signal_text",
]
