"""Offline tests for the standalone Azom Tak WordPress plugin."""

import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


def test_azom_tak_receipts_and_settings() -> None:
    php = resolve_php_binary()
    if php is None:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([php, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("Azom Tak requires PHP 8.1+")
    fixture = Path(__file__).with_name("azom_tak_smoke.php")
    result = subprocess.run(
        [php, "-d", "error_reporting=-1", "-d", "display_errors=stderr", str(fixture)],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not result.stderr
    assert b"32 previews and validation passed" in result.stdout
