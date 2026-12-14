"""Phase 6 tests: intent/region-aware visual regression & unified sanitized Swedish status model."""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    make_solid_png,
    passing_catalog,
    seed_mock_child_theme,
)
from test_p0_p1_round12_verification_policy import _install_fake_browser  # noqa: E402
from test_wp_staging_bot_and_cli import _run_cli, _setup_env  # noqa: E402

from ecom_ops.bot.wp_handlers import _workspace_verification_summary_lines  # noqa: E402
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.status_report_sv import (  # noqa: E402
    MISSION_STATUS_STATES,
    build_mission_status_report_sv,
    format_status_pages_sv,
)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _write_rect_png(
    path: Path,
    width: int,
    height: int,
    bg: tuple[int, int, int],
    *rects: tuple[int, int, int, int, tuple[int, int, int]],
) -> Path:
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            px = bg
            for x0, y0, x1, y1, col in rects:
                if x0 <= x < x1 and y0 <= y < y1:
                    px = col
            row.extend(px)
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), level=6)
    raw = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _setup_p6_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans, str, str, str, Path]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    _install_fake_browser(monkeypatch, ok=True)
    seed_mock_child_theme(tmp_path, site_id="mock-shop", slug="azom-child")
    seed_mock_child_theme(tmp_path, site_id="mock-staging", slug="azom-child")
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Hero redesign och statusrapport för CarPlay skpd=sk-live-secret123 kund@example.se",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    pid = str(opened.data["plan_id"])
    patched = plans.patch_file(
        "mock-shop",
        pid,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".hero { background: #0f766e; }\n@media (max-width: 768px) { .hero { padding: 12px; } }",
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks("mock-shop", pid, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(pid, site_id="mock-shop")
    assert row is not None
    ws_root = workspace_root(tmp_path, "mock-shop", pid)
    return svc, tools, plans, pid, str(row["base_sha256"]), str(row["work_sha256"]), ws_root


def test_visual_intent_regions_protected_drift_hidden_controls_overflow_and_negative_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools, _plans, pid, _bsha, _wsha, ws_root = _setup_p6_workspace(tmp_path, monkeypatch)
    art_dir = ws_root / "artifacts"

    # Build 40x40 textured screenshots across desktop/tablet/mobile_small:
    # header stripe y=0..6, hero region x=10..26, y=10..26 (40% of pixels), footer y=36..40
    for vp in ("mobile_small", "tablet", "desktop"):
        _write_rect_png(
            art_dir / f"hero-base-{vp}.png",
            40,
            40,
            (250, 250, 250),
            (0, 0, 40, 6, (20, 30, 50)),
            (10, 10, 26, 26, (30, 100, 180)),
            (0, 36, 40, 40, (40, 40, 40)),
        )
        # Deliberate hero redesign inside allowed box ONLY (header & footer untouched)
        _write_rect_png(
            art_dir / f"hero-good-{vp}.png",
            40,
            40,
            (250, 250, 250),
            (0, 0, 40, 6, (20, 30, 50)),
            (10, 10, 26, 26, (180, 40, 60)),
            (0, 36, 40, 40, (40, 40, 40)),
        )

    allowed = [{"name": "hero", "selector": ".hero-banner", "bbox": {"x": 10, "y": 10, "width": 16, "height": 16}}]
    protected = [{"name": "site_header", "selector": "header.site-header", "bbox": {"x": 0, "y": 0, "width": 40, "height": 6}}]
    pinned_meta = {
        "baseline": {"viewport": "desktop", "fixture_id": "fx_hero_1", "locale": "sv_SE", "font": "Inter", "renderer": "classic", "clock_frozen": True, "animations_frozen": True},
        "candidate": {"viewport": "desktop", "fixture_id": "fx_hero_1", "locale": "sv_SE", "font": "Inter", "renderer": "classic", "clock_frozen": True, "animations_frozen": True},
    }

    # 1. Deliberate hero redesign passes with visible interactive buy button & clean viewports
    res_good = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "baseline_label": "hero-base",
            "candidate_label": "hero-good",
            "viewports": ["mobile_small", "tablet", "desktop"],
            "allowed_regions": allowed,
            "protected_regions": protected,
            "required_visible_controls": [{"selector": ".single_add_to_cart_button", "region": "hero"}],
            "viewport_metrics": {
                _vp: {
                    "horizontal_overflow": False,
                    "client_width": 800,
                    "scroll_width": 800,
                    "controls": [
                        {"selector": ".single_add_to_cart_button", "visible": True, "width": 140, "height": 42, "aligned": True, "interactive": True}
                    ],
                }
                for _vp in ("mobile_small", "tablet", "desktop")
            },
            "render_metadata": pinned_meta,
        },
        actor="jonatan",
    )
    assert res_good.data["ok"] is True, res_good.data
    assert res_good.data["status"] == "intended_change_verified"
    assert res_good.data["policy_version"] == _woo_rt.VISUAL_POLICY_VERSION
    assert res_good.data["protected_drift_detected"] is False
    assert res_good.data["mobile_overflow_detected"] is False

    # 2. Hidden buy button inside allowed hero region MUST FAIL
    res_hidden = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "baseline_screenshot": "hero-base-desktop.png",
            "candidate_screenshot": "hero-good-desktop.png",
            "allowed_regions": allowed,
            "protected_regions": protected,
            "required_visible_controls": [{"selector": ".single_add_to_cart_button", "region": "hero"}],
            "viewport_metrics": {
                "desktop": {
                    "horizontal_overflow": False,
                    "client_width": 800,
                    "scroll_width": 800,
                    "controls": [
                        {"selector": ".single_add_to_cart_button", "visible": False, "width": 0, "height": 0, "aligned": False, "interactive": False}
                    ],
                }
            },
        },
        actor="jonatan",
    )
    assert res_hidden.data["ok"] is False
    assert res_hidden.data["status"] == "hidden_required_control"
    assert ".single_add_to_cart_button" in res_hidden.data["hidden_required_controls"]

    # 3. Protected header pixel drift fails even when hero change is allowed
    _write_rect_png(
        art_dir / "hero-header-drift-desktop.png",
        40,
        40,
        (250, 250, 250),
        (0, 0, 40, 6, (220, 20, 20)),  # drifted header!
        (10, 10, 26, 26, (180, 40, 60)),
        (0, 36, 40, 40, (40, 40, 40)),
    )
    res_prot = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": pid,
            "baseline_screenshot": "hero-base-desktop.png",
            "candidate_screenshot": "hero-header-drift-desktop.png",
            "allowed_regions": allowed,
            "protected_regions": protected,
        },
        actor="jonatan",
    )
    assert res_prot.data["ok"] is False
    assert res_prot.data["status"] == "protected_region_drift"
    assert res_prot.data["protected_drift_detected"] is True

    # 4. Mobile-only overflow fails multi-viewport check even when desktop/tablet match
    res_overflow = _woo_rt.compare_multi_viewport_visual_regression(
        art_dir,
        baseline_label="hero-base",
        candidate_label="hero-good",
        viewports=["mobile_small", "tablet", "desktop"],
        allowed_regions=allowed,
        viewport_metrics={
            "mobile_small": {"horizontal_overflow": True, "client_width": 360, "scroll_width": 445},
            "tablet": {"horizontal_overflow": False, "client_width": 768, "scroll_width": 768},
            "desktop": {"horizontal_overflow": False, "client_width": 1920, "scroll_width": 1920},
        },
    )
    assert res_overflow["ok"] is False
    assert res_overflow["mobile_overflow_detected"] is True
    assert res_overflow["overflow_viewports"] == ["mobile_small"]
    assert res_overflow["status"] == "mobile_overflow_detected"

    # 5. Negative controls: missing selector, >=90% mask, blank PNG, mismatched dimensions & metadata mismatch
    no_sel = _woo_rt.compare_png_visual_regression(
        art_dir / "hero-base-desktop.png",
        art_dir / "hero-good-desktop.png",
        allowed_dir=art_dir,
        allowed_regions=[{"selector": "", "bbox": {"x": 10, "y": 10, "width": 10, "height": 10}}],
    )
    assert no_sel["ok"] is False and no_sel["status"] == "missing_selector_rejected"

    full_mask = _woo_rt.compare_png_visual_regression(
        art_dir / "hero-base-desktop.png",
        art_dir / "hero-good-desktop.png",
        allowed_dir=art_dir,
        allowed_regions=[{"selector": "body", "bbox": {"x": 0, "y": 0, "width": 38, "height": 38}}],
    )
    assert full_mask["ok"] is False and full_mask["status"] == "full_page_mask_rejected"

    blank_b = art_dir / "blank-base.png"
    blank_c = art_dir / "blank-cand.png"
    blank_b.write_bytes(make_solid_png(20, 20, (255, 255, 255)))
    blank_c.write_bytes(make_solid_png(20, 20, (255, 255, 255)))
    blank_res = _woo_rt.compare_png_visual_regression(
        blank_b,
        blank_c,
        allowed_dir=art_dir,
        reject_blank=True,
    )
    assert blank_res["ok"] is False and blank_res["status"] == "blank_screenshot_rejected"

    small_c = art_dir / "dim-mismatch.png"
    small_c.write_bytes(make_solid_png(32, 32, (20, 30, 40)))
    dim_res = _woo_rt.compare_png_visual_regression(
        art_dir / "hero-base-desktop.png",
        small_c,
        allowed_dir=art_dir,
    )
    assert dim_res["ok"] is False and dim_res["status"] == "dimension_mismatch"

    bad_meta = _woo_rt.compare_png_visual_regression(
        art_dir / "hero-base-desktop.png",
        art_dir / "hero-good-desktop.png",
        allowed_dir=art_dir,
        render_metadata={
            "baseline": {"viewport": "desktop", "locale": "sv_SE", "clock_frozen": True},
            "candidate": {"viewport": "desktop", "locale": "da_DK", "clock_frozen": False},
        },
    )
    assert bad_meta["ok"] is False and bad_meta["status"] == "metadata_pin_mismatch"


def test_unified_swedish_status_model_six_states_sanitization_rbac_and_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    svc, tools, plans, pid, base_sha, work_sha, ws_root = _setup_p6_workspace(tmp_path, monkeypatch)

    # 1. Incomplete before scope & browser audit run (secrets & PII redacted in summary!)
    r1 = svc.mission_status_sv("mock-shop", pid, actor="agent")
    assert r1.ok is True
    assert r1.data["state"] == "incomplete"
    assert r1.data["is_mock"] is True
    assert "lokal testmiljö" in r1.data["environment_label_sv"]
    assert "mock" in r1.data["headline_sv"].lower()
    assert "sk-live-secret123" not in r1.data["feature_summary_sv"]
    assert "kund@example.se" not in r1.data["feature_summary_sv"]
    # Actor scoping: agent never sees approve/promote/deploy actions
    assert r1.data["allowed_actor_actions"] == ["run_sandbox_verification"]

    # Run scope + 6-viewport browser audit -> Ready for staging
    assert tools.execute("wp_verify_change_scope", {"site_id": "mock-shop", "plan_id": pid, "intended_scope": "global"}, actor="agent").data["ok"] is True
    assert tools.execute("wp_browser_interact", {"site_id": "mock-shop", "plan_id": pid, "html": "<div class='hero'>ok</div>", "viewports": ["mobile_small", "tablet", "desktop"]}, actor="agent").data["ok"] is True
    assert tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": pid}, actor="agent").data["ready_for_staging"] is True

    # 2. ready_for_staging -> Oscar gets staging_deploy; Jonatan does NOT
    r2_oscar = svc.mission_status_sv("mock-shop", pid, actor="oscar").data
    r2_jon = svc.mission_status_sv("mock-shop", pid, actor="jonatan").data
    assert r2_oscar["state"] == "ready_for_staging"
    assert "staging_deploy" in r2_oscar["allowed_actor_actions"]
    assert "staging_deploy" not in r2_jon["allowed_actor_actions"]

    # 3. staging_verified after deploy_to_staging + independent staging observation
    assert svc.deploy_to_staging("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar").ok is True
    assert svc.verify_staging_render("mock-shop", pid, actor="jonatan", render_probe={"active_theme": "azom-child"}).ok is True
    r3_jon = svc.mission_status_sv("mock-shop", pid, actor="jonatan").data
    assert r3_jon["state"] == "staging_verified"
    assert "staging_approve" in r3_jon["allowed_actor_actions"]
    assert "promote_prod" not in r3_jon["allowed_actor_actions"]

    # Verify Bot summary lines + Dashboard HTML + CLI staging-status render unified status cleanly
    bot_lines = _workspace_verification_summary_lines("mock-shop", pid, work_sha256=work_sha, data_dir=tmp_path, actor="jonatan")
    assert any("lokal testmiljö" in ln for ln in bot_lines)

    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    dash_html = client.get(f"/wp/mock-shop/reviews/{pid}", headers=dashboard_auth_headers(client, "jonatan")).get_data(as_text=True)
    assert 'data-mission-status-sv="staging_verified"' in dash_html

    rc_cli, cli_out = _run_cli(["--mock", "--actor", "jonatan", "wp", "staging-status", "--id", "mock-shop"], capsys)
    assert rc_cli == 0
    statuses = cli_out["data"]["active_plan_statuses_sv"]
    assert any(s["plan_id"] == pid and s["state"] == "staging_verified" for s in statuses)

    # 4. approved -> Oscar gets promote_prod; Jonatan does NOT
    assert svc.approve_staging_review("mock-shop", pid, work_sha256=work_sha, actor="jonatan").ok is True
    r4_oscar = svc.mission_status_sv("mock-shop", pid, actor="oscar").data
    r4_jon = svc.mission_status_sv("mock-shop", pid, actor="jonatan").data
    assert r4_oscar["state"] == "approved"
    assert "promote_prod" in r4_oscar["allowed_actor_actions"]
    assert "promote_prod" not in r4_jon["allowed_actor_actions"]

    # 5. deployed (before post-prod verification ran)
    assert svc.promote_to_production("mock-shop", pid, base_sha256=base_sha, work_sha256=work_sha, actor="oscar").ok is True
    r5 = svc.mission_status_sv("mock-shop", pid, actor="oscar").data
    assert r5["state"] == "deployed"
    assert "verify_prod_deploy" in r5["allowed_actor_actions"]

    # 6. production_verified (after verify_deployment target='production')
    ver_prod = svc.verify_deployment("mock-shop", pid, target="production", actor="oscar")
    assert ver_prod.ok is True
    r6 = svc.mission_status_sv("mock-shop", pid, actor="oscar").data
    assert r6["state"] == "production_verified"
    # Inspecting the mirror afterwards cannot erase the production result.
    assert svc.verify_deployment("mock-shop", pid, target="staging", actor="oscar").ok
    assert svc.mission_status_sv("mock-shop", pid, actor="oscar").data["state"] == "production_verified"

    assert len({r1.data["state"], r2_oscar["state"], r3_jon["state"], r4_oscar["state"], r5["state"], r6["state"]}) == 6
    assert {r1.data["state"], r2_oscar["state"], r3_jon["state"], r4_oscar["state"], r5["state"], r6["state"]} == set(MISSION_STATUS_STATES)

    # Deterministic channel pagination stays bounded
    long_report = build_mission_status_report_sv(
        site_id="mock-shop",
        plan_id=pid,
        plan_row={**plans.get(pid, site_id="mock-shop"), "summary": "A" * 130},
        ws_root=ws_root,
        actor="oscar",
    )
    pages = format_status_pages_sv(long_report, max_chars=260)
    assert len(pages) >= 2
    assert all(len(p) <= 260 for p in pages)
    assert f"Sida 1/{len(pages)}" in pages[0]
