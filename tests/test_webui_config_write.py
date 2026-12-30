"""Safety properties of WebUI configuration updates, without broker access."""

import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from trading.file_lock import FileLock
from trading import yaml_compat as yaml
from webui.services import account_service


@pytest.fixture
def config(monkeypatch, tmp_path):
    path = tmp_path / "kis.yaml"
    path.write_text(
        "default_mode: demo\ndefault_unit_amount: 100\n"
        "default_unit_amount_usd: 10\n"
        "app_key: placeholder-key\napp_secret: placeholder-secret\n"
        "accounts:\n  - name: first\n    account: placeholder-one\n"
        "    app_secret: account-secret\n  - name: second\n    account: placeholder-two\n"
        "signal_strategy:\n  name: balance_split\n  split_count: 2\n  extra: keep\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(account_service, "CONFIG_PATH", path)
    monkeypatch.setattr(account_service, "EXAMPLE_CONFIG_PATH", tmp_path / "missing.yaml")
    monkeypatch.setattr(account_service, "_CONFIG_LOCK_PATH", tmp_path / "config.lock")
    monkeypatch.delenv("WEBUI_CONFIG_READ_ONLY", raising=False)
    return path


def assert_unchanged(path, before):
    assert path.read_bytes() == before
    assert not list(path.parent.glob(f".{path.name}.*.tmp"))


def assert_saved(path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["default_unit_amount"] == 200
    assert data["default_unit_amount_usd"] == 20
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    return data


def _process_update(path, lock_path, barrier, fields, queue):
    # Spawned interpreters do not inherit pytest's monkeypatches.
    account_service.CONFIG_PATH = Path(path)
    account_service._CONFIG_LOCK_PATH = Path(lock_path)
    original_load = account_service.load_config

    def slow_load():
        data = original_load()
        time.sleep(0.15)
        return data

    account_service.load_config = slow_load
    try:
        barrier.wait(timeout=10)
        account_service.update_config_fields(fields)
        queue.put(None)
    except BaseException as exc:
        queue.put(repr(exc))


def test_concurrent_threads_preserve_both_updates(config, monkeypatch):
    original_load = account_service.load_config
    barrier = threading.Barrier(2)

    def slow_load():
        data = original_load()
        time.sleep(0.15)
        return data

    monkeypatch.setattr(account_service, "load_config", slow_load)

    def update(fields):
        barrier.wait(timeout=10)
        return account_service.update_config_fields(fields)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(update, [
            {"default_unit_amount": "200"}, {"default_unit_amount_usd": "20"},
        ]))
    assert all(result["ok"] for result in results)
    assert_saved(config)


def test_concurrent_processes_preserve_both_updates(config):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    processes = [ctx.Process(target=_process_update, args=(
        str(config), str(account_service._CONFIG_LOCK_PATH), barrier, fields, queue,
    )) for fields in ({"default_unit_amount": "200"}, {"default_unit_amount_usd": "20"})]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
        assert [queue.get(timeout=2) for _ in processes] == [None, None]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
        queue.close()
    assert_saved(config)


def test_lock_timeout_does_not_touch_config(config, monkeypatch):
    before = config.read_bytes()
    real_lock = FileLock
    monkeypatch.setattr(account_service, "FileLock", lambda path, timeout: real_lock(path, timeout=0.1))
    with real_lock(account_service._CONFIG_LOCK_PATH, timeout=1):
        with pytest.raises(TimeoutError):
            account_service.update_config_fields({"default_unit_amount": "200"})
    assert_unchanged(config, before)


def test_replace_failure_cleans_temp_and_preserves_config(config, monkeypatch):
    before = config.read_bytes()

    def fail_replace(*args):
        raise OSError("injected replace failure")

    monkeypatch.setattr(account_service.os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected replace failure"):
        account_service.update_config_fields({"default_unit_amount": "200"})
    assert_unchanged(config, before)


def test_partial_write_failure_cleans_temp_and_preserves_config(config, monkeypatch):
    before = config.read_bytes()
    original = account_service.tempfile.NamedTemporaryFile

    class FailingWriter:
        def __init__(self, *args, **kwargs):
            self.handle = original(*args, **kwargs)

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def write(self, value):
            self.handle.write(value[:10])
            self.handle.flush()
            raise OSError("injected write failure")

    monkeypatch.setattr(account_service.tempfile, "NamedTemporaryFile", FailingWriter)
    with pytest.raises(OSError, match="injected write failure"):
        account_service.update_config_fields({"default_unit_amount": "200"})
    assert_unchanged(config, before)


def test_read_only_rejects_save_without_touching_config(config, monkeypatch):
    before = config.read_bytes()
    monkeypatch.setenv("WEBUI_CONFIG_READ_ONLY", "1")
    with pytest.raises(PermissionError):
        account_service.update_config_fields({"default_unit_amount": "200"})
    assert_unchanged(config, before)


@pytest.mark.parametrize("fields,strategy", [
    ({"default_unit_amount": "-1"}, None),
    ({"default_unit_amount_usd": "-0.1"}, None),
    ({"default_unit_amount_usd": "nan"}, None),
    ({"default_unit_amount_usd": "inf"}, None),
    ({"default_unit_amount_usd": "-inf"}, None),
    ({"default_unit_asset_percent": "100.01"}, None),
    ({"default_unit_asset_percent_usd": "101"}, None),
    ({"default_mode": "invalid"}, None),
    ({"default_unit_amount": "200"}, {"name": "unknown", "split_count": "2"}),
    ({"default_unit_amount": "200"}, {"name": "balance_split", "split_count": "0"}),
    ({"default_unit_amount": "200"}, {"name": "balance_split", "split_count": "-1"}),
])
def test_invalid_updates_leave_config_untouched(config, fields, strategy):
    before = config.read_bytes()
    with pytest.raises(ValueError):
        account_service.update_config_fields(fields, strategy)
    assert_unchanged(config, before)


def test_round_trip_preserves_unrelated_data_and_limits_editor(config):
    before = yaml.safe_load(config.read_text(encoding="utf-8"))
    result = account_service.update_config_fields(
        {"default_unit_amount": "200", "app_secret": "should-not-be-written"},
        {"name": "balance_split", "split_count": "3"},
    )
    after = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert after == before | {"default_unit_amount": 200, "signal_strategy": {
        "name": "balance_split", "split_count": 3, "extra": "keep",
    }}
    model = result["config"]
    assert {field["name"] for field in model["fields"]} == set(account_service.EDITABLE_TOP_LEVEL_FIELDS)
    assert set(model["strategy"]) == {"name", "split_count"}
    assert "placeholder-secret" not in str(model)
    assert "account-secret" not in str(model)
