"""Tests for P0 Preview Truthfulness, P2 Sandbox Preview Shim, Diagnostics, Lineage Dedup, and Captions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.integrations.wp.png_composite import _encode_png_rgb
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.review import preview_coordinator
from ecom_ops.wp_ops.review.preview.diff_overlay import (
    apply_preview_shim,
    count_css_selector_matches,
    has_active_keyframes,
)
from ecom_ops.wp_ops.review.store import _SANDBOX_ONLY_FILES, _unified, public_plan
from ecom_ops.wp_ops.review.workspace_io import ReviewError, tree_hash
from ecom_ops.wp_ops.review_plan import ReviewPlans
from ecom_ops.wp_ops.tools.loop_state import AttachmentTracker, ReviewMetaTracker
from ecom_ops.wp_ops.tools.preview import resolve_self_check_image_path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "wp_sites.yaml"


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    buf = bytearray(rgb * (width * height))
    return _encode_png_rgb(width, height, buf)


def _half_split_png(width: int, height: int, left: tuple[int, int, int], right: tuple[int, int, int]) -> bytes:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            col = left if x < width // 2 else right
            off = (y * width + x) * 3
            buf[off : off + 3] = bytes(col)
    return _encode_png_rgb(width, height, buf)


def _setup_workspace(
    tmp_path: Path,
    *,
    plan_id: str = "wr-111111111111",
    site_id: str = "azom-no",
    theme_relationship: str = "child",
    base_files: dict[str, str] | None = None,
    work_files: dict[str, str] | None = None,
    preview_path: str = "",
    forked_from: str = "",
    variant_group: str = "",
) -> tuple[ReviewPlans, Path]:
    plans = ReviewPlans(data_dir=tmp_path, registry_path=REGISTRY)
    ws_dir = tmp_path / "wp_workspaces" / site_id / plan_id
    (ws_dir / "base").mkdir(parents=True, exist_ok=True)
    (ws_dir / "work").mkdir(parents=True, exist_ok=True)
    for rel, content in (base_files or {}).items():
        p = ws_dir / "base" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    for rel, content in (work_files or {}).items():
        p = ws_dir / "work" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    existing = plans._load()
    existing.append(
        {
            "plan_id": plan_id,
            "site_id": site_id,
            "environment": "production",
            "kind": "theme",
            "slug": "azom-no-woocommerce-26-1-5-child",
            "work_slug": "azom-no-woocommerce-26-1-5-child",
            "theme_relationship": theme_relationship,
            "status": "validated",
            "risk": "low",
            "base_sha256": tree_hash(ws_dir / "base"),
            "work_sha256": tree_hash(ws_dir / "work"),
            "created_at": "2026-12-03T00:00:00+00:00",
            "expires_at": "2099-01-01T00:00:00+00:00",
            "review_path": f"/wp/{site_id}/reviews/{plan_id}",
            "preview_path": preview_path,
            "forked_from": forked_from,
            "variant_group": variant_group,
        }
    )
    plans._save(existing)
    return plans, ws_dir


def _enable_live_preview(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")


def test_pre_chrome_noop_guard_blocks_chrome_for_php_only_and_new_unpreviewed_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_live_preview(monkeypatch, tmp_path)
    plans, _ws_dir = _setup_workspace(
        tmp_path,
        plan_id="wr-aaaa11111111",
        theme_relationship="child",
        base_files={
            "style.css": "/* Theme Name: Child */\n.existing { color: #111; }\n",
            "functions.php": "<?php\n// base\n",
        },
        work_files={
            "style.css": "/* Theme Name: Child */\n.existing { color: #111; }\n",
            "functions.php": "<?php\n// base\nadd_action('wp_head', function() { echo '<div class=\"slide\"></div>'; });\n",
            "inc/volvo-slideshow.php": "<?php\n// newly created PHP file\n",
            "assets/slider.js": "console.log('slide');\n",
        },
    )

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": '<html><head></head><body><section class="hero"><h1>Shop</h1></section></body></html>',
            "bytes": 84,
        },
    )

    chrome_called = False

    def _forbid_capture(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal chrome_called
        chrome_called = True
        raise AssertionError("Chrome capture_preview must NOT be launched on overlay no-op!")

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", _forbid_capture)

    res = plans.live_preview("azom-no", "wr-aaaa11111111", actor="oscar", path="/butikk/volvo/")
    assert res.ok is True
    assert chrome_called is False
    assert res.data["preview_rendered_changes"] is False
    assert res.data["preview_noop_reason"] == "php_not_executed_in_static_overlay"
    assert res.data["needs_visual_fix"] is True
    assert res.data["screenshots"] == []
    assert res.data["screenshot_paths"] == []
    assert res.data["preview_html_ready"] is False
    assert res.data["self_check_image_path"] is None
    assert "inc/volvo-slideshow.php" in res.data["new_unpreviewed_files"]
    assert "assets/slider.js" in res.data["new_unpreviewed_files"]
    assert "preview_shim" in str(res.data["preview_hint"])

    # Also verify through wp_preview_page tool surface
    tools = WpAgentTools()
    out = tools.execute(
        "wp_preview_page",
        {"site_id": "azom-no", "plan_id": "wr-aaaa11111111", "path": "/butikk/volvo/"},
        actor="oscar",
    )
    assert out.data["ok"] is True
    assert out.data["status"] == "preview_noop"
    assert out.data["preview_rendered_changes"] is False
    assert out.data["preview_noop_reason"] == "php_not_executed_in_static_overlay"
    assert out.data["needs_visual_fix"] is True
    assert out.data["attachments_count"] == 0
    assert out.attachments == ()
    assert out.data["self_check_image_path"] is None
    assert chrome_called is False


def test_pre_chrome_noop_guard_js_only_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable_live_preview(monkeypatch, tmp_path)
    plans, _ws_dir = _setup_workspace(
        tmp_path,
        plan_id="wr-aaaa22222222",
        theme_relationship="child",
        base_files={"style.css": "/* Theme Name: Child */\n"},
        work_files={
            "style.css": "/* Theme Name: Child */\n",
            "assets/carousel.js": "window.carousel = true;\n",
        },
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": "<html><head></head><body><main>Volvo</main></body></html>",
            "bytes": 60,
        },
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.capture_preview",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run Chrome")),
    )
    res = plans.live_preview("azom-no", "wr-aaaa22222222", actor="oscar", path="/")
    assert res.ok is True
    assert res.data["preview_rendered_changes"] is False
    assert res.data["preview_noop_reason"] == "no_visible_static_changes"
    assert res.data["new_unpreviewed_files"] == ["assets/carousel.js"]


def test_post_render_diagnostics_pixel_diff_keyframes_selectors_and_safe_self_check_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_live_preview(monkeypatch, tmp_path)
    css_body = (
        "/* Theme Name: Child */\n"
        "@keyframes volvoSlide { 0% { opacity: 1; } 50% { opacity: 0; } 100% { opacity: 1; } }\n"
        ".hero-banner > h1 { color: #fff; animation: volvoSlide 8s infinite; }\n"
        ".nonexistent-widget { display: block; }\n"
    )
    _plans, ws_dir = _setup_workspace(
        tmp_path,
        plan_id="wr-bbbb11111111",
        theme_relationship="child",
        base_files={"style.css": "/* Theme Name: Child */\n"},
        work_files={"style.css": css_body},
    )
    live_png = _solid_png(8, 8, (0, 0, 0))
    preview_png = _half_split_png(8, 8, (0, 0, 0), (255, 0, 0))

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": '<html><head></head><body><div class="hero-banner"><h1>Shop</h1></div></body></html>',
            "bytes": 82,
        },
    )

    def _fake_capture(_site: Any, *, artifact_dir: Path, **_kw: Any) -> dict[str, Any]:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "live-desktop.png").write_bytes(live_png)
        (artifact_dir / "preview-desktop.png").write_bytes(preview_png)
        (artifact_dir / "live-mobile.png").write_bytes(live_png)
        (artifact_dir / "preview-mobile.png").write_bytes(preview_png)
        return {
            "blocked_counts": {},
            "screenshots": ["live-desktop.png", "preview-desktop.png", "live-mobile.png", "preview-mobile.png"],
            "revisions": {"live": {}, "preview": {}},
            "visual_health": {
                "desktop": {"found": True, "warnings": ["contrast_low"]},
                "warnings": ["desktop: contrast_low"],
                "ok": False,
            },
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", _fake_capture)

    tools = WpAgentTools()
    out = tools.execute(
        "wp_preview_page",
        {
            "site_id": "azom-no",
            "plan_id": "wr-bbbb11111111",
            "path": "/butikk/volvo/",
            "reuse_live_baseline": False,
        },
        actor="oscar",
    )
    assert out.data["ok"] is True
    assert out.data["preview_rendered_changes"] is True
    assert out.data["preview_noop_reason"] is None
    assert out.data["keyframes_active"] is True
    assert out.data["css_selector_match_counts"] == {
        ".hero-banner > h1": 1,
        ".nonexistent-widget": 0,
    }
    assert out.data["pixel_diff_ratio"] == pytest.approx(0.5, abs=0.01)
    assert out.data["pixel_diff_advisory"] is False
    assert out.data["visual_health_ok"] is False
    assert out.data["needs_visual_fix"] is True

    # Preferred order: compare-desktop first, then preview before live
    shots = out.data["screenshots"]
    assert shots[0] == "compare-desktop.png"
    assert shots.index("preview-desktop.png") < shots.index("live-desktop.png")
    assert shots.index("preview-mobile.png") < shots.index("live-mobile.png")

    # self_check_image_path is clean workspace-relative, NEVER leaking host absolute path
    rel_self_check = out.data["self_check_image_path"]
    assert rel_self_check == "wp_workspaces/azom-no/wr-bbbb11111111/artifacts/compare-desktop.png"
    assert str(tmp_path) not in json.dumps(out.data)
    assert str(ws_dir) not in json.dumps(out.data)

    # Resolver helper validates strictly inside data_dir/wp_workspaces and rejects escapes
    resolved = resolve_self_check_image_path(rel_self_check, data_dir=tmp_path)
    assert resolved == (ws_dir / "artifacts" / "compare-desktop.png").resolve()
    assert resolve_self_check_image_path("/etc/passwd", data_dir=tmp_path) is None
    assert resolve_self_check_image_path("wp_workspaces/azom-no/wr-bbbb11111111/artifacts/../../etc/passwd", data_dir=tmp_path) is None
    assert resolve_self_check_image_path("wp_workspaces/azom-no/wr-bbbb11111111/artifacts/evil.png", data_dir=tmp_path) is None


def test_sandbox_preview_shim_all_positions_sanitization_pii_and_hash_invariance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Verify _SANDBOX_ONLY_FILES and _unified exclusion
    assert "preview_overlay.json" in _SANDBOX_ONLY_FILES

    base_html = '<html><head></head><body><section class="hero"><h1>Shop</h1></section></body></html>'
    for pos, check_fn in [
        ("replace_inner", lambda h: '<section class="hero"><div class="s">X</div></section>' in h),
        ("prepend", lambda h: '<section class="hero"><div class="s">X</div><h1>Shop</h1></section>' in h),
        ("append", lambda h: '<section class="hero"><h1>Shop</h1><div class="s">X</div></section>' in h),
        ("before", lambda h: '<div class="s">X</div><section class="hero">' in h),
        ("after", lambda h: '</section><div class="s">X</div>' in h),
    ]:
        updated, matched, css_bytes = apply_preview_shim(
            base_html,
            selector="section.hero",
            position=pos,
            sanitized_html='<div class="s">X</div>',
            shim_css=".s { opacity: 1; }",
        )
        assert matched is True
        assert css_bytes > 0
        assert check_fn(updated), f"position={pos} failed: {updated}"

    assert has_active_keyframes(["@keyframes fade { from { opacity: 0; } to { opacity: 1; } }"]) is True
    assert count_css_selector_matches(base_html, ["section.hero h1 { color: red; }"]) == {"section.hero h1": 1}

    # End-to-end wp_preview_page with preview_shim on PHP-only workspace
    _enable_live_preview(monkeypatch, tmp_path)
    plans, ws_dir = _setup_workspace(
        tmp_path,
        plan_id="wr-cccc11111111",
        theme_relationship="child",
        base_files={
            "style.css": "/* Theme Name: Child */\n",
            "functions.php": "<?php\n",
        },
        work_files={
            "style.css": "/* Theme Name: Child */\n",
            "functions.php": "<?php\nadd_action('wp_head', 'azom_volvo_slideshow');\n",
        },
    )
    work_hash_before = tree_hash(ws_dir / "work")

    # Even if someone places preview_overlay.json in work/, _unified excludes it
    (ws_dir / "work" / "preview_overlay.json").write_text('{"selector":".hero"}', encoding="utf-8")
    assert "preview_overlay.json" not in _unified(ws_dir)
    (ws_dir / "work" / "preview_overlay.json").unlink()
    assert tree_hash(ws_dir / "work") == work_hash_before

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": base_html,
            "bytes": len(base_html),
        },
    )
    captured_htmls: list[str] = []

    def _fake_capture(_site: Any, *, artifact_dir: Path, revisions: list[tuple[str, str]], **_kw: Any) -> dict[str, Any]:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        for label, body in revisions:
            if label == "preview":
                captured_htmls.append(body)
        (artifact_dir / "live-desktop.png").write_bytes(_solid_png(4, 4, (0, 0, 0)))
        (artifact_dir / "preview-desktop.png").write_bytes(_solid_png(4, 4, (255, 255, 255)))
        return {
            "blocked_counts": {},
            "screenshots": ["live-desktop.png", "preview-desktop.png"],
            "revisions": {"live": {}, "preview": {}},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", _fake_capture)

    tools = WpAgentTools()
    # Viewer RBAC denied before writing shim
    denied = tools.execute(
        "wp_preview_page",
        {
            "site_id": "azom-no",
            "plan_id": "wr-cccc11111111",
            "preview_shim": {"selector": ".hero", "position": "prepend", "html": "<div>Ok</div>"},
        },
        actor="jonatan",
    )
    assert denied.data["ok"] is False
    assert not (ws_dir / "artifacts" / "preview_overlay.json").exists()

    # Rejects PII
    pii_res = tools.execute(
        "wp_preview_page",
        {
            "site_id": "azom-no",
            "plan_id": "wr-cccc11111111",
            "preview_shim": {
                "selector": ".hero",
                "position": "prepend",
                "html": "<p>Kontakta anna.svensson@gmail.com</p>",
            },
        },
        actor="oscar",
    )
    assert pii_res.data["error_class"] == "RealPiiRefused"

    # Rejects unsafe CSS (expression, javascript:, @import, external url)
    for bad_css in (
        ".x { width: expression(alert(1)); }",
        ".x { background: url('javascript:alert(1)'); }",
        "@import url('https://evil.example/a.css');",
        ".x { background-image: url('https://evil.example/bg.png'); }",
        r".x { background: j\61vascript:alert(1); }",
    ):
        bad_css_res = tools.execute(
            "wp_preview_page",
            {
                "site_id": "azom-no",
                "plan_id": "wr-cccc11111111",
                "preview_shim": {
                    "selector": ".hero",
                    "position": "prepend",
                    "html": '<div class="x">Slide</div>',
                    "css": bad_css,
                },
            },
            actor="oscar",
        )
        assert bad_css_res.data["error_class"] == "InvalidToolArguments", f"Expected reject for: {bad_css}"

    # Valid shim with malicious script/onclick stripped + valid @keyframes + same-site image URL allowed
    good = tools.execute(
        "wp_preview_page",
        {
            "site_id": "azom-no",
            "plan_id": "wr-cccc11111111",
            "path": "/butikk/volvo/",
            "preview_shim": {
                "selector": ".hero",
                "position": "prepend",
                "html": (
                    '<div class="volvo-slides" onclick="alert(1)">'
                    '<script>evil()</script>'
                    '<a href="javascript:alert(1)">Volvo</a>'
                    '<img src="https://azom.no/wp-content/uploads/volvo1.jpg" alt="Volvo">'
                    "</div>"
                ),
                "css": (
                    "@keyframes volvoFade { 0% { opacity: 1; } 100% { opacity: 0.4; } }\n"
                    '.volvo-slides { background-image: url("/wp-content/uploads/volvo1.jpg"); '
                    "animation: volvoFade 6s infinite; }"
                ),
            },
        },
        actor="oscar",
    )
    assert good.data["ok"] is True
    assert good.data["preview_rendered_changes"] is True
    assert good.data["preview_mode"] == "sandbox_html_css_shim"
    assert good.data["preview_disclaimer"] == "HTML/CSS-förhandsvisning — PHP ej exekverad"
    assert good.data["keyframes_active"] is True
    assert good.data["pixel_diff_ratio"] == pytest.approx(1.0, abs=0.01)
    assert good.data["pixel_diff_advisory"] is True
    assert len(good.attachments) >= 2

    # Sanitized HTML has zero script/onclick/javascript:
    rendered_html = captured_htmls[-1]
    assert "<script" not in rendered_html.lower()
    assert "onclick" not in rendered_html.lower()
    assert "javascript:" not in rendered_html.lower()
    assert "volvo-slides" in rendered_html

    # work/ tree_hash and wp_workspace_diff are 100% unchanged!
    assert tree_hash(ws_dir / "work") == work_hash_before
    diff_out = plans.workspace_diff("azom-no", "wr-cccc11111111", actor="oscar")
    assert diff_out.ok is True
    assert "preview_overlay.json" not in str(diff_out.data.get("diff") or "")
    assert all(f.get("path") != "preview_overlay.json" for f in diff_out.data.get("changed_files") or [])

    # Subsequent wp_preview_page without preview_shim automatically reuses persisted shim
    reused = tools.execute(
        "wp_preview_page",
        {"site_id": "azom-no", "plan_id": "wr-cccc11111111", "path": "/butikk/volvo/"},
        actor="oscar",
    )
    assert reused.data["ok"] is True
    assert reused.data["preview_mode"] == "sandbox_html_css_shim"
    assert reused.data["preview_rendered_changes"] is True


def test_attachment_tracker_fork_parent_dedup_sibling_variants_and_revision_replacement(
    tmp_path: Path,
) -> None:
    parent_id = "wr-aaaaaaaa0001"
    child_id = "wr-bbbbbbbb0002"
    sibling_id = "wr-cccccccc0003"

    # Case 1: Forked child supersedes parent (NOT in a shared variant_group) -> drops parent PNGs
    tracker = AttachmentTracker()
    tracker.record(
        "wp_preview_page",
        {"plan_id": parent_id},
        {"ok": True, "plan_id": parent_id},
        ("/p/parent-compare-desktop.png", "/p/parent-preview-desktop.png", "/p/parent-live-desktop.png"),
        site_id="azom-no",
    )
    assert len(tracker.attachments) == 3

    tracker.record(
        "wp_preview_page",
        {"plan_id": child_id},
        {"ok": True, "plan_id": child_id, "forked_from": parent_id, "base_plan_id": parent_id},
        ("/p/child-compare-desktop.png", "/p/child-preview-desktop.png"),
        site_id="azom-no",
    )
    assert parent_id not in tracker.plan_attachments
    assert tracker.attachments == ["/p/child-compare-desktop.png", "/p/child-preview-desktop.png"]

    # Case 2: Same plan_id produces a newer preview in self-check iteration 2 -> replaces old PNGs cleanly
    tracker.record(
        "wp_preview_page",
        {"plan_id": child_id},
        {"ok": True, "plan_id": child_id},
        ("/p/child-v2-preview-desktop.png", "/p/child-v2-preview-mobile.png"),
        site_id="azom-no",
    )
    assert tracker.attachments == ["/p/child-v2-preview-desktop.png", "/p/child-v2-preview-mobile.png"]

    # Case 3: Sibling variants in same variant_group are BOTH preserved + comparison sheet generated
    comp_file = tmp_path / "compare-desktop.png"
    comp_file.write_bytes(_solid_png(2, 2, (1, 2, 3)))

    class _FakePlans:
        def get(self, pid: str, *, site_id: str) -> dict[str, Any]:
            return {
                parent_id: {"plan_id": parent_id, "variant_group": "hero-ab", "forked_from": ""},
                sibling_id: {"plan_id": sibling_id, "variant_group": "hero-ab", "forked_from": parent_id},
            }[pid]

        def build_variant_comparison(self, _site: str, _pids: list[str]) -> Path:
            return comp_file

    meta = ReviewMetaTracker()
    meta.record(
        "wp_workspace_fork",
        {"plan_id": parent_id, "variant_group": "hero-ab"},
        {"ok": True, "plan_id": sibling_id, "forked_from": parent_id, "variant_group": "hero-ab"},
        site_id="azom-no",
        review_plans_fn=_FakePlans,
    )
    assert meta.plan_parents[sibling_id] == parent_id

    vg_tracker = AttachmentTracker()
    vg_tracker.record(
        "wp_preview_page",
        {"plan_id": parent_id},
        {"ok": True, "plan_id": parent_id, "variant_group": "hero-ab"},
        ("/p/v1-preview-desktop.png",),
        site_id="azom-no",
        variant_group="hero-ab",
        plan_variant_groups={parent_id: "hero-ab", sibling_id: "hero-ab"},
        review_plans_fn=_FakePlans,
    )
    vg_tracker.record(
        "wp_preview_page",
        {"plan_id": sibling_id},
        {"ok": True, "plan_id": sibling_id, "forked_from": parent_id, "variant_group": "hero-ab"},
        ("/p/v2-preview-desktop.png",),
        site_id="azom-no",
        variant_group="hero-ab",
        plan_variant_groups={parent_id: "hero-ab", sibling_id: "hero-ab"},
        review_plans_fn=_FakePlans,
    )
    assert parent_id in vg_tracker.plan_attachments
    assert sibling_id in vg_tracker.plan_attachments
    assert vg_tracker.attachments[0] == str(comp_file)
    assert "/p/v1-preview-desktop.png" in vg_tracker.attachments
    assert "/p/v2-preview-desktop.png" in vg_tracker.attachments


def test_check_executor_preserves_preview_path_and_sandbox_review_error_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_live_preview(monkeypatch, tmp_path)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    plans, _ws_dir = _setup_workspace(
        tmp_path,
        plan_id="wr-dddd11111111",
        theme_relationship="no_child",
        base_files={"style.css": "/* Theme Name: Child */\n"},
        work_files={"style.css": "/* Theme Name: Child */\nbody { color: #222; }\n"},
        preview_path="/butikk/volvo/",
    )

    def _raise_versions_unknown(**_kw: Any) -> dict[str, Any]:
        raise ReviewError("VersionsUnknown", "WordPress/WooCommerce-version saknas i siteregistret.")

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_browser_smoke.run_vertical_theme_render",
        _raise_versions_unknown,
    )
    seen_paths: list[str] = []

    def _fake_fetch(site: Any, path: str = "/", **_kw: Any) -> dict[str, Any]:
        seen_paths.append(path)
        return {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": "<html><head></head><body><h1>Volvo</h1></body></html>",
            "bytes": 55,
        }

    def _fake_capture(_site: Any, *, artifact_dir: Path, **_kw: Any) -> dict[str, Any]:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "live-desktop.png").write_bytes(_solid_png(4, 4, (10, 10, 10)))
        (artifact_dir / "preview-desktop.png").write_bytes(_solid_png(4, 4, (200, 10, 10)))
        return {
            "blocked_counts": {},
            "screenshots": ["preview-desktop.png", "live-desktop.png"],
            "revisions": {"live": {}, "preview": {}},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.fetch_live_html", _fake_fetch)
    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", _fake_capture)

    res = plans.run_checks("azom-no", "wr-dddd11111111", actor="oscar")
    assert res.ok is True
    assert res.data["check_run"]["published"] is False
    assert res.data["status"] == "checks_incomplete"
    assert res.data["sandbox_error_code"] == "VersionsUnknown"
    assert "version" in str(res.data["sandbox_error_detail"]).lower()

    browser_row = next(r for r in res.data["checks"] if r["job"] == "browser_smoke")
    assert browser_row["status"] == "unavailable"
    assert browser_row["reason"] == "sandbox_error:VersionsUnknown"
    assert browser_row["sandbox_error_code"] == "VersionsUnknown"
    assert "VersionsUnknown" in browser_row["summary"]
    assert browser_row["reason"] != "wordpress_browser_runtime_unavailable"

    # Stored public plan retains diagnostic fields
    stored = plans.get("wr-dddd11111111", site_id="azom-no")
    assert stored is not None
    proj = public_plan(stored)
    proj_browser = next(r for r in proj["checks"] if r["job"] == "browser_smoke")
    assert proj_browser["sandbox_error_code"] == "VersionsUnknown"

    # Fallback live_preview used plan.preview_path instead of hardcoded "/"
    assert seen_paths == ["/butikk/volvo/"]


def test_telegram_preview_photo_captions_are_honest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert bot_main._format_preview_photo_caption(Path("live-desktop.png")) == "Live (före): live-desktop.png"
    assert bot_main._format_preview_photo_caption(Path("live-mobile.png")) == "Live (före): live-mobile.png"
    assert bot_main._format_preview_photo_caption(Path("preview-desktop.png")) == "Sandlåda (efter): preview-desktop.png"
    assert bot_main._format_preview_photo_caption(Path("change-desktop.png")) == "Sandlåda (efter): change-desktop.png"
    assert bot_main._format_preview_photo_caption(Path("focus-mobile.png")) == "Sandlåda (efter): focus-mobile.png"
    assert bot_main._format_preview_photo_caption(Path("compare-desktop.png")) == "Jämförelse (före/efter): compare-desktop.png"
    assert bot_main._format_preview_photo_caption(Path("base-desktop.png")) == "PHP-sandlåda: base-desktop.png"
    assert bot_main._format_preview_photo_caption(Path("work-mobile.png")) == "PHP-sandlåda: work-mobile.png"

    # Verify _send_attachments passes honest captions to _send_photo
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    art = tmp_path / "wp_workspaces" / "azom-no" / "wr-eeee11111111" / "artifacts"
    art.mkdir(parents=True)
    png_bytes = _solid_png(2, 2, (1, 2, 3))
    paths = []
    for name in ("compare-desktop.png", "preview-desktop.png", "live-desktop.png", "work-desktop.png"):
        p = art / name
        p.write_bytes(png_bytes)
        paths.append(str(p))

    sent_captions: list[str] = []

    def _fake_send_photo(_token: str, _chat: object, photo_path: Path, *, caption: str = "", **_kw: Any) -> dict[str, Any]:
        sent_captions.append(caption)
        return {"ok": True}

    monkeypatch.setattr(bot_main, "_send_photo", _fake_send_photo)
    sent, attempted = bot_main._send_attachments("tok", 42, tuple(paths))
    assert (sent, attempted) == (4, 4)
    assert sent_captions == [
        "Jämförelse (före/efter): compare-desktop.png",
        "Sandlåda (efter): preview-desktop.png",
        "Live (före): live-desktop.png",
        "PHP-sandlåda: work-desktop.png",
    ]


def test_compute_pixel_diff_ratio_identical_and_missing(tmp_path: Path) -> None:
    p1 = tmp_path / "a.png"
    p2 = tmp_path / "b.png"
    p1.write_bytes(_solid_png(4, 4, (10, 20, 30)))
    p2.write_bytes(_solid_png(4, 4, (10, 20, 30)))
    assert preview_coordinator.compute_pixel_diff_ratio(p1, p2) == 0.0
    assert preview_coordinator.compute_pixel_diff_ratio(p1, tmp_path / "missing.png") is None
