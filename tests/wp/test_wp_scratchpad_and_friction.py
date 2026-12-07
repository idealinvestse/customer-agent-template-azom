"""Tests for 10x WP TaskScratchpad memory, unlocked workspace reuse, guides, and Stage 0 routing."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from ecom_ops.bot.dialog_state import (
    TASK_SCRATCHPAD_MAX_BYTES,
    DialogMode,
    build_task_scratchpad,
    classify_turn_route,
    format_scratchpad_untrusted_block,
    update_scratchpad_from_tool,
    validate_task_scratchpad,
)
from ecom_ops.bot.wp_session import (
    build_pending_wp_task,
    get_session_task_scratchpad,
    merge_active_wp_review,
    set_session_task_scratchpad,
    valid_pending_wp_task,
)
from ecom_ops.bot.wp_turn import (
    build_system_prompt,
    dispatch_wp_tool_loop,
    format_active_wp_review_block,
    prepare_wp_turn,
)
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.tools.guides import WP_TOOL_GUIDE

_CASES_RE = re.compile(r"(?i)\b(?:ärende|cases|kundärende)\b")
_MARKETING_RE = re.compile(
    r"(?i)\b(?:google\s+ads|google\s+analytics|ga4|meta\s+pixel|roas|annonser|kampanj(?:rapport)?)\b"
)


def _extract_order_id(text: str) -> str | None:
    match = re.search(r"#(\d{4,10})\b", text or "")
    return match.group(1) if match else None


def _fresh_review(
    *,
    plan_id: str = "wr-6c710ce5275c",
    site_id: str = "azom-dk",
    status: str = "validated",
    preview_path: str = "/azom-thankyou-sandbox/",
    theme_slug: str = "azom-no-woocommerce-26-1-5",
) -> dict[str, Any]:
    return {
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:438805461",
        "site_id": site_id,
        "plan_ids": [plan_id],
        "latest_plan_id": plan_id,
        "variant_group": "azom-dk-thankyou",
        "preview_path": preview_path,
        "focus_selector": ".az-ty",
        "theme_slug": theme_slug,
        "status": status,
        "changed_files": ["page_draft.json"],
        "page_draft": {
            "slug": "azom-thankyou-sandbox",
            "page_type": "thankyou",
            "preview_kind": "standalone_page",
        },
        "updated_at": datetime.now(UTC).isoformat(),
    }


def test_scratchpad_populates_theme_slug_and_template_from_all_tools() -> None:
    pad = build_task_scratchpad(site_id="azom-dk", goal="Bygg dansk tacksida")

    # 1. wp_template_hierarchy supplies theme_slug + first_match template
    pad = update_scratchpad_from_tool(
        pad,
        "wp_template_hierarchy",
        {"context": "checkout"},
        {
            "ok": True,
            "site_id": "azom-dk",
            "theme_slug": "azom-no-woocommerce-26-1-5",
            "first_match": "page-checkout.php",
            "existing_candidates": ["page-checkout.php", "page.php"],
        },
        site_id="azom-dk",
    )
    assert pad["verified_facts"]["theme_slug"] == "azom-no-woocommerce-26-1-5"
    assert pad["verified_facts"]["template"] == "page-checkout.php"
    assert pad["goal"] == "Bygg dansk tacksida"

    # 2. Fallback to existing_candidates[0] when first_match is absent
    pad2 = update_scratchpad_from_tool(
        None,
        "wp_template_hierarchy",
        {"context": "page"},
        {
            "ok": True,
            "site_id": "azom-dk",
            "existing_candidates": ["woocommerce/checkout/thankyou.php", "page.php"],
        },
        site_id="azom-dk",
    )
    assert pad2["verified_facts"]["template"] == "woocommerce/checkout/thankyou.php"

    # 3. theme_slug from wp_open_review_workspace, wp_workspace_status, and wp_read_theme_plugin_file
    pad_open = update_scratchpad_from_tool(
        None,
        "wp_open_review_workspace",
        {"kind": "theme", "slug": "azom-no-woocommerce-26-1-5"},
        {
            "ok": True,
            "site_id": "azom-dk",
            "plan_id": "wr-73689e7aa154",
            "component_kind": "theme",
            "component_slug": "azom-no-woocommerce-26-1-5",
        },
        site_id="azom-dk",
    )
    assert pad_open["verified_facts"]["theme_slug"] == "azom-no-woocommerce-26-1-5"

    pad_status = update_scratchpad_from_tool(
        None,
        "wp_workspace_status",
        {"plan_id": "wr-73689e7aa154"},
        {
            "ok": True,
            "site_id": "azom-dk",
            "plan_id": "wr-73689e7aa154",
            "plan": {"component_kind": "theme", "component_slug": "azom-child"},
        },
        site_id="azom-dk",
    )
    assert pad_status["verified_facts"]["theme_slug"] == "azom-child"

    pad_read = update_scratchpad_from_tool(
        None,
        "wp_read_theme_plugin_file",
        {"kind": "theme", "slug": "azom-theme-read", "path": "page-checkout.php"},
        {"ok": True, "site_id": "azom-dk", "path": "page-checkout.php", "truncated": False},
        site_id="azom-dk",
    )
    assert pad_read["verified_facts"]["theme_slug"] == "azom-theme-read"


def test_scratchpad_pins_page_draft_path_and_blocks_head_clobber() -> None:
    pad = build_task_scratchpad(site_id="azom-dk", plan_id="wr-6c710ce5275c")
    pad = update_scratchpad_from_tool(
        pad,
        "wp_workspace_page_draft",
        {
            "plan_id": "wr-6c710ce5275c",
            "slug": "azom-thankyou-sandbox",
            "title": "Tak for din ordre",
            "focus_selector": ".az-ty",
        },
        {
            "ok": True,
            "site_id": "azom-dk",
            "plan_id": "wr-6c710ce5275c",
            "page_draft": {"slug": "azom-thankyou-sandbox", "page_type": "thankyou"},
        },
        site_id="azom-dk",
    )
    assert pad["preview_path"] == "/azom-thankyou-sandbox/"
    assert pad["focus_selector"] == ".az-ty"
    assert "page_draft.json" in pad["workspace_state"]["modified_files"]

    # Diagnostic tracking check against homepage <head> MUST NOT clobber preview_path or focus_selector
    pad = update_scratchpad_from_tool(
        pad,
        "wp_fetch_page_html",
        {"path": "/", "selector": "head"},
        {"ok": True, "site_id": "azom-dk", "path": "/", "selector": "head"},
        site_id="azom-dk",
    )
    assert pad["preview_path"] == "/azom-thankyou-sandbox/"
    assert pad["focus_selector"] == ".az-ty"
    assert "head" not in pad["verified_facts"]["active_selectors"]


def test_scratchpad_preserves_checks_incomplete_and_marks_outcome_blocked() -> None:
    pad = build_task_scratchpad(site_id="azom-dk", plan_id="wr-6c710ce5275c")
    pad = update_scratchpad_from_tool(
        pad,
        "wp_workspace_run_checks",
        {"plan_id": "wr-6c710ce5275c"},
        {
            "ok": True,
            "site_id": "azom-dk",
            "plan_id": "wr-6c710ce5275c",
            "status": "checks_incomplete",
            "unavailable_jobs": ["wpcs_php", "browser_smoke"],
        },
        site_id="azom-dk",
    )
    assert pad["workspace_state"]["check_status"] == "checks_incomplete"
    assert pad["attempts_log"][-1]["outcome"] == "blocked"
    assert "wpcs_php" in pad["attempts_log"][-1]["summary"]

    # Subsequent static checks MUST NOT overwrite authoritative checks_incomplete
    pad = update_scratchpad_from_tool(
        pad,
        "wp_workspace_static_checks",
        {"plan_id": "wr-6c710ce5275c"},
        {"ok": True, "site_id": "azom-dk", "plan_id": "wr-6c710ce5275c", "passed": True},
        site_id="azom-dk",
    )
    assert pad["workspace_state"]["check_status"] == "checks_incomplete"


def test_scratchpad_read_file_cursors_and_resume_cue() -> None:
    pad = build_task_scratchpad(site_id="azom-dk")
    pad = update_scratchpad_from_tool(
        pad,
        "wp_read_theme_plugin_file",
        {"kind": "theme", "slug": "azom-child", "path": "wc-order-confirmation.php", "start_line": 1, "end_line": 120},
        {
            "ok": True,
            "site_id": "azom-dk",
            "path": "wc-order-confirmation.php",
            "start_line": 1,
            "end_line": 120,
            "next_offset": 4096,
            "truncated": True,
        },
        site_id="azom-dk",
    )
    reads = pad["verified_facts"]["read_files"]
    assert reads == ["wc-order-confirmation.php [lines 1-120, next_offset=4096, truncated]"]

    # Re-reading the same file updates the cursor in place rather than duplicating the entry
    pad = update_scratchpad_from_tool(
        pad,
        "wp_read_theme_plugin_file",
        {"kind": "theme", "slug": "azom-child", "path": "wc-order-confirmation.php", "start_line": 121, "end_line": 220},
        {
            "ok": True,
            "site_id": "azom-dk",
            "path": "wc-order-confirmation.php",
            "start_line": 121,
            "end_line": 220,
            "truncated": False,
        },
        site_id="azom-dk",
    )
    assert pad["verified_facts"]["read_files"] == ["wc-order-confirmation.php [lines 121-220, full]"]

    # Validating round-trips cursor cleanly and rendered block includes resume cue
    revalidated = validate_task_scratchpad(pad, site_id="azom-dk")
    assert revalidated is not None
    assert revalidated["verified_facts"]["read_files"] == ["wc-order-confirmation.php [lines 121-220, full]"]
    assert len(str(revalidated).encode("utf-8")) <= TASK_SCRATCHPAD_MAX_BYTES

    block = format_scratchpad_untrusted_block(revalidated)
    assert "Redan lästa filer (read_files): återläs inte från rad 1" in block
    assert "<<<UNTRUSTED_TASK_SCRATCHPAD nonce=" in block


def test_format_active_wp_review_block_unlocked_in_place_vs_locked_plan_id() -> None:
    unlocked = _fresh_review(status="validated")
    unlocked_txt = format_active_wp_review_block(unlocked)
    assert "PÅ PLATS" in unlocked_txt
    assert "använd INTE wp_workspace_fork" in unlocked_txt
    assert "A/B-variant" in unlocked_txt
    assert "base_plan_id=" not in unlocked_txt

    locked = _fresh_review(status="staging_deployed")
    locked_txt = format_active_wp_review_block(locked)
    assert "får INTE redigeras på plats" in locked_txt
    assert "wp_workspace_fork(site_id=..., plan_id=latest_plan_id)" in locked_txt
    assert "base_plan_id=" not in locked_txt


def test_stage0_tracking_implementation_and_quoted_kunden_stay_in_wp_workspace() -> None:
    review = _fresh_review(status="validated")
    pad = build_task_scratchpad(plan_id="wr-6c710ce5275c", site_id="azom-dk", goal="Bygg dansk tacksida")

    # 1. WP tracking implementation on an active review must NOT trigger explicit_marketing
    dec_track = classify_turn_route(
        "Lägg till Google Analytics GA4 och Meta Pixel konverteringsspårning på tacksidan",
        prior_active_review=review,
        has_wp_site_context=True,
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
        task_scratchpad=pad,
    )
    assert dec_track.domain == DialogMode.WP_WORKSPACE.value
    assert dec_track.reason != "explicit_marketing"

    # 2. Pure marketing reporting STILL triggers explicit_marketing
    dec_report = classify_turn_route(
        "Visa Google Ads ROAS och GA4 intäkter senaste 7 dagarna",
        prior_active_review=review,
        has_wp_site_context=True,
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
        task_scratchpad=pad,
    )
    assert dec_report.action == "switch_domain"
    assert dec_report.reason == "explicit_marketing"

    # 3. Quoted UI copy mentioning "kunden" on active WP review must NOT switch to order_support
    dec_copy = classify_turn_route(
        'Uppdatera knappen och texten "Kunden får leveransbekräftelse via e-post" i sektionen',
        prior_active_review=review,
        has_wp_site_context=True,
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
        task_scratchpad=pad,
    )
    assert dec_copy.domain == DialogMode.WP_WORKSPACE.value
    assert dec_copy.reason != "explicit_order_or_support"

    # 4. Explicit order status inquiry STILL switches to order_support
    dec_order = classify_turn_route(
        "Kolla orderstatus för #123456",
        prior_active_review=review,
        has_wp_site_context=True,
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
        task_scratchpad=pad,
    )
    assert dec_order.domain == DialogMode.ORDER_SUPPORT.value
    assert dec_order.reason == "explicit_order_or_support"


def test_prepare_wp_turn_seeds_goal_preserves_across_continuation_and_canonical_storage() -> None:
    review = _fresh_review(status="validated")
    wp_ctx = {
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:438805461",
        "site_id": "azom-dk",
        "operation_ids": [],
        "updated_at": datetime.now(UTC).isoformat(),
    }
    session: dict[str, Any] = {
        "wp_ops_context": dict(wp_ctx),
        "active_wp_review": dict(review),
    }

    # Turn 1: seeds goal + theme_slug from active review
    state1 = prepare_wp_turn(
        user_message="Kombinera båda tacksidorna och lägg till GA4 + Meta Pixel på tacksidan",
        session=session,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:438805461",
        image_paths=None,
        clarification_context="",
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
    )
    assert state1.task_scratchpad is not None
    assert "Kombinera båda tacksidorna" in state1.task_scratchpad["goal"]
    assert state1.task_scratchpad["verified_facts"]["theme_slug"] == "azom-no-woocommerce-26-1-5"
    assert state1.active_review_followup is True

    # Canonical storage writes ONLY to session["task_scratchpad"] and cleans nested copies
    session["wp_ops_context"]["task_scratchpad"] = state1.task_scratchpad
    session["active_wp_review"]["task_scratchpad"] = state1.task_scratchpad
    set_session_task_scratchpad(session, state1.task_scratchpad, site_id="azom-dk")
    assert "task_scratchpad" in session
    assert "task_scratchpad" not in session["wp_ops_context"]
    assert "task_scratchpad" not in session["active_wp_review"]

    # Turn 2: continuation "Fortsätt" preserves existing goal
    state2 = prepare_wp_turn(
        user_message="Fortsätt",
        session=session,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:438805461",
        image_paths=None,
        clarification_context="",
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
    )
    assert state2.task_scratchpad is not None
    assert "Kombinera båda tacksidorna" in state2.task_scratchpad["goal"]

    # Legacy fallback reader still reads nested task_scratchpad from older sessions
    legacy_session = {"wp_ops_context": {"site_id": "azom-dk", "task_scratchpad": state1.task_scratchpad}}
    assert get_session_task_scratchpad(legacy_session, site_id="azom-dk") is not None

    # merge_active_wp_review does NOT copy task_scratchpad into active_wp_review
    merged_rev = merge_active_wp_review(
        review,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:438805461",
        site_id="azom-dk",
        meta={"latest_plan_id": "wr-6c710ce5275c", "task_scratchpad": state1.task_scratchpad},
    )
    assert merged_rev is not None
    assert "task_scratchpad" not in merged_rev


def test_dispatch_persists_non_retryable_blocker_and_stops_triple_copy(tmp_path) -> None:
    review = _fresh_review(status="validated")
    wp_ctx = {
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:438805461",
        "site_id": "azom-dk",
        "operation_ids": [],
        "updated_at": datetime.now(UTC).isoformat(),
    }
    session: dict[str, Any] = {"wp_ops_context": wp_ctx, "active_wp_review": review}
    state = prepare_wp_turn(
        user_message="Kör kontroller på tacksidan",
        session=session,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:438805461",
        image_paths=None,
        clarification_context="",
        extract_order_id=_extract_order_id,
        cases_intent_re=_CASES_RE,
        marketing_intent_re=_MARKETING_RE,
    )

    def _fake_file_loop(_content: str, _messages: list[dict[str, Any]], **_kwargs: Any) -> Any:
        return SimpleNamespace(
            handled=True,
            calls=2,
            content="Kontrollerna blockerades av värdmiljön (phpcs unavailable).",
            followup_cost_usd=0.0,
            site_id="azom-dk",
            operation_ids=(),
            stage_plan_id=None,
            review_stage_plan_id=None,
            attachments=(),
            stop_reason="host_check_unavailable",
            non_retryable_blocker="checks_incomplete:host_unavailable",
            completed_tools=("wp_workspace_run_checks",),
            results=(
                {
                    "tool": "wp_workspace_run_checks",
                    "ok": True,
                    "plan_id": "wr-6c710ce5275c",
                    "status": "checks_incomplete",
                    "retryable": False,
                    "unavailable_jobs": ["wpcs_php"],
                },
            ),
            active_review_meta={"site_id": "azom-dk", "latest_plan_id": "wr-6c710ce5275c"},
            model_error=False,
        )

    outcome = dispatch_wp_tool_loop(
        content='<tool_call>{"name":"wp_workspace_run_checks","arguments":{"plan_id":"wr-6c710ce5275c"}}</tool_call>',
        messages=[{"role": "user", "content": "Kör kontroller på tacksidan"}],
        state=state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:438805461",
        site="azom-dk",
        session_max_tokens=1024,
        session_think_effort=None,
        complete_stream=lambda _m, **_kw: ("", 0.0),
        run_file_loop_fn=_fake_file_loop,
        run_wp_loop_fn=_fake_file_loop,
        before_tool=lambda: [],
        telemetry=Telemetry(path=tmp_path / "telemetry.jsonl"),
        provenance="live",
    )
    assert outcome.handled is True
    assert outcome.non_retryable_blocker == "checks_incomplete:host_unavailable"
    assert outcome.task_scratchpad is not None
    assert outcome.task_scratchpad["workspace_state"]["check_status"] == "checks_incomplete"
    # Canonical storage: NOT copied into wp_ops_context or active_wp_review
    assert outcome.wp_ops_context is not None
    assert "task_scratchpad" not in outcome.wp_ops_context
    assert outcome.active_wp_review_out is not None
    assert "task_scratchpad" not in outcome.active_wp_review_out
    # Pending task records non_retryable_blocker + host_check_unavailable stop_reason
    pending = outcome.wp_ops_context.get("pending_wp_task")
    assert isinstance(pending, dict)
    assert pending["non_retryable_blocker"] == "checks_incomplete:host_unavailable"
    assert pending["stop_reason"] == "host_check_unavailable"

    validated_pending = valid_pending_wp_task(pending, site_id="azom-dk")
    assert validated_pending is not None
    assert validated_pending["non_retryable_blocker"] == "checks_incomplete:host_unavailable"
    assert build_pending_wp_task(
        site_id="azom-dk",
        stop_reason="host_check_unavailable",
        non_retryable_blocker="host_check_unavailable",
    )["non_retryable_blocker"] == "host_check_unavailable"


def test_guides_and_prompt_budgets_include_new_rules(monkeypatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    assert len(WP_TOOL_GUIDE) <= 6800
    assert "wp_workspace_page_draft(plan_id, slug, title, body_html" in WP_TOOL_GUIDE
    assert "wp_build_sample_data(scenario?: thankyou|landing|campaign|comparison|upsell|custom" in WP_TOOL_GUIDE
    assert "wp_code_index(kind+slug | plan_id" in WP_TOOL_GUIDE
    assert "uppdatera olåst wr-* PÅ PLATS" in WP_TOOL_GUIDE
    assert "kör ej om wp_workspace_run_checks" in WP_TOOL_GUIDE

    prompt, _ver = build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(prompt) < 12986
