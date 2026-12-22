"""Offline browser smoke test. Run with PHP CLI and Playwright's Chromium."""

import argparse
import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

PLUGIN = Path(__file__).resolve().parents[2] / "wordpress-plugin" / "azom-instruktioner"
ORIGIN = "https://guide.test/"


def render_fixture(php):
    """Use the production HTML and only the checked-in reference catalogue."""
    fixture = Path(__file__).with_name("azom_instruktioner_smoke.php")
    fragment = subprocess.check_output(
        [php, str(fixture), "--render"], encoding="utf-8", timeout=15
    )
    marker = '<script id="azig-data" type="application/json">'
    start, body = fragment.split(marker)
    raw, end = body.split("</script>", 1)
    data = json.loads(raw)
    for name in ("biler", "produkter"):
        data[name] = json.loads((PLUGIN / "data" / f"{name}.json").read_text(encoding="utf-8"))
    data["produkter"]["3334"]["mmi"] = True
    payload = json.dumps(data).replace("<", r"\u003c")
    return (
        '<!doctype html><html lang="da"><meta charset="utf-8">'
        '<link rel="stylesheet" href="/plugin/assets/guide.css"><body>'
        f"{start}{marker}{payload}</script>{end}"
        '<script src="/plugin/assets/guide.js"></script></body></html>'
    )


def exercise(page, html):
    errors = []

    def serve(route):
        address = route.request.url
        path = urlsplit(address).path
        if not address.startswith(ORIGIN):
            route.abort()
        elif path == "/":
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif path.startswith("/plugin/assets/") and path == "/plugin/assets/" + Path(path).name:
            route.fulfill(path=PLUGIN / "assets" / Path(path).name)
        else:
            route.abort()

    page.route("**/*", serve)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(5000)
    find = page.locator

    def visit(suffix=""):
        page.goto(ORIGIN + suffix)
        find("#azig.ag-ready").wait_for()

    visit()
    # Text and background must switch together, also with normal motion settings.
    page.emulate_media(reduced_motion="no-preference")
    for group in find(".ag-groups button").all():
        group.click()
        assert group.evaluate("el => getComputedStyle(el).transitionProperty === 'none'")
    page.emulate_media(reduced_motion="reduce")
    search = find("#azig-search")
    labels = find("#azig-list [role=option] strong")
    for term in ("VW Golf 8", "Golf VIII", "102017-1-2"):
        search.fill(term)
        assert not labels.count(), term
    for term in ("102017", "102017-1", "102017-1-1", "103017"):
        search.fill(term)
        assert labels.count() == 1, term
        assert f"Varenr. {term}" in find("#azig-list").inner_text()
    for term, topic in (
        ("CAN-bus", "can"),
        ("bakkamera", "bakkamera"),
        ("delt billede", "signal"),
        ("DAB-Z", "dab"),
        ("DAB+", "dab"),
        ("CarPlay", "mobil"),
        ("Android Auto", "mobil"),
        ("PIN", "pin"),
        ("MIC SWITCH", "mikrofon"),
        ("TPMS", "tpms"),
    ):
        search.fill(term)
        assert labels.first.text_content() == find(f"#guide-{topic} summary > span").text_content()
        search.press("ArrowDown")
        search.press("Enter")
        assert find(f"#guide-{topic}[open]").is_visible(), term
        find("#azig-topic-search").fill(term)
        assert find(f"#guide-{topic}").is_visible(), term

    for suffix in (
        "?vare=6717",
        "?vare=3334",
        "?vare=4629",
        "?bil=e-golf",
        "?bil=volvo-xc60&vare=4629",
        "?vare=6717&vare=4629",
        "?bil[]=bmw-f",
        "?type=wrong",
    ):
        visit(suffix + "#guide-iso")
        if suffix == "?vare=4629":
            assert find("#azig-choices button:visible").count() == 2
        else:
            assert find("#azig-stop").is_visible(), suffix
        for selector in ("#stik", "#opsaetning", "#downloads", ".ag-columns"):
            assert find(selector).is_hidden(), (selector, suffix)
    visit("?bil[]=bmw-f")
    search.fill("103017")
    search.press("Enter")
    assert "bil%5B" not in page.url and "vare=3334" in page.url
    page.reload()
    find("#azig.ag-ready").wait_for()
    assert find("#azig-stop").is_visible()
    visit("?bil=bmw-f&type=radio")
    assert find("#azig-skaerm").is_visible() and find("#azig-radio").is_hidden()
    find("[data-device=radio]").click()
    assert find("#azig-model").is_hidden()
    visit("#guide-bakkamera")
    find("#guide-bakkamera[open]").wait_for()
    for width in (320, 390, 768, 1024, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    for layout in ("a", "b", "c", "d", "e"):
        find(f"[data-layout=bag-{layout}]").click()
        page.wait_for_function("document.querySelector('.ag-diagram img').naturalWidth > 0")
        assert find("[data-port]").count() == 8
        for port in find("[data-port]").all():
            port.click()
            assert page.evaluate("""() => {
                const marker = document.querySelector('.ag-marker').getBoundingClientRect();
                const image = document.querySelector('.ag-diagram img').getBoundingClientRect();
                const link = document.querySelector('.ag-port-info a');
                return marker.left >= image.left && marker.right <= image.right &&
                    marker.top >= image.top && marker.bottom <= image.bottom &&
                    !!document.querySelector(link.hash);
            }""")
    assert not errors, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--php", default="php")
    parser.add_argument("--chromium")
    args = parser.parse_args()
    markup = render_fixture(args.php)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        try:
            exercise(browser.new_page(reduced_motion="reduce"), markup)
        finally:
            browser.close()
    print("Guide browser checks passed")
