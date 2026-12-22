"""Offline storefront checks with synthetic WordPress data. All requests are intercepted."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from ecom_ops.integrations.wp.local_runtime import resolve_local_runtime, runtime_dir_from_env

ROOT = Path(__file__).resolve().parents[2] / "wordpress-plugin"
PLUGIN = ROOT / "azom-site-azom-dk" / "assets"
PRODUCT = ROOT / "azom-produktsida" / "assets"
ORIGIN = "https://shop.test"
WP = Path(__file__).with_name("azom_storefront_smoke.php")
HEROES = [
    "background.jpg",
    "background-768x749.jpg",
    "background-1024x998.jpg",
    "background-1536x1498.jpg",
    "background-2048x1997.jpg",
]
SIZES = [
    (360, 1, 1),
    (390, 2, 3),
    (426, 1, 1),
    (427, 1, 2),
    (767, 1.5, 3),
    (768, 2, 4),
    (1024, 1, 2),
    (1025, 1, 3),
    (1440, 1, 3),
    (1536, 1, 3),
    (1537, 1, 4),
    (1920, 1, 4),
    (2048, 1, 4),
    (2049, 1, 0),
]

# Minimal layout constraints from the supported export. The plugin and product
# scripts, the mini-cart dialog rules and WordPress's HTML filter run unchanged.
THEME = """
* { box-sizing:border-box } body { margin:0 }
.nav02 {position:fixed; top:0; z-index:2; height:56px; width:100%; display:flex; background:white}
.logo-link {display:flex} .logo_image_2 {opacity:0;width:0;height:0}
.test-drawer {position:fixed; left:0; width:100%; visibility:hidden; overflow:hidden}
.dropdown_toggle.bilmerke {padding-left:40px; background-position:10px 50%; background-size:24px 24px}
.nav02_link.spillere,.nav02_link.tilbehor {display:block; width:100%; margin-left:20px}
.nav02_link.tilbehor {margin-right:140px}
@media(max-width:479px) { .dropdown_toggle.bilmerke {background-size:auto} }
@media(max-width:991px) { .logo-link{display:none} }
.h01{height:80vh; background-image:url('/foreign.jpg'); background-size:cover}
.collection-item__card-product { width:min(92vw,325px); opacity:0 }
.wrapper-image__img { display:block; width:100%; height:100% }
.c11 { background-image:url('/steps.jpg'); height:220px }
.t06_avatar { background-image:url('/author.jpg'); height:100px }
.bottom_newsletter_signup { background-image:url('/newsletter.jpg'); height:200px }
.space { height:2900px }
.ag-diagram-sheet { display:block; position:relative; height:220px; width:310px }
.ag-marker { position:absolute; width:20px; height:20px }
#azp-product {width:min(94vw,640px); margin:70px auto} .azp-thumbs a {height:44px}
"""
NAV = """
<nav data-duration="400" data-w-id="nav" class="nav02 w-nav">
 <a href="/" class="logo-link"><img class="logo_image_2" src="/icon.svg" alt="">
 <img width="120" class="logo-image" src="/logo.svg" alt="Azom"></a>
 <a id="next" href="/product">Produkt</a>
 <div class="test-drawer">
  <div class="dropdown_toggle bilmerke">VÆLG BILMÆRKE</div>
  <a class="nav02_link spillere">BILRADIOER</a>
  <a class="nav02_link tilbehor">TILBEHØR</a>
 </div>
 <button id="azmc-open" onclick="document.getElementById('azmc').showModal()">Kurv</button>
</nav>
<dialog id="azmc" style="--azmc-width:380px"><button autofocus>Luk</button></dialog>
"""
HOME = (
    NAV
    + """
<div class="h01 header_1_container-copy"></div><div class="space"></div>
<div class="collection-item__card-product" data-w-id="decorative" style="opacity:0">
<a href="/product" class="card-product_wrapper-image">
<img src="https://azom.dk/wp-content/uploads/test.jpg" class="wrapper-image__img" alt="Radio">
</a></div>
<div class="c11"><button>Trin</button></div>
<div class="t06_slider w-slider" data-duration="500" data-easing="ease-in-quad"><div class="t06_avatar"></div></div>
<div class="bottom_newsletter_signup"></div><div class="space"></div>
"""
)
PHOTO = (
    NAV
    + """
<section class="azp" id="azp-product" lang="da">
 <span class="azp-price">DKK 100</span>
 <div class="azp-gallery">
  <div class="azp-photo"><img class="azp-main-img" src="/one.jpg" width="600" height="400" alt="A"></div>
  <button data-turn="1">Frem</button><a class="azp-zoom" href="/full.jpg">Zoom</a>
  <span class="azp-count">1 / 3</span>
  <div class="azp-thumbs">
   <a data-photo="/one.jpg" href="/full.jpg" data-alt="A">A</a>
   <a data-photo="/two.jpg" href="/larger.jpg" data-alt="B">B</a>
   <a data-photo="/three.jpg" href="/big.jpg" data-alt="C">C</a>
  </div>
  <dialog class="azp-dialog"><button class="azp-dismiss">Luk</button><img alt=""></dialog>
 </div>
</section>
"""
)
GUIDE = (
    NAV
    + """
<div id="azig"><div class="ag-diagram-sheet">
<img src="/one.jpg" alt="Diagram" width="300" height="200"><span class="ag-marker"></span>
</div></div>
"""
)
GUIDE_START = (
    NAV
    + """
<div id="azig">
  <div class="ag-hero">
    <div class="ag-hero-copy">
      <h1>Montering</h1>
      <div class="ag-finder ag-interactive"><div class="ag-searchbox">
        <input type="search" aria-label="Test">
      </div></div>
      <div class="ag-quick ag-interactive"><button>Volvo</button><button>Golf</button></div>
    </div>
  </div>
  <nav class="ag-nav"><a href="#help">Montering</a></nav>
  <div class="ag-columns">
    <div id="help" class="ag-work">Vejledning</div>
    <div class="ag-aside ag-interactive"><h2>Vælg enhed</h2><button>Radio</button></div>
  </div>
</div>
<script>
const y = () => document.querySelector('.ag-nav').getBoundingClientRect().top;
const work = () => document.querySelector('.ag-work').getBoundingClientRect().top;
const before = y();
const workBefore = work();
const visible = getComputedStyle(document.querySelector('.ag-finder')).visibility;
if (location.pathname === '/start') document.querySelector('#azig').classList.add('ag-ready');
window.guideCheck = {before, after:y(), workBefore, workAfter:work(), visible};
</script>
"""
)


def render(runtime, directory, html, **page):
    fixture = {
        "html": html,
        "directory": str(directory),
        "media": {
            1: {
                "file": "test.jpg",
                "width": 1200,
                "height": 800,
                "sizes": {
                    "medium": {"file": "test-300.jpg", "width": 300, "height": 200},
                    "large": {"file": "test-600.jpg", "width": 600, "height": 400},
                },
            }
        },
        **page,
    }
    data = json.loads(
        subprocess.check_output(
            [runtime["php_path"], str(WP), runtime["wordpress_path"]],
            input=json.dumps(fixture).encode(),
            timeout=12,
        )
    )
    links = "".join(
        f'<link rel="preload" href="{link["href"]}" media="{link["media"]}" as="image" fetchpriority="high">'
        for link in data["preloads"]
    )
    css = "".join(
        [
            THEME,
            (ROOT / "azom-instruktioner/assets/guide.css").read_text(encoding="utf-8"),
            (ROOT / "azom-minicart/assets/cart.css").read_text(encoding="utf-8"),
            (PRODUCT / "product.css").read_text(encoding="utf-8"),
            (PLUGIN / "store.css").read_text(encoding="utf-8"),
            *data["inline"],
        ]
    )
    js = '<script src="/product.js"></script>' if page.get("product") else ""
    js += "".join(f'<script src="{s}"></script>' for s in data["scripts"])
    body = 'class="home"' if page.get("front") else ""
    doc = (
        '<!doctype html><html lang="da"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<script>addEventListener("pagereveal",e=>window.hasTransition=!!e.viewTransition);</script>'
        f"<script id='test-viewport'>{data['head'][0]}</script>{links}<style>{css}</style></head>"
        f"<body {body}>{data['html']}{js}</body></html>"
    )
    return doc.replace("https://azom.dk", ORIGIN)


def load(page, docs, url="/"):
    requests, pending, errors = [], {}, []
    image = '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400"><rect width="100%" height="100%"/></svg>'

    def serve(route):
        address = route.request.url
        path = urlsplit(address).path
        requests.append(path)
        if not address.startswith(ORIGIN + "/"):
            errors.append("Unexpected origin")
            route.abort()
        elif path in docs:
            route.fulfill(content_type="text/html; charset=utf-8", body=docs[path])
        elif path == "/product.js":
            route.fulfill(path=PRODUCT / "product.js")
        elif path == "/plugin/assets/photos.js":
            route.fulfill(path=PLUGIN / "photos.js")
        elif path == "/slow.jpg":
            pending["slow"] = route
        elif path in ("/broken.jpg", "/missing.jpg", "/expired.webp"):
            route.fulfill(status=404, content_type="text/plain", body="missing")
        elif path == "/two.jpg":
            route.fulfill(
                content_type="image/svg+xml", body=image.replace('height="400"', 'height="980"')
            )
        elif path.endswith((".jpg", ".svg")):
            route.fulfill(content_type="image/svg+xml", body=image)
        else:
            route.abort()

    page.route("**/*", serve)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(5000)
    page.goto(ORIGIN + url)
    return requests, pending, errors


def exercise_expired_card(browser, docs):
    page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
    requests, _, errors = load(page, docs, "/expired")
    page.wait_for_function(
        """() => {
            const img = document.querySelector('.azdk-card img');
            return img.complete && img.naturalWidth && img.currentSrc.endsWith('/working.jpg');
        }"""
    )
    assert requests.count("/expired.webp") == 1 and requests.count("/working.jpg") == 1
    assert not errors
    page.close()


def exercise_home(browser, docs, width, scale, hero, reduced=False, scripts=True):
    page = browser.new_page(
        viewport={"width": width, "height": 844},
        device_scale_factor=scale,
        java_script_enabled=scripts,
        reduced_motion="reduce" if reduced else "no-preference",
        service_workers="block",
    )
    requests, _, errors = load(page, docs)
    find = page.locator
    expected = "/wp-content/uploads/2026/01/" + HEROES[hero]
    chosen = [f for f in requests if "background" in f or "foreign" in f]
    assert chosen == [expected], (width, scale, chosen)
    background = find(".h01").evaluate("el=>getComputedStyle(el).backgroundImage")
    assert expected in background and ("10, 43, 60" in background) == (width <= 479), background
    assert find(".nav02").get_attribute("data-w-id") == "nav"
    assert find(".nav02").get_attribute("data-duration") == ("0" if reduced and scripts else "190")
    if width <= 991:
        assert find(".bilmerke").evaluate("el=>getComputedStyle(el).backgroundSize") == "24px 24px"
        assert find(".test-drawer").evaluate(
            """box => [...box.querySelectorAll('.nav02_link')].every(a => {
                const bounds = a.getBoundingClientRect();
                return bounds.left === 20 && bounds.right === box.clientWidth - 20;
            })"""
        )
    assert find(".t06_slider").get_attribute("data-duration") == (
        "0" if reduced and scripts else "260"
    )
    assert (
        find(".collection-item__card-product").evaluate("el=>getComputedStyle(el).opacity") == "1"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    backgrounds = {"/steps.jpg", "/newsletter.jpg", "/author.jpg"}
    if scripts:
        assert not backgrounds.intersection(requests), requests
    else:
        assert backgrounds.issubset(requests), requests
    before = find("#next").bounding_box()["x"]
    layout_y = find(".c11").evaluate("e => e.getBoundingClientRect().top + scrollY")
    page.evaluate(
        "scrollBy(0,document.querySelector('.collection-item__card-product').getBoundingClientRect().top-innerHeight*.8)"
    )
    page.wait_for_function("document.querySelector('.wrapper-image__img').naturalWidth > 0")
    if scripts:
        page.wait_for_function("document.querySelectorAll('.azdk-near').length===3")
        page.wait_for_function(
            "performance.getEntriesByName(location.origin+'/newsletter.jpg').length"
        )
        assert backgrounds.issubset(requests), requests
        assert bool(find(".azdk-arrive").count()) == (not reduced)
    assert (
        abs(find(".c11").evaluate("e => e.getBoundingClientRect().top + scrollY") - layout_y) <= 1
    )
    assert abs(find("#next").bounding_box()["x"] - before) <= 1
    image = find(".wrapper-image__img")
    assert not image.evaluate("el=>el.currentSrc.endsWith('/test.jpg')") or scale > 1
    if width >= 992 and page.evaluate("CSS.supports('animation-timeline:scroll()')"):
        page.wait_for_function(
            "opacity=>Number(getComputedStyle(document.querySelector('.logo_image_2')).opacity)===opacity",
            arg=0 if reduced else 1,
        )
    if scripts and width == 1440:
        image.hover()
        if reduced:
            assert image.evaluate("e=>getComputedStyle(e).transform") == "none"
        else:
            page.wait_for_function(
                "getComputedStyle(document.querySelector('.wrapper-image__img')).transform.startsWith('matrix(1.025')"
            )
        find("#azmc-open").press("Enter")
        page.wait_for_selector("dialog[open]")
        page.keyboard.press("Escape")
        page.wait_for_function(
            "getComputedStyle(document.querySelector('#azmc')).display === 'none'"
        )
        assert page.evaluate("document.activeElement.id === 'azmc-open'")
        page.evaluate(
            "() => {const d=document.querySelector('#azmc');d.showModal();d.close();d.showModal()}"
        )
        page.wait_for_selector("dialog[open]")
        page.keyboard.press("Escape")
        page.wait_for_function(
            "getComputedStyle(document.querySelector('#azmc')).display === 'none'"
        )
        find("#next").click()
        page.wait_for_url(ORIGIN + "/product")
        if browser.browser_type.name == "chromium":
            page.wait_for_function("typeof window.hasTransition === 'boolean'")
            assert page.evaluate("hasTransition") == (not reduced)
        page.go_back()
        assert page.url == ORIGIN + "/"
    assert not errors, errors
    page.close()


def exercise_guide_startup(browser, docs):
    for width in (360, 390, 768, 991, 992, 1440):
        page = browser.new_page(viewport={"width": width, "height": 844}, service_workers="block")
        _, _, errors = load(page, docs, "/start")
        metrics = page.evaluate("window.guideCheck")
        assert metrics["visible"] == "hidden"
        assert abs(metrics["after"] - metrics["before"]) < 1, (width, metrics)
        assert abs(metrics["workBefore"] - metrics["workAfter"]) < 1, (width, metrics)
        assert page.locator(".ag-finder").is_visible()
        assert page.locator(".ag-quick").evaluate("el=>getComputedStyle(el).display") == "flex"
        assert page.locator("#azig").evaluate("el=>getComputedStyle(el).paddingTop") == (
            "127px" if width < 992 else "141px"
        )
        page.goto(ORIGIN + "/fallback")
        assert page.locator(".ag-finder").evaluate("el=>getComputedStyle(el).display") == "none"
        assert page.locator(".ag-aside").evaluate("el=>getComputedStyle(el).display") == "none"
        assert page.locator("#help").is_visible()
        assert not errors, errors
        page.close()


def exercise_delayed_script(browser, docs):
    """A cache plugin may postpone the head script until after DOMContentLoaded."""
    page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
    head, tail = docs["/"].split("<script id='test-viewport'>", 1)
    script, body = tail.split("</script>", 1)
    _, _, errors = load(page, {"/": head + body})
    page.add_script_tag(content=script)
    assert page.locator("html.azdk-defer").count() == 1
    page.locator(".c11").scroll_into_view_if_needed()
    page.wait_for_selector(".c11.azdk-near")
    assert "steps.jpg" in page.locator(".c11").evaluate("e=>getComputedStyle(e).backgroundImage")
    page.reload()
    page.evaluate("window.IntersectionObserver=undefined")
    page.add_script_tag(content=script)
    assert not page.locator("html.azdk-defer").count()
    assert "steps.jpg" in page.locator(".c11").evaluate("e=>getComputedStyle(e).backgroundImage")
    assert not errors, errors
    page.close()


def exercise_photos(browser, docs, reduced):
    page = browser.new_page(
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce" if reduced else "no-preference",
        has_touch=True,
        service_workers="block",
    )
    requests, pending, errors = load(page, docs, "/product")
    find = page.locator
    page.evaluate("""() => {
        window.animations = [];
        const animate = Element.prototype.animate;
        Element.prototype.animate = function(frames, options) {
            if (this.matches('img')) animations.push([this.alt,options.duration]);
            return animate.call(this,frames,options);
        };
    }""")
    main = find(".azp-main-img")
    height = find(".azp-photo").bounding_box()["height"]
    page.set_viewport_size({"width": 768, "height": 844})
    wide_height = find(".azp-photo").bounding_box()["height"]
    page.set_viewport_size({"width": 390, "height": 844})
    find("[data-turn]").click()
    page.wait_for_function(
        "document.querySelector('.azp-main-img').complete && document.querySelector('.azp-main-img').alt==='B'"
    )
    if not reduced:
        page.wait_for_function("animations.length === 1")
    assert page.evaluate("animations") == ([] if reduced else [["B", 155]])
    assert find(".azp-photo").bounding_box()["height"] == height
    find(".azp-thumbs a").nth(1).press("ArrowRight")
    assert main.get_attribute("alt") == "C" and find(".azp-count").inner_text() == "3 / 3"
    find(".azp-zoom").click()
    assert find(".azp-dialog[open] img").get_attribute("src") == ORIGIN + "/big.jpg"
    page.keyboard.press("ArrowLeft")
    assert find(".azp-dialog img").get_attribute("src") == ORIGIN + "/larger.jpg"
    page.keyboard.press("Escape")
    page.wait_for_function("!document.querySelector('.azp-dialog').open")
    assert find(".azp-photo").bounding_box()["height"] == height
    main.evaluate("e=>{ e.src='/slow.jpg' }")
    page.wait_for_selector(".azp-main-img[data-azdk-pending]")
    find(".azp-thumbs a").first.click()
    page.wait_for_function("document.querySelector('.azp-main-img').currentSrc.endsWith('one.jpg')")
    if "slow" in pending:
        pending.pop("slow").abort()
    page.wait_for_function("!document.querySelector('[data-azdk-pending]')")
    assert main.get_attribute("alt") == "A" and not find("[data-azdk-failed]").count()
    main.evaluate("e=>{ e.srcset='/missing.jpg 1x' }")
    page.wait_for_function("document.querySelector('.azp-main-img').srcset===''")
    assert "/missing.jpg" in requests
    main.evaluate("e=>{ e.src='/broken.jpg' }")
    page.wait_for_selector(".azp-main-img[data-azdk-failed]", state="attached")
    assert find(".azp-photo [role=status]").inner_text() == "Billedet kunne ikke indlæses."
    assert find(".azp-photo").bounding_box()["height"] == height
    for width, expected in [(768, wide_height), (390, height)]:
        page.set_viewport_size({"width": width, "height": 844})
        page.wait_for_function(
            "h=>Math.abs(document.querySelector('.azp-photo').getBoundingClientRect().height-h)<1",
            arg=expected,
        )
    find("[data-turn]").click()
    page.wait_for_function(
        "!document.querySelector('[data-azdk-failed]') && document.querySelector('.azp-main-img').naturalWidth>0"
    )
    assert not find(".azp-photo [role=status]").inner_text()
    assert main.evaluate("e=>!e.style.getPropertyValue('--azdk-error-height')")
    find(".azp-photo").evaluate("""e => {
        const start = new Event('touchstart'), end = new Event('touchend');
        start.touches = [{clientX:240,clientY:100}];
        end.touches = [];
        end.changedTouches = [{clientX:60,clientY:102}];
        e.dispatchEvent(start);
        e.dispatchEvent(end);
    }""")
    assert main.get_attribute("alt") == "C"
    page.goto(ORIGIN + "/guide")
    guide = find(".ag-diagram-sheet img")
    pulse = find(".ag-marker").evaluate(
        """async e => {
            e.style.left='32%';
            await Promise.resolve();
            return e.getAnimations().map(anim=>anim.effect.getTiming().duration);
        }"""
    )
    assert pulse == ([] if reduced else [140])
    guide.evaluate("e=>{ e.src='/slow.jpg' }")
    page.wait_for_selector(".ag-diagram-sheet [data-azdk-pending]")
    assert find(".ag-marker").is_hidden()
    guide.evaluate("e=>{ e.src='/two.jpg' }")
    if "slow" in pending:
        pending.pop("slow").abort()
    page.wait_for_selector(".ag-marker")
    assert not errors, errors
    page.close()


def exercise_gallery_layouts(browser, docs):
    """Keep the photo box stable with all three alternate gallery layouts."""
    for width, product, mobile in (
        (390, "azp", "azp-mobile-compact"),
        (390, "azp", "azp-mobile-buy azp-mobile-compact"),
        (1320, "azp azp-studio", ""),
    ):
        page = browser.new_page(viewport={"width": width, "height": 844}, service_workers="block")
        markup = (
            docs["/product"]
            .replace('class="azp"', f'class="{product}"')
            .replace(
                '<div class="azp-gallery">',
                f'<div class="azp-lead {mobile}"><div class="azp-gallery">',
            )
            .replace("</section>", "</div></section>")
        )
        _, _, errors = load(page, {"/product": markup}, "/product")
        photo = page.locator(".azp-photo")
        before = photo.bounding_box()["height"]
        for path in ("/two.jpg", "/broken.jpg", "/one.jpg", "/three.jpg"):
            page.locator(".azp-main-img").evaluate("(el,path)=>{ el.src=path }", path)
            if path == "/broken.jpg":
                page.wait_for_selector(".azp-main-img[data-azdk-failed]", state="attached")
            else:
                page.wait_for_function(
                    """path => {
                        const el=document.querySelector('.azp-main-img');
                        return el.naturalWidth && el.complete && el.currentSrc.endsWith(path)
                            && !el.hasAttribute('data-azdk-failed');
                    }""",
                    arg=path,
                )
            after = photo.bounding_box()["height"]
            assert abs(before - after) < 1, (product, mobile, path, before, after)
        assert not errors, errors
        page.close()


def exercise_webflow_timings(browser, docs):
    """The exported theme caches data-duration once per component on startup."""
    page = browser.new_page(viewport={"width": 1440, "height": 900}, service_workers="block")
    _, _, errors = load(page, docs, "/configured")
    for path, desktop, mobile in (
        ("/configured", [300, 325], [120, 130]),
        ("/paused", [190, 260], [0, 0]),
    ):
        if path == "/paused":
            page.goto(ORIGIN + path)
        page.evaluate("""() => {
            const nav = document.querySelector('.w-nav'), slider = document.querySelector('.w-slider');
            const second = slider.cloneNode(false);
            second.className = 'w-slider slider-2';
            slider.after(second);
            nav.insertAdjacentHTML('beforeend', '<div class="w-nav-menu"></div>');
            slider.insertAdjacentHTML('beforeend', '<div class="w-slide"></div>');
            const states = new Map([nav, slider, second].map(el => [el, {
                config:{duration:Number(el.dataset.duration)}, index:2
            }]));
            window.jQuery = {data:(el, key) => el.matches(key) && states.get(el)};
            window.timingsMatch = ([menu, slide]) => [...states].every(([el, state]) =>
                state.config.duration === (el === nav ? menu : slide)
                && state.config.duration === Number(el.dataset.duration) && state.index === 2);
        }""")
        for width, preference, expected in (
            (1440, "no-preference", desktop),
            (991, "no-preference", mobile),
            (992, "no-preference", desktop),
            (992, "reduce", [0, 0]),
            (390, "reduce", [0, 0]),
            (390, "no-preference", mobile),
            (1440, "no-preference", desktop),
        ):
            page.set_viewport_size({"width": width, "height": 844})
            page.emulate_media(reduced_motion=preference)
            page.wait_for_function("args => window.timingsMatch(args)", arg=expected, timeout=3000)
            css = page.evaluate("""() => ['menu', 'slider'].map(key =>
                getComputedStyle(document.documentElement).getPropertyValue('--azdk-' + key).trim()
            )""")
            assert css == [f"{ms}ms" for ms in (desktop if width >= 992 else mobile)]
            if preference == "reduce":
                # The theme stores this value to prepend to future transitions.
                page.wait_for_function("""() => [...document.querySelectorAll('.w-nav-menu,.w-slide')]
                    .every(el => getComputedStyle(el).transitionDuration === '0s'
                        && getComputedStyle(el).transitionProperty === 'all')""")
    assert not errors, errors
    page.close()


def exercise_settings(browser, docs):
    page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
    _, _, errors = load(page, docs, "/configured")
    assert page.locator(".nav02").get_attribute("data-duration") == "120"
    assert page.locator(".t06_slider").get_attribute("data-duration") == "130"
    assert (
        page.evaluate(
            "getComputedStyle(document.documentElement).getPropertyValue('--azdk-entry').trim()"
        )
        == "95ms"
    )
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("document.querySelector('.nav02').dataset.duration === '300'")
    image = page.locator(".wrapper-image__img")
    image.hover()
    page.wait_for_function(
        "getComputedStyle(document.querySelector('.wrapper-image__img')).transform.startsWith('matrix(1.075')"
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(ORIGIN + "/configured-photo")
    page.evaluate("""() => {
        window.effects = [];
        const animate = Element.prototype.animate;
        Element.prototype.animate = function(frames, options) {
            if (this.matches('.azp-main-img')) effects.push([frames[0].opacity, options.duration, options.easing]);
            return animate.call(this, frames, options);
        };
    }""")
    page.locator("[data-turn]").click()
    page.wait_for_function("effects.length === 1")
    assert page.evaluate("effects") == [[0.56, 160, "linear"]]
    page.goto(ORIGIN + "/paused")
    assert page.locator(".nav02").get_attribute("data-duration") == "0"
    assert (
        page.evaluate(
            "getComputedStyle(document.documentElement).getPropertyValue('--azdk-drawer').trim()"
        )
        == "0ms"
    )
    page.set_viewport_size({"width": 1440, "height": 900})
    button = page.locator("#azc .azc-primary")
    button.hover()
    assert button.evaluate("el => getComputedStyle(el).transform") == "none"
    assert not errors, errors
    page.close()


def exercise_panel(browser, runtime):
    template = json.loads(
        subprocess.check_output(
            [runtime["php_path"], str(WP), runtime["wordpress_path"]],
            input=json.dumps({"render_panel": True, "admin": True}).encode(),
            timeout=15,
        )
    )["html"]
    css = (PLUGIN / "panel.css").read_text(encoding="utf-8")
    js = (PLUGIN / "panel.js").read_text(encoding="utf-8")
    html = (
        f'<!doctype html><meta charset="utf-8"><style>{css}</style>{template}<script>{js}</script>'
    )
    page = browser.new_page(viewport={"width": 1200, "height": 900}, service_workers="block")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: route.abort())
    page.route(ORIGIN + "/admin", lambda route: route.fulfill(content_type="text/html", body=html))
    page.goto(ORIGIN + "/admin")
    page.set_default_timeout(10000)
    find = page.locator
    find("#az-search").fill("zoom")
    assert find(".az-row:visible").count() == 1
    find('[data-id="zoom"] [type="number"]').fill("5.3")
    assert find("#range-zoom").input_value() == "53"
    find("#az-zoom").uncheck()
    find("#az-search").fill("")
    find('[data-preset="fluid"]').click()
    assert find("#range-mobile").input_value() == "115"
    assert not find("#az-zoom").is_checked() and find("#range-zoom").input_value() == "53"
    pressed = find('[data-preset][aria-pressed="true"]')
    assert pressed.count() == 1 and pressed.get_attribute("data-preset") == "fluid"
    # Match the PHP calculation at 115%, including exact half-milliseconds.
    sample, device, timing = find("#az-sample"), find("#az-device"), find("#az-timing")
    device.select_option("desktop")
    sample.select_option("menu")
    assert device.input_value() == "mobile" and device.is_disabled()
    assert timing.inner_text() == "Mobil · 219 ms"
    sample.select_option("lift")
    assert device.input_value() == "desktop" and device.is_enabled()
    assert timing.inner_text() == "Dator · 221 ms"
    device.select_option("mobile")
    assert timing.inner_text() == "Mobil · 196 ms"
    # If all distinguishing values are off no single preset can be inferred.
    for key in ("desktop", "mobile", "curve"):
        find(f"#az-{key}").uncheck()
    for key in ("entry", "photo", "drawer"):
        find(f'nav a[href="#group-{key}"]').click()
        find(f'#group-{key} [data-group="off"]').click()
    assert pressed.count() == 0
    find('nav a[href="#group-page"]').click()
    find('#group-page [data-group="off"]').click()
    assert pressed.count() == 0
    find('nav a[href="#group-motion"]').click()
    find("#az-discard").click()
    assert pressed.count() == 1 and pressed.get_attribute("data-preset") == "default"
    assert find("#range-mobile").input_value() == "100"
    assert find("#az-zoom").is_checked() and find("#range-zoom").input_value() == "25"
    find("#az-mobile").uncheck()
    find("#az-device").select_option("mobile")
    assert "Av" in find("#az-timing").inner_text()
    find("#az-discard").click()
    page.set_viewport_size({"width": 360, "height": 800})
    find('[aria-controls="az-preview-box"]').click()
    assert find("#az-preview-box").is_visible()
    page.emulate_media(reduced_motion="reduce")
    page.wait_for_function("document.querySelector('#az-timing').textContent.includes('Minskad')")
    find("#az-replay").click()
    assert not page.evaluate(
        "document.querySelector('.az-scene').getAnimations({subtree:true}).length"
    )
    assert not errors, errors
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["chromium", "firefox", "webkit"], default="chromium")
    parser.add_argument("--executable")
    args = parser.parse_args()
    runtime = resolve_local_runtime(runtime_dir_from_env())
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "2026/01").mkdir(parents=True)
        for name in HEROES:
            (directory / "2026/01" / name).write_bytes(b"fixture")
        controls = {
            "mobile": {"value": 50},
            "desktop": {"value": 125},
            "menu": {"value": 240},
            "curve": {"value": 3},
            "zoom": {"value": 75},
            "photo": {"value": 320},
            "blend": {"value": 44},
        }
        docs = {
            "/": render(runtime, directory, HOME, front=True),
            "/configured": render(runtime, directory, HOME, front=True, controls=controls),
            "/configured-photo": render(runtime, directory, PHOTO, product=True, controls=controls),
            "/paused": render(
                runtime,
                directory,
                HOME + '<div id="azc"><button class="azc-primary">Cart</button></div>',
                front=True,
                controls={"mobile": {"on": False}, "button": {"on": False}},
            ),
            "/expired": render(
                runtime,
                directory,
                NAV
                + '<picture class="azdk-card"><source type="image/webp" srcset="/expired.webp">'
                + '<img src="/working.jpg" width="300" height="200"></picture>',
                shop=True,
            ),
            "/product": render(runtime, directory, PHOTO, product=True),
            "/guide": render(runtime, directory, GUIDE, guide=True),
            "/start": render(runtime, directory, GUIDE_START, guide=True),
        }
        docs["/fallback"] = docs["/start"]
    with sync_playwright() as pw:
        browser = getattr(pw, args.engine).launch(executable_path=args.executable)
        print(args.engine, browser.version, flush=True)
        exercise_expired_card(browser, docs)
        exercise_webflow_timings(browser, docs)
        exercise_settings(browser, docs)
        exercise_panel(browser, runtime)
        for size in SIZES:
            exercise_home(browser, docs, *size)
            print("Passed", size[:2], flush=True)
        exercise_home(browser, docs, 1440, 1, 3, reduced=True)
        exercise_home(browser, docs, 390, 2, 3, scripts=False)
        exercise_delayed_script(browser, docs)
        exercise_guide_startup(browser, docs)
        exercise_photos(browser, docs, reduced=False)
        exercise_photos(browser, docs, reduced=True)
        exercise_gallery_layouts(browser, docs)
        browser.close()
        print("Passed reduced motion, no JS, dialogs, photo selection, errors and recovery")


if __name__ == "__main__":
    main()
