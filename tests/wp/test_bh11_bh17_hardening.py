"""BH-11 atomic writes + BH-17 bridge open-permission build check (mock/synthetic only)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from ecom_ops.wp_ops import file_transport as ft

_ROOT = Path(__file__).resolve().parents[2]


def _load_builder():
    spec = importlib.util.spec_from_file_location("bh_build_bridge", _ROOT / "bin" / "build-wp-bridge-plugin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_atomic_write_failure_keeps_original(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_bytes(b"ORIGINAL")

    def boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        ft.atomic_write_bytes(target, b"NEW")
    assert target.read_bytes() == b"ORIGINAL"
    assert [p.name for p in tmp_path.iterdir()] == ["a.txt"]  # temp cleaned up


def test_atomic_write_calls_fsync(tmp_path, monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    ft.atomic_write_bytes(tmp_path / "b.txt", b"x")
    assert calls
    assert (tmp_path / "b.txt").read_bytes() == b"x"


def test_backup_once_preserves_first(tmp_path):
    target = tmp_path / "c.txt"
    target.write_bytes(b"v1")
    ft.write_backup_once(target)
    target.write_bytes(b"v2")
    ft.write_backup_once(target)
    assert (tmp_path / "c.txt.azom-bak").read_bytes() == b"v1"


def test_open_permission_callback_fails_check(tmp_path):
    builder = _load_builder()
    plugin = tmp_path / "azom-ops-bridge"
    plugin.mkdir()
    (plugin / "x.php").write_text(
        "<?php\nif (!defined('ABSPATH')) { exit; }\n"
        "register_rest_route('a/v1','/x',['permission_callback' => '__return_true']);\n",
        encoding="utf-8",
    )
    # Bypass the required-file gate by calling the scan regex directly plus full validation on real tree.
    assert builder._OPEN_PERMISSION_RE.search((plugin / "x.php").read_text(encoding="utf-8"))
    assert not builder._OPEN_PERMISSION_RE.search("'permission_callback' => [__CLASS__, 'authorize']")


def test_real_bridge_passes_check():
    builder = _load_builder()
    assert builder.validate_plugin_source()["ok"] is True
