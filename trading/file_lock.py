"""Small cross-platform advisory file lock for local runtime state."""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from types import TracebackType
from typing import IO


class FileLock:
    """Hold an exclusive OS-backed lock for the lifetime of this context.

    A zero timeout makes one attempt. A positive timeout bounds retries
    after contention, and None waits indefinitely.
    """

    def __init__(self, path: Path, *, timeout: float | None = None):
        self.path = Path(path)
        self.timeout = timeout
        self._handle: IO[bytes] | None = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while True:
            try:
                self._acquire(handle)
                self._handle = handle
                return self
            except OSError as exc:
                if not self._is_contention_error(exc):
                    handle.close()
                    raise
                if deadline is None:
                    time.sleep(0.05)
                    continue
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.05, remaining))
                    if time.monotonic() < deadline:
                        continue
                handle.close()
                raise TimeoutError(f"timed out acquiring file lock: {self.path}")

    @staticmethod
    def _is_contention_error(exc: OSError) -> bool:
        if isinstance(exc, BlockingIOError):
            return True
        return exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}

    @staticmethod
    def _acquire(handle: IO[bytes]) -> None:
        if os.name == "nt":
            import msvcrt

            # The byte range may extend past EOF, including on an empty file.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def fsync_parent_directory(path: Path) -> None:
    """Persist an atomic rename's directory entry on POSIX.

    A file fsync before os.replace() protects the new bytes, but the rename
    itself may be lost across a sudden power failure without syncing the
    containing directory. On POSIX, errors opening or syncing that directory
    propagate to the caller. A missing parent raises FileNotFoundError with
    the directory path.

    On Windows this is a no-op because the POSIX directory-fsync interface
    is unavailable.
    """
    if os.name == "nt":
        return
    directory = Path(path).parent
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
