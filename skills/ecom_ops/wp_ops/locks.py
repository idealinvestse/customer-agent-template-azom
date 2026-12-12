"""In-process per-site locks and cross-platform advisory file locks for WordPress ops."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path

_LOCKS: dict[str, threading.Lock] = {}
_LOCK_GUARD = threading.Lock()
_MUTATION_LOCKS: dict[str, threading.Lock] = {}
_MUTATION_LOCK_GUARD = threading.Lock()
_SAFE_LOCK_PREFIX_RE = re.compile(r"[^A-Za-z0-9_-]+")

# errno values that mean "another holder has the lock" (never a real I/O fault).
_BUSY_ERRNOS = frozenset(
    {
        errno.EAGAIN,
        errno.EACCES,
        errno.EWOULDBLOCK,
        getattr(errno, "EDEADLK", errno.EAGAIN),
        getattr(errno, "EDEADLOCK", errno.EAGAIN),
    }
)


class LockTimeout(TimeoutError, BlockingIOError):
    """The lock stayed busy for the whole timeout (classified ``unavailable``).\r\n\r\n    Also a ``BlockingIOError`` so pre-existing ``except BlockingIOError`` callers keep working.\r\n    """

    error_class = "unavailable"

    def __init__(self, message: str = "Sajten är låst av en annan körning.") -> None:
        super().__init__(message)
        self.message = message


def _is_busy(exc: OSError) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    return exc.errno in _BUSY_ERRNOS or getattr(exc, "winerror", None) in {32, 33}


def site_lock(site_id: str) -> threading.Lock:
    """Return the process-local lock for ``site_id``."""
    with _LOCK_GUARD:
        lock = _LOCKS.get(site_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[site_id] = lock
        return lock


@contextlib.contextmanager
def hold_site(site_id: str, *, timeout: float | None = None) -> Iterator[None]:
    """Acquire ``site_lock(site_id)`` for the duration of the context.

    ``timeout=None`` blocks indefinitely (legacy behaviour); a number raises
    :class:`LockTimeout` once the lock stayed busy for that many seconds.
    """
    lock = site_lock(site_id)
    if timeout is None:
        lock.acquire()
    elif not lock.acquire(timeout=max(0.0, float(timeout))):
        raise LockTimeout()
    try:
        yield
    finally:
        lock.release()


def _chmod_quiet(path: Path, mode: int | None) -> None:
    if mode is None:
        return
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _acquire_posix_lock(fd: int, *, timeout_s: float, raise_on_timeout: bool) -> bool:
    """Acquire non-blocking POSIX ``fcntl.flock`` with bounded timeout.

    Only a busy lock counts as contention; any other ``OSError`` propagates.
    """
    import fcntl

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if not _is_busy(exc):
                raise
            if time.monotonic() >= deadline:
                if raise_on_timeout:
                    raise LockTimeout() from exc
                return False
            time.sleep(0.02)


@contextlib.contextmanager
def advisory_file_lock(
    lock_path: Path,
    *,
    timeout_s: float = 5.0,
    mode: int | None = None,
    raise_on_timeout: bool = True,
) -> Iterator[None]:
    """Cross-platform advisory exclusive file lock (``fcntl.flock`` / ``msvcrt.locking``).

    Raises :class:`LockTimeout` when the lock stays busy; other ``OSError`` propagate.
    """
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is not None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, mode)
        _chmod_quiet(path, mode)
        fh = os.fdopen(fd, "r+b")
    else:
        fh = path.open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() < 1:
                fh.write(b"\0")
                fh.flush()
            deadline = time.monotonic() + max(0.0, float(timeout_s))
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if not _is_busy(exc):
                        raise
                    if time.monotonic() >= deadline:
                        if raise_on_timeout:
                            raise LockTimeout() from exc
                        break
                    time.sleep(0.02)
        else:
            locked = _acquire_posix_lock(
                fh.fileno(),
                timeout_s=timeout_s,
                raise_on_timeout=raise_on_timeout,
            )
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        with contextlib.suppress(OSError):
            fh.close()


def _mutation_lock_path(key: str, *, lock_dir: Path | None = None) -> Path:
    """Return a path-safe cross-process lock file path for ``key``."""
    if lock_dir is None:
        from ecom_ops.wp_ops.config import data_dir_path

        base = data_dir_path() / "locks"
    else:
        base = Path(lock_dir)
    clean = str(key or "").strip() or "_default"
    prefix = _SAFE_LOCK_PREFIX_RE.sub("_", clean).strip("_")[:32] or "lock"
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]
    return base / f"{prefix}_{digest}.lock"


def mutation_lock(key: str) -> threading.Lock:
    """Return the process-local mutation lock for ``key`` (separate from ``site_lock``)."""
    clean_key = str(key or "").strip() or "_default"
    with _MUTATION_LOCK_GUARD:
        lock = _MUTATION_LOCKS.get(clean_key)
        if lock is None:
            lock = threading.Lock()
            _MUTATION_LOCKS[clean_key] = lock
        return lock


@contextlib.contextmanager
def hold_mutation_locks(
    *keys: str, timeout: float = 120.0, lock_dir: Path | None = None
) -> Iterator[None]:
    """Acquire shared in-process and cross-process mutation locks in sorted order.

    Must always be acquired outermost (before ``site_lock`` / ``ReviewPlans._locks``).
    Raises :class:`LockTimeout` if any lock cannot be acquired before ``timeout``.
    """
    ordered = sorted({str(k).strip() for k in keys if str(k or "").strip()})
    deadline = time.monotonic() + max(0.0, float(timeout))
    with contextlib.ExitStack() as stack:
        for key in ordered:
            lock = mutation_lock(key)
            remaining = max(0.0, deadline - time.monotonic())
            if not lock.acquire(timeout=remaining):
                raise LockTimeout()
            stack.callback(lock.release)
            file_remaining = max(0.0, deadline - time.monotonic())
            stack.enter_context(
                advisory_file_lock(
                    _mutation_lock_path(key, lock_dir=lock_dir),
                    timeout_s=file_remaining,
                    raise_on_timeout=True,
                )
            )
        yield


__all__ = [
    "LockTimeout",
    "advisory_file_lock",
    "hold_mutation_locks",
    "hold_site",
    "mutation_lock",
    "site_lock",
]
