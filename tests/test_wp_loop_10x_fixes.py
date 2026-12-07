"""Wave 2 10x loop controller, dedup cache, non-retryable blocker, and quick-reply tests."""

from __future__ import annotations

import json
from typing import Any

from ecom_ops.agent_loop_controller import DynamicLoopController
from ecom_ops.bot.quick_replies import build_fallback_quick_replies
from ecom_ops.wp_ops.tools.loop_state import (
    TURN_IMMUTABLE_READ_TOOLS,
    WORKSPACE_SCOPED_READ_TOOLS,
    LoopBudget,
    LoopPolicy,
    LoopResultBuilder,
    ReviewMetaTracker,
)
from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop
from ecom_ops.wp_ops.tools.registry import READ_ONLY_TOOLS, WORKSPACE_MUTATING_TOOLS
from ecom_ops.wp_ops.tools.types import ToolOutput


def _tc(name: str, args: dict[str, Any]) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': args}, ensure_ascii=False)}</tool_call>"


def test_dynamic_controller_non_retryable_check_blocker_and_fast_breaker() -> None:
    ctrl = DynamicLoopController(
        "wp_file",
        read_only_tools=READ_ONLY_TOOLS,
        authoring_tools=WORKSPACE_MUTATING_TOOLS,
    )
    # 1. wp_workspace_run_checks returning checks_incomplete with retryable=False sets non_retryable_blocker
    #    and does NOT count as forward progress.
    d1 = ctrl.record_call(
        "wp_workspace_run_checks",
        {"site_id": "azom-dk", "plan_id": "wr-6c710ce5275c"},
        ok=True,
        data={
            "ok": True,
            "status": "checks_incomplete",
            "retryable": False,
            "unavailable_jobs": ["wpcs_php", "egress_probe"],
            "work_sha256": "02cb8509d2abcdef",
        },
        site_id="azom-dk",
    )
    assert d1.non_retryable_blocker is not None
    assert "host_check_unavailable" in d1.non_retryable_blocker
    assert d1.counted_as_progress is False
    assert "checks_incomplete" in d1.strategy_hint
    assert ctrl.non_retryable_blocker == d1.non_retryable_blocker

    # 2. Repeating an identical non-recoverable error trips anti_loop on the 2nd call (>=2).
    ctrl2 = DynamicLoopController(
        "wp_file",
        read_only_tools=READ_ONLY_TOOLS,
        authoring_tools=WORKSPACE_MUTATING_TOOLS,
    )
    r1 = ctrl2.record_call(
        "wp_inspect_element",
        {"site_id": "azom-dk", "path": "/checkout/order-received/"},
        ok=False,
        error_class="PreviewPathRefused",
        is_read_only=True,
    )
    assert r1.allow_continue is True
    r2 = ctrl2.record_call(
        "wp_inspect_element",
        {"site_id": "azom-dk", "path": "/checkout/order-received/"},
        ok=False,
        error_class="PreviewPathRefused",
        is_read_only=True,
    )
    assert r2.allow_continue is False
    assert r2.breaker_reason == "anti_loop"


def test_file_loop_preserves_substantive_reply_and_exits_in_one_turn_on_host_check_unavailable() -> None:
    executed: list[str] = []

    class _FakeTools:
        def execute(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            actor: str,
            sticky_site_id: str | None = None,
            channel: str = "",
            conversation_id: str = "",
        ) -> ToolOutput:
            del actor, sticky_site_id, channel, conversation_id
            executed.append(name)
            if name == "wp_workspace_run_checks":
                return ToolOutput(
                    {
                        "ok": True,
                        "site_id": "azom-dk",
                        "plan_id": "wr-6c710ce5275c",
                        "status": "checks_incomplete",
                        "retryable": False,
                        "unavailable_jobs": ["wpcs_php", "egress_probe"],
                        "work_sha256": "02cb8509d2abcdef",
                    },
                    site_id="azom-dk",
                )
            return ToolOutput({"ok": True, "site_id": "azom-dk"}, site_id="azom-dk")

    final_prose = (
        "Kontrollerna kördes för wr-6c710ce5275c på azom-dk. PHP-syntax är OK, men "
        "host-kontrollerna wpcs_php och egress_probe saknas på servern. "
        "Nästa steg: granska i dashboarden innan staging. Inget har publicerats."
    )
    replies = iter([final_prose])
    res = run_bounded_file_tool_loop(
        _tc("wp_workspace_run_checks", {"site_id": "azom-dk", "plan_id": "wr-6c710ce5275c"}),
        [{"role": "user", "content": "Fortsätt i sandboxen wr-6c710ce5275c"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:loop-10x",
        tools=_FakeTools(),  # type: ignore[arg-type]
        require_action=True,
        allow_wp_first=True,
    )
    assert res.handled is True
    assert executed == ["wp_workspace_run_checks"]
    assert res.stop_reason == "host_check_unavailable"
    assert res.non_retryable_blocker is not None
    assert "Filverktyg för" not in res.content
    assert "WordPress-uppgiften kunde inte verifieras som klar" not in res.content
    assert "PHP-syntax är OK" in res.content
    assert res.check_outcomes == {"checks_incomplete": 1}


def test_expanded_turn_cache_and_zero_call_cost_for_deduped_reads() -> None:
    for tool in (
        "wp_list_components",
        "wp_list_pages",
        "wp_list_products",
        "wp_list_workspaces",
        "wp_plugin_inventory",
        "wc_template_overrides_audit",
        "wp_staging_status",
    ):
        assert tool in TURN_IMMUTABLE_READ_TOOLS
    for tool in ("wp_workspace_static_checks", "wp_workspace_run_checks", "wp_preview_page"):
        assert tool in WORKSPACE_SCOPED_READ_TOOLS

    executed: list[str] = []

    class _ReadTools:
        def execute(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            actor: str,
            sticky_site_id: str | None = None,
            channel: str = "",
            conversation_id: str = "",
        ) -> ToolOutput:
            del arguments, actor, sticky_site_id, channel, conversation_id
            executed.append(name)
            return ToolOutput({"ok": True, "site_id": "azom-dk", "items": ["a"]}, site_id="azom-dk")

    # Parallel batch with 2 identical wp_list_components + 1 wp_plugin_inventory, then repeated wp_list_components
    first = (
        _tc("wp_list_components", {"site_id": "azom-dk"})
        + "\n"
        + _tc("wp_list_components", {"site_id": "azom-dk"})
        + "\n"
        + _tc("wp_plugin_inventory", {"site_id": "azom-dk"})
    )
    replies = iter(
        [
            _tc("wp_list_components", {"site_id": "azom-dk"}),
            "Klart — komponenter och plugins inspekterade på azom-dk.",
        ]
    )
    res = run_bounded_file_tool_loop(
        first,
        [{"role": "user", "content": "Lista komponenter och plugins på azom-dk"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:dedup-10x",
        tools=_ReadTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res.handled is True
    assert executed.count("wp_list_components") == 1
    assert executed.count("wp_plugin_inventory") == 1
    # Only the 2 unique backend executions consumed call budget; 2 cache hits cost 0 calls!
    assert res.calls == 2
    assert res.cache_hits >= 2


def test_review_meta_tracker_protects_page_draft_path_from_diagnostic_html_fetch() -> None:
    tracker = ReviewMetaTracker()
    tracker.record(
        "wp_workspace_page_draft",
        {"site_id": "azom-dk", "plan_id": "wr-6c710ce5275c"},
        {
            "ok": True,
            "plan_id": "wr-6c710ce5275c",
            "page_draft": {
                "slug": "azom-thankyou-sandbox",
                "title": "Tak for din ordre",
                "page_type": "thankyou",
                "focus_selector": ".az-ty",
            },
        },
        site_id="azom-dk",
    )
    assert tracker.preview_path == "/azom-thankyou-sandbox/"
    assert tracker.focus_selector == ".az-ty"

    # Diagnostic homepage/head fetch MUST NOT clobber standalone page draft preview_path/focus_selector
    tracker.record(
        "wp_fetch_page_html",
        {"site_id": "azom-dk", "path": "/", "focus_selector": "head"},
        {"ok": True, "path": "/", "focus_selector": "head"},
        site_id="azom-dk",
    )
    assert tracker.preview_path == "/azom-thankyou-sandbox/"
    assert tracker.focus_selector == ".az-ty"


def test_loop_result_builder_timings_cap_40_and_counters() -> None:
    policy = LoopPolicy(
        max_calls=50,
        max_seconds=120.0,
        max_reads=30,
        max_searches=20,
        max_result_bytes=16384,
        max_total_bytes=65536,
    )
    builder = LoopResultBuilder(budget=LoopBudget(policy=policy), include_file_fields=True)
    for i in range(42):
        builder.record_timing(tool=f"t_{i}", elapsed_s=0.1, ok=True)
    # 43rd entry is slow + failed -> must evict an earlier fast-ok row and be preserved!
    builder.record_timing(
        tool="wp_workspace_run_checks",
        elapsed_s=6.2,
        ok=False,
        error_class="UpstreamTimeout",
        status="checks_incomplete",
    )
    res = builder.build(True, "Done")
    assert len(res.tool_timings_ms) == 40
    assert any(t["tool"] == "wp_workspace_run_checks" and t["ok"] is False for t in res.tool_timings_ms)
    assert res.tool_error_count == 1
    assert res.tool_error_classes == {"UpstreamTimeout": 1}
    assert res.slow_tool_count == 1
    assert res.max_tool_ms == 6200
    assert res.check_outcomes == {"checks_incomplete": 1}


def test_quick_replies_suppresses_continue_on_non_retryable_blocker() -> None:
    qr = build_fallback_quick_replies(
        text="Kontrollerna kunde inte slutföras på servern.",
        actor_can_wp_operate=True,
        pending_wp_task={
            "plan_id": "wr-6c710ce5275c",
            "site_id": "azom-dk",
            "stop_reason": "host_check_unavailable",
            "non_retryable_blocker": "host_check_unavailable:wpcs_php",
        },
    )
    assert qr is not None
    assert qr.source == "fallback_pending_wp_task_blocked"
    labels = [opt.label for opt in qr.options]
    assert not any("Fortsätt" in lbl for lbl in labels)
    assert any("Visa status" in lbl for lbl in labels)
