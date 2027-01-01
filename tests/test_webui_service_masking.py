"""Offline regression coverage for untrusted service display data."""
import asyncio
import json
import pytest
from dataclasses import dataclass

from webui.services import (account_service, activity_service, dry_run_service,
                            log_service, queue_service, readiness_service,
                            signal_service, telegram_service, trade_service)
from webui.services.masking import mask_text, safe_path_label

SECRET = "sensitive-short-value"
ACCOUNT = "12345678-01"
HOSTILE = f"{ACCOUNT} {SECRET} /home/alice/private/file"


def assert_safe(value):
    text = str(value)
    assert SECRET not in text
    assert ACCOUNT not in text
    assert "/home/alice" not in text


def test_masking_assignments_paths_and_private_keys(monkeypatch):
    monkeypatch.setenv("APP_SECRET", SECRET)
    text = f"prefix password=hunter2 {HOSTILE}\n-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\nBearer abcdefghijklmnop"
    result = mask_text(text, __import__('os').environ)
    assert_safe(result)
    assert "hunter2" not in result and "abcdefghijk" not in result and "abc\n" not in result
    assert "12345678" not in mask_text("12345678 01")
    assert SECRET not in safe_path_label(f"/tmp/{SECRET}.json")


def test_account_config_fields_and_filename(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SECRET", SECRET)
    path = tmp_path / f"{SECRET}.yaml"
    path.write_text(f"default_mode: demo\naccounts:\n  - account: '12345678'\n    name: '{HOSTILE}'\n    product: '01'\nsignal_strategy:\n  name: '{HOSTILE}'\n")
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    assert_safe(account_service.list_accounts())
    assert_safe(account_service.get_config_editor_model())
    path.write_text("accounts: [broken")
    assert not account_service.list_accounts()["ok"]


def test_queue_and_activity_corrupt_missing_and_display(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SECRET", SECRET)
    path = tmp_path / f"{SECRET}.json"
    assert queue_service.summarize_queue(path)["ok"]
    path.write_text(json.dumps([{"signal": {"company_name": HOSTILE}, "failure_message": HOSTILE}]))
    assert_safe(queue_service.summarize_queue(path))
    path.write_text("{bad")
    assert not queue_service.summarize_queue(path)["ok"]
    assert not activity_service.summarize_activity(path)["ok"]
    assert activity_service.summarize_activity(tmp_path / "missing")["ok"]


def test_signal_and_dry_run_mask_fields_and_errors(monkeypatch):
    monkeypatch.setenv("APP_SECRET", SECRET)
    payload = {"type": "BUY", "ticker": "AAPL", "market": "US", "price": 1, "company_name": HOSTILE}
    assert_safe(signal_service.parse_signal_input(payload))
    assert_safe(dry_run_service.simulate_dispatch(payload))
    assert_safe(signal_service.parse_signal_input({"type": HOSTILE, "ticker": "AAPL", "price": 1}))
    assert not signal_service.parse_signal_input("{broken")["ok"]


def test_log_masks_whole_key_and_handles_read_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SECRET", SECRET)
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    path = tmp_path / "logs" / f"{SECRET}.log"
    path.write_text(f"{HOSTILE}\n-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n")
    monkeypatch.setitem(log_service._ALLOWED_LOGS, "test", log_service.Path("logs") / path.name)
    result = log_service.tail_log("test")
    assert_safe(result)
    assert "abc" not in str(result)
    assert_safe(log_service.tail_log(HOSTILE))
    monkeypatch.setattr(log_service, "_open_log", lambda *a, **k: (_ for _ in ()).throw(OSError(HOSTILE)))
    assert_safe(log_service.tail_log("test"))
    assert not log_service.tail_log("test")["ok"]


def test_readiness_masks_values_and_failure(monkeypatch):
    import pubsub_readiness
    monkeypatch.setenv("APP_SECRET", SECRET)
    assert_safe(readiness_service.get_config_status({"GCP_PROJECT_ID": HOSTILE}))
    monkeypatch.setattr(pubsub_readiness, "check_pubsub_readiness", lambda: (_ for _ in ()).throw(RuntimeError(HOSTILE)))
    assert_safe(readiness_service.get_readiness_summary(run_live_check=True))


def test_telegram_masks_post_and_failure(monkeypatch):
    from trading import telegram_fetch
    monkeypatch.setenv("APP_SECRET", SECRET)
    @dataclass
    class Post:
        message_id: str = HOSTILE
        url: str = HOSTILE
        text: str = HOSTILE
    monkeypatch.setattr(telegram_fetch, "fetch_channel_posts", lambda *a, **k: [Post()])
    monkeypatch.setattr(telegram_fetch, "parse_signal_post", lambda p: None)
    assert_safe(telegram_service.preview_telegram(HOSTILE))
    def fail(*args, **kwargs):
        raise telegram_fetch.TelegramFetchError(HOSTILE)
    monkeypatch.setattr(telegram_fetch, "fetch_channel_posts", fail)
    assert_safe(telegram_service.preview_telegram(HOSTILE))


def test_trade_masks_nested_result_and_exception(monkeypatch):
    from trading.dispatch import DispatchResult, AccountDispatchResult
    monkeypatch.setenv("APP_SECRET", SECRET)
    class Dispatcher:
        def __init__(self, **kwargs): pass
        async def dispatch(self, signal):
            return DispatchResult("executed", HOSTILE, "BUY", "US", [AccountDispatchResult(HOSTILE, ACCOUNT, "executed", HOSTILE)])
    monkeypatch.setattr(trade_service, "TradeDispatcher", Dispatcher)
    result = asyncio.run(trade_service.dispatch_manual_order(action="BUY", ticker="AAPL", price=1, company_name=HOSTILE, force_dry_run=True))
    assert_safe(result)
    class Broken:
        def __init__(self, **kwargs): raise RuntimeError(HOSTILE)
    monkeypatch.setattr(trade_service, "TradeDispatcher", Broken)
    with pytest.raises(RuntimeError):
        asyncio.run(trade_service.dispatch_manual_order(action="BUY", ticker="AAPL", price=1, force_dry_run=True))


def test_config_secrets_not_repeated_in_labels(monkeypatch, tmp_path):
    path = tmp_path / "shortsecret.yaml"
    path.write_text("default_mode: demo\naccounts:\n  - account: '12345678'\n    app_secret: shortsecret\n    name: shortsecret\n    buy_amount_krw: 10000000\n")
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    result = account_service.list_accounts()
    assert "shortsecret" not in str(result)
    assert "12345678" not in str(result)


def test_oversized_and_unreadable_files(monkeypatch, tmp_path):
    path = tmp_path / "queue.json"
    path.write_bytes(b" " * (queue_service.MAX_QUEUE_BYTES + 1))
    assert not queue_service.summarize_queue(path)["ok"]
    opened = []

    def deny_open(self, *args, **kwargs):
        opened.append(self)
        raise PermissionError(HOSTILE)

    monkeypatch.setattr(type(path), "open", deny_open)
    queue_result = queue_service.summarize_queue(path)
    activity_result = activity_service.summarize_activity(path)
    assert opened == [path, path]
    assert not queue_result["ok"] and queue_result["error"]
    assert not activity_result["ok"] and activity_result["error"]
    assert_safe(queue_result)
    assert_safe(activity_result)


def test_multiline_yaml_secret():
    assert "shortsecret" not in mask_text("token: |\n  shortsecret\n  anothersecret\nnext: value\n")


def test_nested_multiline_yaml_secret():
    assert "shortprivate" not in mask_text("description: |\n  api_secret: |\n    shortprivate\n", {})
