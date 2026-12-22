"""Offline contracts for the Danish installation guide and its Udesly footer."""

import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

PLUGIN = Path(__file__).resolve().parents[2] / "wordpress-plugin" / "azom-instruktioner"


def read_guide(name):
    return json.loads((PLUGIN / "data" / f"{name}.json").read_text(encoding="utf-8"))


def test_guide_catalogue_coverage_and_product_routes():
    cars = read_guide("biler")
    items = read_guide("produkter")
    skus = [item["sku"] for item in items.values() if item["sku"]]
    assert len(items) >= 99
    assert len(cars) >= 57
    assert len(skus) == len(set(skus))
    assert {str(i) for car in cars.values() for i in car["products"]} == set(items)
    for car in cars.values():
        assert car["title"] and car["terms"] and len(car["checks"]) >= 2
        assert car["type"] in {"radio", "skaerm", "dax3", "xp90", "hold"}
        assert car["products"] and len(car["products"]) == len(set(car["products"]))
    for key, item in items.items():
        path = urlsplit(item["path"])
        assert key.isdecimal() and item["name"] and item["variant"]
        assert not (path.scheme or path.netloc or path.query or path.fragment)
        assert path.path.startswith("/produkt/") and ".." not in path.path


def test_guide_keeps_incompatible_devices_separate():
    cars = read_guide("biler")
    items = read_guide("produkter")
    assert items["6717"]["sku"] == "102017-1-1"
    assert cars["volvo-xc60"]["type"] == cars["e-golf"]["type"] == "hold"
    assert cars["volvo-xc60"]["products"] == [6717]
    assert all(c["type"] == "hold" for c in cars.values() if 6717 in c["products"])
    assert cars["golf-7"]["type"] == "radio"
    assert "golf7" not in cars["e-golf"]["refs"]
    assert cars["dax3"]["type"] == "dax3"
    assert cars["xp90"]["type"] == "xp90"
    assert "MMI" in " ".join(cars["audi-b8"]["checks"])
    assert items["3334"]["sku"] == "103017"


def test_guide_references_are_reviewable_and_in_use():
    sources = read_guide("kilder")
    cars = read_guide("biler")
    assert {ref for car in cars.values() for ref in car["refs"]} == set(sources)
    for title, caption, href in sources.values():
        assert title and caption
        url = urlsplit(href)
        if href.startswith("/"):
            assert href.startswith("/wp-content/uploads/") and ".." not in href
            assert Path(url.path).suffix in {".jpg", ".jpeg", ".png", ".webp"}
        else:
            assert url.scheme == "https" and url.hostname
            assert not (url.username or url.password)


def test_guide_assets_are_available():
    assets = PLUGIN / "assets"
    for name in (
        "bilradio",
        "radio",
        "skaerm",
        "dax3",
        "xp90",
        "quadlock",
        "fakra",
        "dab",
        "kamera",
    ):
        image = (assets / f"{name}.webp").read_bytes()
        assert image[:4] == b"RIFF" and image[8:12] == b"WEBP"
    pdf = (assets / "azom-tjekliste.pdf").read_bytes()
    assert pdf.startswith(b"%PDF-") and b"/AcroForm" in pdf
    assert b"https://azom.dk/instruktioner/" in pdf


def test_handbook_sections_topics_and_references():
    book = read_guide("vejledninger")
    expected = {
        "kabler": "iso batteri can can-bil rat wifi",
        "kameraer": "bakkamera traadloest signal originalkamera frontkamera kamera-360",
        "lyd": "dab fm mikrofon mic-niveau lyd rca",
        "apps": "mobil navigation igo obd tpms",
        "system": "pin ur tema medier koeling nulstil",
        "autocamper": "xbo xbo-ramme xbo-tur",
    }
    topics = {}
    for group in book["groups"].values():
        assert group["title"] and group["icon"]
        assert set(topics).isdisjoint(group["entries"])
        topics.update(group["entries"])
    for key, names in expected.items():
        assert set(names.split()) <= book["groups"][key]["entries"].keys()
    assert {p for item in topics.values() for p in item["photos"]} == set(book["pictures"])
    assert {p for item in topics.values() for p in item["links"]} == set(book["resources"])
    for slug, item in topics.items():
        assert slug.isascii() and slug.replace("-", "").isalnum() and not slug.isdigit()
        assert item["title"] and item["intro"] and item["terms"]
        assert len(item["steps"]) >= 3 and all(item["steps"])
        assert slug not in item["see"] and set(item["see"]) <= topics.keys()
    for label, href in book["resources"].values():
        url = urlsplit(href)
        assert label and url.scheme == "https" and url.hostname
        assert not (url.username or url.password or url.path.lower().endswith(".apk"))
    assert "CAMERA IN" in " ".join(topics["bakkamera"]["steps"])
    for term in ("VIDEO OUT", "AMP", "AUTO ANT", "BACK"):
        assert term in topics["bakkamera"]["warning"]
    assert "CAN" in " ".join(topics["batteri"]["steps"])
    assert "255" in topics["mic-niveau"]["warning"]


def test_handbook_pictures_and_downloadable_manuals():
    assets = PLUGIN / "assets"
    book = read_guide("vejledninger")
    assert {"standard", "standard-2", "xbo", "plus"} <= book["manuals"].keys()
    for key, (title, language, original, summary) in book["manuals"].items():
        assert title and language and summary
        assert original.startswith("https://drive.google.com/")
        pdf = (assets / f"azom-{key}.pdf").read_bytes()
        assert pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:]
    assert {"can-guide", "rat-guide", "rca"} <= book["pictures"].keys()
    assert all(book["pictures"].values())
    rear_panels = {f"bag-{name}" for name in "abcde"}
    for key in rear_panels | book["pictures"].keys():
        picture = (assets / f"{key}.webp").read_bytes()
        thumb = (assets / f"{key}-small.webp").read_bytes()
        assert len(picture) > len(thumb) > 0
        for image in (thumb, picture):
            assert image[:4] == b"RIFF" and image[8:12] == b"WEBP"


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("azom_instruktioner_smoke.php", b"Guide and footer checks passed"),
        ("azom_instruktioner_catalog.php", b"Catalogue checks passed"),
        ("azom_instruktioner_console.php", b"Dashboard checks passed"),
    ],
)
def test_guide_wordpress_and_udesly_hooks(name, message):
    php = resolve_php_binary()
    if php is None:
        pytest.skip("PHP CLI required")
    info = subprocess.check_output(
        [php, "-r", 'echo PHP_VERSION_ID, " ", (int)class_exists("DOMDocument");'],
        timeout=10,
    )
    version, dom = map(int, info.split())
    if version < 80100 or not dom:
        pytest.skip("PHP 8.1+ with DOM is required for Udesly integration")
    fixture = Path(__file__).with_name(name)
    result = subprocess.run(
        [php, "-d", "error_reporting=-1", "-d", "display_errors=stderr", str(fixture)],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not result.stderr
    assert message in result.stdout
