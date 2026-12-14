"""Cross-process exclusive lock for JSONL append/purge coordination.

Writers (audit, telemetry, escalations) and purgers (retention) share one
lock file per JSONL file so a purge can never replace a file while an append
is in flight — or silently drop an event appended during the purge.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic as _monotonic


@contextmanager
def jsonl_file_lock(path: Path | str, *, timeout_s: float = 15.0) -> Iterator[None]:
    """Hold an exclusive OS file lock for ``<name>.lock`` beside ``path``."""
    target = Path(path)
    lock_path = target.parent / f"{target.name}.lock"
    if lock_path.is_symlink():
        raise OSError(f"Refusing symlinked JSONL lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    fh = os.fdopen(fd, "r+b")
    try:
        deadline: float | None = None
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    now = _monotonic()
                    if deadline is None:
                        deadline = now + max(0.1, float(timeout_s))
                    elif now >= deadline:
                        raise OSError(
                            f"Timed out acquiring JSONL lock: {lock_path}"
                        ) from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    now = _monotonic()
                    if deadline is None:
                        deadline = now + max(0.1, float(timeout_s))
                    elif now >= deadline:
                        raise OSError(
                            f"Timed out acquiring JSONL lock: {lock_path}"
                        ) from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def jsonl_lock_available(path: Path | str) -> bool:
    """Best-effort probe used by tests; never blocks."""
    try:
        with jsonl_file_lock(path, timeout_s=0.2):
            return True
    except OSError:
        return False


__all__ = ["jsonl_file_lock", "jsonl_lock_available"]
