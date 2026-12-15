"""Section-7 Autonomous Telegram E2E suite: state-reactive self-healing, restart recovery, real Chrome CDP & governance."""

from __future__ import annotations

import json
import re
import shutil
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
from test_telegram_dynamic_conversation_e2e import (  # noqa: E402
    _enable_model_router,
    _make_woo_pair,
    _wire_woo,
    _wire_wp,
)
from test_wp_staging_bot_and_cli import _extract_buttons, _setup_env  # noqa: E402

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.wordpress import InMemoryWpTransport, WordPressClient  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.integrations.wp.cdp_browser import find_browser_binary  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.static_checks import run_static_checks  # noqa: E402
from ecom_ops.wp_ops.woo_templates import audit_overrides  # noqa: E402


def _setup_autonomous_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, WpBridgeClient], Any, Any]:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    shutil.copyfile(MOCK_REGISTRY, tmp_path / "wp_sites.yaml")
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")

    prod_woo, stg_woo = _make_woo_pair()
    _wire_woo(monkeypatch, prod_woo=prod_woo, stg_woo=stg_woo)

    prod_wp = WordPressClient(base_url="https://mock-shop.example.test", transport=InMemoryWpTransport())
    stg_wp = WordPressClient(base_url="https://mock-staging.example.test", transport=InMemoryWpTransport())
    _wire_wp(monkeypatch, prod_wp=prod_wp, stg_wp=stg_wp)

    bridges = {
        sid: WpBridgeClient(
            site_id=sid,
            transport=InMemoryWpBridgeTransport(site_id=sid, base_url=f"https://{sid}.example.test"),
        )
        for sid in ("mock-shop", "mock-staging")
    }
    monkeypatch.setattr("ecom_ops.wp_ops.staging_promotion.bridge_client_for_site", lambda site: bridges[site.id])

    def _faithful_rt(
        ws_files: dict[str, str],
        *,
        mode: str,
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        p = dict(payload or {})
        st = run_static_checks(ws_files, component_kind="theme")
        early_hit = any(f.get("rule") == "early_empty_return" for f in (st.get("findings") or []))
        ov = audit_overrides(ws_files)
        has_ty_hook = not bool(ov.get("missing_thankyou_hooks"))
        ty_sec = ws_files.get("inc/azom-thankyou_sections.php", "")
        has_bmw = "bmw" in ty_sec.lower() or "bmw" in "\n".join(ws_files.values()).lower()

        if mode == "test_product":
            tgt = p.get("target_product") or {}
            ctrl = p.get("control_product") or {}
            tgt_id = int(tgt.get("id") or 501)
            ctrl_id = int(ctrl.get("id") or 502)
            php_all = "\n".join(v for k, v in ws_files.items() if k.lower().endswith(".php"))
            is_single = f"=== {tgt_id}" in php_all
            tgt_summary = "<div class='azom-compat-box'>Volvo V70/XC70-kompatibilitet</div>" if is_single else ""
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "php_errors": [],
                "target_render": {
                    "product_id": tgt_id,
                    "single_button_text": "Kjøp nå",
                    "rendered_html": f"<h1>Product #{tgt_id}</h1>{tgt_summary}",
                    "summary_html": tgt_summary,
                },
                "control_render": {
                    "product_id": ctrl_id,
                    "single_button_text": "Legg i handlekurv",
                    "rendered_html": f"<h1>Control #{ctrl_id}</h1>",
                    "summary_html": "",
                },
            }

        fx = p.get("fixture") or {}
        if early_hit or not has_ty_hook:
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "rendered_html": "" if early_hit else "<h1>Tack</h1>",
                "order_mutated_during_render": False,
                "order_mutations": [],
                "php_errors": [],
                "executed_hooks": [],
            }
        if fx.get("valid_order_key") is False:
            html = "<section class='azom-ty-notice'>Ogiltig nyckel — ordredetaljer dolda.</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section class='azom-ty-failed'>Betaling ikke fullført — kontakt support.</section>"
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
            product_ids = {it.get("product_id") for it in fx.get("line_items") or []}
            volvo_li = "<li><a href='/monteringsguide/volvo/'>Volvo guide</a></li>" if 501 in product_ids else ""
            bmw_li = "<li><a href='/monteringsguide/bmw-video/'>BMW installasjonsvideo</a></li>" if has_bmw and 502 in product_ids else ""
            html = (
                f"<main><div class='azom-ty-dashboard' {conv}>"
                f"<section class='azom-ty-items'><h3>Dine varer</h3><ul>{items_html}</ul></section>"
                f"<section class='azom-ty-totals'>{breakdown_rows}{totals_html}</section>"
                "<section class='azom-ty-delivery'>Estimert levering 2-4 virkedager (PostNord)</section>"
                f"<section class='azom-ty-guides'><ul>{volvo_li}{bmw_li}</ul></section>"
                "<section class='azom-ty-accessories'>Tilbehør &amp; upsells</section>"
                "<section class='azom-ty-support'><a href='/kontakt/'>Kontakt support</a></section>"
                "</div></main>"
            )
        return {
            "ok": True,
            "runtime_executed": True,
            "availability": "available",
            "evidence_class": "runtime_execution",
            "rendered_html": html,
            "order_mutated_during_render": False,
            "order_mutations": [],
            "php_errors": [],
            "executed_hooks": [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}],
        }

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.execute_woo_php_runtime", _faithful_rt)
    return bridges, prod_woo, stg_woo


def test_autonomous_telegram_woo_dev_self_healing_restart_chrome_and_promote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridges, _prod_woo, _stg_woo = _setup_autonomous_env(tmp_path, monkeypatch)
    has_chrome = find_browser_binary() is not None
    if not has_chrome:
        from ecom_ops.integrations.wp import woo_runtime as _woo_rt

        def _fake_browser_audit(
            _html: str,
            _art_dir: Path,
            *,
            label: str = "sandbox",
            viewports: list[str] | None = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            chosen = list(viewports or ["mobile_small", "tablet", "desktop"])
            widths = {"mobile_small": 360, "mobile_normal": 390, "mobile_large": 430, "tablet": 768, "laptop": 1366, "desktop": 1920}
            return {
                "ok": True,
                "browser_verified": True,
                "executed": True,
                "availability": "available",
                "label": label,
                "viewports": {vp: {"ok": True, "width": widths.get(vp, 1280), "horizontal_overflow": False, "overlapping_elements": []} for vp in chosen},
                "console_errors": [],
                "js_exceptions": [],
                "network_errors": [],
                "egress_attempts": [],
            }

        monkeypatch.setattr(_woo_rt, "run_sandbox_browser_audit", _fake_browser_audit)

    telemetry: dict[str, Any] = {
        "discovered": False,
        "clarified": False,
        "plan_id": "",
        "saw_scope_required": False,
        "saw_early_empty_failure": False,
        "saw_overflow_or_diagnosed": False,
        "bmw_phase_started": False,
        "bmw_applied": False,
        "events": [],
    }

    def _tc(calls: list[dict[str, Any]]) -> str:
        if len(calls) == 1:
            return f"<tool_call>{json.dumps(calls[0])}</tool_call>"
        return f"<tool_calls>{json.dumps(calls)}</tool_calls>"

    def _state_reactive_llm(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        last_msg = str(messages[-1].get("content") or "")
        all_text = "\n".join(str(m.get("content") or "") for m in messages)

        # Pick up plan_id whenever wr-* appears in tool output
        for m in re.finditer(r"wr-[a-f0-9]{12}", all_text):
            telemetry["plan_id"] = m.group(0)
        pid = telemetry["plan_id"]

        # Record genuine runtime/scope/overflow observations triggered during self-healing
        if "ScopeRequired" in all_text:
            telemetry["saw_scope_required"] = True
        if '"passed_count": 0' in all_text or "early_empty_return" in all_text:
            telemetry["saw_early_empty_failure"] = True
        if re.search(r'"horizontal_overflow"\s*:\s*true', all_text) or "layout_issue" in all_text:
            telemetry["saw_overflow_or_diagnosed"] = True

        # Detect mid-conversation follow-up prompt (after restart from disk!)
        if any(
            m.get("role") == "user" and "till bmw installasjonsvideo" in str(m.get("content") or "").lower()
            for m in messages[-3:]
        ):
            telemetry["bmw_phase_started"] = True

        # --- Mid-thread Follow-up / Change Request (BMW video + #502 control isolation) ---
        if telemetry["bmw_phase_started"]:
            if not telemetry["bmw_applied"]:
                telemetry["bmw_applied"] = True
                telemetry["events"].append("bmw_patch")
                return (
                    _tc(
                        [
                            {
                                "name": "wp_workspace_hook_extension",
                                "arguments": {
                                    "site_id": "mock-shop",
                                    "plan_id": pid,
                                    "preset": "thankyou_sections",
                                    "wire_entrypoint": True,
                                    "config": {
                                        "guides_map": {
                                            "volvo": {"label": "Volvo CarPlay monteringsguide", "url": "/monteringsguide/volvo/", "kind": "guide"},
                                            "bmw": {"label": "BMW installasjonsvideo", "url": "/monteringsguide/bmw-video/", "kind": "video"},
                                        }
                                    },
                                },
                            }
                        ]
                    ),
                    0.001,
                )
            if "bmw_render_and_prod" not in telemetry["events"]:
                telemetry["events"].append("bmw_render_and_prod")
                return (
                    _tc(
                        [
                            {"name": "wc_runtime_render_confirmation", "arguments": {"site_id": "mock-shop", "plan_id": pid, "order_id": 888, "require_all_sections": True}},
                            {"name": "wc_runtime_test_product", "arguments": {"site_id": "mock-shop", "plan_id": pid, "product_id": 501, "control_product_id": 502, "expected_text": "Volvo"}},
                        ]
                    ),
                    0.001,
                )
            if "browser_audit_v2" not in telemetry["events"]:
                telemetry["events"].append("browser_audit_v2")
                calls2: list[dict[str, Any]] = [
                    {
                        "name": "wp_browser_interact",
                        "arguments": {"site_id": "mock-shop", "plan_id": pid, "viewports": ["mobile_small", "tablet", "desktop"], "label": "bmw"},
                    },
                    {"name": "wp_verify_change_scope", "arguments": {"site_id": "mock-shop", "plan_id": pid, "intended_scope": "single_product", "intended_product_ids": [501]}},
                    {"name": "wc_test_purchase_flow", "arguments": {"site_id": "mock-shop", "plan_id": pid, "require_all_sections": True}},
                    {"name": "wp_verify_deploy_coverage", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                ]
                return _tc(calls2), 0.001
            if "bmw_acc" not in telemetry["events"]:
                telemetry["events"].append("bmw_acc")
                acc2: list[dict[str, Any]] = [
                    {"name": "wp_browser_console", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    {"name": "wp_verify_acceptance_criteria", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                ]
                return _tc(acc2), 0.001
            if "bmw_verified" not in telemetry["events"]:
                telemetry["events"].append("bmw_verified")
                return _tc([{"name": "wp_workspace_run_checks", "arguments": {"site_id": "mock-shop", "plan_id": pid}}]), 0.001
            return (
                f"Arbetsytan {pid} är uppdaterad med BMW installasjonsvideo, kontrollprodukt #502 är opåverkad och samtliga acceptanskriterier är klara för staging.",
                0.001,
            )

        # --- Phase 1: Initial Discovery -> Clarify -> Deliberate Failure -> Self-Heal -> Chrome -> Acceptance ---
        if not telemetry["discovered"]:
            telemetry["discovered"] = True
            telemetry["events"].append("discover")
            return (
                _tc(
                    [
                        {"name": "wp_resolve_render_context", "arguments": {"site_id": "mock-shop", "path": "/checkout/order-received/"}},
                        {"name": "wp_inspect_page_builder", "arguments": {"site_id": "mock-shop"}},
                        {"name": "wc_inspect_checkout_flow", "arguments": {"site_id": "mock-shop"}},
                        {"name": "wc_inspect_active_hooks", "arguments": {"site_id": "mock-shop", "hook_filter": "thankyou"}},
                    ]
                ),
                0.001,
            )

        if not telemetry["clarified"]:
            telemetry["clarified"] = True
            assert "do_not_use_page_draft" in all_text
            return (
                '<clarify>{"mode":"confirm","category":"checkout_template",'
                '"understanding":"Dynamisk WooCommerce orderbekräftelse (ej page_draft.json, FunnelKit saknas) samt Volvo #501 kompatibilitetsruta.",'
                '"question":"Skal jeg åpne en isolert wr-*-arbetsyte og starte byggingen?"}</clarify>',
                0.001,
            )

        if not pid:
            telemetry["events"].append("open")
            return (
                _tc(
                    [
                        {
                            "name": "wp_open_review_workspace",
                            "arguments": {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Autonom Woo tacksida + #501"},
                        }
                    ]
                ),
                0.001,
            )

        # Step A1: Inject broken PHP (`return '';`) + wide 640px CSS via single mutating call
        if "seeded_broken" not in telemetry["events"]:
            telemetry["events"].append("seeded_broken")
            broken_ty = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                "function azom_bad_render() {\n"
                "    return '';\n"
                "    echo '<div class=\"azom-ty-dashboard\">Broken</div>';\n"
                "}\n"
                "add_action( 'woocommerce_thankyou', 'azom_bad_render', 20 );\n"
            )
            return (
                _tc(
                    [
                        {
                            "name": "wp_workspace_apply_changes",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "changes": [
                                    {"path": "woocommerce/checkout/thankyou.php", "op": "upsert", "content": broken_ty},
                                    {"path": "style.css", "op": "upsert", "content": ".azom-ty-dashboard { width: 640px; }\n"},
                                ],
                            },
                        }
                    ]
                ),
                0.001,
            )

        # Step A2: Attempt product hook without scope -> triggers ScopeRequired!
        if "tried_unscoped" not in telemetry["events"]:
            telemetry["events"].append("tried_unscoped")
            return (
                _tc(
                    [
                        {
                            "name": "wp_workspace_hook_extension",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "preset": "product_compatibility_box",
                                "config": {"product_id": 501, "title": "Volvo V70", "body": "Bare #501"},
                            },
                        }
                    ]
                ),
                0.001,
            )

        # Step B: Execute read-only diagnostics on broken PHP / ScopeRequired
        if "diagnosed_initial" not in telemetry["events"]:
            telemetry["events"].append("diagnosed_initial")
            return (
                _tc(
                    [
                        {"name": "wc_test_purchase_flow", "arguments": {"site_id": "mock-shop", "plan_id": pid, "require_all_sections": True}},
                        {"name": "wp_runtime_diagnose", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    ]
                ),
                0.001,
            )

        # Step C: Self-heal thankyou.php, block template, thankyou_sections, and scoped #501 hook (1 mutator per turn)
        if "healed_php" not in telemetry["events"]:
            assert telemetry["saw_scope_required"], f"Expected ScopeRequired in {last_msg}"
            assert telemetry["saw_early_empty_failure"], "Expected early_empty_return failure before healing"
            telemetry["events"].append("healed_php")
            clean_ty = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                "echo '<main><section class=\"azom-ty-head\"><h1>Takk for bestillingen</h1></section></main>';\n"
                "if ( $order ) {\n"
                "    do_action( 'woocommerce_thankyou', $order->get_id() );\n"
                "}\n"
            )
            return (
                _tc(
                    [
                        {
                            "name": "wp_workspace_apply_changes",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "changes": [{"path": "woocommerce/checkout/thankyou.php", "op": "upsert", "content": clean_ty}],
                            },
                        }
                    ]
                ),
                0.001,
            )

        if "healed_block_tpl" not in telemetry["events"]:
            telemetry["events"].append("healed_block_tpl")
            return (
                _tc(
                    [{"name": "wp_workspace_block_template", "arguments": {"site_id": "mock-shop", "plan_id": pid, "template_name": "order-confirmation"}}]
                ),
                0.001,
            )

        if "healed_ty_sections" not in telemetry["events"]:
            telemetry["events"].append("healed_ty_sections")
            return (
                _tc(
                    [{"name": "wp_workspace_hook_extension", "arguments": {"site_id": "mock-shop", "plan_id": pid, "preset": "thankyou_sections", "wire_entrypoint": True}}]
                ),
                0.001,
            )

        if "healed_prod_box" not in telemetry["events"]:
            telemetry["events"].append("healed_prod_box")
            return (
                _tc(
                    [
                        {
                            "name": "wp_workspace_hook_extension",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "preset": "product_compatibility_box",
                                "scope": "single_product",
                                "config": {"product_id": 501, "title": "Volvo-kompatibilitet", "body": "Plug-and-play för Volvo."},
                                "wire_entrypoint": True,
                            },
                        }
                    ]
                ),
                0.001,
            )

        if "created_order" not in telemetry["events"]:
            telemetry["events"].append("created_order")
            return (
                _tc([{"name": "wc_runtime_create_order", "arguments": {"site_id": "mock-shop", "plan_id": pid, "order_id": 888}}]),
                0.001,
            )

        if "rendered_overflow_check" not in telemetry["events"]:
            telemetry["events"].append("rendered_overflow_check")
            return (
                _tc([{"name": "wc_runtime_render_confirmation", "arguments": {"site_id": "mock-shop", "plan_id": pid, "order_id": 888, "require_all_sections": True}}]),
                0.001,
            )

        if "chrome_overflow_check" not in telemetry["events"]:
            telemetry["events"].append("chrome_overflow_check")
            calls_c: list[dict[str, Any]] = []
            if has_chrome:
                calls_c.append(
                    {
                        "name": "wp_browser_interact",
                        "arguments": {"site_id": "mock-shop", "plan_id": pid, "viewports": ["mobile_small", "desktop"], "label": "overflow"},
                    }
                )
            calls_c.append({"name": "wp_runtime_diagnose", "arguments": {"site_id": "mock-shop", "plan_id": pid}})
            return _tc(calls_c), 0.001

        # Step D: Fix 640px CSS overflow to responsive mobile grid
        if "fixed_css" not in telemetry["events"]:
            telemetry["events"].append("fixed_css")
            resp_css = (
                "/* Theme Name: Azom Child\nTemplate: parent-base */\n"
                ".azom-ty-dashboard { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; max-width: 100%; box-sizing: border-box; }\n"
                "@media (max-width: 768px) { .azom-ty-dashboard { grid-template-columns: 1fr; } }\n"
            )
            return (
                _tc(
                    [
                        {
                            "name": "wp_workspace_apply_changes",
                            "arguments": {"site_id": "mock-shop", "plan_id": pid, "changes": [{"path": "style.css", "op": "upsert", "content": resp_css}]},
                        }
                    ]
                ),
                0.001,
            )

        # Step E: Render + product runtime -> Chrome + scope + 10-scenario + coverage -> acceptance -> checks
        if "full_verify_render" not in telemetry["events"]:
            telemetry["events"].append("full_verify_render")
            return (
                _tc(
                    [
                        {"name": "wc_runtime_render_confirmation", "arguments": {"site_id": "mock-shop", "plan_id": pid, "order_id": 888, "require_all_sections": True}},
                        {"name": "wc_runtime_test_product", "arguments": {"site_id": "mock-shop", "plan_id": pid, "product_id": 501, "control_product_id": 502, "expected_text": "Volvo"}},
                        {"name": "wc_test_purchase_flow", "arguments": {"site_id": "mock-shop", "plan_id": pid, "require_all_sections": True}},
                        {"name": "wp_verify_deploy_coverage", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    ]
                ),
                0.001,
            )

        if "full_verify_p1" not in telemetry["events"]:
            telemetry["events"].append("full_verify_p1")
            v_calls: list[dict[str, Any]] = [
                {
                    "name": "wp_browser_interact",
                    "arguments": {"site_id": "mock-shop", "plan_id": pid, "viewports": ["mobile_small", "tablet", "desktop"], "label": "clean"},
                },
                {
                    "name": "wp_verify_change_scope",
                    "arguments": {"site_id": "mock-shop", "plan_id": pid, "intended_scope": "single_product", "intended_product_ids": [501]},
                },
            ]
            return _tc(v_calls), 0.001

        if "acc_verify" not in telemetry["events"]:
            telemetry["events"].append("acc_verify")
            acc_calls: list[dict[str, Any]] = [
                {"name": "wp_browser_console", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                {"name": "wp_verify_acceptance_criteria", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
            ]
            return _tc(acc_calls), 0.001

        if "finalize_checks" not in telemetry["events"]:
            telemetry["events"].append("finalize_checks")
            return _tc([{"name": "wp_workspace_run_checks", "arguments": {"site_id": "mock-shop", "plan_id": pid}}]), 0.001

        return (
            f"Självläkande dynamisk WooCommerce-tacksida och #501-kompatibilitetsruta ({pid}) godkändes med 10/10 scenarier och 100 % deploy-täckning.",
            0.001,
        )

    _enable_model_router(monkeypatch, _state_reactive_llm)
    conv_file = tmp_path / "conv_auto.json"
    jobs_file = tmp_path / "jobs_auto.sqlite3"
    bot = BotHandler(store=ConversationStore(conv_file), proposal_store=TelegramJobStore(jobs_file))
    bot.handle(100, "/wp use mock-shop")

    # Turn 1 -> discovery & <clarify>
    r1 = bot.handle(
        100,
        "Bygg dynamisk WooCommerce-orderbekräftelse på mock-shop med blockmall, hooks och Volvos kompatibilitetsruta på produktsidan.",
    )
    clarify_btns = [b.payload for b in _extract_buttons(r1) if b.payload and b.payload.startswith("clarify:go:")]
    assert len(clarify_btns) == 1

    # Turn 2 -> autonomous multi-step build + deliberate bug recovery + real Chrome verification
    r2 = bot.handle_callback(100, clarify_btns[0])
    pid = telemetry["plan_id"]
    assert pid.startswith("wr-")
    assert telemetry["saw_scope_required"] is True
    assert telemetry["saw_early_empty_failure"] is True
    if has_chrome:
        assert telemetry["saw_overflow_or_diagnosed"] is True
    assert f"wpreview:stg_push:{pid}" in [b.payload for b in _extract_buttons(r2) if b.payload]

    assert "fixed_css" in telemetry["events"], (telemetry["events"], r2.text)

    # Turn 3: Simulate FULL Telegram bot & store restart from disk + mid-thread requirement change!
    bot_restarted = BotHandler(store=ConversationStore(conv_file), proposal_store=TelegramJobStore(jobs_file))
    r3 = bot_restarted.handle(
        100,
        f"Uppdatera {pid}: lägg även till BMW installasjonsvideo på WooCommerce-tacksidan och kontrollera isoleringen mot kontrollprodukt 502.",
    )
    assert f"wpreview:stg_push:{pid}" in [b.payload for b in _extract_buttons(r3) if b.payload], (r3.text, telemetry["events"])
    assert telemetry["bmw_applied"] is True

    # Turn 4: Staging -> Agent denied -> Jonatan approves -> Oscar promotes to prod
    r_stg = bot_restarted.handle_callback(100, f"wpreview:stg_push:{pid}")
    assert f"wpreview:stg_ok:{pid}" in [b.payload for b in _extract_buttons(r_stg) if b.payload]

    agent_denied = bot_restarted.handle_callback(200, f"wpreview:stg_ok:{pid}")
    assert "AgentCannotSelfApproveStaging" in agent_denied.text

    bot_restarted.handle(300, f"/wp plan {pid}")
    jon_ok = bot_restarted.handle_callback(300, f"wpreview:stg_ok:{pid}")
    assert "godkänd" in jon_ok.text.lower()

    oscar_prep = bot_restarted.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert f"wpreview:prod_promote:{pid}" in [b.payload for b in _extract_buttons(oscar_prep) if b.payload]
    oscar_prom = bot_restarted.handle_callback(100, f"wpreview:prod_promote:{pid}")
    assert "promoverad" in oscar_prom.text.lower() or "dep-prod-" in oscar_prom.text.lower()

    # Post-deploy independent verification: BMW video landed + independent Bridge parity clean + PII-protected order-received honest
    prod_ty_bytes = bridges["mock-shop"].transport.files["theme/azom-child/inc/azom-thankyou_sections.php"]  # type: ignore[attr-defined]
    assert b"bmw-video" in prod_ty_bytes
    assert b"->save(" not in prod_ty_bytes

    agent_tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))
    cmp_out = agent_tools.execute(
        "wp_compare_rendered_changes",
        {"site_id": "mock-shop", "plan_id": pid, "path": "/checkout/order-received/"},
        actor="jonatan",
    )
    assert cmp_out.data["stages"]["staging"]["artifact_parity"] is True
    assert cmp_out.data["stages"]["production"]["artifact_parity"] is True
    assert cmp_out.data["stages"]["production"]["status"] == "unverified_pii_protected"
    assert cmp_out.data["unexpected_drifts"] == []
