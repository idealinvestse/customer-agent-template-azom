"""BH-12: lock timeouts raise typed ``LockTimeout``; only busy errors count as contention."""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path

import pytest

from ecom_ops.wp_ops import locks as wp_locks
from ecom_ops.wp_ops.locks import LockTimeout, advisory_file_lock, hold_site
from ecom_ops.wp_ops.staging_promotion import _hold_promotion_locks, _lock_timeout_guard


def test_hold_site_times_out_while_thread_holds_lock() -> None:
    site = "bh12-site"
    held = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with hold_site(site):
            held.set()
            release.wait(5)

    t = threading.Thread(target=_holder)
    t.start()
    assert held.wait(2)
    try:
        start = time.monotonic()
        with pytest.raises(LockTimeout) as exc, hold_site(site, timeout=0.2):
            pass
        assert time.monotonic() - start < 2
        assert exc.value.error_class == "unavailable"
        assert "låst av en annan körning" in str(exc.value)
    finally:
        release.set()
        t.join()
    with hold_site(site, timeout=0.5):
        pass


def test_promotion_lock_timeout_becomes_classified_failed_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion._PROMOTION_LOCK_TIMEOUT_S", 0.1)
    held = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with _hold_promotion_locks("bh12-key"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=_holder)
    t.start()
    assert held.wait(2)

    @_lock_timeout_guard
    def _guarded() -> object:
        with _hold_promotion_locks("bh12-key"):
            raise AssertionError("must not get the lock")

    try:
        res = _guarded()
    finally:
        release.set()
        t.join()
    assert res.ok is False
    assert res.data["error_class"] == "LockTimeout" and res.data["error_kind"] == "unavailable"
    assert res.data["executed"] is False
    assert "låst av en annan körning" in res.message


def test_file_lock_non_busy_oserror_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        import msvcrt

        def _boom(*_a: object, **_k: object) -> None:
            raise OSError(errno.EIO, "disk on fire")

        monkeypatch.setattr(msvcrt, "locking", _boom)
    else:
        import fcntl

        def _boom(*_a: object, **_k: object) -> None:
            raise OSError(errno.EIO, "disk on fire")

        monkeypatch.setattr(fcntl, "flock", _boom)
    with pytest.raises(OSError) as exc, advisory_file_lock(tmp_path / "x.lock", timeout_s=0.2):
        pass
    assert not isinstance(exc.value, LockTimeout)
    assert exc.value.errno == errno.EIO


def test_file_lock_busy_raises_lock_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        import msvcrt

        def _busy(*_a: object, **_k: object) -> None:
            raise OSError(errno.EACCES, "busy")

        monkeypatch.setattr(msvcrt, "locking", _busy)
    else:
        import fcntl

        def _busy(*_a: object, **_k: object) -> None:
            raise BlockingIOError(errno.EAGAIN, "busy")

        monkeypatch.setattr(fcntl, "flock", _busy)
    with pytest.raises(LockTimeout), advisory_file_lock(tmp_path / "y.lock", timeout_s=0.05):
        pass
    # raise_on_timeout=False still proceeds unlocked without raising.
    with advisory_file_lock(tmp_path / "y.lock", timeout_s=0.05, raise_on_timeout=False):
        pass


def test_is_busy_classification() -> None:
    assert wp_locks._is_busy(BlockingIOError())
    assert wp_locks._is_busy(OSError(errno.EACCES, "x"))
    assert not wp_locks._is_busy(OSError(errno.EIO, "x"))
    assert not wp_locks._is_busy(OSError(errno.ENOSPC, "x"))
