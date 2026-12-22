"""Offline contracts for the Danish search and buying guide integration."""

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

PLUGINS = Path(__file__).resolve().parents[2] / "wordpress-plugin"
GUIDE = PLUGINS / "azom-instruktioner" / "data"


@pytest.fixture(scope="module")
def php():
    binary = resolve_php_binary()
    if not binary:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([binary, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("PHP 8.1+ required")
    return binary


def run_contract(binary, scenario):
    fixture = Path(__file__).with_name("azom_dk_seo_smoke.php")
    command = [binary, "-d", "display_errors=stderr", "-d", "error_reporting=-1"]
    check_mb = subprocess.check_output(
        [binary, "-r", 'echo (int)extension_loaded("mbstring");'], timeout=10
    )
    if check_mb != b"1":
        if not (Path(binary).parent / "ext" / "php_mbstring.dll").is_file():
            pytest.skip("PHP mbstring required")
        command.extend(["-d", f"extension_dir={Path(binary).parent / 'ext'}"])
        command.extend(["-d", "extension=mbstring"])
    result = subprocess.run(
        [*command, str(fixture), scenario],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0 and not result.stderr, result.stderr.decode("utf-8")
    return result.stdout


@pytest.mark.parametrize(
    "scenario",
    [
        "payment", "shop", "feeds", "links", "pagination", "support",
        "catalog-search", "empty-search", "help", "recovery", "product-edit",
    ],
)
def test_discovery_rules(php, scenario):
    assert run_contract(php, scenario) == b"ok"


def test_editorial_coverage_and_guide_targets(php):
    data = json.loads(run_contract(php, "product"))
    products = data["products"]
    categories = data["categories"]
    assert len(products) >= 134 and len(categories) >= 18
    titles, descriptions = [], []
    for signature, title, description in products.values():
        assert re.fullmatch(r"[a-f0-9]{20}", signature)
        assert title and description
        assert not re.search(r"<|>|\[jgm|https?://|@\w|^Q AZOM", title + description)
        titles.append(title)
        descriptions.append(description)
    for row in categories.values():
        assert len(row) == 7 and all(row)
        titles.append(row[1])
        descriptions.append(row[2])
    for title, description in data["pages"].values():
        titles.append(title)
        descriptions.append(description)
    assert len(titles) == len(set(titles))
    assert len(descriptions) == len(set(descriptions))

    cars = json.loads((GUIDE / "biler.json").read_text(encoding="utf-8"))
    topics = json.loads((GUIDE / "vejledninger.json").read_text(encoding="utf-8"))
    anchors = {entry for group in topics["groups"].values() for entry in group["entries"]}
    guide = data["guide"]
    paths = [row[5] for row in categories.values()]
    paths += re.findall(r'href="https://azom.dk(/instruktioner/[^"]*)"', guide)
    for path in paths:
        url = urlsplit(path)
        assert url.path in {"/afspillere/", "/instruktioner/"}
        if url.query:
            assert parse_qs(url.query)["bil"][0] in cars
        if url.fragment.startswith("guide-"):
            assert url.fragment.removeprefix("guide-") in anchors
    for target in re.findall(r'href="#([^"]+)"', guide):
        assert guide.count(f'id="{target}"') == 1
    assert guide.count("<details") == 5
    assert "e-Manager" in guide and "MMI" in guide and "Ducato" in guide
