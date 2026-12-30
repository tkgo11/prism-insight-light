"""Offline hostile input coverage across Telegram, schema and the safety gate."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from trading.schema import MAX_SIGNAL_BYTES, SignalValidationError, parse_signal_bytes
from trading.signal_safety import SignalSafetyConfig, SignalSafetyGate
from trading.telegram_fetch import TelegramChannelPost, TelegramFetchError, fetch_channel_posts, fetch_signal_messages, parse_signal_post


def post(text, id='1'):
    return TelegramChannelPost('test', id, f'https://t.me/test/{id}', None, text)


@pytest.mark.parametrize('raw, message', [
    (b'{"type":"BUY","ticker":"AAPL","price":1,"price":2}', 'Duplicate'),
    (b'{"type":"BUY","ticker":"AAPL","price":1,"extra":' + b'[' * 1100 + b'0' + b']' * 1100 + b'}', 'nested'),
    (b' ' * (MAX_SIGNAL_BYTES + 1), 'size'),
    (b'\xff', 'UTF-8'),
    (b'{"type":"BUY","ticker":"AAPL","price":1,"x":"\\ud800"}', 'Unicode'),
    (b'<html>error</html>', 'JSON'),
    (b'{"type":"BUY","ticker":"AAPL","price":"1,000"}', 'price'),
    (b'{"type":"BUY","ticker":"AAPL","price":"5%"}', 'price'),
    (b'{"type":"BUY","ticker":"AAPL","price":NaN}', 'price'),
    (b'{"type":"BUY","ticker":"AAPL","price":Infinity}', 'price'),
    (b'{"type":"BUY","ticker":"AAPL","price":-1}', 'price'),
    (b'{"type":"BUY","ticker":"AAPL","price":1,"quantity":-1}', 'quantity'),
    (b'{"type":"BUY","ticker":"AAPL","price":1,"quantity":0}', 'quantity'),
    (b'{"type":"BUY","price":1}', 'ticker'),
])
def test_invalid_bytes_fail_with_typed_error(raw, message):
    with pytest.raises(SignalValidationError, match=message):
        parse_signal_bytes(raw)


def test_unknown_fields_are_preserved_without_changing_order():
    signal = parse_signal_bytes(b'{"type":"BUY","ticker":"AAPL","price":100,"extra":{"note":"hello"}}')
    assert signal.price == 100 and signal.raw['extra'] == {'note': 'hello'}


@pytest.mark.parametrize('text', [
    '{"type":"BUY","ticker":"AAPL","price":NaN}',
    'Buy: Apple(AAPL)\nPrice: NaN (17%)',
    'Buy: Apple(AAPL)\nPrice: 1e3',
    'Buy: Apple(AAPL)\nPrice: 1,2',
    'Buy: Apple(AAPL)\nPrice: 100%',
    'Buy: Apple(AAPL)\nPrice: 100\nMarket: EU',
    '{"type":"BUY","ticker":"AAPL","price":1,"extra":' + '[' * 1100 + '0' + ']' * 1100 + '}',
    '\ud800',
])
def test_polling_skips_bad_posts_and_continues(text):
    with pytest.raises(SignalValidationError):
        parse_signal_post(post(text))
    with patch('trading.telegram_fetch.fetch_channel_posts', return_value=[post(text), post('{"type":"BUY","ticker":"AAPL","price":100}', '2')]):
        signals = fetch_signal_messages()
    assert [s.signal.price for s in signals] == [100]


def test_labeled_commas_and_percent_are_normalized():
    signal = parse_signal_post(post('Sell: Apple(AAPL)\nSell Price: 1,200 USD\nProfit Rate: +5%')).signal
    assert signal.price == 1200 and signal.profit_rate == 5


@pytest.mark.parametrize('timestamp, reason', [('1970-01-01T00:00:00Z', 'stale_signal'), ('2099-01-01T00:00:00Z', 'future_timestamp')])
def test_timestamp_gate_rejects_outliers_even_with_older_publish_time(timestamp, reason):
    signal = parse_signal_bytes(('{"type":"BUY","ticker":"AAPL","price":100,"timestamp":"' + timestamp + '"}').encode())
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    decision = SignalSafetyGate(SignalSafetyConfig(audit_enabled=False)).evaluate_received(signal, now=now, publish_time=now)
    assert decision.outcome == 'reject' and decision.reason == reason and decision.detail


def test_replayed_signal_with_different_ids_is_suppressed_in_batch():
    text = '{"type":"BUY","ticker":"AAPL","price":100,"signal_id":"one"}'
    replay = text.replace("one", "two")
    with patch('trading.telegram_fetch.fetch_channel_posts', return_value=[post(text, '1'), post(replay, '2')]):
        signals = fetch_signal_messages()
    assert [(s.post.message_id, s.signal.price) for s in signals] == [('1', 100)]


class Response:
    def __init__(self, data): self.data = data
    def raise_for_status(self): pass
    def iter_content(self, chunk_size):
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start:start + chunk_size]
    def close(self): pass


class Session:
    def __init__(self, data): self.data = data
    def get(self, *args, **kwargs): return Response(self.data)


@pytest.mark.parametrize('body, error', [(b'x' * (MAX_SIGNAL_BYTES + 1), 'size'), (b'\xff', 'UTF-8'), (b'<html>error</html>', 'No readable')])
def test_preview_rejects_bad_bodies(body, error, monkeypatch):
    for key in ('TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'TELEGRAM_SESSION_PATH'):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(TelegramFetchError, match=error):
        fetch_channel_posts(session=Session(body))


def test_hostile_post_id_is_not_used_for_pagination(monkeypatch):
    for key in ('TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'TELEGRAM_SESSION_PATH'):
        monkeypatch.delenv(key, raising=False)
    html = b'<div class="tgme_widget_message_wrap"><div data-post="test/not-a-number"><div class="tgme_widget_message_text">hello</div></div></div>'
    with pytest.raises(TelegramFetchError, match='No readable'):
        fetch_channel_posts(session=Session(html))
