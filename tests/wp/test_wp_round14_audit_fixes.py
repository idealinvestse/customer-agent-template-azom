"""Regression tests for the Round 14 audit (P0/P1/P2), one block per finding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.wp._helpers import MOCK_REGISTRY
from tests.wp.test_wp_staging_promotion import _seed_prod_code_plan, _setup_mock_env

# ---------------------------------------------------------------------------
# P0-1: staging render must attest the deployed target, not just the origin
# ---------------------------------------------------------------------------


def _live_render_env(monkeypatch: pytest.MonkeyPatch, fetch: Any) -> None:
    from ecom_ops.integrations import wp_live_preview
    from ecom_ops.wp_ops import staging_promotion as promotion

    monkeypatch.setattr(wp_live_preview, "fetch_live_html", fetch)
    monkeypatch.setattr(wp_live_preview, "live_preview_enabled", lambda: True)
    monkeypatch.setattr(promotion, "is_mock_mode", lambda: False)


def test_p0_1_login_redirect_rejected_for_code_product_and_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops import staging_promotion as promotion

    site = SimpleNamespace(id="mirror", canonical_url="https://mirror.invalid")

    def fetch(target: Any, path: str, *, use_cache: bool) -> dict[str, Any]:
        return {
            "status": 200,
            "final_url": "https://mirror.invalid/login/",
            "html": "<main>Login</main>",
        }

    _live_render_env(monkeypatch, fetch)
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "page_draft.json").write_text(
        json.dumps({"body_html": "Hej staging"}), encoding="utf-8"
    )
    product = {"product_id": 501, "slug": "carplay", "name": "CarPlay Skärm"}
    for deploy in (
        {"staging_site_id": "mirror", "artifact_kinds": ["code"]},
        {"staging_site_id": "mirror", "artifact_kinds": ["product_edits"], "product_results": [product]},
        {
            "staging_site_id": "mirror",
            "artifact_kinds": ["code", "page_draft"],
            "staging_page_id": 7,
            "staging_page_url": "https://mirror.invalid/thank-you/",
            "product_results": [product],
        },
    ):
        got = promotion._read_staging_render(site, deploy, tmp_path)
        assert got["ok"] is False, (deploy, got)


def test_p0_1_product_target_content_and_unattestable_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops import staging_promotion as promotion

    site = SimpleNamespace(id="mirror", canonical_url="https://mirror.invalid")

    def fetch(target: Any, path: str, *, use_cache: bool) -> dict[str, Any]:
        return {
            "status": 200,
            "final_url": f"https://mirror.invalid{path}",
            "html": "<main><h1>CarPlay Skärm</h1></main>",
        }

    _live_render_env(monkeypatch, fetch)
    deploy = {
        "staging_site_id": "mirror",
        "artifact_kinds": ["product_edits"],
        "product_results": [{"product_id": 501, "slug": "carplay", "name": "CarPlay Skärm"}],
    }
    got = promotion._read_staging_render(site, deploy, tmp_path)
    assert got["ok"] is True, got
    assert got["checked_targets"] == [{"path": "/product/carplay/", "target_id": "501"}]

    # Wrong product content on the product page fails.
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda target, path, *, use_cache: {
            "status": 200,
            "final_url": f"https://mirror.invalid{path}",
            "html": "<main><h1>Annan produkt</h1></main>",
        },
    )
    assert promotion._read_staging_render(site, deploy, tmp_path)["ok"] is False

    # A product without a derivable public page cannot be attested.
    no_slug = {
        "staging_site_id": "mirror",
        "artifact_kinds": ["product_edits"],
        "product_results": [{"product_id": 501, "name": "CarPlay Skärm"}],
    }
    assert promotion._read_staging_render(site, no_slug, tmp_path).get("unavailable_fixture") is True

    # Thank-you/order targets need a synthetic order, never a public fetch.
    thankyou = {"staging_site_id": "mirror", "artifact_kinds": ["code"]}
    got_ty = promotion._read_staging_render(
        site, thankyou, tmp_path, mission_contract={"target_type": "thankyou_page"}
    )
    assert got_ty.get("unavailable_fixture") is True


def test_p0_1_login_form_at_target_path_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops import staging_promotion as promotion

    site = SimpleNamespace(id="mirror", canonical_url="https://mirror.invalid")

    def fetch(target: Any, path: str, *, use_cache: bool) -> dict[str, Any]:
        return {
            "status": 200,
            "final_url": f"https://mirror.invalid{path}",
            "html": '<form id="loginform"><input type="password" name="pwd"></form>',
        }

    _live_render_env(monkeypatch, fetch)
    got = promotion._read_staging_render(
        site, {"staging_site_id": "mirror", "artifact_kinds": ["code"]}, tmp_path
    )
    assert got["ok"] is False
    assert got.get("reason") == "staging_login_page"


# ---------------------------------------------------------------------------
# P0-2: production verification re-reads deployed files (SHA-256 drift)
# ---------------------------------------------------------------------------


def test_p0_2_production_file_drift_fails_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
    from ecom_ops.wp_ops.service import WpOpsService

    _setup_mock_env(tmp_path, monkeypatch)
    now_box = [datetime(2026, 12, 3, 10, 0, tzinfo=UTC)]
    _plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path, clock=lambda: now_box[0])

    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    orig_style = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_prod.files["theme/azom-child/style.css"] = orig_style
    tr_stg.files["theme/azom-child/style.css"] = orig_style
    bc_prod = WpBridgeClient(site_id="mock-shop", transport=tr_prod)
    bc_stg = WpBridgeClient(site_id="mock-staging", transport=tr_stg)
    svc = WpOpsService(
        registry_path=MOCK_REGISTRY,
        data_dir=tmp_path,
        clock=lambda: now_box[0],
        bridge_factory=lambda s: bc_stg if s.id == "mock-staging" else bc_prod,
    )

    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
    )
    assert dep.ok is True, dep
    app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan")
    assert app.ok is True, app
    promo = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
    )
    assert promo.ok is True, promo
    assert b"#0a7" in tr_prod.files["theme/azom-child/style.css"]

    ver_ok = svc.verify_deployment("mock-shop", plan_id, target="production", actor="oscar", bridge_client=bc_prod)
    assert ver_ok.data["verdict"] == "passed", ver_ok.data
    assert ver_ok.data["verification_stages"]["change_persisted"] is True
    assert ver_ok.data["file_verification"]["ok"] is True

    # Simulate the deployed CSS being reverted on production afterwards.
    tr_prod.files["theme/azom-child/style.css"] = orig_style
    ver_bad = svc.verify_deployment("mock-shop", plan_id, target="production", actor="oscar", bridge_client=bc_prod)
    assert ver_bad.data["verdict"] == "failed", ver_bad.data
    assert ver_bad.data["verification_stages"]["change_persisted"] is False
    assert ver_bad.data["verification_stages"]["result_verified"] is False
    assert ver_bad.data["file_verification"]["ok"] is False
    assert "style.css" in ver_bad.data["file_verification"]["mismatched_paths"]
    status = svc.mission_status_sv("mock-shop", plan_id, actor="oscar")
    assert status.data.get("state") != "production_verified"


# ---------------------------------------------------------------------------
# P1-1: resume skip requires every file in a multi-change call to match disk
# ---------------------------------------------------------------------------


def test_p1_1_multi_change_skip_requires_all_files_on_disk(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.mission_planner import MissionStepPlanner

    root = tmp_path / "ws"
    (root / "work" / "inc").mkdir(parents=True)
    (root / "work" / "style.css").write_text("body{color:red}", encoding="utf-8")
    (root / "work" / "inc" / "a.php").write_text("<?php // a", encoding="utf-8")
    planner = MissionStepPlanner(
        ws_root=root, plan_id="wr-aaaaaaaaaaaa", site_id="mock-shop", work_sha256="a" * 64
    )
    args = {
        "plan_id": "wr-aaaaaaaaaaaa",
        "changes": [
            {"op": "upsert", "path": "style.css", "content": "body{color:red}"},
            {"op": "upsert", "path": "inc/a.php", "content": "<?php // a"},
        ],
    }
    planner.record_tool_outcome("wp_workspace_apply_changes", args, {"ok": True}, work_sha256="a" * 64)
    assert planner.should_skip_completed_write("wp_workspace_apply_changes", args) is True

    # One file overwritten afterwards: the call must NOT be skipped.
    (root / "work" / "style.css").write_text("body{color:blue}", encoding="utf-8")
    assert planner.should_skip_completed_write("wp_workspace_apply_changes", args) is False

    # One file deleted afterwards: the call must NOT be skipped either.
    (root / "work" / "style.css").write_text("body{color:red}", encoding="utf-8")
    (root / "work" / "inc" / "a.php").unlink()
    assert planner.should_skip_completed_write("wp_workspace_apply_changes", args) is False


def test_p1_1_edit_change_skip_checks_new_and_old_text(tmp_path: Path) -> None:
    from ecom_ops.wp_ops.mission_planner import MissionStepPlanner

    root = tmp_path / "ws"
    (root / "work").mkdir(parents=True)
    (root / "work" / "style.css").write_text("body{color:red}", encoding="utf-8")
    planner = MissionStepPlanner(
        ws_root=root, plan_id="wr-aaaaaaaaaaaa", site_id="mock-shop", work_sha256="a" * 64
    )
    args = {
        "plan_id": "wr-aaaaaaaaaaaa",
        "changes": [
            {
                "op": "edit",
                "path": "style.css",
                "edits": [{"old_text": "color:blue", "new_text": "color:red"}],
            }
        ],
    }
    planner.record_tool_outcome("wp_workspace_apply_changes", args, {"ok": True}, work_sha256="a" * 64)
    assert planner.should_skip_completed_write("wp_workspace_apply_changes", args) is True
    (root / "work" / "style.css").write_text("body{color:blue}", encoding="utf-8")
    assert planner.should_skip_completed_write("wp_workspace_apply_changes", args) is False


# ---------------------------------------------------------------------------
# P1-2: staging render verification re-reads product fields via WooCommerce
# ---------------------------------------------------------------------------


class _FakeWoo:
    def __init__(self, product: dict[str, Any]) -> None:
        self._product = product

    def get_product(self, pid: str) -> dict[str, Any]:
        return dict(self._product)


def test_p1_2_staging_render_rereads_product_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.wp_ops.service import WpOpsService

    _setup_mock_env(tmp_path, monkeypatch)
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path)
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True, dep

    # Attach an approved product row to the staging deploy record.
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    row = dict(row)
    sd = dict(row.get("staging_deploy") or {})
    sd["product_results"] = [
        {
            "product_id": 501,
            "slug": "carplay",
            "name": "CarPlay Skärm",
            "verified": True,
            "after_subset": {"name": "CarPlay Skärm", "regular_price": "1490"},
            "after_fields_sha256": "x" * 64,
        }
    ]
    row["staging_deploy"] = sd
    plans._replace(row)

    probe = {"active_theme": "azom-child", "html": "<div class='azom-thankyou'>ok</div>"}
    drifted = svc.verify_staging_render(
        "mock-shop",
        plan_id,
        actor="jonatan",
        render_probe=probe,
        woo_client=_FakeWoo({"id": 501, "name": "Gammal produkt", "regular_price": "999"}),
    )
    assert drifted.ok is False, drifted.data
    assert any(
        "staging_product_mismatch:501" in str(r)
        for r in (drifted.data.get("blocking_reasons") or [])
    )

    matching = svc.verify_staging_render(
        "mock-shop",
        plan_id,
        actor="jonatan",
        render_probe=probe,
        woo_client=_FakeWoo({"id": 501, "name": "CarPlay Skärm", "regular_price": "1490"}),
    )
    assert matching.ok is True, matching.data
    assert matching.data["product_readback"]["checked_count"] == 1


# ---------------------------------------------------------------------------
# P2-1: mission_planner must import first in a clean process (no cycle)
# ---------------------------------------------------------------------------


def test_p2_1_mission_planner_imports_first_in_clean_process() -> None:
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "skills")
    env["AZOM_USE_MOCK"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from ecom_ops.wp_ops.mission_planner import MissionStepPlanner;"
                "import ecom_ops.wp_ops.tools;"
                "from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY;"
                "print('ok', len(TOOL_REGISTRY))"
            ),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "ok 119" in proc.stdout
