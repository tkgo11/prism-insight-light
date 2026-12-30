"""Contract tests for the OS lock and durable rename helpers."""

from __future__ import annotations

import errno
import multiprocessing
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading import file_lock
from trading.file_lock import FileLock, fsync_parent_directory


def _hold_lock(path, pipe):
    with pipe:
        with FileLock(path, timeout=0):
            pipe.send("held")
            assert pipe.poll(15), "parent did not request release"
            assert pipe.recv() == "release"
        pipe.send("released")


@pytest.fixture
def held_in_another_process(tmp_path):
    path = tmp_path / "execution.lock"
    # Spawn opens the file in an independent interpreter without inheriting a lock.
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_hold_lock, args=(path, child))
    with parent, child:
        process.start()
        child.close()
        try:
            assert parent.poll(10), "child did not acquire the lock"
            assert parent.recv() == "held"

            def release():
                parent.send("release")
                assert parent.poll(5), "child did not release the lock"
                assert parent.recv() == "released"
                process.join(5)
                assert process.exitcode == 0

            yield path, release
        finally:
            if process.is_alive():
                process.terminate()
            process.join(5)


def test_nonblocking_lock_contends_across_processes(held_in_another_process):
    path, release = held_in_another_process
    with pytest.raises(TimeoutError, match="timed out acquiring file lock"):
        with FileLock(path, timeout=0):
            pytest.fail("acquired the lock while the child held it")

    release()
    with FileLock(path, timeout=0):
        pass


def test_positive_timeout_waits_for_another_process(held_in_another_process, monkeypatch):
    path, release = held_in_another_process
    waits = []

    def sleep_after_contention(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            release()
        time.sleep(seconds)

    monkeypatch.setattr(
        file_lock, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep_after_contention)
    )
    with FileLock(path, timeout=10):
        assert waits


def test_positive_timeout_does_not_acquire_after_deadline(tmp_path, monkeypatch):
    path = tmp_path / "execution.lock"
    now = 0

    def advance_clock(seconds):
        nonlocal now
        now += seconds
        if now >= 0.02:
            holder.__exit__(None, None, None)

    monkeypatch.setattr(
        file_lock, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance_clock)
    )
    with FileLock(path, timeout=0) as holder:
        with pytest.raises(TimeoutError, match="timed out acquiring file lock"):
            with FileLock(path, timeout=0.01):
                pytest.fail("acquired the lock after the deadline")

    assert now == pytest.approx(0.01)


def test_exception_in_body_releases_lock(tmp_path):
    path = tmp_path / "execution.lock"
    with pytest.raises(RuntimeError, match="body failed"):
        with FileLock(path, timeout=0):
            raise RuntimeError("body failed")

    with FileLock(path, timeout=0):
        pass


def test_sequential_uses_on_same_path(tmp_path):
    path = tmp_path / "execution.lock"
    for _ in range(2):
        with FileLock(path, timeout=0):
            assert path.is_file()


def test_lock_creates_missing_parent_directories(tmp_path):
    path = tmp_path / "runtime" / "nested" / "execution.lock"
    with FileLock(path, timeout=0):
        assert path.is_file()


@pytest.mark.parametrize("contents", [b"", b"existing lock\x00\xff\n"])
def test_lock_does_not_modify_existing_file(tmp_path, contents):
    path = tmp_path / "execution.lock"
    path.write_bytes(contents)
    with FileLock(path, timeout=0):
        pass
    assert path.read_bytes() == contents


def test_windows_lock_does_not_write_to_empty_file(tmp_path, monkeypatch):
    path = tmp_path / "execution.lock"
    path.touch()
    locking = Mock()
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(locking=locking, LK_NBLCK=2, LK_UNLCK=0)
    )
    monkeypatch.setattr(file_lock, "os", SimpleNamespace(name="nt", SEEK_END=os.SEEK_END))

    with FileLock(path, timeout=0):
        assert path.stat().st_size == 0

    assert [call.args[1:] for call in locking.call_args_list] == [(2, 1), (0, 1)]


def test_distinct_locks_in_same_process_contend(tmp_path):
    path = tmp_path / "execution.lock"
    with FileLock(path, timeout=0):
        with pytest.raises(TimeoutError, match="timed out acquiring file lock"):
            with FileLock(path, timeout=0):
                pytest.fail("a second lock entered the critical section")

    with FileLock(path, timeout=0):
        pass


def test_directory_fsync_is_a_noop_on_windows(tmp_path, monkeypatch):
    open_directory = Mock(side_effect=PermissionError("directory handles unavailable"))
    monkeypatch.setattr(file_lock, "os", SimpleNamespace(name="nt", open=open_directory))

    fsync_parent_directory(tmp_path / "ledger.json")

    open_directory.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory sync")
def test_directory_fsync_propagates_open_error(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    error = PermissionError(errno.EACCES, "cannot open directory", tmp_path)
    monkeypatch.setattr(os, "open", Mock(side_effect=error))

    with pytest.raises(PermissionError) as exc_info:
        fsync_parent_directory(path)

    assert exc_info.value is error


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory sync")
def test_directory_fsync_names_missing_parent(tmp_path):
    path = tmp_path / "missing" / "ledger.json"

    with pytest.raises(FileNotFoundError) as exc_info:
        fsync_parent_directory(path)

    assert exc_info.value.errno == errno.ENOENT
    assert os.fspath(path.parent) == exc_info.value.filename
