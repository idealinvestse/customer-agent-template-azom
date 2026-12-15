"""Round-9 P0 & P1 audit suite: isolated PHP CLI runtime, 6-viewport Chrome CDP, strict scopes, order-mutation ban & acceptance gates."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import MOCK_REGISTRY, seed_mock_child_theme  # noqa: E402
from test_wp_staging_bot_and_cli import _setup_env  # noqa: E402

from ecom_ops.bot.wp_handlers import _workspace_product_callout_lines  # noqa: E402
from ecom_ops.integrations.woocommerce import InMemoryWooTransport, WooCommerceClient  # noqa: E402
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.cdp_browser import find_browser_binary  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402
from ecom_ops.wp_ops.static_checks import run_static_checks  # noqa: E402
from ecom_ops.wp_ops.tools.registry import (  # noqa: E402
    ALL_FILE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
    WORKSPACE_TOOLS,
)
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    COMPONENT_SCOPES,
    DEFAULT_ACCEPTANCE_CRITERIA,
    build_hook_extension_php,
)


def _setup_round9_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[WpOpsService, WpAgentTools, ReviewPlans, dict[str, WpBridgeClient], WooCommerceClient]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    bridges = {
        sid: WpBridgeClient(
            site_id=sid,
            transport=InMemoryWpBridgeTransport(site_id=sid, base_url=f"https://{sid}.example.test"),
        )
        for sid in ("mock-shop", "mock-staging")
    }
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion.bridge_client_for_site", lambda site: bridges[site.id])
    woo_cli = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    return svc, tools, plans, bridges, woo_cli


def _open_workspace(tools: WpAgentTools, *, summary: str = "Round 9 audit") -> str:
    res = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": summary},
        actor="oscar",
    )
    assert res.data["ok"] is True, res.data
    return str(res.data["plan_id"])


def _wire_faithful_php_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Faithful workspace-inspecting runtime simulator when CLI php binary is absent."""
    from ecom_ops.wp_ops.woo_templates import audit_overrides

    def _sim(
        ws_files: dict[str, str],
        *,
        mode: str,
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        p = dict(payload or {})
        st = run_static_checks(ws_files, component_kind="theme")
        early_hit = any(f.get("rule") == "early_empty_return" for f in (st.get("findings") or []))
        mut_hit = any(f.get("rule") == "order_mutation_during_render" for f in (st.get("findings") or []))
        ov = audit_overrides(ws_files)
        has_ty_hook = not bool(ov.get("missing_thankyou_hooks"))

        if mode == "inspect":
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "active_confirmation_template": (
                    "templates/order-confirmation.html"
                    if "templates/order-confirmation.html" in ws_files
                    else "woocommerce/checkout/thankyou.php"
                ),
            }
        if mode == "trace_hooks":
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "executed_hooks": (
                    [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}]
                    if has_ty_hook
                    else []
                ),
            }
        if mode == "test_product":
            tgt = p.get("target_product") or {}
            ctrl = p.get("control_product") or {}
            tgt_id = int(tgt.get("id") or 501)
            ctrl_id = int(ctrl.get("id") or 999991)
            php_all = "\n".join(v for k, v in ws_files.items() if k.lower().endswith(".php"))
            # Emulate single_product scope guard vs unscoped global mutation
            is_single_pid = f"=== {tgt_id}" in php_all or f"array( {tgt_id}" in php_all
            is_global = "@azom-scope: global" in php_all or (
                "woocommerce_" in php_all and "=== " not in php_all and "$target_pids" not in php_all
            )
            tgt_btn = "Kjøp nå"
            ctrl_btn = "Legg i handlekurv"
            tgt_summary = ""
            ctrl_summary = ""
            if is_global:
                ctrl_btn = tgt_btn
                ctrl_summary = "Global compat"
                tgt_summary = "Global compat"
            elif is_single_pid:
                tgt_summary = "<div class='azom-compat-box'>Volvo compat</div>"
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "php_errors": [],
                "target_render": {
                    "product_id": tgt_id,
                    "single_button_text": tgt_btn,
                    "rendered_html": f"<button>{tgt_btn}</button>{tgt_summary}",
                    "summary_html": tgt_summary,
                },
                "control_render": {
                    "product_id": ctrl_id,
                    "single_button_text": ctrl_btn,
                    "rendered_html": f"<button>{ctrl_btn}</button>{ctrl_summary}",
                    "summary_html": ctrl_summary,
                },
            }

        # render_confirmation
        fx = p.get("fixture") or {}
        if early_hit:
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "rendered_html": "",
                "order_mutated_during_render": mut_hit,
                "order_mutations": [{"method": "save"}] if mut_hit else [],
                "php_errors": [],
                "executed_hooks": [],
            }
        if fx.get("valid_order_key") is False:
            html = "<section class='azom-ty-notice'>Ogiltig ordrenyckel</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section class='azom-ty-failed'>Betaling mislyktes — kontakt support.</section>"
        else:
            conv = 'data-conversion-state="paid"' if fx.get("is_paid", True) else 'data-conversion-state="unpaid"'
            cur = str(fx.get("currency") or "NOK")
            items_html = "".join(
                f"<li>{it.get('name')} &times; {int(it.get('quantity') or 1)} — "
                f"{float(it.get('line_total') or it.get('unit_price') or 0.0):.2f} {cur}</li>"
                for it in (fx.get("line_items") or [])
            )
            total_val = float(fx.get("total") or 0.0)
            disc_val = float(fx.get("discount_total") or 0.0)
            ship_val = float(fx.get("shipping_total") or 0.0)
            tax_val = float(fx.get("tax_total") or 0.0)
            breakdown_rows = ""
            if disc_val > 0:
                breakdown_rows += f"<span>Rabat: {disc_val:.2f} {cur}</span>"
            if ship_val > 0:
                breakdown_rows += f"<span>Frakt: {ship_val:.2f} {cur}</span>"
            if tax_val > 0:
                breakdown_rows += f"<span>Moms: {tax_val:.2f} {cur}</span>"
            totals_html = (
                "<table class='order-total'>"
                f"<tr><th>Totalt</th><td><strong>{total_val:.2f} {cur}</strong></td></tr>"
                "</table>"
            )
            html = (
                f"<div class='azom-ty-dashboard' {conv}>"
                f"<section class='azom-ty-items'><ul>{items_html}</ul></section>"
                f"<section class='azom-ty-totals'>{breakdown_rows}{totals_html}</section>"
                "<section class='azom-ty-delivery'>Estimert levering 2-4 virkedager PostNord</section>"
                "<section class='azom-ty-guides'><a href='/monteringsguide/volvo/'>Volvo guide</a></section>"
                "<section class='azom-ty-accessories'>Tilbehør &amp; upsells</section>"
                "<section class='azom-ty-support'><a href='/kontakt/'>Kontakt support</a></section>"
                "</div>"
            )
        return {
            "ok": True,
            "runtime_executed": True,
            "availability": "available",
            "evidence_class": "runtime_execution",
            "rendered_html": html,
            "order_mutated_during_render": mut_hit,
            "order_mutations": [{"method": "save"}] if mut_hit else [],
            "php_errors": [],
            "executed_hooks": (
                [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}]
                if has_ty_hook
                else []
            ),
        }

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.execute_woo_php_runtime", _sim)


# ---------------------------------------------------------------------------
# P0.1: Isolated PHP runtime + Codex early_empty_return reproduction + LF/subprocess contract
# ---------------------------------------------------------------------------


def test_p0_1_codex_early_empty_return_reproduction_and_subprocess_runtime_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, _plans, _bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    plan_id = _open_workspace(tools, summary="P0.1 empty return repro")

    harness_path = Path("skills/ecom_ops/integrations/wp/templates/woo_runtime_harness.php")
    harness_bytes = harness_path.read_bytes()
    assert b"\r\n" not in harness_bytes
    harness_text = harness_bytes.decode("utf-8")
    assert "PHP_SAPI !== 'cli'" in harness_text
    assert "function is_paid()" in harness_text
    assert "azom_order_mutations" in harness_text
    assert "function save()" in harness_text

    # Reproduce Codex's exact early `return '';` bug inside functions.php thankyou callback
    broken_php = (
        "<?php\n"
        "defined( 'ABSPATH' ) || exit;\n"
        "function azom_codex_broken_thankyou( $order_id ) {\n"
        "    return '';\n"
        "    echo '<div class=\"azom-ty-dashboard\">Skal aldrig kunna fejkrapporteras som ok</div>';\n"
        "}\n"
        "add_action( 'woocommerce_thankyou', 'azom_codex_broken_thankyou', 20 );\n"
    )
    assert tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [{"path": "functions.php", "op": "upsert", "content": broken_php}],
        },
        actor="oscar",
    ).data["ok"] is True

    st = tools.execute(
        "wp_workspace_static_checks",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="jonatan",
    )
    assert any(f["rule"] == "early_empty_return" for f in (st.data.get("findings") or []))

    # Fail-closed honesty when PHP CLI is unavailable / sandbox disabled
    no_rt = tools.execute(
        "wc_test_purchase_flow",
        {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True},
        actor="jonatan",
    )
    assert no_rt.data["ok"] is True
    assert no_rt.data["passed"] is False
    assert no_rt.data["runtime_verified"] is False
    assert no_rt.data["passed_count"] == 0

    # With faithful PHP runtime execution: broken return ''; MUST fail 0/10!
    _wire_faithful_php_runtime(monkeypatch)
    rt_broken = tools.execute(
        "wc_test_purchase_flow",
        {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True},
        actor="jonatan",
    )
    assert rt_broken.data["passed"] is False
    assert rt_broken.data["passed_count"] == 0
    assert rt_broken.data["total_count"] == 10

    # Verify execute_woo_php_runtime real subprocess invocation contract when php CLI is mocked available
    monkeypatch.undo()
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.resolve_php_binary", lambda: "/usr/bin/php")
    seen_calls: list[dict[str, Any]] = []

    def _fake_subproc(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_calls.append({"cmd": cmd, "kw": kw})
        nonce = ""
        try:
            nonce = str(json.loads(Path(cmd[-1]).read_text(encoding="utf-8")).get("_azom_result_nonce") or "")
        except (OSError, ValueError):
            nonce = ""
        body = json.dumps({"ok": True, "runtime_executed": True, "rendered_html": "<div>OK</div>"})
        head = "AZOM_RUNTIME_RESULT_V1:" + hashlib.sha256(f"{nonce}|{body}".encode()).hexdigest()
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=f"{head}\n{body}",
            stderr="",
        )

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.subprocess.run", _fake_subproc)
    out = _woo_rt.execute_woo_php_runtime(
        {"functions.php": "<?php defined('ABSPATH') || exit;"},
        mode="render_confirmation",
        payload={"fixture": {"order_id": 100}},
        timeout_s=12.0,
    )
    assert out["runtime_executed"] is True
    assert out["evidence_class"] == "runtime_execution"
    cmd = seen_calls[0]["cmd"]
    assert seen_calls and cmd[0] == "/usr/bin/php" and cmd[1] == "-n"
    assert "allow_url_fopen=0" in cmd
    assert any(c.startswith("open_basedir=") for c in cmd)
    ob = next(c for c in cmd if c.startswith("open_basedir=")).split("=", 1)[1].split(_woo_rt.os.pathsep)
    assert str(harness_path.parent.resolve()) not in ob
    assert any(c.startswith("disable_functions=") and "curl_exec" in c for c in cmd)
    assert Path(cmd[-2]).name == "_azom_harness.php"
    assert Path(cmd[-2]).parent == Path(cmd[-1]).parent
    assert seen_calls[0]["kw"]["shell"] is False
    assert seen_calls[0]["kw"]["timeout"] == 12.0


# ---------------------------------------------------------------------------
# P0.2: Honest compare_rendered_changes + independent Bridge readback + tamper detection
# ---------------------------------------------------------------------------


def test_p0_2_compare_refuses_copied_preview_verifies_readback_and_detects_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    plan_id = _open_workspace(tools, summary="P0.2 honest compare")

    assert tools.execute(
        "wp_workspace_hook_extension",
        {"site_id": "mock-shop", "plan_id": plan_id, "preset": "thankyou_sections", "wire_entrypoint": True},
        actor="oscar",
    ).data["ok"] is True
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True

    # 1. Explicit copied_preview MUST be refused
    bad_cmp = tools.execute(
        "wp_compare_rendered_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "path": "/checkout/order-received/",
            "stages": {"staging": {"evidence_source": "copied_preview", "html": "<h1>Copied</h1>"}},
        },
        actor="jonatan",
    )
    assert bad_cmp.data["ok"] is False
    assert bad_cmp.data["stages"]["staging"]["reason"] == "copied_evidence_refused"
    assert "copied_evidence_refused:staging" in bad_cmp.data["unexpected_drifts"]

    # 2. Deploy staging -> approve -> promote prod -> independent Bridge get_snapshot readback succeeds
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_res = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=row["base_sha256"], work_sha256=row["work_sha256"], actor="oscar"
    )
    assert stg_res.ok is True, stg_res
    assert stg_res.data["staging_deploy"]["readback_verification"]["files_matched"] is True

    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=row["work_sha256"], actor="jonatan", note="OK"
    ).ok is True
    prod_res = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=row["base_sha256"], work_sha256=row["work_sha256"], actor="oscar"
    )
    assert prod_res.ok is True, prod_res
    assert prod_res.data["production_promotion"]["readback_verification"]["files_matched"] is True

    cmp_ok = tools.execute(
        "wp_compare_rendered_changes",
        {"site_id": "mock-shop", "plan_id": plan_id, "path": "/checkout/order-received/"},
        actor="jonatan",
    )
    assert cmp_ok.data["ok"] is True
    assert cmp_ok.data["stages"]["staging"]["artifact_parity"] is True
    assert cmp_ok.data["stages"]["production"]["artifact_parity"] is True
    assert cmp_ok.data["stages"]["production"]["status"] == "unverified_pii_protected"
    assert cmp_ok.data["comparisons"]["staging_vs_production"]["identical_render"] is None
    assert cmp_ok.data["unexpected_drifts"] == []

    # 3. Post-deploy tampering on staging Bridge MUST trigger drift_detected
    bridges["mock-staging"].transport.files["theme/azom-child/inc/azom-thankyou_sections.php"] = b"<?php // tampered"  # type: ignore[attr-defined]
    cmp_tamper = tools.execute(
        "wp_compare_rendered_changes",
        {"site_id": "mock-shop", "plan_id": plan_id, "path": "/checkout/order-received/"},
        actor="jonatan",
    )
    assert cmp_tamper.data["overall_status"] == "drift_detected"
    assert cmp_tamper.data["stages"]["staging"]["artifact_parity"] is False
    assert "preview_vs_staging_artifact_differs" in cmp_tamper.data["unexpected_drifts"]


# ---------------------------------------------------------------------------
# P0.3: Strict product ID, literal value & functions.php wiring coverage
# ---------------------------------------------------------------------------


def test_p0_3_strict_product_coverage_catches_pid_mismatch_value_mismatch_and_unwired_inc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, _plans, _bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    plan_id = _open_workspace(tools, summary="P0.3 strict coverage")

    assert tools.execute(
        "wp_workspace_product_edit",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "product_id": 501,
            "product_path": "/produkt/volvo-carplay/",
            "button_text": "Kjøp nå",
        },
        actor="oscar",
    ).data["ok"] is True

    # 1. Wrong product_id (#999 instead of #501) -> product_id_mismatch
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_button_text",
            "scope": "single_product",
            "module_slug": "wrong-pid",
            "config": {"product_id": 999, "button_text": "Kjøp nå"},
        },
        actor="oscar",
    ).data["ok"] is True
    cov_pid = tools.execute("wp_verify_deploy_coverage", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert cov_pid.data["all_changes_deployable"] is False
    assert any("product_id_mismatch" in r for r in cov_pid.data["blocking_reasons"])

    # 2. Correct #501, wrong text literal -> expected_value_mismatch
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_button_text",
            "scope": "single_product",
            "module_slug": "wrong-pid",
            "config": {"product_id": 501, "button_text": "Annan knapp"},
        },
        actor="oscar",
    ).data["ok"] is True
    cov_val = tools.execute("wp_verify_deploy_coverage", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert cov_val.data["all_changes_deployable"] is False
    assert any("expected_value_mismatch" in r for r in cov_val.data["blocking_reasons"])

    # 3. Unwired file in inc/ (not require_once'd in functions.php) -> unwired_module
    assert tools.execute(
        "wp_workspace_create_file",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "path": "inc/azom-orphan.php",
            "content": "<?php defined('ABSPATH') || exit;\n",
        },
        actor="oscar",
    ).data["ok"] is True
    # Fix product button hook properly & keep wire_entrypoint=True
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_button_text",
            "scope": "single_product",
            "module_slug": "wrong-pid",
            "config": {"product_id": 501, "button_text": "Kjøp nå"},
            "wire_entrypoint": True,
        },
        actor="oscar",
    ).data["ok"] is True
    cov_orphan = tools.execute("wp_verify_deploy_coverage", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert cov_orphan.data["all_changes_deployable"] is False
    assert "inc/azom-orphan.php" in cov_orphan.data["unwired_modules"]

    # Remove orphan -> 100% coverage & binding_provenance populated
    assert tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [{"path": "inc/azom-orphan.php", "op": "delete"}],
        },
        actor="oscar",
    ).data["ok"] is True
    cov_ok = tools.execute("wp_verify_deploy_coverage", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert cov_ok.data["all_changes_deployable"] is True
    assert cov_ok.data["coverage_pct"] == 100.0
    assert any(b["file"] == "inc/azom-wrong-pid.php" for b in cov_ok.data["binding_provenance"])


# ---------------------------------------------------------------------------
# P0.4: All 5 scopes, control isolation, global approval gate & Telegram callout
# ---------------------------------------------------------------------------


def test_p0_4_five_level_scopes_isolation_and_global_approval_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    _wire_faithful_php_runtime(monkeypatch)
    plan_id = _open_workspace(tools, summary="P0.4 5-level scope gate")

    # All 5 scope variants generate clean PHP with @azom-scope headers
    assert COMPONENT_SCOPES == ("single_product", "product_variation", "selected_products", "product_category", "global")
    for sc, cfg in (
        ("single_product", {"product_id": 501, "title": "Volvo"}),
        ("product_variation", {"product_id": 501, "variation_id": 511, "title": "Var"}),
        ("selected_products", {"product_ids": [501, 503], "title": "Sel"}),
        ("product_category", {"category_slugs": ["volvo-carplay"], "title": "Cat"}),
        ("global", {"title": "Global"}),
    ):
        built = build_hook_extension_php("product_compatibility_box", scope=sc, config=cfg)
        assert built["ok"] is True, (sc, built)
        assert f"@azom-scope: {sc}" in built["php_content"]

    # Missing scope fails closed with ScopeRequired
    no_sc = tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_compatibility_box",
            "config": {"product_id": 501, "title": "Volvo", "body": "Bare 501"},
        },
        actor="oscar",
    )
    assert no_sc.data["ok"] is False
    assert no_sc.data["error_class"] == "ScopeRequired"

    # Write single_product #501 hook -> control product #999991 untouched
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_compatibility_box",
            "scope": "single_product",
            "config": {"product_id": 501, "title": "Volvo compat", "body": "Bare 501"},
            "wire_entrypoint": True,
        },
        actor="oscar",
    ).data["ok"] is True
    rt_iso = tools.execute(
        "wc_runtime_test_product",
        {"site_id": "mock-shop", "plan_id": plan_id, "product_id": 501, "control_product_id": 999991, "expected_text": "Volvo compat"},
        actor="jonatan",
    )
    assert rt_iso.data["passed"] is True
    sc_ok = tools.execute(
        "wp_verify_change_scope",
        {"site_id": "mock-shop", "plan_id": plan_id, "intended_scope": "single_product", "intended_product_ids": [501]},
        actor="jonatan",
    )
    assert sc_ok.data["ok"] is True
    assert sc_ok.data["runtime_isolation_ok"] is True

    # Global scope change -> blocked from unintended single_product scope, triggers Telegram callout & approval gate
    assert tools.execute(
        "wp_workspace_hook_extension",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "preset": "product_compatibility_box",
            "scope": "global",
            "config": {"title": "Butikkmelding", "body": "Vises på alle produkter"},
            "wire_entrypoint": True,
        },
        actor="oscar",
    ).data["ok"] is True

    sc_bad = tools.execute(
        "wp_verify_change_scope",
        {"site_id": "mock-shop", "plan_id": plan_id, "intended_scope": "single_product", "intended_product_ids": [501]},
        actor="jonatan",
    )
    assert sc_bad.data["ok"] is False
    assert any("unintended_global_scope" in f for f in sc_bad.data["findings"])

    callout = _workspace_product_callout_lines("mock-shop", plan_id, data_dir=tmp_path)
    assert any("GLOBAL BUTIKSÄNDRING" in line for line in callout), callout

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg = promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=row["base_sha256"], work_sha256=row["work_sha256"], actor="oscar"
    )
    assert stg.ok is True
    assert bool(stg.data["staging_deploy"]["global_scope_components"]) is True

    blocked_app = promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=row["work_sha256"], actor="jonatan", note="No global confirm"
    )
    assert blocked_app.ok is False
    assert blocked_app.data["error_class"] == "GlobalScopeApprovalRequired"
    assert "--confirm-global-scope" in blocked_app.message
    assert "Dashboard" in blocked_app.message

    assert promo.approve_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=row["work_sha256"],
        actor="jonatan",
        confirm_global_scope=True,
        note="Explisitt global OK",
    ).ok is True

    blocked_prod = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=row["base_sha256"], work_sha256=row["work_sha256"], actor="oscar"
    )
    assert blocked_prod.ok is False
    assert blocked_prod.data["error_class"] == "GlobalScopeApprovalRequired"

    ok_prod = promo.promote_to_production(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
        confirm_global_scope=True,
    )
    assert ok_prod.ok is True, ok_prod


# ---------------------------------------------------------------------------
# P0.5: Order-mutation ban during render + dynamic thankyou_sections & conditional_upsells
# ---------------------------------------------------------------------------


def test_p0_5_ban_order_mutations_and_dynamic_thankyou_upsell_generation() -> None:
    dirty = (
        "<?php\ndefined('ABSPATH') || exit;\n"
        "function bad_ty($order_id) { $order = wc_get_order($order_id); $order->update_meta_data('_x', 1); $order->save(); echo '<p>hi</p>'; }\n"
        "add_action('woocommerce_thankyou', 'bad_ty');\n"
    )
    st = run_static_checks({"inc/azom-bad.php": dirty}, component_kind="theme")
    assert st["ok"] is False
    assert any(f["rule"] == "order_mutation_during_render" for f in st["findings"])

    ty = build_hook_extension_php(
        "thankyou_sections",
        config={"accessory_map": [91, 92], "guides_map": {"volvo": {"label": "Volvo PDF", "url": "/volvo/", "kind": "guide"}}},
    )
    assert ty["ok"] is True
    code = ty["php_content"]
    assert "->save(" not in code
    assert "update_meta_data(" not in code
    assert "$order->is_paid()" in code
    assert "_azom_install_video_url" in code
    assert "is_on_backorder()" in code
    assert "in_array( $cid, $purchased_ids, true )" in code
    assert "$cand->is_purchasable()" in code
    assert "$cand->is_in_stock()" in code

    up = build_hook_extension_php(
        "conditional_upsells",
        scope="selected_products",
        config={"product_ids": [501, 503], "upsell_product_ids": [601, 602], "market": "NO", "max_items": 2},
    )
    assert up["ok"] is True
    up_code = up["php_content"]
    assert "WC()->cart->get_cart()" in up_code
    assert "$cid === $cur_id" in up_code
    assert "$cand->is_in_stock()" in up_code
    assert "$cand->is_purchasable()" in up_code


# ---------------------------------------------------------------------------
# P1.1–P1.4, P1.7–P1.8: Real 6-viewport Chrome CDP, visual regression, acceptance gate & RBAC
# ---------------------------------------------------------------------------


def test_p1_real_6_viewport_chrome_cdp_console_visual_regression_and_browser_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if find_browser_binary() is None:
        pytest.skip("Headless Chromium binary unavailable in this environment")

    _svc, tools, _plans, _bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    plan_id = _open_workspace(tools, summary="P1 real 6-viewport Chrome CDP")

    # 1. Broken wide layout + console error -> MUST fail across small viewports & capture console error
    bad_html = (
        "<main><div class='wide-card' style='width:640px;padding:12px;background:#eee'>Wide overflow box</div>"
        "<button id='tab-btn' data-tab='guide'>Guide</button></main>"
        "<script>console.error('AZOM_SANDBOX_JS_ERR');</script>"
    )
    bad_audit = tools.execute(
        "wp_browser_interact",
        {"site_id": "mock-shop", "plan_id": plan_id, "html": bad_html, "label": "before"},
        actor="jonatan",
    )
    assert bad_audit.data["browser_verified"] is True
    assert bad_audit.data["ok"] is False
    assert set(bad_audit.data["viewports"]) == {"mobile_small", "mobile_normal", "mobile_large", "tablet", "laptop", "desktop"}
    assert bad_audit.data["viewports"]["mobile_small"]["horizontal_overflow"] is True
    assert bad_audit.data["viewports"]["mobile_small"]["ok"] is False

    bad_con = tools.execute("wp_browser_console", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert bad_con.data["clean"] is False
    assert bad_con.data["total_errors"] >= 1
    assert any("AZOM_SANDBOX_JS_ERR" in e for e in bad_con.data["console_errors"])

    # 2. Fixed responsive HTML + click interaction -> ALL 6 viewports pass + 0 console errors
    good_html = (
        "<main><div class='azom-card' style='box-sizing:border-box;width:100%;max-width:100%;padding:16px;background:#16a34a;color:#fff'>Responsive OK</div>"
        "<button id='tab-btn' style='min-height:40px;padding:8px 16px;' "
        "onclick=\"document.getElementById('tab-panel').textContent='ACTIVATED'\">Show guide</button>"
        "<div id='tab-panel'>Idle</div></main>"
    )
    good_audit = tools.execute(
        "wp_browser_interact",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "html": good_html,
            "interactions": [{"action": "click", "selector": "#tab-btn"}],
            "label": "after",
        },
        actor="jonatan",
    )
    assert good_audit.data["browser_verified"] is True
    assert good_audit.data["ok"] is True, good_audit.data
    for vp in ("mobile_small", "mobile_normal", "mobile_large", "tablet", "laptop", "desktop"):
        assert good_audit.data["viewports"][vp]["ok"] is True
        assert good_audit.data["viewports"][vp]["horizontal_overflow"] is False
    assert good_audit.data["viewports"]["mobile_small"]["interaction_results"][0]["ok"] is True

    good_con = tools.execute("wp_browser_console", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert good_con.data["clean"] is True
    assert good_con.data["total_errors"] == 0

    # 3. Real PNG pixel diff regression tool + same-file self-compare refusal
    diff_res = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "baseline_screenshot": "before-desktop.png",
            "candidate_screenshot": "after-desktop.png",
            "max_diff_ratio": 0.5,
        },
        actor="jonatan",
    )
    assert diff_res.data["verified"] is True
    assert diff_res.data["dimensions"] == [1920, 1080]
    assert diff_res.data["diff_ratio"] > 0.0

    same_res = tools.execute(
        "wp_visual_regression",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "baseline_screenshot": "after-desktop.png",
            "candidate_screenshot": "after-desktop.png",
        },
        actor="jonatan",
    )
    assert same_res.data["verified"] is False
    assert same_res.data["reason"] == "same_file_comparison_refused"

    # 4. Fail-closed when browser binary is missing
    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.find_browser_binary", lambda: None)
    missing_res = _woo_rt.run_sandbox_browser_audit(good_html, tmp_path / "no-chrome", label="none")
    assert missing_res["ok"] is False
    assert missing_res["browser_verified"] is False
    assert missing_res["reason"] == "browser_binary_missing"


def test_p1_acceptance_gate_diagnose_reset_and_12_tool_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _svc, tools, plans, _bridges, _woo = _setup_round9_env(tmp_path, monkeypatch)
    _wire_faithful_php_runtime(monkeypatch)
    plan_id = _open_workspace(tools, summary="P1.8 acceptance + RBAC")

    twelve_new_tools = {
        "wp_runtime_inspect",
        "wp_runtime_trace_hooks",
        "wc_runtime_create_order",
        "wc_runtime_render_confirmation",
        "wc_runtime_test_product",
        "wp_browser_interact",
        "wp_browser_console",
        "wp_visual_regression",
        "wp_verify_change_scope",
        "wp_verify_acceptance_criteria",
        "wp_runtime_diagnose",
        "wp_runtime_reset",
    }
    assert twelve_new_tools.issubset(TOOL_REGISTRY)
    assert twelve_new_tools.issubset(ALL_FILE_TOOLS)
    assert twelve_new_tools.issubset(WORKSPACE_TOOLS)
    ro_four = {
        "wp_runtime_inspect",
        "wp_runtime_trace_hooks",
        "wp_browser_console",
        "wp_runtime_diagnose",
    }
    assert ro_four.issubset(READ_ONLY_TOOLS)
    assert ro_four.issubset(PARALLEL_SAFE_TOOLS)
    assert (twelve_new_tools - ro_four).isdisjoint(READ_ONLY_TOOLS)
    assert (twelve_new_tools - ro_four).isdisjoint(PARALLEL_SAFE_TOOLS)

    # RBAC: Jonatan (viewer) can run read-only tools & is denied on workspace mutators
    assert tools.execute("wp_runtime_inspect", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ok"] is True
    assert tools.execute("wp_runtime_trace_hooks", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ok"] is True
    # RBAC: Jonatan (viewer) & Agent denied on prod workspace mutators; Oscar allowed; Agent allowed on staging
    stg_plan = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child", "summary": "Staging mutator check"},
        actor="agent",
    )
    assert stg_plan.data["ok"] is True, stg_plan.data
    stg_pid = str(stg_plan.data["plan_id"])
    for mut in ("wc_runtime_create_order", "wp_runtime_reset"):
        denied_j = tools.execute(mut, {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
        assert denied_j.data["ok"] is False
        assert denied_j.data["error_class"] == "AccessDenied"
        denied_a = tools.execute(mut, {"site_id": "mock-shop", "plan_id": plan_id}, actor="agent")
        assert denied_a.data["ok"] is False
        assert denied_a.data["error_class"] == "AccessDenied"
        assert tools.execute(mut, {"site_id": "mock-staging", "plan_id": stg_pid}, actor="agent").data["ok"] is True
        assert tools.execute(mut, {"site_id": "mock-shop", "plan_id": plan_id}, actor="oscar").data["ok"] is True

    # Build valid dynamic thankyou workspace -> fail acceptance gate BEFORE evidence runs -> diagnose -> pass
    assert tools.execute(
        "wp_workspace_hook_extension",
        {"site_id": "mock-shop", "plan_id": plan_id, "preset": "thankyou_sections", "wire_entrypoint": True},
        actor="oscar",
    ).data["ok"] is True
    assert tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [{"path": "style.css", "op": "upsert", "content": "@media (max-width: 768px) { .azom-ty-dashboard { display: grid; } }\n"}],
        },
        actor="oscar",
    ).data["ok"] is True

    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    blocked_acc = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
        require_acceptance_criteria=True,
    )
    assert blocked_acc.ok is False
    assert blocked_acc.data["error_class"] == "AcceptanceCriteriaUnmet"

    # Populate all required evidence (mock chrome browser audit result if binary missing)
    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    assert len(DEFAULT_ACCEPTANCE_CRITERIA) >= 6
    assert tools.execute("wc_runtime_create_order", {"site_id": "mock-shop", "plan_id": plan_id, "order_id": 777}, actor="oscar").data["ok"] is True
    assert tools.execute("wc_runtime_render_confirmation", {"site_id": "mock-shop", "plan_id": plan_id, "order_id": 777, "require_all_sections": True}, actor="jonatan").data["passed"] is True
    assert tools.execute("wc_test_purchase_flow", {"site_id": "mock-shop", "plan_id": plan_id, "require_all_sections": True}, actor="jonatan").data["passed"] is True
    assert tools.execute("wp_verify_change_scope", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan").data["ok"] is True

    if find_browser_binary() is not None:
        br = tools.execute(
            "wp_browser_interact",
            {"site_id": "mock-shop", "plan_id": plan_id, "viewports": ["mobile_small", "tablet", "desktop"], "label": "acc"},
            actor="jonatan",
        )
        assert br.data["ok"] is True
    else:
        (ws_root / "artifacts" / "runtime_browser_audit.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "browser_verified": True,
                    "work_sha256": row["work_sha256"],
                    "viewports": {
                        "mobile_small": {"ok": True, "width": 360},
                        "tablet": {"ok": True, "width": 768},
                        "desktop": {"ok": True, "width": 1920},
                    },
                    "console_errors": [],
                    "js_exceptions": [],
                    "network_errors": [],
                }
            ),
            encoding="utf-8",
        )

    diag = tools.execute("wp_runtime_diagnose", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert diag.data["clean"] is True

    acc_ok = tools.execute("wp_verify_acceptance_criteria", {"site_id": "mock-shop", "plan_id": plan_id}, actor="jonatan")
    assert acc_ok.data["ready_for_staging"] is True, acc_ok.data

    stg_ok = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=row["base_sha256"],
        work_sha256=row["work_sha256"],
        actor="oscar",
        require_acceptance_criteria=True,
    )
    assert stg_ok.ok is True, stg_ok

    # Reset clears runtime artifacts while leaving work/ files intact
    rst = tools.execute("wp_runtime_reset", {"site_id": "mock-shop", "plan_id": plan_id}, actor="oscar")
    assert rst.data["ok"] is True and rst.data["state"] == "reset"
    assert (ws_root / "work" / "inc" / "azom-thankyou_sections.php").is_file()
