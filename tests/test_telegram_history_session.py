"""Offline checks for authenticated Telegram configuration and session handling."""
import asyncio
import socket
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from trading import telegram_history as history, telegram_login as login
from trading.telegram_fetch import TelegramFetchError


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("network access is forbidden")
    monkeypatch.setattr(socket.socket, "connect", blocked)


@pytest.fixture
def settings(monkeypatch, tmp_path):
    path = tmp_path / "account.session"
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "secret-hash")
    monkeypatch.setenv("TELEGRAM_SESSION_PATH", str(path))
    return path


@pytest.mark.parametrize("key", history._CONFIG_KEYS)
@pytest.mark.parametrize("value", [None, "", "  "])
def test_missing_or_blank_settings(monkeypatch, settings, key, value):
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    with pytest.raises(TelegramFetchError, match="requires"):
        history.history_settings()


def test_settings_trim_and_expand_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_API_ID", " 12345 ")
    monkeypatch.setenv("TELEGRAM_API_HASH", " hash ")
    monkeypatch.setenv("TELEGRAM_SESSION_PATH", " ~/account.session ")
    assert history.history_settings() == (12345, "hash", tmp_path / "account.session")


@pytest.mark.parametrize("value", ["abc", "0", "-1", "+1", "1_0", "１２３", "2147483648", "9" * 5000])
def test_invalid_api_id(monkeypatch, settings, value):
    monkeypatch.setenv("TELEGRAM_API_ID", value)
    with pytest.raises(TelegramFetchError, match="positive integer"):
        history.history_settings()


@pytest.mark.parametrize("name", ["account.txt", "account.SESSION", "../account.session"])
def test_invalid_session_paths(monkeypatch, settings, name):
    monkeypatch.setenv("TELEGRAM_SESSION_PATH", str(settings.parent / name))
    with pytest.raises(TelegramFetchError):
        history.history_settings()


def test_symlinked_session_and_parent_rejected(monkeypatch, settings, tmp_path):
    target = tmp_path / "real.session"
    target.write_text("private")
    settings.symlink_to(target)
    with pytest.raises(TelegramFetchError, match="symlink"):
        history.history_settings()
    directory = tmp_path / "alias"
    directory.symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("TELEGRAM_SESSION_PATH", str(directory / "real.session"))
    with pytest.raises(TelegramFetchError, match="symlink"):
        history.history_settings()


def test_missing_and_directory_session(settings):
    with pytest.raises(TelegramFetchError, match="missing"):
        history.fetch_authenticated_history("valid_channel", limit=1, timeout=1)
    settings.mkdir()
    with pytest.raises(TelegramFetchError, match="missing"):
        history.fetch_authenticated_history("valid_channel", limit=1, timeout=1)


def test_unreadable_session_redacts_exception(monkeypatch, settings):
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    def denied(*args, **kwargs):
        raise PermissionError("secret-hash private-session")
    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(TelegramFetchError) as exc:
        history.fetch_authenticated_history("valid_channel", limit=1, timeout=1)
    assert "secret-hash" not in "".join(traceback.format_exception(exc.value))
    assert "private-session" not in "".join(traceback.format_exception(exc.value))


@pytest.mark.parametrize("session", ["", "  ", "not-a-valid-session"])
def test_invalid_session_fails_before_async(monkeypatch, settings, session):
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: session)
    monkeypatch.setattr(history.asyncio, "run", lambda *a: pytest.fail("started async work"))
    with pytest.raises(TelegramFetchError):
        history.fetch_authenticated_history("valid_channel", limit=1, timeout=1)


@pytest.mark.parametrize("handle", ["한글채널이름", "@", "ab", "joinchat", "share", "@bad@handle"])
def test_invalid_handle_fails_before_read(monkeypatch, settings, handle):
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("read session"))
    with pytest.raises(TelegramFetchError):
        history.fetch_authenticated_history(handle, limit=1, timeout=1)


def test_timeout_passed_and_traceback_redacted(monkeypatch, settings):
    settings.write_text("fake-session")
    monkeypatch.setattr(history, "StringSession", lambda value: object())
    async def fail(*args, **kwargs):
        raise TimeoutError("secret-hash fake-session")
    monkeypatch.setattr(history, "_read_history", fail)
    original = asyncio.wait_for
    seen = []
    def wait_for(awaitable, timeout):
        seen.append(timeout)
        return original(awaitable, timeout)
    monkeypatch.setattr(history.asyncio, "wait_for", wait_for)
    with pytest.raises(TelegramFetchError) as exc:
        history.fetch_authenticated_history("@valid_channel", limit=1, timeout=2.5)
    assert seen == [2.5]
    formatted = "".join(traceback.format_exception(exc.value))
    assert "secret-hash" not in formatted and "fake-session" not in formatted


def test_login_private_file_and_no_secrets(monkeypatch, settings, capsys):
    client = SimpleNamespace(start=AsyncMock(), disconnect=AsyncMock())
    monkeypatch.setattr(login, "TelegramClient", lambda *a, **kw: client)
    monkeypatch.setattr(login, "StringSession", lambda *a: SimpleNamespace(save=lambda: "session-secret"))
    asyncio.run(login._login())
    assert settings.read_text() == "session-secret"
    assert settings.stat().st_mode & 0o777 == 0o600
    assert "session-secret" not in capsys.readouterr().out
    client.disconnect.assert_awaited_once()


def test_login_exception_redacted(monkeypatch, settings):
    client = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("secret-hash session-secret")), disconnect=AsyncMock())
    monkeypatch.setattr(login, "TelegramClient", lambda *a, **kw: client)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(login._login())
    formatted = "".join(traceback.format_exception(exc.value))
    assert "secret-hash" not in formatted and "session-secret" not in formatted


def test_login_rejects_symlink_before_start(monkeypatch, settings, tmp_path):
    target = tmp_path / "real.session"
    target.write_text("existing")
    settings.symlink_to(target)
    monkeypatch.setattr(login, "TelegramClient", lambda *a, **kw: pytest.fail("started login"))
    with pytest.raises(TelegramFetchError, match="symlink"):
        asyncio.run(login._login())
    assert target.read_text() == "existing"
