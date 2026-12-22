"""Offline checks for the WordPress mini-cart, including the actual PHP-generated markup."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


@pytest.fixture(scope="module")
def cart_php():
    php = resolve_php_binary()
    if not php or subprocess.call([php, "-r", "exit(PHP_VERSION_ID < 80100 ? 1 : 0);"]):
        pytest.skip("PHP CLI 8.1+ required")
    return php


@pytest.mark.parametrize(
    "page", ["shop", "cart", "checkout", "order-pay", "order-received", "disabled", "admin"]
)
def test_minicart_render(cart_php, page):
    fixture = Path(__file__).with_name("azom_minicart_smoke.php")
    result = subprocess.run(
        [cart_php, "-d", "error_reporting=-1", "-d", "display_errors=stderr", str(fixture), page],
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert not result.stderr
    html = result.stdout.decode("utf-8")
    if page == "disabled":
        assert not html.strip()
    elif page == "admin":
        assert "Spara inställningar" in html and 'name="revision"' in html
        assert 'name="_wpnonce"' in html and "Förhandsvisning" in html
    else:
        assert html.count('id="azmc-open"') == html.count('id="azmc"') == 1
        config = json.loads(re.search(r'id="azmc-data">(.*?)</script>', html).group(1))
        assert config["readOnly"] == (page != "shop")
        assert config["auto"] == (page == "shop")
        assert config["lang"] == "da" and config["labels"]["pay"] == "Til betaling"


def test_minicart_interactions(cart_php):
    node = shutil.which("node")
    if (
        not node
        or subprocess.run(
            [node, "-e", "require('jsdom')"], capture_output=True, timeout=10
        ).returncode
    ):
        pytest.skip("Install jsdom 26 and Node.js 20+ for the DOM tests")
    subprocess.run(
        [node, str(Path(__file__).with_name("azom_minicart_ui.cjs")), cart_php],
        check=True,
        timeout=45,
    )
