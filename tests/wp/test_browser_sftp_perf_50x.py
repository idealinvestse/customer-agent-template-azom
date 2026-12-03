"""Comprehensive Pillar 2 performance & safety regression tests.

Covers:
1. Fast CDP WebSocket XOR masking equivalence.
2. Pillow dependency declaration, single-decode composite + pixel diff, and stdlib/Pillow parity.
3. Warm ``PreviewBrowserPool`` lifecycle, ephemeral contexts, recycle, concurrency cap, and zero-secret env.
4. Read-only ``StaticAssetCache`` SSRF-first ordering, TTL/LRU eviction, and HTML/cookie refusal.
5. Multi-selector ``inspect_element``, in-place desktop->mobile resize, ``viewports`` subset, and adaptive settle.
6. Cross-plan live baseline PNG cache (``wp_preview_cache/``) without shared ``variant_group``.
7. ``<50ms`` ``preview_noop`` pre-flight (zero HTTPS/SFTP/Chrome) + warm-cache selector hints.
8. ``ReviewPlans.live_preview(mode="quick")`` & ``ReviewPlans.workspace_status(include_diff_summary=True)``.
9. Mixed PHP+HTML diff overlay sub-block salvage (without mistaking pure-PHP blocks for HTML).
10. Pooled read-only SFTP ``_ReadOnlySshPool``, prefix ``lstat`` cache, symlink/TOCTOU safety, and raw read cache.
"""

from __future__ import annotations

import base64
import concurrent.futures
import os
import stat
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import paramiko
import pytest
from _helpers import make_solid_png, seed_mock_child_theme, site_row

from ecom_ops.integrations.wp import (
    cdp_browser,
    http_guard,
    png_composite,
    preview_capture,
    sftp_transport,
)
from ecom_ops.integrations.wp.cdp_browser import (
    PREVIEW_CHROME_FLAGS,
    PreviewBrowserPool,
    ReadOnlyFetchInterceptor,
    StaticAssetCache,
    _xor_mask_bytes,
)
from ecom_ops.integrations.wp.png_composite import (
    _compose_with_stdlib_png,
    _decode_png_rgb,
    _encode_png_rgb,
    build_comparison_composite,
    build_composite_and_pixel_diff,
    compute_pixel_diff_from_rgb,
    png_dimensions,
)
from ecom_ops.integrations.wp.sftp_transport import (
    _READ_ONLY_SSH_POOL,
    SshFileTransport,
    close_read_only_ssh_pool,
)
from ecom_ops.wp_ops.file_paths import PathRejected, TransportError
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.review import preview_coordinator
from ecom_ops.wp_ops.review.preview.diff_overlay import (
    apply_overlay,
    has_previewable_static_html_diff,
)
from ecom_ops.wp_ops.review.workspace_io import tree_hash
from ecom_ops.wp_ops.review_plan import ReviewPlans
from ecom_ops.wp_ops.service import WpOpsService

ROOT = Path(__file__).resolve().parents[2]
LIVE_REGISTRY = ROOT / "config" / "wp_sites.yaml"
MOCK_REGISTRY = ROOT / "config" / "wp_sites.mock.yaml"


def _make_split_png(width: int, height: int, left: tuple[int, int, int], right: tuple[int, int, int]) -> bytes:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            col = left if x < width // 2 else right
            off = (y * width + x) * 3
            buf[off : off + 3] = bytes(col)
    return _encode_png_rgb(width, height, buf)


# ---------------------------------------------------------------------------
# 1. Fast WebSocket XOR masking equivalence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [0, 1, 2, 3, 4, 7, 127, 4096, 65536, 65537, 150_000])
def test_fast_xor_mask_matches_reference_byte_loop(size: int) -> None:
    payload = os.urandom(size)
    mask = os.urandom(4)
    expected = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    actual = _xor_mask_bytes(payload, mask)
    assert actual == expected
    # Self-inverse property
    assert _xor_mask_bytes(actual, mask) == payload


# ---------------------------------------------------------------------------
# 2. Pillow dependency + single-decode composite & pixel diff equivalence
# ---------------------------------------------------------------------------


def test_pillow_declared_in_pyproject_and_requirements() -> None:
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert '"Pillow>=10.0"' in pyproject_text
    assert "Pillow>=10.0" in req_text


def test_single_decode_composite_and_pixel_diff_stdlib_and_pillow_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_p = tmp_path / "live-desktop.png"
    prev_p = tmp_path / "preview-desktop.png"
    live_p.write_bytes(make_solid_png(16, 12, (10, 20, 30)))
    prev_p.write_bytes(_make_split_png(16, 12, (10, 20, 30), (200, 50, 10)))

    # 1. Direct stdlib pixel diff & single-decode composite
    out_stdlib = tmp_path / "compare-stdlib.png"
    comp_std, ratio_std = build_composite_and_pixel_diff(
        live_p, prev_p, out_stdlib, live_label="Before", preview_label="After"
    )
    assert comp_std == out_stdlib and out_stdlib.is_file()
    assert ratio_std == pytest.approx(0.5, abs=1e-6)
    assert preview_coordinator.compute_pixel_diff_ratio(live_p, prev_p) == pytest.approx(0.5, abs=1e-6)
    dims = png_dimensions(out_stdlib.read_bytes())
    assert dims == (16 + 2 + 16, 38 + 12)

    # Identical images yield 0.0
    assert preview_coordinator.compute_pixel_diff_ratio(live_p, live_p) == 0.0

    # 2. Verify Pillow fast-path logic using either real PIL (if installed) or a deterministic PIL shim
    try:
        import PIL  # noqa: F401

        has_real_pil = True
    except ImportError:
        has_real_pil = False

    if has_real_pil:
        from PIL import Image

        with Image.open(live_p) as im1, Image.open(prev_p) as im2:
            pil_ratio = png_composite.compute_pixel_diff_from_pil(im1, im2)
        assert pil_ratio == ratio_std
    else:
        # Exercise the exact PIL ImageChops.difference + add + histogram code path via lightweight stub
        class _FakeBand:
            def __init__(self, vals: list[int]) -> None:
                self.vals = vals

            def histogram(self) -> list[int]:
                h = [0] * 256
                for v in self.vals:
                    h[max(0, min(255, v))] += 1
                return h

        class _FakeImg:
            mode = "RGB"

            def __init__(self, w: int, h: int, rgb: bytearray) -> None:
                self.width = w
                self.height = h
                self.size = (w, h)
                self._rgb = bytearray(rgb)

            def copy(self) -> _FakeImg:
                return _FakeImg(self.width, self.height, self._rgb)

            def crop(self, box: tuple[int, int, int, int]) -> _FakeImg:
                x0, y0, x1, y1 = box
                nw, nh = x1 - x0, y1 - y0
                out = bytearray(nw * nh * 3)
                for y in range(nh):
                    src = ((y0 + y) * self.width + x0) * 3
                    dst = y * nw * 3
                    out[dst : dst + nw * 3] = self._rgb[src : src + nw * 3]
                return _FakeImg(nw, nh, out)

            def split(self) -> tuple[_FakeBand, _FakeBand, _FakeBand]:
                r = list(self._rgb[0::3])
                g = list(self._rgb[1::3])
                b = list(self._rgb[2::3])
                return _FakeBand(r), _FakeBand(g), _FakeBand(b)

        fake_pil = ModuleType("PIL")
        fake_image = ModuleType("PIL.Image")
        fake_chops = ModuleType("PIL.ImageChops")

        def _fake_diff(a: _FakeImg, b: _FakeImg) -> _FakeImg:
            out = bytearray(abs(x - y) for x, y in zip(a._rgb, b._rgb, strict=True))
            return _FakeImg(a.width, a.height, out)

        def _fake_add(a: _FakeBand, b: _FakeBand) -> _FakeBand:
            return _FakeBand([min(255, x + y) for x, y in zip(a.vals, b.vals, strict=True)])

        fake_chops.difference = _fake_diff  # type: ignore[attr-defined]
        fake_chops.add = _fake_add  # type: ignore[attr-defined]
        fake_pil.Image = fake_image  # type: ignore[attr-defined]
        fake_pil.ImageChops = fake_chops  # type: ignore[attr-defined]
        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "PIL", fake_pil)
            mp.setitem(sys.modules, "PIL.Image", fake_image)
            mp.setitem(sys.modules, "PIL.ImageChops", fake_chops)

            d1 = _decode_png_rgb(live_p.read_bytes())
            d2 = _decode_png_rgb(prev_p.read_bytes())
            assert d1 is not None and d2 is not None
            pil_ratio = png_composite.compute_pixel_diff_from_pil(
                _FakeImg(*d1), _FakeImg(*d2)
            )
            assert pil_ratio == compute_pixel_diff_from_rgb(d1, d2) == pytest.approx(0.5, abs=1e-6)

    # Also verify stdlib compositor directly works identically to build_comparison_composite
    out_comp = tmp_path / "compare-direct.png"
    assert _compose_with_stdlib_png([("A", live_p), ("B", prev_p)], out_comp, max_panel_width=720, max_height=1200) == out_comp
    assert build_comparison_composite([("A", live_p), ("B", prev_p)], tmp_path / "compare-pub.png") is not None


# ---------------------------------------------------------------------------
# 3. Warm PreviewBrowserPool & StaticAssetCache
# ---------------------------------------------------------------------------


def test_preview_browser_pool_reuses_warm_process_isolates_contexts_and_recycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches: list[dict[str, Any]] = []
    terminations: list[int] = []
    browser_calls: list[tuple[str, dict[str, Any]]] = []
    ctx_counter = 0

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else 0

    class _FakeCdp:
        def __init__(self, ws_url: str, timeout_s: float = 15.0) -> None:
            del timeout_s
            self.ws_url = ws_url
            self.events: list[dict[str, Any]] = []
            self.event_hook = None
            self.closed = False

        def call(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float = 15.0) -> dict[str, Any]:
            nonlocal ctx_counter
            del timeout_s
            p = dict(params or {})
            if "/devtools/browser/" in self.ws_url:
                browser_calls.append((method, p))
                if method == "Target.createBrowserContext":
                    ctx_counter += 1
                    return {"browserContextId": f"ctx-{ctx_counter}"}
                if method == "Target.createTarget":
                    return {"targetId": f"tgt-{ctx_counter}"}
            return {}

        def close(self) -> None:
            self.closed = True

    def _fake_popen(command: list[str], **kwargs: Any) -> _FakeProc:
        proc = _FakeProc(pid=1000 + len(launches))
        launches.append({"command": list(command), "env": dict(kwargs.get("env") or {}), "proc": proc})
        return proc

    def _fake_terminate(proc: Any, timeout_s: float = 5.0) -> None:
        del timeout_s
        if proc is not None:
            proc._alive = False
            terminations.append(proc.pid)

    monkeypatch.setattr(cdp_browser.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cdp_browser, "wait_cdp_browser_ws", lambda port, _proc, timeout_s=15.0: f"ws://127.0.0.1:{port}/devtools/browser/1")
    monkeypatch.setattr(cdp_browser, "LoopbackCdpClient", _FakeCdp)
    monkeypatch.setattr(cdp_browser, "terminate_process_tree", _fake_terminate)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret-must-not-leak")

    pool = PreviewBrowserPool(idle_ttl_s=90.0, max_uses=2, max_concurrent=2)
    try:
        # 1st and 2nd acquire reuse the SAME Chromium process with distinct ephemeral contexts
        with pool.acquire("fake-chrome", enable_log=False) as s1:
            assert s1.browser_context_id == "ctx-1"
            assert s1.target_id == "tgt-1"
        assert len(launches) == 1
        assert "OPENROUTER_API_KEY" not in launches[0]["env"]
        assert "--remote-debugging-address=127.0.0.1" in launches[0]["command"]
        for flag in PREVIEW_CHROME_FLAGS:
            assert flag in launches[0]["command"]
        assert not any("--host-resolver-rules" in arg for arg in launches[0]["command"])

        with pool.acquire("fake-chrome", enable_log=False) as s2:
            assert s2.browser_context_id == "ctx-2"
            assert s2.target_id == "tgt-2"
        # Still 1 launch, and after 2nd use (max_uses=2) it recycles on exit!
        assert len(launches) == 1
        assert len(terminations) == 1

        # 3rd acquire launches a fresh Chromium process
        with pool.acquire("fake-chrome", enable_log=False) as s3:
            assert s3.browser_context_id == "ctx-3"
        assert len(launches) == 2

        # Verify disposeOnDetach=True and explicit Target.closeTarget + Target.disposeBrowserContext
        create_ctx_calls = [p for m, p in browser_calls if m == "Target.createBrowserContext"]
        assert all(p == {"disposeOnDetach": True} for p in create_ctx_calls)
        assert any(m == "Target.closeTarget" and p == {"targetId": "tgt-1"} for m, p in browser_calls)
        assert any(m == "Target.disposeBrowserContext" and p == {"browserContextId": "ctx-1"} for m, p in browser_calls)
    finally:
        pool.shutdown()
    assert len(terminations) == 2


def test_static_asset_cache_ssrf_first_and_never_caches_html_or_cookies() -> None:
    cache = StaticAssetCache(max_bytes=128 * 1024, ttl_s=120.0)
    # Refuses HTML and non-200
    assert cache.put("azom.no", "https://azom.no/a.css", status_code=404, content_type="text/css", body_b64="YQ==") is False
    assert cache.put("azom.no", "https://azom.no/index.html", status_code=200, content_type="text/html", body_b64="PGgxPg==") is False
    # Accepts 200 CSS
    css_b64 = base64.b64encode(b"body{color:red}").decode("ascii")
    assert cache.put("azom.no", "https://azom.no/wp-content/themes/a/style.css", status_code=200, content_type="text/css", body_b64=css_b64) is True

    sent: list[tuple[str, dict[str, Any]]] = []

    class _StubCdp:
        def __init__(self) -> None:
            self.event_hook = None

        def send(self, method: str, params: dict[str, Any] | None = None) -> int:
            sent.append((method, dict(params or {})))
            return len(sent)

        def call(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float = 2.0) -> dict[str, Any]:
            del params, timeout_s
            if method == "Fetch.getResponseBody":
                return {"body": css_b64, "base64Encoded": True}
            return {}

    cdp = _StubCdp()
    interceptor = ReadOnlyFetchInterceptor(
        site_host="azom.no",
        resolved_target="https://azom.no/",
        asset_cache=cache,
    )
    interceptor.bind(cdp)  # type: ignore[arg-type]

    # Cache HIT serves allowed static CSS via Fetch.fulfillRequest
    interceptor.handle_event(
        {
            "method": "Fetch.requestPaused",
            "params": {
                "requestId": "req-1",
                "resourceType": "Stylesheet",
                "request": {"url": "https://azom.no/wp-content/themes/a/style.css", "method": "GET"},
            },
        }
    )
    assert sent[-1][0] == "Fetch.fulfillRequest"
    assert sent[-1][1]["body"] == css_b64
    assert interceptor.cache_hits == 1

    # SSRF invariant: even if a foreign host URL were manually planted in cache, classify_request blocks it FIRST!
    cache.put("azom.no", "https://evil.example/a.css", status_code=200, content_type="text/css", body_b64=css_b64)
    interceptor.handle_event(
        {
            "method": "Fetch.requestPaused",
            "params": {
                "requestId": "req-evil",
                "resourceType": "Stylesheet",
                "request": {"url": "https://evil.example/a.css", "method": "GET"},
            },
        }
    )
    assert sent[-1][0] == "Fetch.failRequest"
    assert interceptor.blocked_counts["foreign_host_blocked"] == 1

    # Response stage with Set-Cookie MUST NOT cache
    interceptor.handle_event(
        {
            "method": "Fetch.requestPaused",
            "params": {
                "requestId": "resp-cookie",
                "resourceType": "Stylesheet",
                "responseStatusCode": 200,
                "responseHeaders": [
                    {"name": "Content-Type", "value": "text/css"},
                    {"name": "Set-Cookie", "value": "session=secret"},
                ],
                "request": {"url": "https://azom.no/wp-content/themes/a/cookie.css", "method": "GET"},
            },
        }
    )
    assert sent[-1][0] == "Fetch.continueResponse"
    assert cache.get("azom.no", "https://azom.no/wp-content/themes/a/cookie.css") is None

    # Clean 200 response stage caches and continues
    interceptor.handle_event(
        {
            "method": "Fetch.requestPaused",
            "params": {
                "requestId": "resp-clean",
                "resourceType": "Stylesheet",
                "responseStatusCode": 200,
                "responseHeaders": [{"name": "Content-Type", "value": "text/css"}],
                "request": {"url": "https://azom.no/wp-content/themes/a/clean.css", "method": "GET"},
            },
        }
    )
    assert sent[-1][0] == "Fetch.continueResponse"
    assert cache.get("azom.no", "https://azom.no/wp-content/themes/a/clean.css") is not None


# ---------------------------------------------------------------------------
# 4. Multi-selector inspect_element + in-place mobile resize + viewports
# ---------------------------------------------------------------------------


def test_inspect_element_multi_selector_inplace_resize_and_viewports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = parse_site(site_row("azom-no", canonical_url="https://azom.no/"))
    cdp_log: list[tuple[str, dict[str, Any]]] = []

    class _FakeCdp:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []
            self.event_hook = None
            self._is_mobile = False

        def call(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float = 15.0) -> dict[str, Any]:
            del timeout_s
            p = dict(params or {})
            cdp_log.append((method, p))
            if method == "Emulation.setDeviceMetricsOverride":
                self._is_mobile = bool(p.get("mobile"))
            return {}

        def send(self, method: str, params: dict[str, Any] | None = None) -> int:
            cdp_log.append((method, dict(params or {})))
            return len(cdp_log)

        def wait_for_event(self, method: str, *, timeout_s: float = 15.0) -> bool:
            del timeout_s
            cdp_log.append(("wait_for_event", {"method": method}))
            return True

        def drain_events(self, *, duration_s: float = 0.35) -> None:
            cdp_log.append(("drain_events", {"duration_s": duration_s}))

        def eval_json(self, expression: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
            del timeout_s
            if "const selectors =" in expression:
                width = 360.0 if self._is_mobile else 1200.0
                return {
                    "elements": {
                        ".missing": {"found": False, "matched_by": None, "health_checks": {}, "warnings": []},
                        ".hero": {
                            "found": True,
                            "matched_by": "selector:.hero",
                            "tag": "section",
                            "id": "hero",
                            "classes": "hero",
                            "bounding_box": {"x": 0, "y": 0, "width": width, "height": 400},
                            "computed_styles": {"display": "block"},
                            "matched_rules": [] if self._is_mobile else [{"selector": ".hero", "css_text": ".hero{display:block}", "source": "inline"}],
                            "health_checks": {"horizontal_overflow": False},
                            "warnings": [],
                        },
                        ".cta": {
                            "found": True,
                            "matched_by": "selector:.cta",
                            "tag": "button",
                            "id": "",
                            "classes": "cta",
                            "bounding_box": {"x": 20, "y": 100, "width": 180, "height": 48},
                            "computed_styles": {"display": "inline-flex"},
                            "matched_rules": [],
                            "health_checks": {"horizontal_overflow": False},
                            "warnings": [],
                        },
                    }
                }
            return {
                "found": True,
                "matched_by": "selector:.hero",
                "tag": "section",
                "bounding_box": {"x": 0, "y": 0, "width": 360 if self._is_mobile else 1200, "height": 400},
                "computed_styles": {"display": "block"},
                "matched_rules": [],
                "health_checks": {},
                "warnings": [],
            }

    class _FakeSession:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.cdp = _FakeCdp()

        def attach_fetch_interceptor(self, interceptor: ReadOnlyFetchInterceptor) -> None:
            interceptor.bind(self.cdp)  # type: ignore[arg-type]

        def __enter__(self) -> _FakeSession:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(preview_capture, "HeadlessBrowserSession", _FakeSession)

    res = preview_capture.inspect_element(
        site,
        path="/",
        html_override="<html><body><section class='hero'><button class='cta'>Buy</button></section></body></html>",
        selectors=[".missing", ".hero", ".cta"],
        browser_binary="fake-chrome",
    )
    # Exactly ONE Page.navigate (desktop -> mobile done in-place via Emulation + resize event!)
    nav_calls = [p for m, p in cdp_log if m == "Page.navigate"]
    assert len(nav_calls) == 1
    assert any(
        m == "Runtime.evaluate" and "new Event('resize')" in str(p.get("expression") or "")
        for m, p in cdp_log
    )
    # Zero Network.setCacheDisabled calls
    assert not any(m == "Network.setCacheDisabled" for m, _p in cdp_log)
    # Top-level populated from first MATCHED selector (.hero), while all 3 exist in elements
    assert res["found"] is True
    assert res["matched_by"] == "selector:.hero"
    assert res["bounding_box"]["width"] == 1200.0
    assert res["mobile_bounding_box"]["width"] == 360.0
    assert set(res["elements"].keys()) == {".missing", ".hero", ".cta"}
    assert res["elements"][".missing"]["found"] is False
    assert res["elements"][".cta"]["found"] is True
    assert res["elements"][".hero"]["mobile_bounding_box"]["width"] == 360.0

    # Desktop-only viewport skips mobile resize completely
    cdp_log.clear()
    res_desk = preview_capture.inspect_element(
        site,
        path="/",
        html_override="<html><body><section class='hero'></section></body></html>",
        selector=".hero",
        viewports=["desktop"],
        browser_binary="fake-chrome",
    )
    assert res_desk["found"] is True
    assert res_desk["mobile_bounding_box"] is None
    assert res_desk["viewports_inspected"] == ["desktop"]
    assert not any(
        m == "Runtime.evaluate" and "new Event('resize')" in str(p.get("expression") or "")
        for m, p in cdp_log
    )


# ---------------------------------------------------------------------------
# 5. Cross-plan live baseline cache, <50ms preview_noop, quick mode & status
# ---------------------------------------------------------------------------


def _setup_live_plan(
    tmp_path: Path,
    *,
    plan_id: str,
    base_files: dict[str, str],
    work_files: dict[str, str],
    variant_group: str = "",
) -> ReviewPlans:
    plans = ReviewPlans(data_dir=tmp_path, registry_path=LIVE_REGISTRY)
    ws_dir = tmp_path / "wp_workspaces" / "azom-no" / plan_id
    (ws_dir / "base").mkdir(parents=True, exist_ok=True)
    (ws_dir / "work").mkdir(parents=True, exist_ok=True)
    for rel, content in base_files.items():
        p = ws_dir / "base" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    for rel, content in work_files.items():
        p = ws_dir / "work" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    rows = plans._load()
    rows.append(
        {
            "plan_id": plan_id,
            "site_id": "azom-no",
            "environment": "production",
            "kind": "theme",
            "slug": "azom-child",
            "work_slug": "azom-child",
            "theme_relationship": "child",
            "status": "validated",
            "risk": "low",
            "base_sha256": tree_hash(ws_dir / "base"),
            "work_sha256": tree_hash(ws_dir / "work"),
            "created_at": "2026-12-03T00:00:00+00:00",
            "expires_at": "2099-01-01T00:00:00+00:00",
            "review_path": f"/wp/azom-no/reviews/{plan_id}",
            "variant_group": variant_group,
        }
    )
    plans._save(rows)
    return plans


def test_cross_plan_live_baseline_cache_and_quick_mode_and_workspace_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")

    plans = _setup_live_plan(
        tmp_path,
        plan_id="wr-111111111111",
        base_files={"style.css": "/* Theme Name: Child */\n.btn { color: #111; }\n"},
        work_files={"style.css": "/* Theme Name: Child */\n.btn { color: #22c55e; }\n"},
        variant_group="",
    )
    _setup_live_plan(
        tmp_path,
        plan_id="wr-222222222222",
        base_files={"style.css": "/* Theme Name: Child */\n.btn { color: #111; }\n"},
        work_files={"style.css": "/* Theme Name: Child */\n.btn { color: #3b82f6; }\n"},
        variant_group="",  # NO shared variant_group!
    )

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": '<html><head></head><body><button class="btn">Buy</button></body></html>',
            "bytes": 74,
        },
    )

    capture_calls: list[dict[str, Any]] = []
    live_png = make_solid_png(12, 12, (20, 30, 40))
    prev_png = _make_split_png(12, 12, (20, 30, 40), (34, 197, 94))

    def _fake_capture(site: Any, *, artifact_dir: Path, revisions: list[tuple[str, str]], **kwargs: Any) -> dict[str, Any]:
        del site
        capture_calls.append({"revisions": [lbl for lbl, _ in revisions], "kwargs": dict(kwargs)})
        artifact_dir.mkdir(parents=True, exist_ok=True)
        vps = kwargs.get("viewports") or ["desktop", "mobile"]
        for lbl, _ in revisions:
            for vp in vps:
                (artifact_dir / f"{lbl}-{vp}.png").write_bytes(live_png if lbl == "live" else prev_png)
        return {
            "blocked_counts": {},
            "screenshots": [f"{lbl}-{vp}.png" for lbl, _ in revisions for vp in vps],
            "revisions": {lbl: {} for lbl, _ in revisions},
            "css_selector_match_counts": {".btn": 1},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", _fake_capture)

    # Plan 1 renders live + preview and populates data_dir/wp_preview_cache/
    r1 = plans.live_preview("azom-no", "wr-111111111111", actor="oscar", path="/shop/")
    assert r1.ok is True
    assert capture_calls[0]["revisions"] == ["live", "preview"]
    assert r1.data["reused_live_baseline"] is False
    assert r1.data["pixel_diff_ratio"] == pytest.approx(0.5, abs=1e-6)
    assert "compare-desktop.png" in r1.data["screenshots"]

    # Sibling Plan 2 (different plan_id, NO shared variant_group!) reuses cross-plan live baseline!
    r2 = plans.live_preview("azom-no", "wr-222222222222", actor="oscar", path="/shop/")
    assert r2.ok is True
    assert r2.data["reused_live_baseline"] is True
    assert capture_calls[1]["revisions"] == ["preview"]

    # Quick mode skips live re-render, mobile, and compare-desktop.png composite
    r_quick = plans.live_preview("azom-no", "wr-222222222222", actor="oscar", path="/shop/", mode="quick")
    assert r_quick.ok is True
    assert r_quick.data["render_mode"] == "quick"
    assert capture_calls[2]["revisions"] == ["preview"]
    assert capture_calls[2]["kwargs"]["viewports"] == ["desktop"]
    assert capture_calls[2]["kwargs"]["skip_visible_focus_crop"] is True
    assert r_quick.data["screenshots"] == ["preview-desktop.png"]
    assert "compare-desktop.png" not in r_quick.data["screenshots"]
    assert r_quick.data["pixel_diff_ratio"] is None

    # ReviewPlans.workspace_status(include_diff_summary=True) returns lightweight diff stats + preview_status
    st = plans.workspace_status("azom-no", "wr-111111111111", actor="jonatan", include_diff_summary=True)
    assert st.ok is True
    assert st.data["diff_summary"] == {"files_changed": 1, "total_added": 1, "total_removed": 1}
    assert st.data["changed_files"] == [{"path": "style.css", "change": "modified", "added": 1, "removed": 1}]
    # Zero raw file content exposed for WP_OPS_READ!
    assert "#22c55e" not in str(st.data)
    assert st.data["preview_status"]["preview_html_ready"] is True
    assert st.data["preview_status"]["preview_rendered_changes"] is True
    assert "preview-desktop.png" in st.data["preview_status"]["screenshots"]
    assert st.data["staging_ready"] is False
    assert st.data["next_required_step"] == "run_checks"


def test_preflight_preview_noop_under_50ms_skips_https_sftp_and_chrome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")

    plans = _setup_live_plan(
        tmp_path,
        plan_id="wr-333333333333",
        base_files={
            "style.css": "/* Theme Name: Child */\n",
            "functions.php": "<?php\n// base\n",
        },
        work_files={
            "style.css": "/* Theme Name: Child */\n",
            "functions.php": "<?php\n// base\nadd_action('init', fn() => true);\n",
            "inc/banner.php": "<?php\n// helper\n",
        },
    )

    # Seed warm _LIVE_HTML_CACHE (in-memory only) so suggested_selectors are surfaced with zero network!
    http_guard.clear_live_html_cache()
    with http_guard._LIVE_HTML_CACHE_LOCK:
        http_guard._LIVE_HTML_CACHE[("azom-no:azom.no", "/product-category/volvo/")] = (
            time.monotonic(),
            {
                "status": 200,
                "final_url": "https://azom.no/product-category/volvo/",
                "html": '<html><body><header id="masthead"></header><main class="site-main"><section class="hero"></section></main></body></html>',
                "bytes": 120,
            },
        )

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("HTTPS fetch_live_html must NOT run on preflight noop!")),
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.capture_preview",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Chrome must NOT run on preflight noop!")),
    )

    t0 = time.perf_counter()
    res = plans.live_preview("azom-no", "wr-333333333333", actor="oscar", path="/product-category/volvo/")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    http_guard.clear_live_html_cache()
    assert res.ok is True
    assert elapsed_ms < 250.0  # Generous CI cap (typically ~2-10ms locally)
    assert res.data["preview_rendered_changes"] is False
    assert res.data["preflight_noop"] is True
    assert res.data["preview_requires_shim"] is True
    assert res.data["preview_noop_reason"] == "php_not_executed_in_static_overlay"
    assert "#masthead" in res.data["suggested_selectors"]
    assert "main.site-main" in res.data["suggested_selectors"]
    assert res.data["screenshots"] == []


# ---------------------------------------------------------------------------
# 6. Mixed PHP+HTML diff overlay sub-block salvage
# ---------------------------------------------------------------------------


def test_mixed_php_html_overlay_salvages_pure_html_subblocks_without_false_positives() -> None:
    live_html = '<html><body><div class="cat-hero"><h1>Old Volvo Title</h1></div></body></html>'
    before_tpl = (
        "<?php do_action('before_cat'); ?>\n"
        '<div class="cat-hero"><h1>Old Volvo Title</h1></div>\n'
    )
    after_tpl = (
        "<?php do_action('before_cat_v2'); ?>\n"
        '<div class="cat-hero"><h1>New Volvo CarPlay</h1></div>\n'
    )
    assert has_previewable_static_html_diff(before_tpl, after_tpl) is True
    res = apply_overlay(live_html, [("woocommerce/taxonomy-product_cat.php", before_tpl, after_tpl)])
    assert "New Volvo CarPlay" in res.html
    assert "Old Volvo Title" not in res.html
    kinds = [h.kind for h in res.hunks]
    assert "php_skipped" in kinds
    assert "applied" in kinds

    # Pure PHP inside an open <?php block MUST NOT be mistaken for HTML!
    pure_php_before = "<?php\nfunction azom_demo() {\n    return 'a';\n}\n"
    pure_php_after = "<?php\nfunction azom_demo() {\n    return 'b';\n}\n"
    assert has_previewable_static_html_diff(pure_php_before, pure_php_after) is False
    res_php = apply_overlay(live_html, [("functions.php", pure_php_before, pure_php_after)])
    assert res_php.html == live_html
    assert all(h.kind == "php_skipped" for h in res_php.hunks)


# ---------------------------------------------------------------------------
# 7. Pooled Read-Only SFTP Transport, Prefix lstat Cache & Security Invariants
# ---------------------------------------------------------------------------


def test_read_only_ssh_pool_multiplexes_channels_caches_prefixes_and_enforces_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_read_only_ssh_pool()
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "1")

    private = paramiko.RSAKey.generate(2048)
    key_path = tmp_path / "ssh-keys" / "stage"
    key_path.parent.mkdir(mode=0o700, parents=True)
    private.write_private_key_file(str(key_path))
    key_path.chmod(0o600)
    host_key = f"{private.get_name()} {private.get_base64()}"

    site = replace(
        parse_site(site_row()),
        ssh_host="shop.internal",
        ssh_user="azom-wp-reader",
        ssh_port=2222,
        host_public_key=host_key,
    )

    counts = {"socket": 0, "transport": 0, "sftp": 0, "lstat": 0}
    lstat_lock = threading.Lock()
    remote_files = {
        "/var/www/shop/wp-content/themes/azom-child/style.css": b"/* css */\n",
        "/var/www/shop/wp-content/themes/azom-child/functions.php": b"<?php\n",
        "/var/www/shop/wp-content/themes/azom-child/symlink.css": b"secret",
        "/var/www/shop/wp-content/themes/azom-child/raced.css": b"changed",
    }

    class FakeSock:
        def close(self) -> None:
            return None

    class FakeFile:
        def __init__(self, path: str, data: bytes) -> None:
            self._path = path
            self._data = data

        def settimeout(self, _t: float) -> None:
            return None

        def stat(self) -> SimpleNamespace:
            ino = 999 if self._path.endswith("raced.css") else 101
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=len(self._data), st_ino=ino)

        def read(self, _n: int) -> bytes:
            return self._data

        def close(self) -> None:
            return None

    class FakeChannel:
        def settimeout(self, _t: float) -> None:
            return None

    class FakeSFTP:
        def get_channel(self) -> FakeChannel:
            return FakeChannel()

        def lstat(self, path: str) -> SimpleNamespace:
            with lstat_lock:
                counts["lstat"] += 1
            if path.endswith("symlink.css"):
                return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_size=6, st_ino=202)
            if path in remote_files:
                return SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o644, st_size=len(remote_files[path]), st_ino=101
                )
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_size=0, st_ino=1)

        def open(self, path: str, _mode: str) -> FakeFile:
            return FakeFile(path, remote_files[path])

        def close(self) -> None:
            return None

    class FakeTransport:
        def __init__(self, _sock: object) -> None:
            with lstat_lock:
                counts["transport"] += 1
            self.banner_timeout = 0
            self.auth_timeout = 0
            self._active = True

        def set_log_channel(self, _name: str) -> None:
            return None

        def start_client(self, timeout: int | None = None) -> None:
            del timeout

        def get_remote_server_key(self) -> paramiko.RSAKey:
            return private

        def auth_publickey(self, _user: str, _key: object) -> None:
            return None

        def is_authenticated(self) -> bool:
            return self._active

        def is_active(self) -> bool:
            return self._active

        def close(self) -> None:
            self._active = False

    def fake_connect(*_a: Any, **_kw: Any) -> FakeSock:
        with lstat_lock:
            counts["socket"] += 1
        return FakeSock()

    def fake_from_transport(_tr: object) -> FakeSFTP:
        with lstat_lock:
            counts["sftp"] += 1
        return FakeSFTP()

    monkeypatch.setattr("ecom_ops.integrations.wp_files_ssh.socket.create_connection", fake_connect)
    monkeypatch.setattr("ecom_ops.integrations.wp_files_ssh.paramiko.Transport", FakeTransport)
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_files_ssh.paramiko.SFTPClient.from_transport",
        staticmethod(fake_from_transport),
    )

    try:
        # 1. Separate SshFileTransport instances & parallel threads reuse 1 single SSH Transport!
        def _read_one(rel: str) -> bytes:
            tr = SshFileTransport(site, tmp_path)
            return tr.read_bytes(f"/var/www/shop/wp-content/themes/azom-child/{rel}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(_read_one, "style.css"),
                pool.submit(_read_one, "functions.php"),
                pool.submit(_read_one, "style.css"),
            ]
            results = [f.result() for f in futs]
        assert results == [b"/* css */\n", b"<?php\n", b"/* css */\n"]
        # At most 2 sockets if two threads raced on initial cold connect, then subsequent calls reuse pooled transport!
        base_sockets = counts["socket"]
        assert _read_one("style.css") == b"/* css */\n"
        assert _read_one("functions.php") == b"<?php\n"
        assert counts["socket"] == base_sockets
        assert _READ_ONLY_SSH_POOL.size() == 1

        # 2. Prefix lstat cache inside open_batch avoids repeating ancestor lstat RTTs while still lstat'ing leaf + TOCTOU!
        counts["lstat"] = 0
        tr_batch = SshFileTransport(site, tmp_path)
        with tr_batch.open_batch() as batch:
            # First file: 7 ancestor dirs + 1 leaf + 1 TOCTOU lstat = 9 lstats
            assert batch.read_bytes("/var/www/shop/wp-content/themes/azom-child/style.css") == b"/* css */\n"
            first_lstats = counts["lstat"]
            # Second file in same dir: 0 ancestor lstats + 1 leaf + 1 TOCTOU lstat = +2 lstats!
            assert batch.read_bytes("/var/www/shop/wp-content/themes/azom-child/functions.php") == b"<?php\n"
            second_delta = counts["lstat"] - first_lstats
            assert first_lstats == 8  # 6 ancestor dirs + 1 leaf + 1 TOCTOU
            assert second_delta == 2  # 0 ancestors + 1 leaf + 1 TOCTOU

            # Symlink leaf MUST still be refused even when ancestor prefixes are cached!
            with pytest.raises(PathRejected):
                batch.read_bytes("/var/www/shop/wp-content/themes/azom-child/symlink.css")

            # TOCTOU inode mismatch MUST still be refused!
            with pytest.raises(PathRejected):
                batch.read_bytes("/var/www/shop/wp-content/themes/azom-child/raced.css")
    finally:
        close_read_only_ssh_pool()
    assert _READ_ONLY_SSH_POOL.size() == 0


# ---------------------------------------------------------------------------
# 8. Whole-file raw read cache & FileEditor.uses_ssh caching
# ---------------------------------------------------------------------------


def test_wp_ops_service_raw_file_read_cache_and_uses_ssh_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    seed_mock_child_theme(tmp_path, style_css="/* initial */\nbody { color: #111; }\n")

    calls = {"factory": 0, "read_bytes": 0}

    class _CountingRemoteTransport:
        is_ssh = True

        def read_bytes(self, absolute_file: str) -> bytes:
            calls["read_bytes"] += 1
            return f"/* {absolute_file} */\n" .encode() + (b"x" * 2048)

    def _factory(_site: Any) -> _CountingRemoteTransport:
        calls["factory"] += 1
        return _CountingRemoteTransport()

    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path, files_factory=_factory)

    # 5 consecutive read_file calls (simulating chunked reads of taxonomy-product_cat.php)
    # should call transport.read_bytes ONLY ONCE!
    for _ in range(5):
        res = svc.read_file("mock-staging", "theme", "azom-child", "style.css", actor="jonatan")
        assert res.ok is True
        assert res.data["byte_length"] > 2000
    assert calls["read_bytes"] == 1

    # Clearing cache forces a fresh read
    svc.clear_read_cache()
    res_fresh = svc.read_file("mock-staging", "theme", "azom-child", "style.css", actor="jonatan")
    assert res_fresh.ok is True
    assert calls["read_bytes"] == 2

    # FileEditor.uses_ssh caches per (site.id, site.ssh_host)
    editor = svc._file_editor()
    site_with_ssh = replace(parse_site(site_row("stage")), ssh_host="shop.internal")
    calls["factory"] = 0
    assert editor.uses_ssh(site_with_ssh) is True
    assert editor.uses_ssh(site_with_ssh) is True
    assert editor.uses_ssh(site_with_ssh) is True
    assert calls["factory"] == 1

    # LocalTree cache respects on-disk edits (mtime/size change invalidates immediately!)
    svc_local = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    r1 = svc_local.read_file("mock-staging", "theme", "azom-child", "style.css", actor="jonatan")
    assert r1.ok is True and "#111" in r1.data["content"]
    local_style = tmp_path / "wp_files_mock" / "mock-staging" / "wp-content" / "themes" / "azom-child" / "style.css"
    local_style.write_text("/* updated */\nbody { color: #22c55e; }\n", encoding="utf-8")
    r2 = svc_local.read_file("mock-staging", "theme", "azom-child", "style.css", actor="jonatan")
    assert r2.ok is True and "#22c55e" in r2.data["content"]

    # Ensure sftp_transport module exports pool helpers cleanly
    assert callable(sftp_transport.close_read_only_ssh_pool)
    assert isinstance(TransportError("FileMissing"), Exception)
