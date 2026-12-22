"""Offline regression tests for the standalone Azom cart page."""

import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


@pytest.mark.parametrize("scenario", ["template", "options", "shipping", "actions"])
def test_cart_page(scenario):
    php = resolve_php_binary()
    if not php or subprocess.call([php, "-r", "exit(PHP_VERSION_ID < 80100 ? 1 : 0);"]):
        pytest.skip("PHP CLI 8.1+ required")
    fixture = Path(__file__).with_name("azom_cart_smoke.php")
    result = subprocess.run(
        [php, "-d", "error_reporting=-1", "-d", "display_errors=stderr", str(fixture), scenario],
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert not result.stderr
    assert result.stdout == b"ok"
