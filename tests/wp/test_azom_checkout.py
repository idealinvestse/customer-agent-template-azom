"""Offline tests for Azom checkout settings, Kustom and Klarna Payments."""

import shutil
import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


@pytest.fixture(scope="module")
def checkout_php():
    php = resolve_php_binary()
    if not php or subprocess.call([php, "-r", "exit(PHP_VERSION_ID < 80100 ? 1 : 0);"]):
        pytest.skip("PHP CLI 8.1+ required")
    return php


@pytest.mark.parametrize(
    "scenario",
    [
        "settings",
        "admin",
        "privacy",
        "links",
        "disabled",
        "returns",
        "passthrough",
        "checkout",
        "klarna",
        "invalid",
        "review",
    ],
)
def test_azom_checkout(checkout_php, scenario):
    fixture = Path(__file__).with_name("azom_checkout_smoke.php")
    result = subprocess.run(
        [
            checkout_php,
            "-d",
            "error_reporting=-1",
            "-d",
            "display_errors=stderr",
            str(fixture),
            scenario,
        ],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert not result.stderr
    assert result.stdout == b"ok"


def test_azom_checkout_sync():
    node = shutil.which("node")
    if (
        not node
        or subprocess.run(
            [node, "-e", "require('jsdom')"], capture_output=True, timeout=10
        ).returncode
    ):
        pytest.skip("Install jsdom 26 and Node.js 20+ for the DOM tests")
    subprocess.run(
        [node, str(Path(__file__).with_name("azom_checkout_sync.cjs"))], check=True, timeout=15
    )
