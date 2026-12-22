"""Danish shop image and motion contracts, using the offline WordPress HTML API."""

import base64
import hashlib
import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.local_runtime import resolve_local_runtime, runtime_dir_from_env
from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary
from ecom_ops.wp_ops.review_workspace import ReviewError

PLUGIN = Path(__file__).resolve().parents[2] / "wordpress-plugin" / "azom-site-azom-dk"
FIXTURE = Path(__file__).with_name("azom_storefront_smoke.php")
UPLOADS = "https://azom.dk/wp-content/uploads/"
THEME = "https://azom.dk/wp-content/themes/azom-no-woocommerce-26-1-5/images/"
ORIGINAL = UPLOADS + "2026/01/player.png"
METADATA = {
    "file": "2026/01/player.png",
    "width": 1200,
    "height": 800,
    "sizes": {
        "thumbnail": {"file": "player-150x150.png", "width": 150, "height": 150},
        "medium": {"file": "player-300x200.png", "width": 300, "height": 200},
        "large": {"file": "player-1024x683.png", "width": 1024, "height": 683},
    },
}
CARD = f'<img class="wrapper-image__img" src="{ORIGINAL}" alt="Radio &amp; kabler">'
NAV = '<nav class="nav02" data-w-id="control"></nav>'


class Elements(HTMLParser):
    def __init__(self, html, tag="img"):
        super().__init__()
        self.tag = tag
        self.items = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if self.tag == tag:
            self.items.append(dict(attrs))


@pytest.fixture(scope="module")
def render():
    try:
        runtime = resolve_local_runtime(runtime_dir_from_env())
    except ReviewError:
        pytest.skip("Offline WordPress runtime required")

    def apply(content, **kwargs):
        cmd = [
            runtime["php_path"],
            "-d",
            "error_reporting=-1",
            "-d",
            "display_errors=stderr",
            str(FIXTURE),
            runtime["wordpress_path"],
        ]
        result = subprocess.run(
            cmd,
            input=json.dumps({"html": content, **kwargs}).encode(),
            timeout=15,
            capture_output=True,
        )
        assert result.returncode == 0 and not result.stderr, result.stderr.decode(errors="replace")
        return json.loads(result.stdout)

    return apply


def test_syntax():
    php = resolve_php_binary()
    node = shutil.which("node")
    if not php or not node:
        pytest.skip("PHP CLI and Node.js required")
    for path in [FIXTURE, *PLUGIN.rglob("*.php")]:
        subprocess.run([php, "-l", str(path)], check=True, capture_output=True, timeout=10)
    subprocess.run([node, "--check", str(PLUGIN / "assets/photos.js")], check=True, timeout=10)
    subprocess.run([node, "--check", str(PLUGIN / "assets/panel.js")], check=True, timeout=10)


@pytest.mark.parametrize(
    "scope",
    [
        {"host": "azom.no"},
        {"host": "azom.dk.example.org"},
        {"theme": "other"},
        {"method": "POST"},
        {"admin": True},
        {"ajax": True},
        {"feed": True},
        {"json": True},
        {"preview": True},
        {"not_found": True},
        {"editor": True},
        {"disabled": True},
        {"account": True},
        {"checkout": True},
        {"slug": "paypal-checkout"},
        {"slug": "password-reset"},
        {"slug": "pakkesporing"},
        {"slug": "login"},
    ],
)
def test_non_storefront_responses_are_untouched(render, scope):
    raw = NAV + CARD
    result = render(raw, product=True, front=True, media={3: METADATA}, **scope)
    assert result["html"] == raw
    assert not result["buffered"]
    assert all(
        not result[k] for k in ("head", "scripts", "styles", "inline", "preloads", "batches")
    )


def test_streaming_opt_out_skips_image_work(render):
    raw = NAV + CARD
    result = render(raw, stream=True, media={3: METADATA})
    assert result["html"] == raw and not result["buffered"] and not result["batches"]


@pytest.mark.parametrize("stream", [False, True])
def test_nested_template_handlers_preserve_earlier_filters_and_one_image_pass(render, stream):
    raw = '<nav class="nav02 w-nav" data-duration="400"></nav>' + CARD
    settings = dict(stream=stream, nested_buffer=True, media={3: METADATA})
    result = render(raw, seo=True, **settings)
    assert result["html"].endswith("<!-- prior handler -->")
    assert 'data-duration="190"' in result["html"]
    assert result["html"].count("srcset=") == 1
    assert result["batches"] == [["post", [3]]]
    assert len(result["handlers"]) == (3 if stream else 2)
    if stream:
        # A non-SEO handler must never opt a streamed response into image processing.
        skipped = render(raw, **settings)
        assert skipped["html"] == raw + "<!-- prior handler -->"
        assert len(skipped["handlers"]) == 1 and not skipped["batches"]


@pytest.mark.parametrize("stream", [False, True])
def test_seo_hero_is_preserved_and_local_rollback_restores_previous_output(
    render, tmp_path, stream
):
    folder = tmp_path / "2026/01"
    folder.mkdir(parents=True)
    (folder / "background.jpg").write_bytes(b"fixture")
    (folder / "background-600x585.jpg").write_bytes(b"fixture")
    raw = '<nav class="nav02 w-nav" data-duration="400"></nav>' + CARD
    settings = dict(
        front=True, directory=str(tmp_path), seo=True, stream=stream, media={3: METADATA}
    )
    before = render(raw, inactive=True, **settings)
    active = render(raw, **settings)
    disabled = render(raw, disabled=True, **settings)
    inactive = render(raw, inactive=True, **settings)
    assert before["head_markup"].count('rel="preload"') == 6
    assert "background-600x585.jpg" in before["head_markup"]
    assert active["head_markup"] == before["head_markup"]
    assert not active["inline"] and not active["preloads"]
    assert active["buffered"] is not stream
    assert active["batches"] == [["post", [3]]]
    assert 'data-duration="190"' in active["html"] and active["html"].count("srcset=") == 1
    assert len(active["handlers"]) == (2 if stream else 1)
    for mode in (disabled, inactive):
        assert mode["html"] == before["html"] == raw
        assert {k: v for k, v in mode.items() if k != "elapsed_ns"} == {
            k: v for k, v in before.items() if k != "elapsed_ns"
        }


@pytest.mark.parametrize("hook", ["post_thumbnail_id", "woocommerce_product_get_image_id"])
def test_cached_product_with_only_attachment_id(render, hook):
    result = render(NAV + CARD, media={13: {**METADATA, "from_id": hook}})
    card = Elements(result["html"]).items[0]
    assert result["buffered"] and result["batches"] == [["post", [13]]]
    assert card["width"] == "1200" and "300w" in card["srcset"]


@pytest.mark.parametrize("host", ["azom.dk", "www.azom.dk", "staging.azom.dk"])
def test_script_scope_and_no_rewriting_other_templates(render, host):
    result = render(CARD, host=host)
    assert result["styles"] == ["/plugin/assets/store.css"]
    assert len(result["head"]) == 1
    assert not result["scripts"]
    assert result["html"] == CARD
    for view in ("product", "guide"):
        other = render(NAV, host=host, **{view: True})
        assert other["scripts"] == ["/plugin/assets/photos.js"]


@pytest.mark.parametrize("view", ["shop", "category", "front", "product"])
def test_card_candidates_keep_ratio_and_visible_archive_image(render, view):
    result = render(NAV + CARD * 3, media={11: METADATA}, **{view: True})
    assert result["batches"] == [["post", [11]]]
    cards = Elements(result["html"]).items
    assert len(cards) == 3
    for i, card in enumerate(cards):
        assert (card["width"], card["height"]) == ("1200", "800")
        assert card["src"] == ORIGINAL and card["alt"] == "Radio & kabler"
        assert "150x150" not in card["srcset"]
        assert "player-300x200.png 300w" in card["srcset"]
        assert "player-1024x683.png 1024w" in card["srcset"] and "1200w" not in card["srcset"]
        assert "24vw" in card["sizes"]
        if i == 0 and view in ("shop", "category"):
            assert "loading" not in card and not card["sizes"].startswith("auto,")
        else:
            assert card["loading"] == "lazy" and card["decoding"] == "async"
            assert card["sizes"].startswith("auto,")
    assert render(result["html"], media={11: METADATA}, **{view: True})["html"] == result["html"]


def test_oversized_png_pruning_is_card_only_and_preserves_a_large_fallback(render):
    source = {
        **METADATA,
        "filesize": 380000,
        "sizes": {
            **METADATA["sizes"],
            "single": {"file": "player-600.png", "width": 600, "height": 400, "filesize": 310000},
            "medium_large": {
                "file": "player-768.png",
                "width": 768,
                "height": 512,
                "filesize": 190000,
            },
        },
    }
    raw = NAV + CARD + CARD.replace("wrapper-image__img", "azp-main-img")
    card, product = Elements(render(raw, product=True, media={3: source})["html"]).items
    assert "600w" not in card["srcset"] and "768w" in card["srcset"]
    assert "1200w" not in card["srcset"] and card["src"] == ORIGINAL
    assert "1200w" in product["srcset"] and "600w" in product["srcset"]
    del source["sizes"]["large"]
    assert "1200w" in Elements(render(raw, media={3: source})["html"]).items[0]["srcset"]


def test_stale_original_size_never_removes_the_two_mobile_densities(render):
    source = {
        **METADATA,
        "filesize": 100000,
        "sizes": {
            **METADATA["sizes"],
            "large": {**METADATA["sizes"]["large"], "filesize": 260000},
            "medium_large": {
                "file": "player-768.png",
                "width": 768,
                "height": 512,
                "filesize": 160000,
            },
        },
    }
    card = Elements(render(NAV + CARD, media={3: source})["html"]).items[0]
    assert "768w" in card["srcset"] and "1024w" in card["srcset"]
    assert "1200w" not in card["srcset"]


def test_existing_product_webp_variants_are_reused_without_writes(render, tmp_path):
    folder = tmp_path / "2026/01"
    folder.mkdir(parents=True)
    (folder / "player.png").write_bytes(b"fixture")
    source = folder / "player-300x200.png"
    source.write_bytes(b"0" * 10000)
    key = f"webp86|/2026/01/{source.name}|300|10000|{int(source.stat().st_mtime)}"
    cache = tmp_path / "azom-produktsida"
    cache.mkdir()
    copy = cache / ("3-" + hashlib.sha256(key.encode()).hexdigest()[:24] + ".webp")
    # A 300 x 200 solid colour WebP. The production helper verifies the dimensions.
    copy.write_bytes(
        base64.b64decode(
            "UklGRqYAAABXRUJQVlA4IJoAAABwEACdASosAcgAPkkkkUaioiGhICgAUAkJaW7hdrEbQAns"
            "A99snIe+2TkPfbJyHvtk5D32ych77ZOQ99snIe+2TkPfbJyHvtk5D32ych77ZOQ99snIe+2Tk"
            "PfbJyHvtk5D32ych77ZOQ99snIe+2TkPfbJyHvtk5D32ych77ZOQ99snIe+2TkPfbJwoAD+/+"
            "S/gAAAAAAAAAAA"
        )
    )
    options = dict(directory=str(tmp_path), covers=True, media={3: METADATA}, shop=True)
    link = '<a class="card-product_wrapper-image w-inline-block">'
    card = CARD.replace("Radio &amp; kabler", "Radio > 4 &amp; kabler")
    inert = f"<script>const item = '{card}'</script>"
    raw = NAV + inert + (link + card + "</a>") * 2
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = render(raw, **options)["html"]
    assert result.count('<picture class="azdk-card">') == result.count("</picture></a>") == 2
    assert inert in result and "data-azdk-slot" not in result
    for fallback, webp in zip(
        Elements(result).items, Elements(result, "source").items, strict=True
    ):
        assert fallback["alt"] == "Radio > 4 & kabler"
        assert fallback["src"] == ORIGINAL and ".webp" not in fallback["srcset"]
        assert webp["type"] == "image/webp" and webp["sizes"] == fallback["sizes"]
        assert copy.name + " 300w" in webp["srcset"] and "1024w" in webp["srcset"]
    assert render(result, **options)["html"] == result
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    for other in (
        card,
        link + "<picture>" + card + "</picture></a>",
        link + card.replace("<img", '<img srcset="own.png 300w"') + "</a>",
        link + card + "<span>Label</span></a>",
    ):
        output = render(NAV + other, **options)["html"]
        assert "azdk-card" not in output and "data-azdk-slot" not in output
    copy.write_bytes(b"damaged")
    assert "azdk-card" not in render(raw, **options)["html"]
    copy.unlink()
    assert "azdk-card" not in render(raw, **options)["html"] and not copy.exists()


def test_preserve_existing_choices_and_gallery_compatibility(render):
    large = ORIGINAL.replace("player.png", "player-1024x683.png")
    hero = f'<img src="{large}" class="azp-main-img" fetchpriority="high">'
    multi = '<div class="azp-thumbs"></div><img data-srcset="unrelated" src="placeholder">'
    result = render(NAV + hero + multi, media={9: METADATA}, product=True)
    main = Elements(result["html"]).items[0]
    assert main["fetchpriority"] == "high" and main["decoding"] == "async"
    assert "loading" not in main and "srcset" not in main
    single = render(NAV + hero, media={9: METADATA}, product=True)
    assert "player-300x200" in Elements(single["html"]).items[0]["srcset"]
    current = hero.replace("<img", '<img srcset="new.png 700w" sizes="50vw"')
    raw = NAV + current + multi + CARD.replace("<img", '<img loading="eager" sizes="82vw"')
    raw += CARD.replace("<img", '<img fetchpriority="high" srcset="user.png 512w"')
    main, _, eager, high = Elements(render(raw, media={9: METADATA})["html"]).items
    assert main["srcset"] == "new.png 700w" and main["sizes"] == "50vw"
    assert eager["loading"] == "eager" and eager["sizes"] == "82vw"
    assert high["srcset"] == "user.png 512w" and "loading" not in high


def test_menu_legacy_product_and_no_assumed_derivatives(render):
    menu = CARD.replace("wrapper-image__img", "list-menu-item_image")
    current = CARD.replace("wrapper-image__img", "product-images current")
    old = current.replace("current", "old")
    result = render(NAV + menu + current + old, media={11: METADATA})
    logo, first, second = Elements(result["html"]).items
    assert logo["sizes"] == "auto, 32px" and logo["loading"] == "lazy"
    assert "loading" not in first and second["loading"] == "lazy"
    assert "srcset" not in first and "srcset" not in second
    assert first["width"] == "1200" and second["height"] == "800"
    for media in (
        {},
        {11: {**METADATA, "url": ORIGINAL, "file": "2024/01/player.png"}},
        {11: {**METADATA, "url": ORIGINAL + "?custom"}},
        {11: {**METADATA, "height": 0}},
        {11: {**METADATA, "sizes": {}}},
    ):
        card = Elements(render(NAV + CARD, media=media)["html"]).items[0]
        assert "srcset" not in card and "sizes" not in card
        assert card["src"] == ORIGINAL


def test_empty_menu_icon_is_inert_without_hiding_future_sources(render):
    raw = NAV + '<img src="" width="32" height="32" class="list-menu-item_image" alt="">'
    raw += '<img src="" class="list-menu-item_image" srcset="a.png 1x">'
    raw += '<img src="" class="list-menu-item_image" data-src="b.png">'
    raw += '<img src="" class="unrelated">'
    empty, responsive, deferred, unrelated = Elements(render(raw)["html"]).items
    assert "src" not in empty and "hidden" not in empty
    assert empty["width"] == empty["height"] == "32"
    assert responsive["srcset"] == "a.png 1x" and responsive["src"] == ""
    assert deferred["data-src"] == "b.png" and deferred["src"] == ""
    assert unrelated["src"] == ""


def test_incomplete_size_metadata_never_breaks_a_page(render):
    sizes = {
        "medium": METADATA["sizes"]["medium"],
        "missing-height": {"file": "bad.png", "width": 500},
        "missing-file": {"width": 300, "height": 200},
        "large": {"file": [], "width": 750, "height": 500},
        "unavailable": False,
    }
    for data in (sizes, "unavailable"):
        result = render(NAV + CARD, product=True, media={3: {**METADATA, "sizes": data}})
        card = Elements(result["html"]).items[0]
        assert card["src"] == ORIGINAL and card["width"] == "1200"
        if data == sizes:
            assert "300w" in card["srcset"] and "bad.png" not in card["srcset"]
        else:
            assert "srcset" not in card


def test_only_known_badges_and_icons_use_theme_urls(render):
    legacy = "".join(
        f'<img class="trustbadge-product" src="images/TrustBadge_Product-{i}.png">'
        for i in range(1, 5)
    )
    icon = THEME + "Azom_Icon_Hollow.svg?v=42"
    remote = "https://uploads-ssl.webflow.com/5ea7cf3a99f15297bfbe4b76/5ebd239df100a77d616f31a4_Azom_Icon_Hollow.svg"
    html = NAV + legacy + f'<img src="{icon}"><img width="24" src="{remote}">'
    html += f'<img src="{THEME}Visa.svg" class="payment_option_image" alt="Visa">'
    html += '<img src="images/TrustBadge_Product-2.png" alt="other">'
    items = Elements(render(html)["html"]).items
    for i in range(3):
        assert items[i]["src"] == THEME + f"TrustBadge_Product-{i + 1}.png"
        assert items[i]["height"] == "132" and items[i]["loading"] == "lazy"
    assert items[3]["src"] == "images/TrustBadge_Product-4.png"
    assert items[4]["src"] == items[5]["src"] == icon
    assert items[4]["width"] == "48" and items[5]["height"] == "24"
    assert items[6]["loading"] == "lazy" and items[6]["alt"] == "Visa"
    assert items[7] == {"src": "images/TrustBadge_Product-2.png", "alt": "other"}


def test_webflow_only_disconnects_decorative_effects(render):
    raw = NAV + '<div class="collection-item__card-product" data-w-id="fly" style="opacity:0">'
    raw += '<img src="" class="wrapper-image__img"></div>'
    raw += '<button data-w-id="open" class="dropdown_toggle" aria-expanded="false">Menu</button>'
    raw += '<div data-w-id="faq" class="faq01_block" style="opacity:0"></div>'
    result = render(raw)["html"]
    assert 'data-w-id="fly"' not in result and result.count("opacity:0") == 1
    assert all(f'data-w-id="{effect}"' in result for effect in ("open", "faq", "control"))
    assert "hidden" in Elements(result).items[0] and "src" not in Elements(result).items[0]
    dynamic = NAV + f"<script>const text='{CARD}';</script>" + f"<!--{CARD}-->"
    for attr in ("data-lazy-src", "data-srcset", "data-src"):
        dynamic += CARD.replace("<img", f'<img {attr}="loader"')
    assert render(dynamic, media={11: METADATA})["html"] == dynamic


def test_hero_only_uses_present_local_files_and_matching_preloads(render, tmp_path):
    def home(**overrides):
        return render(NAV, front=True, directory=str(tmp_path), **overrides)

    assert not home()["preloads"]
    folder = tmp_path / "2026/01"
    folder.mkdir(parents=True)
    (folder / "background.jpg").touch()
    assert not home()["preloads"]
    (folder / "background.jpg").write_bytes(b"fixture")
    assert len(home()["preloads"]) == 1
    assert not home(page_id=55)["preloads"]
    assert not home(baseurl="https://elsewhere.invalid/uploads")["preloads"]
    assert not home(error="missing")["preloads"]
    (folder / "background-1536x1498.jpg").write_bytes(b"fixture")
    (folder / "background-1024x998.jpg").touch()
    partial = home()["preloads"]
    assert len(partial) == 2
    fallback = next(entry for entry in partial if "1024px" in entry["media"])
    assert fallback["href"].endswith("background-1536x1498.jpg")
    for name in ("768x749", "1024x998", "1536x1498", "2048x1997"):
        (folder / f"background-{name}.jpg").write_bytes(b"fixture")
    result = home()
    assert len(result["preloads"]) == 5 and len(result["inline"]) == 1
    for resource in result["preloads"]:
        assert resource["as"] == "image" and resource["fetchpriority"] == "high"
        assert resource["href"] in result["inline"][0] and resource["media"] in result["inline"][0]


def test_dashboard_controls(render):
    nav = '<nav class="nav02 w-nav" data-duration="400"></nav>'
    slide = '<div class="w-slider slider-2" data-duration="500"></div>'
    result = render(
        nav + slide + CARD + CARD,
        controls={
            "menu": {"value": "338"},
            "slider": {"on": "0"},
            "zoom": {"value": 55},
            "entry": {"value": "9999"},
            "lift": {"value": "1;display:none"},
            "lazy": {"on": False},
            "near": {"value": 1100},
        },
    )
    assert 'data-duration="338"' in result["html"]
    assert 'data-duration="0"' in result["html"]
    assert 'loading="lazy"' not in result["html"]
    assert "1100px 0px" in result["head"][0]
    css = result["inline"][0]
    assert "--azdk-zoom:1.055;" in css and "--azdk-entry:700ms;" in css
    assert "--azdk-lift:-2px;" in css and "1;display:none" not in css


def test_dashboard_motion_off_keeps_images(render):
    nav = '<nav class="nav02 w-nav" data-duration="400"></nav>'
    result = render(nav + CARD + CARD, controls={"motion": {"on": "0"}})
    assert 'data-duration="0"' in result["html"]
    assert 'loading="lazy"' in result["html"]
    css = result["inline"][0]
    for key in ["photo", "drawer", "page", "entry", "marker", "open", "slider", "shade"]:
        assert f"--azdk-{key}:0ms;" in css
    assert "@view-transition{navigation:none}" in css
    assert "--azdk-thumbs:auto;" in css
    assert "700px 0px" in result["head"][0]


@pytest.mark.parametrize(
    "group,view",
    [
        ("home", "front"),
        ("catalog", "shop"),
        ("catalog", "category"),
        ("product", "product"),
        ("guide", "guide"),
        ("cart", "cart"),
        ("other", "other"),
    ],
)
def test_scoped_motion_keeps_responsive_images(render, group, view):
    markup = '<nav class="nav02 w-nav" data-duration="400"></nav>' + CARD + CARD
    settings = {group: {"on": False}, "near": {"value": 1120}}
    page = render(markup, controls=settings, media={3: METADATA}, **{view: True})
    assert 'data-duration="0"' in page["html"] and 'srcset="' in page["html"]
    assert "--azdk-entry:0ms;" in page["inline"][0] and "1120px 0px" in page["head"][0]
    other = render(markup, controls=settings, front=group != "home")
    assert 'data-duration="190"' in other["html"]


def test_dashboard_values_preserved_and_duration_scaling(render):
    previous = render(NAV + CARD, controls={"links": {"value": 324}, "zoom": {"value": 41}})
    assert "--azdk-lift_time:324ms;" in previous["inline"][0]
    assert "--azdk-zoom:1.041;" in previous["inline"][0]
    result = render(
        NAV + CARD,
        controls={
            "desktop": {"value": 150},
            "mobile": {"value": 50},
            "curve": {"value": 3},
            "entry": {"value": 300},
            "fade": {"value": 35},
            "delay": {"value": 129},
            "threshold": {"value": 91},
        },
    )
    style = result["inline"][0]
    assert "--azdk-entry:450ms;" in style and "--azdk-entry:150ms;" in style
    assert "--azdk-ease:linear;" in style and "--azdk-fade:0.65;" in style
    assert style.count("--azdk-delay:129ms;") == 2
    assert "innerHeight * 0.09" in result["head"][0]


def test_dashboard_catalogue_loading(render):
    requested = {"eager": {"value": 3}, "responsive": {"on": False}}
    result = render(NAV + CARD * 5, shop=True, controls=requested, media={11: METADATA})
    assert result["html"].count('loading="lazy"') == 2
    assert 'width="1200"' in result["html"] and "srcset=" not in result["html"]
    assert "picture" not in result["html"]
    disabled = render(NAV + CARD * 5, shop=True, controls={"eager": {"on": False}})
    assert disabled["html"].count('loading="lazy"') == 5


def test_panel_is_admin_only_and_migrates_existing_values(render):
    assert not render("", render_panel=True)["html"]
    html = render(
        "",
        admin=True,
        render_panel=True,
        controls={"links": {"value": 234}, "slide": {"value": 400}, "webp": {"on": False}},
    )["html"]
    fields = {item.get("id"): item for item in Elements(html, "input").items}
    assert "checked" not in fields["az-webp"]
    assert fields["range-links"]["value"] == fields["range-lift_time"]["value"] == "234"
    assert fields["range-desktop"]["value"] == fields["range-mobile"]["value"] == "100"
    assert fields["range-slider"]["value"] == "260"
    assert 'name="controls[curve][value]"' in html
    assert 'name="controls[slide][value]"' not in html
