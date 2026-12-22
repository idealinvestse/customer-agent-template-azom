"""Offline queue regressions. All data, transport and WordPress functions are local fixtures."""

import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


def test_offline_runtime() -> None:
    php = resolve_php_binary()
    if (
        not php
        or int(subprocess.check_output([php, "-r", "echo PHP_VERSION_ID;"], timeout=10)) < 80100
    ):
        pytest.skip("PHP CLI 8.1+ required")
    modules = subprocess.check_output([php, "-m"], timeout=10).lower().splitlines()
    if not {b"mbstring", b"gd"}.issubset(modules):
        pytest.skip("Enable mbstring and GD for media regressions")
    result = subprocess.run(
        [php, "-d", "display_errors=stderr", str(Path(__file__).with_name("runtime.php"))],
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout.strip() == b"MEKEDE runtime checks passed"
    assert not result.stderr
