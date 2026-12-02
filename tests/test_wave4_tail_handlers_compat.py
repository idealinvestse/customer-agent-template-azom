"""Compatibility and monkeypatch-contract tests for Wave 4 BotHandler mixin split."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.bot import (
    handlers,
    handlers_callbacks,
    handlers_cases_mail,
    handlers_clarify_media,
)
from ecom_ops.bot.change_clarifier import (
    ChangeAssessment,
    ClarificationOption,
    ClarificationProposal,
)
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.store import ConversationStore


def _make_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BotHandler:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")
    store = ConversationStore(tmp_path / "conv.json")
    return BotHandler(store=store, channel="telegram")


def test_handlers_line_budget_and_mixin_inheritance() -> None:
    handlers_path = Path("skills/ecom_ops/bot/handlers.py")
    loc = len(handlers_path.read_text(encoding="utf-8").splitlines())
    assert loc < 1700, f"Expected handlers.py < 1700 LOC, got {loc}"

    assert issubclass(BotHandler, handlers_callbacks.CallbacksMixin)
    assert issubclass(BotHandler, handlers_cases_mail.CasesMailMixin)
    assert issubclass(BotHandler, handlers_clarify_media.ClarifyMediaMixin)


def test_bothandler_preserves_all_methods_and_reexports() -> None:
    expected_methods = (
        "__init__",
        "_peer_allowed",
        "_resolve_actor",
        "_deny_allowlist",
        "_deny_actor",
        "_mutations_blocked_reply",
        "_session_market",
        "_actor_obj",
        "_merge_state",
        "_update_session_atomic",
        "_clear_mismatched_wp_context",
        "handle_ephemeral_oauth_callback",
        "handle",
        "_continue_flow",
        "_run_llm_chat",
        "_pending_allowed",
        "_deny_pending_reply",
        "_persist_review_hashes",
        "_bind_actions_in_reply",
        "_consume_bound_legacy_callback",
        "_pin_review_hashes",
        "_clear_review_tracking",
        "handle_callback",
        "_clear_pending",
        "_start_escalate_confirm",
        "_execute_escalate",
        "_confirm_escalate",
        "_actions_for_pending",
        "_start_pending",
        "_confirm_pending_text",
        "_exec_pending",
        "_handle_wpreview_callback",
        "_handle_research_callback",
        "_lookup_order_with_progress",
        "_dispatch_oc_with_progress",
        "_touch_session_research",
        "_touch_session_order",
        "_touch_session_case",
        "_wp_plans_command",
        "_wp_plan_command",
        "_wp_context_command",
        "_infer_research_category",
        "_research_wp_context_for_actor",
        "_research_status_actions",
        "_session_research_taint",
        "_enqueue_research_spec",
        "_format_research_status_reply",
        "_format_research_brief_reply",
        "_resolve_peer_research_id",
        "_handle_jobs_command",
        "_handle_steer_command",
        "_handle_cancel_command",
        "_handle_search_command",
        "_handle_research_command",
        "_stage_pending_inbound_images",
        "_resolve_turn_images",
        "_handle_clarify_callback",
        "_continue_clarify_flow",
        "_clarify_lookup_breakout",
        "_set_clarify_flow",
        "_clear_clarify_flow",
        "_store_session_clarification",
        "_consume_clarification",
        "_is_research_clarify_id",
        "_cancel_clarification",
        "_start_clarification",
        "_execute_clarified_step",
        "_start_research_clarify_dialog",
        "_execute_research_clarified_step",
    )
    for name in expected_methods:
        assert callable(getattr(BotHandler, name, None)), f"Missing method: {name}"

    for name in (
        "_FILE_PLAN_ID",
        "_REVIEW_PLAN_ID",
        "_BOUND_LEGACY_CALLBACK_RE",
        "_PROPOSAL_YES_RE",
        "_PROPOSAL_NO_RE",
        "_PENDING_PROGRESS_LABELS",
    ):
        assert getattr(handlers, name) is getattr(handlers_callbacks, name), name

    for name in (
        "ORDER_FAST_RE",
        "_RESEARCH_ID_PREFIX_RE",
        "_RESEARCH_TERMINAL_STATUSES",
        "_slash_command_meta",
        "_reply_text",
    ):
        assert getattr(handlers, name) is getattr(handlers_cases_mail, name), name

    for name in (
        "_MAX_CLARIFY_SESSION_CACHE",
        "_CLARIFY_ID_RE",
        "_CLARIFY_PICK_RE",
        "_CLARIFY_GO_RE",
        "_CLARIFY_OTHER_RE",
        "_CLARIFY_CANCEL_RE",
        "_CLARIFY_CANCEL_WORDS",
        "_CLARIFY_CONFIRM_WORDS",
        "_OFFLINE_READ_OPTION_PROMPTS",
        "_PHOTO_WAIT_REPLY",
        "_MAX_TURN_IMAGES",
        "_is_unrelated_lookup",
        "_normalize_inbound_image_paths",
        "_append_clarify_note",
        "_format_clarify_history_tag",
    ):
        assert getattr(handlers, name) is getattr(handlers_clarify_media, name), name


def test_callbacks_mixin_honors_handlers_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _make_handler(tmp_path, monkeypatch)

    seen_order: list[dict[str, Any]] = []
    monkeypatch.setattr(
        handlers,
        "execute_order_status",
        lambda **kwargs: (seen_order.append(kwargs) or (True, "patched order status")),
    )
    res_order = handler.handle_callback("100", "order:set:1001:completed")
    assert "patched order status" in res_order.text
    assert seen_order and seen_order[0]["order_id"] == "1001"
    assert seen_order[0]["status"] == "completed"

    seen_wpfile: list[tuple[str, str]] = []
    monkeypatch.setattr(
        handlers,
        "handle_wpfile_callback",
        lambda actor, raw, on_progress=None: (
            seen_wpfile.append((actor, raw)) or BotReply(text="patched wpfile")
        ),
    )
    res_wpfile = handler.handle_callback("100", "wpfile:stage:fe-0123456789ab")
    assert res_wpfile.text == "patched wpfile"
    assert seen_wpfile == [("oscar", "wpfile:stage:fe-0123456789ab")]

    seen_wpreview: list[tuple[str, str]] = []
    monkeypatch.setattr(
        handlers,
        "handle_wpreview_callback",
        lambda _self, _chat_id, actor, raw, on_progress=None: (
            seen_wpreview.append((actor, raw)) or BotReply(text="patched wpreview")
        ),
    )
    res_wpreview = handler.handle_callback("100", "wpreview:stage:wr-0123456789ab")
    assert res_wpreview.text == "patched wpreview"
    assert seen_wpreview == [("oscar", "wpreview:stage:wr-0123456789ab")]


def test_cases_mail_mixin_honors_handlers_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _make_handler(tmp_path, monkeypatch)

    seen_orders: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        handlers,
        "tool_lookup_order",
        lambda oid, domain=None: (
            seen_orders.append((oid, domain)) or f"patched lookup #{oid}"
        ),
    )
    res_order = handler.handle("100", "order 1001")
    assert res_order.text == "patched lookup #1001"
    assert seen_orders == [("1001", None)]

    seen_oc: list[str] = []
    monkeypatch.setattr(
        handlers,
        "dispatch_openclaw_command",
        lambda chat_id, raw, store, channel="telegram": (
            seen_oc.append(raw) or "patched cases list"
        ),
    )
    res_cases = handler.handle("100", "/cases list")
    assert res_cases.text == "patched cases list"
    assert seen_oc == ["/cases list"]

    fake_router = SimpleNamespace(
        any_configured=lambda: False,
        has_route_outside_openrouter_budget=lambda: False,
    )
    fake_service = SimpleNamespace(
        is_mock=lambda: True,
        quick_search=lambda q, **kwargs: {
            "sources": [
                {
                    "source_id": "S1",
                    "title": "Patched Source",
                    "domain": "example.se",
                    "url": "https://example.se/test",
                    "snippet": "Test snippet",
                }
            ],
            "conflicts": [],
            "provenance": "mock",
            "evidence_status": "sufficient",
        },
    )
    monkeypatch.setattr(handlers, "get_model_router", lambda: fake_router)
    monkeypatch.setattr(handlers, "get_research_service", lambda: fake_service)
    res_search = handler._handle_search_command("100", "PostNord drift")
    assert "Patched Source" in res_search.text


def test_clarify_media_mixin_honors_handlers_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _make_handler(tmp_path, monkeypatch)

    monkeypatch.setattr(
        handlers,
        "_is_allowed_chat_image_path",
        lambda item: str(item) if str(item).endswith(".png") else None,
    )
    res_img = handler.handle("100", "", image_paths=["/tmp/mock-shot.png", "/tmp/bad.txt"])
    assert res_img.text == handlers._PHOTO_WAIT_REPLY
    state = handler.store.get("100") or {}
    assert (state.get("session") or {}).get("pending_image_paths") == ["/tmp/mock-shot.png"]

    monkeypatch.setattr(
        handlers,
        "detect_change_ambiguity",
        lambda raw: ChangeAssessment(
            is_change_request=True,
            is_ambiguous=True,
            category="page",
            reasons=("patched",),
            mentions_screenshot_or_annotation=False,
        ),
    )
    assert handlers._is_unrelated_lookup("visa sajten") is False

    seen_chat: list[dict[str, Any]] = []
    monkeypatch.setattr(
        handlers,
        "run_chat",
        lambda msg, **kwargs: (
            seen_chat.append({"msg": msg, **kwargs})
            or SimpleNamespace(
                text=f"clarified: {msg}",
                messages=[{"role": "user", "content": msg}],
                new_messages=[],
                tool_digest="",
                clear_tool_digest=False,
                attachments=(),
                offer_escalate=False,
                file_stage_plan_id=None,
                review_stage_plan_id=None,
                pending_action=None,
                clarification=None,
                soft_escalate_nudge=False,
                case_id8=None,
                suggest_case_ids=(),
                sticky_order_id=None,
                sticky_case_id8=None,
                sticky_market=None,
                order_list_shown=None,
                sticky_product_id=None,
                sticky_page_id=None,
                sticky_post_id=None,
                wp_ops_context=None,
                active_wp_review=None,
            )
        ),
    )
    proposal = ClarificationProposal(
        understanding="Uppdatera hjälpsidan",
        question="Vilken del?",
        options=(
            ClarificationOption(id="hero", label="Hero", summary="Ändra rubrik"),
            ClarificationOption(id="footer", label="Footer", summary="Ändra sidfot"),
        ),
        mode="options",
        original_request="ändra sidan",
    )
    start_rep = handler._start_clarification(
        "100",
        proposal,
        "Välj spår",
        original_request="ändra sidan",
    )
    cid = (handler.store.get("100") or {}).get("slots", {}).get("clarify_id")
    assert start_rep.actions is not None and cid
    pick_rep = handler.handle_callback("100", f"clarify:pick:{cid}:hero")
    assert "clarified:" in pick_rep.text
    assert seen_chat and seen_chat[0]["clarification_round"] == 2
