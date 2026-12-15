"""Section-8 Telegram E2E tests: Complete dynamic WooCommerce Thank You & 3-layer Product development."""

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
from ecom_ops.integrations.wp.woo_runtime import find_browser_binary  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.review.plans import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402


def _setup_telegram_mission_env(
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
    return bridges, prod_woo, stg_woo


def _maybe_stub_missing_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    if find_browser_binary() is not None:
        return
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


def test_telegram_dynamic_thankyou_page_dev_full_lifecycle_and_stage_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mission 1: Discovery -> clarify -> broken thankyou caught -> fixed + block template + hooks -> 10/10 -> 100% coverage -> Staging -> Jonatan OK -> Oscar Prod -> Compare."""
    bridges, _prod_woo, _stg_woo = _setup_telegram_mission_env(tmp_path, monkeypatch)
    _maybe_stub_missing_browser(monkeypatch)

    from ecom_ops.wp_ops.woo_templates import audit_overrides as _audit_ov

    def _ty_php_runtime(ws_files: dict[str, str], *, mode: str, payload: dict | None = None, **_kw: object) -> dict[str, Any]:
        del mode
        p = payload or {}
        fx = p.get("fixture") or {}
        ov = _audit_ov(ws_files)
        has_ty_hook = not bool(ov.get("missing_thankyou_hooks"))
        exec_hooks = [{"hook": "woocommerce_thankyou", "callbacks_run": 1, "has_order_id": True}] if has_ty_hook else []
        if not has_ty_hook:
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "rendered_html": "<h1>Tack</h1>",
                "order_mutated_during_render": False,
                "order_mutations": [],
                "php_errors": [],
                "executed_hooks": [],
            }
        if fx.get("valid_order_key") is False:
            html = "<section class='azom-ty-error'>Ogiltig ordernyckel</section>"
        elif str(fx.get("status") or "").lower() in {"failed", "cancelled", "refunded"}:
            html = "<section class='azom-ty-failed'>Betalningen misslyckades — kontakt support.</section>"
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
                f"<div class='azom-ty-items'><ul>{items_html}</ul></div>"
                f"<div class='azom-ty-totals'>{breakdown_rows}{totals_html}</div>"
                "<div class='azom-ty-delivery'>Levering 2-4 virkedager PostNord</div>"
                "<div class='azom-ty-guides'>Monteringsguide</div>"
                "<div class='azom-ty-accessories'>Tilbehør</div>"
                "<div class='azom-ty-support'>Support</div>"
                "</div>"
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
            "executed_hooks": exec_hooks,
        }

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.execute_woo_php_runtime", _ty_php_runtime)

    seen_prompts: list[str] = []
    captured: dict[str, Any] = {}

    def _thankyou_llm(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        step = len(seen_prompts)
        last_msg = str(messages[-1].get("content") or "")
        all_msgs = "\n".join(str(m.get("content") or "") for m in messages)
        seen_prompts.append(last_msg)

        if step == 0:
            # Parallel read-only discovery before clarify
            return (
                "<tool_calls>"
                + json.dumps(
                    [
                        {
                            "name": "wp_resolve_render_context",
                            "arguments": {"site_id": "mock-shop", "path": "/checkout/order-received/"},
                        },
                        {"name": "wp_inspect_page_builder", "arguments": {"site_id": "mock-shop"}},
                        {"name": "wc_inspect_checkout_flow", "arguments": {"site_id": "mock-shop"}},
                        {
                            "name": "wc_inspect_active_hooks",
                            "arguments": {"site_id": "mock-shop", "hook_filter": "thankyou"},
                        },
                    ]
                )
                + "</tool_calls>",
                0.001,
            )
        if step == 1:
            captured["discovery_msg"] = last_msg
            return (
                '<clarify>{"mode":"confirm","category":"checkout_template",'
                '"understanding":"Bygga om WooCommerce dynamiska tacksida (templates/order-confirmation.html + thankyou.php + dynamiska ordersektioner) och verifiera 10 köpflödesscenarier i wr-*-sandlådan.",'
                '"question":"Bekräfta att jag ska öppna wr-*-arbetsytan och bygga tacksidan?"}</clarify>',
                0.001,
            )
        if step == 2:
            return (
                '<tool_call>{"name": "wp_open_review_workspace", "arguments": {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Dynamisk tacksida order-received"}}</tool_call>',
                0.001,
            )
        if step == 3:
            m = re.search(r"wr-[a-f0-9]{12}", last_msg)
            assert m is not None, f"Missing wr-* plan_id in open result: {last_msg}"
            pid = m.group(0)
            captured["plan_id"] = pid
            broken_ty = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                "// do_action( 'woocommerce_thankyou', $order->get_id() );\n"
                "echo '<section class=\"az-ty\"><h1>Tack</h1></section>';\n"
            )
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_create_file",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "path": "woocommerce/checkout/thankyou.php",
                            "content": broken_ty,
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 4:
            pid = captured["plan_id"]
            return (
                "<tool_calls>"
                + json.dumps(
                    [
                        {"name": "wp_workspace_static_checks", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                        {"name": "wc_test_purchase_flow", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    ]
                )
                + "</tool_calls>",
                0.001,
            )
        if step == 5:
            # Verify broken hook was genuinely caught in step 4 results!
            captured["initial_failure_msg"] = all_msgs
            assert "missing_woocommerce_thankyou_hook" in all_msgs
            assert re.search(r'"passed"\s*:\s*false', all_msgs, re.I) or "failed" in all_msgs.lower()
            pid = captured["plan_id"]
            fixed_ty = (
                "<?php\n"
                "defined( 'ABSPATH' ) || exit;\n"
                "echo '<section class=\"az-ty\"><h1>Tack för din beställning</h1></section>';\n"
                "if ( $order ) {\n"
                "    do_action( 'woocommerce_thankyou', $order->get_id() );\n"
                "}\n"
            )
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_patch_file",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "path": "woocommerce/checkout/thankyou.php",
                            "old_text": "// do_action( 'woocommerce_thankyou', $order->get_id() );\necho '<section class=\"az-ty\"><h1>Tack</h1></section>';\n",
                            "new_text": fixed_ty.split("defined( 'ABSPATH' ) || exit;\n", 1)[1],
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 6:
            pid = captured["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_block_template",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "template_name": "order-confirmation",
                            "title": "Orderbekreftelse",
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 7:
            pid = captured["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_hook_extension",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "preset": "thankyou_sections",
                            "wire_entrypoint": True,
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 8:
            pid = captured["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_apply_changes",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "changes": [
                                {
                                    "path": "style.css",
                                    "op": "upsert",
                                    "content": (
                                        "/* Theme Name: Azom Child\nTemplate: parent-base */\n"
                                        "@media (max-width: 768px) { .azom-ty-dashboard { display: grid; grid-template-columns: 1fr; } }\n"
                                    ),
                                }
                            ],
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 9:
            pid = captured["plan_id"]
            return (
                "<tool_calls>"
                + json.dumps(
                    [
                        {
                            "name": "wc_test_purchase_flow",
                            "arguments": {"site_id": "mock-shop", "plan_id": pid, "require_all_sections": True},
                        },
                        {"name": "wp_verify_deploy_coverage", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    ]
                )
                + "</tool_calls>",
                0.001,
            )
        if step == 10:
            captured["verified_matrix_msg"] = all_msgs
            assert re.search(r'"passed_count"\s*:\s*10\b', all_msgs)
            assert re.search(r'"coverage_pct"\s*:\s*100(?:\.0)?\b', all_msgs)
            pid = captured["plan_id"]
            return (
                "<tool_calls>"
                + json.dumps(
                    [
                        {
                            "name": "wp_browser_interact",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "viewports": ["mobile_small", "tablet", "desktop"],
                                "label": "thankyou",
                            },
                        },
                        {"name": "wp_verify_change_scope", "arguments": {"site_id": "mock-shop", "plan_id": pid}},
                    ]
                )
                + "</tool_calls>",
                0.001,
            )
        if step == 11:
            pid = captured["plan_id"]
            return (
                f'<tool_call>{{"name": "wp_verify_acceptance_criteria", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        if step == 12:
            assert re.search(r'"ready_for_staging"\s*:\s*true', all_msgs), all_msgs[-2000:]
            pid = captured["plan_id"]
            return (
                f'<tool_call>{{"name": "wp_workspace_run_checks", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        pid = captured["plan_id"]
        return (
            f"Dynamisk WooCommerce-tacksida ({pid}) passerade 10/10 köpflödestester och 100 % deploy-täckning. "
            "Alla ändringar (thankyou.php, order-confirmation.html, azom-thankyou_sections.php) är redo för staging.",
            0.001,
        )

    _enable_model_router(monkeypatch, _thankyou_llm)
    jstore = TelegramJobStore(tmp_path / "jobs_ty.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv_ty.json"), proposal_store=jstore)
    bot.handle(100, "/wp use mock-shop")

    r_clarify = bot.handle(
        100,
        "Bygg om WooCommerce dynamiska tacksida på mock-shop med blockmall, hooks och 10-scenariers köpflödestest.",
    )
    clarify_btns = [b.payload for b in _extract_buttons(r_clarify) if b.payload and b.payload.startswith("clarify:go:")]
    assert len(clarify_btns) == 1

    r_done = bot.handle_callback(100, clarify_btns[0])
    pid = captured["plan_id"]
    assert pid in r_done.text
    assert f"wpreview:stg_push:{pid}" in [b.payload for b in _extract_buttons(r_done) if b.payload]

    # Oscar pushes high-risk thankyou workspace to staging -> extra pre-backup recorded
    r_stg = bot.handle_callback(100, f"wpreview:stg_push:{pid}")
    assert "Hög risk" in r_stg.text or "Deployad till staging" in r_stg.text
    assert f"wpreview:stg_ok:{pid}" in [b.payload for b in _extract_buttons(r_stg) if b.payload]

    # Agent cannot approve staging
    agent_denied = bot.handle_callback(200, f"wpreview:stg_ok:{pid}")
    assert "AgentCannotSelfApproveStaging" in agent_denied.text

    # Jonatan approves staging
    jon_plan = bot.handle(300, f"/wp plan {pid}")
    assert f"wpreview:stg_ok:{pid}" in [b.payload for b in _extract_buttons(jon_plan) if b.payload]
    jon_ok = bot.handle_callback(300, f"wpreview:stg_ok:{pid}")
    assert "godkänd" in jon_ok.text.lower()

    # Jonatan cannot promote to production
    jon_prep = bot.handle_callback(300, f"wpreview:prod_prep:{pid}")
    assert "oscar" in jon_prep.text.lower()

    # Oscar promotes in 2 steps (prod_prep -> prod_promote)
    oscar_prep = bot.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert f"wpreview:prod_promote:{pid}" in [b.payload for b in _extract_buttons(oscar_prep) if b.payload]
    oscar_prom = bot.handle_callback(100, f"wpreview:prod_promote:{pid}")
    assert "promoverad" in oscar_prom.text.lower() or "dep-prod-" in oscar_prom.text.lower()

    # Verify deployed artifacts on BOTH staging and prod bridges match identically
    for rel in (
        "woocommerce/checkout/thankyou.php",
        "templates/order-confirmation.html",
        "inc/azom-thankyou_sections.php",
        "functions.php",
    ):
        stg_key = f"theme/azom-child/{rel}"
        assert stg_key in bridges["mock-staging"].transport.files  # type: ignore[attr-defined]
        assert stg_key in bridges["mock-shop"].transport.files  # type: ignore[attr-defined]
        assert (
            bridges["mock-staging"].transport.files[stg_key]  # type: ignore[attr-defined]
            == bridges["mock-shop"].transport.files[stg_key]  # type: ignore[attr-defined]
        )

    # Jonatan verifies rendered stages comparison (before/preview/staging/production, independent Bridge readback parity, honest PII protection on live order-received)
    agent_tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))
    cmp_out = agent_tools.execute(
        "wp_compare_rendered_changes",
        {"site_id": "mock-shop", "plan_id": pid, "path": "/checkout/order-received/"},
        actor="jonatan",
    )
    assert cmp_out.data["ok"] is True
    assert cmp_out.data["stages"]["staging"]["available"] is True
    assert cmp_out.data["stages"]["staging"]["artifact_parity"] is True
    assert cmp_out.data["stages"]["production"]["available"] is True
    assert cmp_out.data["stages"]["production"]["artifact_parity"] is True
    assert cmp_out.data["stages"]["production"]["status"] == "unverified_pii_protected"
    assert cmp_out.data["comparisons"]["staging_vs_production"]["artifact_parity"] is True
    assert cmp_out.data["comparisons"]["staging_vs_production"]["identical_render"] is None
    assert cmp_out.data["unexpected_drifts"] == []


def test_telegram_product_page_three_layers_and_commercial_price_callout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mission 2: 3-layer Product Page separation (Woo data/regular_price + design hook + logic hook) + Telegram commercial callout."""
    bridges, prod_woo, stg_woo = _setup_telegram_mission_env(tmp_path, monkeypatch)
    _maybe_stub_missing_browser(monkeypatch)

    def _product_php_runtime(
        ws_files: dict[str, str],
        *,
        mode: str,
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        if mode == "test_product":
            p = dict(payload or {})
            tgt_id = int((p.get("target_product") or {}).get("id") or 501)
            ctrl_id = int((p.get("control_product") or {}).get("id") or 502)
            php_all = "\n".join(v for k, v in ws_files.items() if k.lower().endswith(".php"))
            is_single = f"=== {tgt_id}" in php_all
            has_btn = is_single and "Beställ idag" in php_all
            has_box = is_single and "Volvo-kompatibilitet" in php_all
            tgt_btn = "Beställ idag" if has_btn else "Legg i handlekurv"
            tgt_summary = "<div class='azom-compat-box'>Volvo-kompatibilitet</div>" if has_box else ""
            return {
                "ok": True,
                "runtime_executed": True,
                "availability": "available",
                "evidence_class": "runtime_execution",
                "php_errors": [],
                "target_render": {
                    "product_id": tgt_id,
                    "single_button_text": tgt_btn,
                    "rendered_html": f"<h1>Product #{tgt_id}</h1><button type='submit'>{tgt_btn}</button>{tgt_summary}",
                    "summary_html": tgt_summary,
                },
                "control_render": {
                    "product_id": ctrl_id,
                    "single_button_text": "Legg i handlekurv",
                    "rendered_html": f"<h1>Control #{ctrl_id}</h1>",
                    "summary_html": "",
                },
            }
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "unavailable",
            "reason": "unsupported_mode",
        }

    monkeypatch.setattr("ecom_ops.integrations.wp.woo_runtime.execute_woo_php_runtime", _product_php_runtime)

    seen_msgs: list[str] = []
    state: dict[str, str] = {}

    def _product_llm(messages: list[dict[str, Any]], **_kw: Any) -> tuple[str, float]:
        step = len(seen_msgs)
        last_msg = str(messages[-1].get("content") or "")
        all_msgs = "\n".join(str(m.get("content") or "") for m in messages)
        seen_msgs.append(last_msg)

        if step == 0:
            return (
                '<tool_call>{"name": "wc_inspect_product_layout", "arguments": {"site_id": "mock-shop", "product_id": 501}}</tool_call>',
                0.001,
            )
        if step == 1:
            return (
                '<clarify>{"mode":"confirm","category":"product_layout",'
                '"understanding":"Separera produktsidans 3 lager på #501: regulärt pris till 2790, köpknapp Beställ idag samt kompatibilitetsruta.",'
                '"question":"Bekräfta 3-lagersändringen på mock-shop?"}</clarify>',
                0.001,
            )
        if step == 2:
            return (
                '<tool_call>{"name": "wp_open_review_workspace", "arguments": {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "3-lagers produktdesign och pris #501"}}</tool_call>',
                0.001,
            )
        if step == 3:
            m = re.search(r"wr-[a-f0-9]{12}", last_msg)
            assert m is not None
            pid = m.group(0)
            state["plan_id"] = pid
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_product_edit",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "product_id": 501,
                            "product_path": "/produkt/volvo-carplay-skarm/",
                            "regular_price": "2790",
                            "button_text": "Beställ idag",
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 4:
            pid = state["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_hook_extension",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "preset": "product_button_text",
                            "scope": "single_product",
                            "config": {"button_text": "Beställ idag", "product_id": 501},
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 5:
            pid = state["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wp_workspace_hook_extension",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "preset": "product_compatibility_box",
                            "scope": "single_product",
                            "config": {"product_id": 501, "title": "Volvo-kompatibilitet", "body": "Plug-and-play i utvalda modeller."},
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 6:
            pid = state["plan_id"]
            return (
                f'<tool_call>{{"name": "wp_verify_deploy_coverage", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        if step == 7:
            assert re.search(r'"all_changes_deployable"\s*:\s*true', all_msgs)
            assert re.search(r'"coverage_pct"\s*:\s*100(?:\.0)?\b', all_msgs)
            pid = state["plan_id"]
            return (
                "<tool_call>"
                + json.dumps(
                    {
                        "name": "wc_runtime_test_product",
                        "arguments": {
                            "site_id": "mock-shop",
                            "plan_id": pid,
                            "product_id": 501,
                            "control_product_id": 502,
                            "expected_text": "Volvo",
                            "expected_button_text": "Beställ idag",
                        },
                    }
                )
                + "</tool_call>",
                0.001,
            )
        if step == 8:
            pid = state["plan_id"]
            return (
                "<tool_calls>"
                + json.dumps(
                    [
                        {
                            "name": "wp_browser_interact",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "viewports": ["mobile_small", "tablet", "desktop"],
                                "label": "product501",
                            },
                        },
                        {
                            "name": "wp_verify_change_scope",
                            "arguments": {
                                "site_id": "mock-shop",
                                "plan_id": pid,
                                "intended_scope": "single_product",
                                "intended_product_ids": [501],
                            },
                        },
                    ]
                )
                + "</tool_calls>",
                0.001,
            )
        if step == 9:
            pid = state["plan_id"]
            return (
                f'<tool_call>{{"name": "wp_verify_acceptance_criteria", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        if step == 10:
            assert re.search(r'"ready_for_staging"\s*:\s*true', all_msgs), all_msgs[-2000:]
            pid = state["plan_id"]
            return (
                f'<tool_call>{{"name": "wp_workspace_run_checks", "arguments": {{"site_id": "mock-shop", "plan_id": "{pid}"}}}}</tool_call>',
                0.001,
            )
        pid = state["plan_id"]
        return f"3-lagersproduktutkast ({pid}) har 100 % deploy-täckning och är redo för staging.", 0.001

    _enable_model_router(monkeypatch, _product_llm)
    jstore = TelegramJobStore(tmp_path / "jobs_prod.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv_prod.json"), proposal_store=jstore)
    bot.handle(100, "/wp use mock-shop")

    r_clarify = bot.handle(100, "Uppdatera produktsidan för #501 med nytt regular_price 2790, köpknapp och kompatibilitetsruta.")
    cbtn = [b.payload for b in _extract_buttons(r_clarify) if b.payload and b.payload.startswith("clarify:go:")][0]
    r_ready = bot.handle_callback(100, cbtn)
    pid = state["plan_id"]
    assert f"wpreview:stg_push:{pid}" in [b.payload for b in _extract_buttons(r_ready) if b.payload]

    # Push to staging -> Woo staging price updated, prod untouched
    r_stg = bot.handle_callback(100, f"wpreview:stg_push:{pid}")
    assert stg_woo.get_product("501")["regular_price"] == "2790"
    assert prod_woo.get_product("501")["regular_price"] == "2490"

    # Jonatan approves staging
    bot.handle(300, f"/wp plan {pid}")
    bot.handle_callback(300, f"wpreview:stg_ok:{pid}")

    # Oscar prod_prep shows explicit KOMMERSIELL PRISÄNDRING callout BEFORE prod mutation!
    prep_reply = bot.handle_callback(100, f"wpreview:prod_prep:{pid}")
    assert "KOMMERSIELL PRISÄNDRING" in prep_reply.text
    assert "2790" in prep_reply.text
    assert prod_woo.get_product("501")["regular_price"] == "2490"

    # Oscar confirms prod promote -> prod price + both hook files land cleanly
    prom_reply = bot.handle_callback(100, f"wpreview:prod_promote:{pid}")
    assert "promoverad" in prom_reply.text.lower() or "dep-prod-" in prom_reply.text.lower()
    assert prod_woo.get_product("501")["regular_price"] == "2790"
    assert "theme/azom-child/inc/azom-product_button_text.php" in bridges["mock-shop"].transport.files  # type: ignore[attr-defined]
    assert "theme/azom-child/inc/azom-product_compatibility_box.php" in bridges["mock-shop"].transport.files  # type: ignore[attr-defined]
    assert "theme/azom-child/functions.php" in bridges["mock-shop"].transport.files  # type: ignore[attr-defined]
    assert ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY).get(pid, site_id="mock-shop")["status"] == "deployed"
