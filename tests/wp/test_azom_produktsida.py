"""Offline checks for the dedicated product page plugin. No WordPress site required."""

import shutil
import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

PLUGIN = Path(__file__).parents[2] / "wordpress-plugin" / "azom-produktsida"


def test_product_page_rendering_and_cart_rules() -> None:
    php = resolve_php_binary()
    if not php:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([php, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("Azom Produktsida requires PHP 8.1+")
    for path in PLUGIN.rglob("*.php"):
        subprocess.run([php, "-l", str(path)], timeout=15, check=True, capture_output=True)
    fixture = Path(__file__).with_name("azom_produktsida_smoke.php")
    result = subprocess.run(
        [php, "-d", "error_reporting=-1", "-d", "display_errors=stderr", str(fixture)],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not result.stderr
    assert b"product page tests passed" in result.stdout


def test_product_mobile_images(tmp_path: Path) -> None:
    php = resolve_php_binary()
    if not php or subprocess.call(
        [php, "-r", "exit(PHP_VERSION_ID < 80100 || !function_exists('imagewebp') ? 1 : 0);"]
    ):
        pytest.skip("PHP CLI 8.1+ with GD and WebP support required")
    fixture = Path(__file__).with_name("azom_produktsida_images.php")
    result = subprocess.run(
        [
            php,
            "-d",
            "error_reporting=-1",
            "-d",
            "display_errors=stderr",
            str(fixture),
            str(tmp_path),
        ],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not result.stderr
    assert b"mobile image tests passed" in result.stdout


@pytest.mark.parametrize("filename", ["admin.js", "product.js", "terms.js"])
def test_product_javascript(filename: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    mode = "module" if filename == "terms.js" else "commonjs"
    subprocess.run(
        [node, "--check", "--input-type=" + mode],
        input=(PLUGIN / "assets" / filename).read_bytes(),
        check=True,
        timeout=15,
        capture_output=True,
    )


def test_product_browser_checks_require_explicit_live_run() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    script = str(Path(__file__).with_name("azom_produktsida_browser.cjs"))
    subprocess.run([node, "--check", script], timeout=10, capture_output=True, check=True)
    for args in ([], ["--live-azom-dk", "webkit", "1.5.0", "https://example.test/"]):
        trial = subprocess.run([node, script, *args], timeout=10, capture_output=True)
        assert trial.returncode != 0 and b"Use an approved live run" in trial.stderr


def test_product_interactions() -> None:
    node = shutil.which("node")
    if (
        not node
        or subprocess.run(
            [node, "-e", "require('jsdom')"], capture_output=True, timeout=10
        ).returncode
    ):
        pytest.skip("Install jsdom 26 and Node.js 20+ for the DOM tests")
    subprocess.run(
        [node, str(Path(__file__).with_name("azom_produktsida_ui.cjs"))], check=True, timeout=30
    )
