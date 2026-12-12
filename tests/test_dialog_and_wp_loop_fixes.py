"""Regression tests for dialog callback persistence, WP tools, theme_slug, web_search market defaults, and staging truth."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import chat_agent
from ecom_ops.bot.dialog_state import build_task_scratchpad, update_scratchpad_from_tool
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.store import TelegramConversationStore
from ecom_ops.bot.wp_intents import WP_AFFIRMATIVE_CONTINUE_RE
from ecom_ops.bot.wp_session import merge_active_wp_review, valid_action_outcome
from ecom_ops.bot.wp_turn import (
    append_wp_context_blocks,
    dispatch_wp_tool_loop,
    prepare_wp_turn,
)
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.models import Site
from ecom_ops.wp_ops.review.knowledge import template_candidates
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review_workspace import VerifiedTheme
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.loop_state import ReviewMetaTracker
from ecom_ops.wp_ops.tools.progress import format_file_results_sv, with_review_notice


def _seed_dk_registry(tmp_path: Path) -> tuple[Path, Path]:
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    reg_file = reg_dir / "wp_sites.yaml"
    common = [
        "    woocommerce: true",
        "    canary_paths:",
        "      - /",
        "    maintenance_window: 'not agreed'",
        "    business_owner: Azom",
        "    hosting_provider: hetzner",
        "    alert_owner: oscar",
        "    alert_confirmations: 2",
        "    check_interval_seconds: 300",
        "    timeout_seconds: 10",
        "    dedupe_window_seconds: 30",
        "    capabilities:",
        "      hosting_api: unknown",
        "      wp_cli: unknown",
        "      staging: unknown",
        "      backup: unknown",
        "      restore: unknown",
        "      uptime: unknown",
        "      security_scanner: unknown",
    ]
    reg_file.write_text(
        "\n".join(
            [
                "sites:",
                "  - id: azom-dk",
                "    display_name: Azom DK",
                "    environment: production",
                "    market: dk",
                "    canonical_url: https://azom.dk",
                "    critical_urls:",
                "      - https://azom.dk/",
                "    staging_site_id: azom-dk-staging",
                "    files_root: /var/www/azom.dk",
                "    secret_ref: WP_SECRET_AZOM_DK",
                *common,
                "  - id: azom-dk-staging",
                "    display_name: Azom DK Staging",
                "    environment: staging",
                "    market: dk",
                "    canonical_url: https://staging.azom.dk",
                "    critical_urls:",
                "      - https://staging.azom.dk/",
                "    production_site_id: azom-dk",
                "    files_root: /var/www/staging.azom.dk",
                "    secret_ref: WP_SECRET_AZOM_DK_STAGING",
                *common,
            ]
        ),
        encoding="utf-8",
    )
    return reg_file, data_dir


def test_callback_outcome_persisted_and_prova_igen_avoids_rebuild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")

    now_iso = datetime.now(UTC).isoformat()
    store = TelegramConversationStore(tmp_path / "tg.sqlite3")
    store.append_turn_atomic(
        100,
        new_messages=[
            {"role": "user", "content": "Bygg en ny tacksida på azom-dk"},
            {"role": "assistant", "content": "Sandlåda wr-c1eb47f4f1c1 skapad."},
        ],
        session_updates={
            "wp_ops_context": {
                "actor_id": "oscar",
                "channel": "telegram",
                "conversation_id": "telegram:100",
                "site_id": "azom-dk",
                "updated_at": now_iso,
            },
            "active_wp_review": {
                "actor_id": "oscar",
                "channel": "telegram",
                "conversation_id": "telegram:100",
                "site_id": "azom-dk",
                "latest_plan_id": "wr-c1eb47f4f1c1",
                "plan_ids": ["wr-c1eb47f4f1c1"],
                "theme_slug": "azom-no-woocommerce-26-1-5",
                "page_draft": {"slug": "azom-thankyou-sandbox", "page_type": "thankyou"},
                "updated_at": now_iso,
            },
            "task_scratchpad": build_task_scratchpad(
                plan_id="wr-c1eb47f4f1c1",
                site_id="azom-dk",
                goal="Bygg en ny tacksida på azom-dk",
                theme_slug="azom-no-woocommerce-26-1-5",
            ),
        },
    )

    bot = BotHandler(store=store)
    monkeypatch.setattr(
        bot,
        "_handle_wpreview_callback",
        lambda *_a, **_kw: BotReply(
            text=(
                "Staging-deploy misslyckades (StagingDeployDisabled). Ingen ändring deployades. "
                "Bearer sk-secret-token-should-be-redacted-12345"
            )
        ),
    )

    reply = bot.handle_callback(100, "wpreview:stg_push:wr-c1eb47f4f1c1")
    assert "StagingDeployDisabled" in reply.text

    saved = store.get(100)
    assert saved is not None
    msgs = saved["messages"]
    assert msgs[-1]["role"] == "assistant"
    assert "wpreview:stg_push" in msgs[-1]["content"]
    assert "wr-c1eb47f4f1c1" in msgs[-1]["content"]
    assert "StagingDeployDisabled" in msgs[-1]["content"]
    assert "sk-secret-token-should-be-redacted-12345" not in msgs[-1]["content"]

    sess = saved["session"]
    outcome = valid_action_outcome(sess.get("last_action_outcome"), site_id="azom-dk")
    assert outcome is not None
    assert outcome["action"] == "wpreview:stg_push"
    assert outcome["plan_id"] == "wr-c1eb47f4f1c1"
    assert outcome["ok"] is False
    assert outcome["error_class"] == "StagingDeployDisabled"
    assert "sk-secret-token" not in outcome["message"]

    pad = sess["task_scratchpad"]
    assert pad["goal"] == "Bygg en ny tacksida på azom-dk"
    assert pad["attempts_log"][-1]["step"] == "wpreview:stg_push"
    assert pad["attempts_log"][-1]["outcome"] == "failed"

    # Follow-up "Prova igen" must see the failed staging callback, preserve original goal,
    # and NOT force require_page_preview rebuild.
    assert WP_AFFIRMATIVE_CONTINUE_RE.fullmatch("Prova igen")
    wp_state = prepare_wp_turn(
        user_message="Prova igen",
        session=sess,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        image_paths=None,
        clarification_context="",
        extract_order_id=chat_agent._extract_order_id,
        cases_intent_re=chat_agent.CASES_INTENT_RE,
        marketing_intent_re=chat_agent.MARKETING_INTENT_RE,
    )
    assert wp_state.last_action_outcome is not None
    assert wp_state.last_action_outcome["error_class"] == "StagingDeployDisabled"
    assert wp_state.task_scratchpad is not None
    assert wp_state.task_scratchpad["goal"] == "Bygg en ny tacksida på azom-dk"

    ctx_block = append_wp_context_blocks("", wp_state)
    assert "wpreview:stg_push" in ctx_block
    assert "StagingDeployDisabled" in ctx_block
    assert "Bygg INTE om arbetsytan" in ctx_block

    seen_loop_kwargs: dict[str, Any] = {}

    def _fake_file_loop(content: str, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        seen_loop_kwargs.update(kwargs)
        from ecom_ops.wp_ops.tools.types import ToolLoopResult

        return ToolLoopResult(True, "Staging är avstängd (StagingDeployDisabled).", (), "azom-dk", (), 0, 0.0, 0.0, False)

    out = dispatch_wp_tool_loop(
        content="<tool_call>{\"name\":\"wp_staging_status\",\"arguments\":{\"site_id\":\"azom-dk\"}}</tool_call>",
        messages=msgs + [{"role": "user", "content": "Prova igen"}],
        state=wp_state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        site="azom-dk",
        session_max_tokens=1024,
        session_think_effort=None,
        complete_stream=lambda *_a, **_kw: ("ok", 0.0),
        run_file_loop_fn=_fake_file_loop,
        run_wp_loop_fn=_fake_file_loop,
        before_tool=list,
        telemetry=chat_agent.default_telemetry,
        provenance="mock",
        require_action=True,
    )
    assert out.handled is True
    assert seen_loop_kwargs.get("require_page_preview") in (None, False)


def test_wp_template_hierarchy_accepts_order_received_and_woo_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    reg_file, data_dir = _seed_dk_registry(tmp_path)
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    theme_dir = data_dir / "wp_files_mock" / "azom-dk" / "wp-content" / "themes" / "azom-no-woocommerce-26-1-5"
    theme_dir.mkdir(parents=True, exist_ok=True)
    (theme_dir / "style.css").write_text("/* Theme Name: Azom */\n", encoding="utf-8")
    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    tools = WpAgentTools(svc)

    for alias, expected_ctx in (
        ("order-received", "woo_order_confirmation"),
        ("order_received", "woo_order_confirmation"),
        ("thankyou", "woo_order_confirmation"),
        ("checkout", "woo_checkout"),
        ("cart", "woo_cart"),
        ("shop", "woo_shop"),
        ("product", "woo_product"),
    ):
        direct = template_candidates(alias)
        assert direct["context"] == expected_ctx
        out = tools.execute(
            "wp_template_hierarchy",
            {"site_id": "azom-dk", "context": alias},
            actor="oscar",
            sticky_site_id="azom-dk",
        )
        assert out.data["ok"] is True, (alias, out.data)
        assert out.data["context"] == expected_ctx

    bad = tools.execute(
        "wp_template_hierarchy",
        {"site_id": "azom-dk", "context": "not-a-real-context"},
        actor="oscar",
        sticky_site_id="azom-dk",
    )
    assert bad.data["ok"] is False
    assert bad.data["error_class"] == "InvalidToolArguments"
    assert "allowed_contexts" in bad.data
    assert "woo_checkout" in bad.data["allowed_contexts"]


def test_wp_inspect_element_standalone_page_draft_and_focus_normalization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")
    monkeypatch.setenv("AZOM_WP_REST_READS", "1")
    reg_file, data_dir = _seed_dk_registry(tmp_path)
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))

    plans = ReviewPlans(data_dir=data_dir, registry_path=reg_file)
    opened = plans.open(
        "azom-dk",
        "theme",
        "",
        actor="oscar",
        summary="Thankyou prototype",
        verified_theme=VerifiedTheme(
            stylesheet="azom-no-woocommerce-26-1-5",
            template="azom-no-woocommerce-26-1-5",
        ),
    )
    assert opened.ok is True
    plan_id = opened.data["plan_id"]
    draft_json = json.dumps(
        {
            "slug": "azom-thankyou-sandbox",
            "title": "Tak for din ordre",
            "page_type": "thankyou",
            "shell_path": "/",
            "body_html": "<section class='az-ty'><h1>Tak for din ordre</h1></section>",
            "page_css": ".az-ty { padding: 24px; }",
        }
    )
    created = plans.create_file("azom-dk", plan_id, "page_draft.json", draft_json, actor="oscar")
    assert created.ok is True

    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/", **_kw: {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": "<html><head></head><body><main>Shell</main></body></html>",
            "bytes": 60,
        },
    )
    seen_calls: list[dict[str, Any]] = []

    def _fake_inspect(site: Site, **kwargs: Any) -> dict[str, Any]:
        seen_calls.append(dict(kwargs))
        return {
            "found": True,
            "matched_by": "selector",
            "tag": "div",
            "classes": ["azom-page-draft-root"],
            "computed_styles": {"display": "block"},
            "health_checks": {"ok": True},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.inspect_element", _fake_inspect)

    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    tools = WpAgentTools(svc)

    # 1. Calling wp_inspect_element with only plan_id (no selector, and even with /checkout/order-received/ path)
    res1 = tools.execute(
        "wp_inspect_element",
        {"site_id": "azom-dk", "plan_id": plan_id, "path": "/checkout/order-received/"},
        actor="oscar",
    )
    assert res1.data["ok"] is True, res1.data
    assert res1.data["preview_kind"] == "standalone_page"
    assert seen_calls[-1]["selector"] == ".azom-page-draft-root"

    # 2. Long comma-separated selector (>120 chars) + newlines splits cleanly instead of InvalidFocusTarget
    long_sel = (
        ".azom-page-draft-root .az-hero-card,\n"
        ".azom-page-draft-root .az-order-summary-card,\n"
        ".azom-page-draft-root .az-next-steps-card"
    )
    assert len(long_sel) > 120
    res2 = tools.execute(
        "wp_inspect_element",
        {"site_id": "azom-dk", "plan_id": plan_id, "selector": long_sel},
        actor="oscar",
    )
    assert res2.data["ok"] is True, res2.data
    assert len(res2.data["selectors"]) == 3

    # 3. Genuine unsafe selector gives actionable InvalidFocusTarget hint
    bad = tools.execute(
        "wp_inspect_element",
        {"site_id": "azom-dk", "plan_id": plan_id, "selector": "javascript:alert(1)"},
        actor="oscar",
    )
    assert bad.data["ok"] is False
    assert bad.data["error_class"] == "InvalidFocusTarget"
    assert bad.data.get("recovery_tool") == "wp_inspect_element"
    assert "hint" in bad.data


def test_no_child_theme_never_records_hallucinated_child_slug(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    reg_file, data_dir = _seed_dk_registry(tmp_path)
    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    tools = WpAgentTools(svc)

    monkeypatch.setattr(
        "ecom_ops.wp_ops.tools.workspace.verified_theme_pair",
        lambda *_a, **_kw: VerifiedTheme(
            stylesheet="azom-no-woocommerce-26-1-5",
            template="azom-no-woocommerce-26-1-5",
        ),
    )
    out = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "azom-dk", "kind": "theme", "slug": "", "summary": "Test no child"},
        actor="oscar",
    )
    assert out.data["ok"] is True
    assert out.data["theme_relationship"] == "no_child"
    assert out.data["active_theme"] == "azom-no-woocommerce-26-1-5"
    assert out.data["parent_theme_slug"] == "azom-no-woocommerce-26-1-5"

    plan_id = out.data["plan_id"]
    tracker = ReviewMetaTracker()
    tracker.record(
        "wp_open_review_workspace",
        {"site_id": "azom-dk", "kind": "theme", "slug": ""},
        out.data,
        site_id="azom-dk",
        review_plans_fn=lambda: tools._review_plans(),
    )
    assert tracker.theme_slug == "azom-no-woocommerce-26-1-5"

    pad = update_scratchpad_from_tool(
        None,
        "wp_open_review_workspace",
        {"site_id": "azom-dk", "kind": "theme", "slug": ""},
        out.data,
        site_id="azom-dk",
    )
    assert pad["verified_facts"]["theme_slug"] == "azom-no-woocommerce-26-1-5"

    # Even when handlers.py passes plan_row["slug"] (*-child) into merge_active_wp_review,
    # no_child resolves to the real active theme, never "-child".
    plan_row = tools._review_plans().get(plan_id, site_id="azom-dk")
    assert plan_row is not None
    assert plan_row["slug"] == "azom-no-woocommerce-26-1-5-child"
    assert plan_row["active_theme"] == "azom-no-woocommerce-26-1-5"

    merged = merge_active_wp_review(
        None,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        site_id="azom-dk",
        meta={"latest_plan_id": plan_id, "theme_slug": plan_row["slug"]},
        review_plan_id=plan_id,
    )
    assert merged is not None
    assert merged["theme_slug"] == "azom-no-woocommerce-26-1-5"


def test_web_search_uses_bound_wp_site_market_instead_of_se_sv_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_RESEARCH_DEFAULT_COUNTRY", "SE")
    monkeypatch.setenv("AZOM_RESEARCH_DEFAULT_LANG", "sv")
    reg_file, data_dir = _seed_dk_registry(tmp_path)
    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    tools = WpAgentTools(svc)

    captured_calls: list[dict[str, Any]] = []

    def _fake_execute_research_tool(name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        captured_calls.append({"name": name, "args": dict(args)})
        return {
            "ok": True,
            "tool": name,
            "profile_id": "general_web",
            "evidence_status": "mock",
            "provenance": "mock",
            "hits_count": 1,
            "content": "ok",
        }

    monkeypatch.setattr("ecom_ops.research.tools.execute_research_tool", _fake_execute_research_tool)

    tools.execute(
        "web_search",
        {"query": "WooCommerce thankyou tracking"},
        actor="oscar",
        sticky_site_id="azom-dk",
    )
    assert captured_calls[-1]["args"]["locale"] == "da-DK"

    # Verify _resolve_locale_country turns da-DK into lang="da", country="DK" even with SE/sv defaults
    from ecom_ops.research import _resolve_locale_country
    from ecom_ops.research.profiles import get_profile

    lang, ctry = _resolve_locale_country(captured_calls[-1]["args"]["locale"], None, get_profile("quick_pulse"))
    assert lang == "da"
    assert ctry == "DK"

    # Explicit locale passed by caller still wins
    tools.execute(
        "web_search",
        {"query": "Posten sporing", "locale": "nb-NO"},
        actor="oscar",
        sticky_site_id="azom-dk",
    )
    assert captured_calls[-1]["args"]["locale"] == "nb-NO"


def test_staging_readiness_truth_and_thankyou_page_draft_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "0")
    monkeypatch.delenv("WP_BRIDGE_SECRET_AZOM_DK_STAGING", raising=False)
    reg_file, data_dir = _seed_dk_registry(tmp_path)
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))

    plans = ReviewPlans(data_dir=data_dir, registry_path=reg_file)
    opened = plans.open(
        "azom-dk",
        "theme",
        "",
        actor="oscar",
        summary="Thankyou",
        verified_theme=VerifiedTheme(
            stylesheet="azom-no-woocommerce-26-1-5",
            template="azom-no-woocommerce-26-1-5",
        ),
    )
    plan_id = opened.data["plan_id"]
    svc = WpOpsService(registry_path=reg_file, data_dir=data_dir)
    tools = WpAgentTools(svc)

    # 1. wp_workspace_page_draft with page_type="thankyou" warns about wc-order-confirmation & staging unavailability
    draft_res = tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "azom-dk",
            "plan_id": plan_id,
            "slug": "azom-thankyou-sandbox",
            "title": "Tak for din ordre",
            "page_type": "thankyou",
            "shell_path": "/",
            "body_html": "<section><h1>Tak for din ordre</h1></section>",
        },
        actor="oscar",
    )
    assert draft_res.data["ok"] is True
    assert draft_res.data["staging_ready"] is False
    assert draft_res.data["staging_mirror_state"] == "unprovisioned"
    assert "checkout_template_warning" in draft_res.data
    assert "wc-order-confirmation.php" in draft_res.data["checkout_template_warning"]
    assert "låsa upp knappen 'Skicka till staging'" not in draft_res.data["note"]

    # 2. handle_workspace_run_checks reports staging_ready=False when unprovisioned/disabled
    monkeypatch.setattr(
        plans,
        "run_checks",
        lambda *_a, **_kw: type(
            "R",
            (),
            {
                "ok": True,
                "message": "Kontroller godkända.",
                "data": {
                    "plan_id": plan_id,
                    "site_id": "azom-dk",
                    "status": "tests_passed",
                    "checks": [{"job": "page_draft_validate", "status": "passed", "summary": "OK"}],
                    "check_run": {"run_id": "chk-1", "published": True, "work_sha256": "a" * 64},
                },
            },
        )(),
    )
    chk_res = tools.execute(
        "wp_workspace_run_checks",
        {"site_id": "azom-dk", "plan_id": plan_id},
        actor="oscar",
    )
    assert chk_res.data["ok"] is True
    assert chk_res.data["staging_ready"] is False
    assert chk_res.data["staging_deploy_enabled"] is False
    assert chk_res.data["staging_mirror_state"] == "unprovisioned"

    # 3. with_review_notice & format_file_results_sv NEVER claim "Skicka till staging är nu tillgänglig"
    sanitized = with_review_notice(
        "Allt är klart! Knappen 'Skicka till staging' är nu tillgänglig.",
        [chk_res.data],
    )
    assert "skicka till staging' är nu tillgänglig" not in sanitized.lower()
    assert "ännu inte tillgänglig" in sanitized.lower()

    summary = format_file_results_sv([chk_res.data], "Klart")
    assert "redo för nästa steg mot staging" not in summary.lower()
    assert "ej aktiverad/provisionerad" in summary.lower()
