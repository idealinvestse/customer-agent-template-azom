"""Synthetic-only tests for the agent workspace browser verifier."""

from __future__ import annotations

import importlib.util
import os
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ecom_ops.integrations.wp import cdp_browser
from ecom_ops.orchestration import browser_check as browser

PAGE = "docs/index.html"
SITE = {PAGE: b"<body>Hi</body>"}
needs_browser = pytest.mark.skipif(
    not importlib.util.find_spec("playwright")
    or not importlib.util.find_spec("PIL")
    or not cdp_browser.find_browser_binary()
    or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="Requires optional Playwright and local Chromium with its renderer sandbox enabled",
)


def render(files):
    return browser.verify(files, PAGE, timeout_s=20, check=lambda: None)


@pytest.mark.parametrize(
    "path",
    [
        "https://agent.invalid/index.html",
        "/index.html",
        "../index.html",
        ".git/index.html",
        "index.html?query=test",
        "docs%2findex.html",
        "index.js",
        "C:\\index.html",
    ],
)
def test_rejects_unsafe_entrypoints(path):
    result = browser.verify({path: b"Hi"}, path, timeout_s=5, check=lambda: None)
    assert result == {"ok": False, "code": "invalid_page", "views": []}


def test_only_bounded_static_assets_pass_to_worker(monkeypatch):
    assert browser._bundle(
        {
            **SITE,
            "style.css": b"",
            ".env": b"private",
            "auth.json": b"private",
            "config.py": b"private",
            ".cache/hidden.js": b"private",
        },
        PAGE,
    ) == {PAGE: "PGJvZHk+SGk8L2JvZHk+", "style.css": ""}
    assert render({})["code"] == "invalid_page"
    assert render({PAGE: b""})["code"] == "invalid_page"
    assert render({**SITE, "big.png": b"x" * (4 * 1024 * 1024 + 1)})["code"] == "invalid_page"
    monkeypatch.setattr(browser, "_LIMIT", len(SITE[PAGE]))
    assert render({**SITE, "f.css": b"x"})["code"] == "invalid_page"


def test_interception_serves_only_supplied_files_and_one_document():
    site = browser._Site(browser._bundle(SITE, PAGE), PAGE)
    entry = "https://agent.invalid/" + PAGE

    def send(url, resource_type="document", method="GET"):
        route = SimpleNamespace(
            request=SimpleNamespace(url=url, resource_type=resource_type, method=method),
            abort=Mock(),
            fulfill=Mock(),
        )
        site.route(route)
        if route.abort.called:
            route.abort.assert_called_once_with("blockedbyclient")
            route.fulfill.assert_not_called()
            return None
        return route.fulfill.call_args.kwargs

    for url in [
        "https://outside.invalid/" + PAGE,
        "https://agent.invalid:1234/" + PAGE,
        "file:///index.html",
        "https://agent.invalid/%2e%2e/index.html",
        "https://agent.invalid/not-the-page.html",
    ]:
        assert send(url) is None
    assert send(entry, method="POST") is None
    response = send(entry)
    assert response["status"] == 200 and response["body"] == SITE[PAGE]
    assert "default-src 'none'" in response["headers"]["Content-Security-Policy"]
    assert send(entry) is None
    assert site.blocked == 7
    assert send("https://agent.invalid/missing.png", "image")["status"] == 404
    assert site.broken == 1
    site.requests = 256
    assert send(entry, "fetch") is None
    websocket = Mock()
    site.reject_socket(websocket)
    websocket.close.assert_called_once_with(code=1008)
    assert site.blocked == 9


def test_engine_failure_and_deadline_are_reported_without_raw_exceptions(monkeypatch):
    monkeypatch.setattr(cdp_browser, "find_browser_binary", lambda: None)
    assert render(SITE) == {"ok": False, "code": "unavailable", "views": []}
    assert browser.verify(SITE, PAGE, timeout_s=0, check=lambda: None)["code"] == "timeout"
    monkeypatch.setattr(cdp_browser, "find_browser_binary", lambda: "local-chromium")
    monkeypatch.setattr(browser.subprocess, "Popen", Mock(side_effect=OSError("private path")))
    assert render(SITE) == {"ok": False, "code": "browser_failed", "views": []}


def test_cancellation_tears_down_worker_and_propagates(monkeypatch):
    monkeypatch.setattr(cdp_browser, "find_browser_binary", lambda: "local-chromium")
    proc = Mock()
    proc.poll.return_value = None
    popen = Mock(return_value=proc)
    monkeypatch.setattr(browser.subprocess, "Popen", popen)
    stop = Mock()
    monkeypatch.setattr(browser, "_stop", stop)
    monkeypatch.setenv("AZOM_PRIVATE_DATA", "private")
    with pytest.raises(ValueError, match="cancelled"):
        browser.verify(
            SITE, PAGE, timeout_s=10, check=Mock(side_effect=[None, None, ValueError("cancelled")])
        )
    stop.assert_called_once_with(proc)
    assert "AZOM_PRIVATE_DATA" not in popen.call_args.kwargs["env"]


@needs_browser
def test_busy_script_hits_wall_clock_limit_and_profile_is_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(browser.tempfile, "tempdir", str(tmp_path))
    result = browser.verify(
        {PAGE: b"<script>while(true){}</script>"}, PAGE, timeout_s=2, check=lambda: None
    )
    assert result == {"ok": False, "code": "timeout", "views": []}
    assert not list(tmp_path.iterdir())


@needs_browser
def test_chromium_renders_local_javascript_css_and_two_independent_viewports():
    result = render(
        {
            PAGE: b'<link rel="stylesheet" href="../styles.css?v=1"><body><script src="run.js"></script>',
            "styles.css": b"body { background:#002244; color:white; }",
            "docs/run.js": b"""
            if (localStorage.getItem('loaded')) throw Error('reused profile');
            localStorage.setItem('loaded', 'yes');
            document.body.textContent = 'Verified locally';
        """,
        }
    )
    assert result["ok"] and result["code"] == "passed"
    assert [(v["width"], v["height"]) for v in result["views"]] == [(1280, 800), (390, 844)]
    for view in result["views"]:
        assert view["ok"] and not view["blank"]
        assert view["png"].startswith(b"\x89PNG\r\n\x1a\n")
        assert struct.unpack(">II", view["png"][16:24]) == (view["width"], view["height"])
        assert all(type(v) in (bool, int) for k, v in view.items() if k != "png")


@needs_browser
def test_chromium_identifies_mobile_only_overflow():
    result = render({PAGE: b'<main style="width: 650px">Content</main>'})
    assert result["code"] == "layout_failed" and not result["ok"]
    desktop, mobile = result["views"]
    assert desktop["ok"] and not desktop["overflow"]
    assert not mobile["ok"] and mobile["overflow"] and mobile["png"]


@needs_browser
def test_chromium_rejects_blank_page_even_with_visible_elements():
    result = render({PAGE: b'<body style="color:white;background:white">Hidden</body>'})
    assert result["code"] == "layout_failed"
    assert all(v["blank"] and not v["ok"] for v in result["views"])


@needs_browser
def test_chromium_detects_broken_assets_blocked_origin_and_script_error():
    result = render(
        {
            PAGE: b"""
        <body><img src="absent.png"><img src="https://blocked.invalid/icon.png">
        <script>throw new Error('confidential diagnostic')</script>
        </body>"""
        }
    )
    assert result["code"] == "layout_failed"
    for view in result["views"]:
        assert not view["ok"]
        assert view["blocked_requests"] and view["broken_assets"] and view["script_errors"]
        assert "confidential" not in str({k: v for k, v in view.items() if k != "png"})


@pytest.mark.parametrize(
    "steps", [["click html"], ["run #foo"], ["click #id div"], ["click #a\n"], ["click #ok"] * 7]
)
def test_browser_actions_require_a_short_list_of_ids(steps):
    assert (
        browser.verify(SITE, PAGE, steps=steps, check=lambda: None, timeout_s=2)["code"]
        == "invalid_steps"
    )


@needs_browser
def test_chromium_fails_a_required_interaction_on_mobile_only():
    result = browser.verify(
        {
            PAGE: b'<style>@media(max-width:600px){#details{display:none}}</style><p>Demo</p><p id="details">Read me</p>'
        },
        PAGE,
        steps=["visible #details"],
        check=lambda: None,
        timeout_s=18,
    )
    assert result["code"] == "layout_failed"
    assert [v["failed_step"] for v in result["views"]] == [0, 1]
    assert all(v["png"] for v in result["views"])


def test_old_renderer_cannot_certify_a_requested_click(monkeypatch):
    monkeypatch.setattr(cdp_browser, "find_browser_binary", lambda: "synthetic")
    monkeypatch.setattr(
        browser, "_execute", lambda *_: dict(ok=True, views=[{"ok": True}, {"ok": True}])
    )
    assert (
        browser.verify(SITE, PAGE, steps=["click #open"], timeout_s=2, check=lambda: None)["code"]
        == "browser_failed"
    )


@pytest.mark.parametrize(
    "steps",
    [
        ["json total 129"],
        ["click #a", "response GET /api", 'json user.email "a@b.c"'],
        ["click #a", "response GET /api", "json total 1234567"],
        ["click #a", "response GET /api", "json total NaN"],
        ["click #a", "response GET /api", "json total {}"],
        ["click #a", "response GET /api", "json /host null"],
        ["press #field Control+V"],
        ["press #field F12"],
        ["select #menu https://example.com"],
        ["location //external"],
        ["location /../page"],
        ["location https://example.com"],
    ],
)
def test_extended_journey_rejects_unsafe_actions(steps):
    assert not browser.valid_steps(steps, dynamic=True)


@pytest.mark.parametrize(
    ("body", "step", "matches"),
    [
        (b'{"order":{"total":129}}', "json order.total 129", True),
        (b'{"value":true}', "json value 1", False),
        (b'{"value":false}', "json value false", True),
        (b'{"value":"OK"}', 'json value "OK"', True),
        (b'{"value":null}', "json value null", True),
        (b"{}", "json value null", False),
        (b'{"value":0,"value":1}', "json value 1", False),
        (b'{"value":2}', "json value 3", False),
        (b'{"value":true}' + b" " * (1024 * 1024), "json value true", False),
        (b"\xff", "json value null", False),
    ],
)
def test_json_assertion_uses_exact_typed_scalar_and_never_returns_content(body, step, matches):
    response = SimpleNamespace(
        headers={"content-type": "application/json; charset=utf-8"}, body=lambda: body
    )
    assert browser._json_matches(response, step) is matches
    response.headers["content-type"] = "text/plain"
    assert not browser._json_matches(response, step)


@needs_browser
def test_select_press_check_and_explicit_private_filmstrip():
    import io

    from PIL import Image

    files = {
        PAGE: b"""<!doctype html>
    <body><h1>Choose</h1><input type="checkbox" id="opt">
    <select id="color" onchange="document.getElementById('msg').textContent=this.value">
    <option value="red">Red</option><option value="green">Green</option></select>
    <p id="msg">red</p></body>"""
    }
    steps = [
        "unchecked #opt",
        "press #opt Space",
        "checked #opt",
        "select #color green",
        "text #msg green",
    ]
    result = browser.verify(
        files, PAGE, steps=steps, record_steps=True, timeout_s=35, check=lambda: None
    )
    assert result["ok"], result["code"]
    for view in result["views"]:
        frames = view["frames"]
        assert [f["step"] for f in frames] == list(range(len(steps) + 1))
        assert frames[0]["png"] != frames[-1]["png"]
        with Image.open(io.BytesIO(frames[-1]["png"])) as image:
            assert max(image.size) <= 352
    assert (
        browser.verify(files, PAGE, record_steps=True, timeout_s=10, check=lambda: None)["code"]
        == "invalid_steps"
    )


def test_legacy_or_forged_renderer_cannot_attest_recorded_journey(monkeypatch):
    monkeypatch.setattr(cdp_browser, "find_browser_binary", lambda: "synthetic")
    for frames in [
        [],
        [{"step": 0, "png": b"bad"}],
        [{"step": 0, "png": b"x"}, {"step": 1, "png": b"x"}],
    ]:
        monkeypatch.setattr(
            browser,
            "_execute",
            lambda *a, frames=frames: dict(ok=True, views=[dict(failed_step=0, frames=frames)] * 2),
        )
        result = browser.verify(
            SITE, PAGE, steps=["visible #msg"], record_steps=True, timeout_s=10, check=lambda: None
        )
        assert not result["ok"] and result["code"] == "browser_failed"


@needs_browser
def test_dashboard_journey_slider_is_keyboard_accessible_in_offline_chromium():
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "infrastructure/dashboard/static/js/missions.js"
    html = b"""<!doctype html>
    <body><h1>Review</h1>
      <details open data-journey><summary>Inspect steps</summary>
      <label data-step-control hidden>Step
        <input id="frame" type="range" min="0" max="1" value="0">
      </label>
      <ol aria-live="polite">
        <li id="initial" data-journey-frame><p>Start</p></li>
        <li id="result" data-journey-frame><p>Step one</p></li>
      </ol>
      </details><script src="missions.js"></script>
    </body>"""
    result = browser.verify(
        {PAGE: html, "docs/missions.js": script.read_bytes()},
        PAGE,
        steps=[
            "visible #initial",
            "hidden #result",
            "press #frame ArrowUp",
            "visible #result",
            "hidden #initial",
        ],
        timeout_s=30,
        check=lambda: None,
    )
    assert result["ok"], result["code"]


@needs_browser
def test_dashboard_child_selection_keeps_the_limit_and_distinguishes_waiting():
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "infrastructure/dashboard/static/js/missions.js"
    html = """<!doctype html><body><h1>Review</h1>
    <output id="count" data-collect-count></output>
    <input id="next" name="collect" type="checkbox" form="agent-send" data-await-review>
    <input id="first" name="collect" type="checkbox" form="agent-send" checked>
    <input name="collect" type="checkbox" form="agent-send" checked>
    <input name="collect" type="checkbox" form="agent-send" checked>
    <input id="last" name="collect" type="checkbox" form="agent-send" checked>
    <form id="agent-send"><button><span id="label" data-agent-submit>Send</span></button></form>
    <script src="missions.js"></script>
    <script>
      if (!document.querySelector('#next').disabled) throw Error();
    </script></body>"""
    result = browser.verify(
        {PAGE: html.encode(), "docs/missions.js": script.read_bytes()},
        PAGE,
        steps=[
            "text #count 4 av 4 valda",
            "text #label Granska tillsammans",
            "click #first",
            "click #next",
            "text #count 4 av 4 valda",
            "text #label Invänta och granska",
        ],
        timeout_s=30,
        check=lambda: None,
    )
    assert result["ok"], result["code"]


@pytest.mark.parametrize(
    "step",
    [
        'click button="Reserve" button="Cancel"',
        'click button="Reserve" >> nth=1',
        'click button="Res.*"',
        'click [role="button"]',
        'click button="Same  name"',
        'visible heading=" Search"',
        'checked checkbox="Opt in "',
        'press checkbox="Opt in" Backspace',
        'fill label="Account 123456" Test',
        'text status="Result" https://example.com',
        'fill label="Email" person@example.com',
        'click label="one\ntwo"',
        'click unknown="Title"',
        'click label=""',
        'select combobox="Country" dk\n',
        'follow link="Go next" //example',
        'submit button="Save" /next?key=one',
    ],
)
def test_accessible_targets_never_accept_unbounded_selectors_or_payloads(step):
    assert not browser.valid_steps([step], dynamic=True)


def test_navigation_and_response_only_after_an_allowed_activation():
    for step in ['follow link="Checkout" /checkout', 'submit button="Save" /done']:
        assert browser.valid_steps([step], dynamic=True)
        assert not browser.valid_steps([step])
    for step in ['click button="Pay now"', 'press textbox="Quantity" Enter', "press #go Space"]:
        pair = [step, "response GET /api"]
        assert browser.valid_steps(pair, dynamic=True)
        assert not browser.valid_steps(pair)
    for step in ['text heading="Book" OK', 'press label="Name" Tab', "press #go ArrowDown"]:
        assert not browser.valid_steps([step, "response GET /api"], dynamic=True)


@needs_browser
def test_chromium_matches_literal_accessible_names_without_ids():
    files = {
        PAGE: """<!doctype html><meta charset="utf-8"><h1>Välj storlek</h1>
    <label>Antal varor <input value="1"></label>
    <label><input type="checkbox">Lägg till</label>
    <select aria-label="Storlek"><option value="s">Small</option><option value="m">Medium</option></select>
    <button onclick="throw Error()">Visa mer</button>
    <button onclick="document.querySelector('output').textContent=
    document.querySelector('input').value + ' ' + document.querySelector('select').value">Visa</button>
    <output aria-label="Resultat" role="status">Tomt</output>""".encode()
    }
    steps = [
        'fill label="Antal varor" 3',
        'press checkbox="Lägg till" Space',
        'checked checkbox="Lägg till"',
        'select combobox="Storlek" m',
        'click button="Visa"',
        'text status="Resultat" 3 m',
    ]
    result = browser.verify(files, PAGE, steps=steps, timeout_s=35, check=lambda: None)
    assert result["ok"] and len(result["views"]) == 2, result["code"]


@needs_browser
def test_ambiguous_named_controls_fail_without_choosing_the_first_match():
    files = {PAGE: b"<h1>Directory</h1><button>Open</button><button>Open</button>"}
    result = browser.verify(
        files, PAGE, steps=['click button="Open"'], timeout_s=35, check=lambda: None
    )
    assert not result["ok"] and len(result["views"]) == 2
    assert all(v["failed_step"] == 1 for v in result["views"])
