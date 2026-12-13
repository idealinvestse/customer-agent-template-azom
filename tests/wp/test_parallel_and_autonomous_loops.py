"""Tests for universal tool-call parsing, parallel execution, wall-clock budgets, and autonomous recovery."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY as REGISTRY
from _helpers import REPO_ROOT as ROOT
from _helpers import write_theme_file as _write_theme

from ecom_ops.bot import progress_events as _progress_events
from ecom_ops.bot.wp_turn import build_system_prompt, use_file_tool_loop
from ecom_ops.rbac import ROLE_PERMISSIONS, Permission, clear_rbac_cache
from ecom_ops.wp_ops import agent_tools
from ecom_ops.wp_ops.agent_tools import (
    ALL_FILE_TOOLS,
    FILE_LOOP_MAX_CONTINUATION_NUDGES,
    FILE_LOOP_MAX_SECONDS,
    FILE_LOOP_MAX_WALL_SECONDS,
    PARALLEL_SAFE_TOOLS,
    WP_DRIFT_TOOL_GUIDE,
    WP_TOOL_GUIDE,
    WP_TOOL_MAX_WALL_SECONDS,
    WP_TOOL_NAMES,
    ToolOutput,
    WpAgentTools,
    parse_tool_calls,
    run_bounded_file_tool_loop,
    run_bounded_wp_tool_loop,
    tool_name_from,
)
from ecom_ops.wp_ops.review_workspace import workspace_root
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.loops import _build_progress_event
from ecom_ops.wp_ops.tools.validation import parse_tool_call


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mock: str = "1") -> WpOpsService:
    monkeypatch.setenv("AZOM_USE_MOCK", mock)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_XAI_GROK_BUILD", "0")
    monkeypatch.setenv("XAI_GROK_BIN", "")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()
    return WpOpsService(registry_path=REGISTRY, data_dir=tmp_path)


# ---------------------------------------------------------------------------
# 1. Universal Tool-Call Parser
# ---------------------------------------------------------------------------


def test_parse_tool_calls_supports_multi_tags_bare_fenced_and_preserves_default() -> None:
    allowed = ALL_FILE_TOOLS | WP_TOOL_NAMES

    # Multiple <tool_call> tags
    multi_tc = (
        '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>\n'
        '<tool_call>{"name":"wp_site_status","arguments":{"site_id":"mock-shop"}}</tool_call>'
    )
    assert parse_tool_calls(multi_tc) == [
        ("wp_list_sites", {}),
        ("wp_site_status", {"site_id": "mock-shop"}),
    ]

    # <tool_calls>[...]</tool_calls> array
    batch_tag = (
        '<tool_calls>```json\n'
        '[{"name":"wp_list_products","arguments":{"site_id":"mock-shop"}},'
        '{"name":"wp_list_pages","arguments":{"site_id":"mock-shop"}}]\n'
        "```</tool_calls>"
    )
    assert parse_tool_calls(batch_tag) == [
        ("wp_list_products", {"site_id": "mock-shop"}),
        ("wp_list_pages", {"site_id": "mock-shop"}),
    ]

    # Default parse_tool_call preserves allow_bare=False contract
    bare_single = 'quicklich\n{"name":"wp_list_sites","arguments":{}}'
    assert parse_tool_call(bare_single) is None
    assert parse_tool_call(bare_single, allowed_names=allowed, allow_bare=True) == ("wp_list_sites", {})

    # Markdown-fenced & bare arrays when allow_bare=True and name in allowed_names
    fenced_arr = (
        "Här kommer anropen:\n```json\n"
        '[{"name":"wp_list_products","arguments":{"site_id":"mock-shop"}},'
        '{"name":"wp_get_product","arguments":{"site_id":"mock-shop","product_id":501}}]\n'
        "```"
    )
    assert parse_tool_calls(fenced_arr, allowed_names=allowed, allow_bare=True) == [
        ("wp_list_products", {"site_id": "mock-shop"}),
        ("wp_get_product", {"site_id": "mock-shop", "product_id": 501}),
    ]

    # Arbitrary non-tool JSON is ignored even when allow_bare=True
    arbitrary = 'Produktdata: {"name":"Toyota Corolla","arguments":{"year":2009}} och {"ok":true}'
    assert parse_tool_calls(arbitrary, allowed_names=allowed, allow_bare=True) == []

    # tool_name_from and use_file_tool_loop support bare/fenced/batch
    assert tool_name_from(bare_single) == "wp_list_sites"
    assert use_file_tool_loop(fenced_arr) is True
    assert use_file_tool_loop(arbitrary) is False


# ---------------------------------------------------------------------------
# 2. Registry parallel_safe & PARALLEL_SAFE_TOOLS
# ---------------------------------------------------------------------------


def test_parallel_safe_registry_separates_reads_from_mutations() -> None:
    expected_safe = {
        "wp_list_sites",
        "wp_site_status",
        "wp_backup_status",
        "wp_security_findings",
        "wp_list_open_operations",
        "wp_list_products",
        "wp_get_product",
        "wp_list_pages",
        "wp_get_page",
        "wp_fetch_page_html",
        "wp_inspect_element",
        "wp_read_theme_plugin_file",
        "wp_list_components",
        "wp_list_component_tree",
        "wp_search_component",
        "wp_code_index",
        "wp_workspace_list_files",
        "wp_workspace_read_file",
        "wp_workspace_diff",
        "wp_workspace_status",
        "wp_workspace_static_checks",
        "wp_seo_drift_digest",
        "wp_shop_intel_status",
        "wp_shop_intel_query",
        "wp_shop_intel_security_audit",
        "wp_playbook",
        "web_search",
        "web_fetch_extract",
        "web_research_status",
        "web_research_get",
    }
    assert expected_safe.issubset(PARALLEL_SAFE_TOOLS)

    expected_unsafe = {
        "wp_open_review_workspace",
        "wp_workspace_fork",
        "wp_workspace_patch_file",
        "wp_workspace_create_file",
        "wp_workspace_apply_changes",
        "wp_workspace_bulk_replace",
        "wp_workspace_page_draft",
        "wp_workspace_product_edit",
        "wp_workspace_run_checks",
        "wp_propose_file_diff",
        "wp_propose_new_file",
        "wp_preview_page",
        "wp_plan_plugin_updates",
        "wp_plan_plugin_autoupdate",
        "wp_plan_plugin_recovery",
        "wp_seo_audit",
        "wp_seo_plan_meta",
        "wp_seo_batch_plan",
        "wp_seo_link_package",
        "wp_seo_autopilot",
        "wp_shop_intel_run",
        "wp_prepare_update_plan",
        "wp_prepare_restore_plan",
        "web_research_start",
        "wp_workspace_attach_research",
        "wc_test_purchase_flow",
        "wc_runtime_render_confirmation",
        "wc_runtime_test_product",
        "wp_browser_interact",
        "wp_visual_regression",
        "wp_verify_change_scope",
        "wp_verify_acceptance_criteria",
    }
    assert expected_unsafe.isdisjoint(PARALLEL_SAFE_TOOLS)


# ---------------------------------------------------------------------------
# 3. True Parallel Execution & ProgressEvent Signature Compatibility
# ---------------------------------------------------------------------------


def test_file_and_wp_loops_execute_parallel_safe_batches_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    barrier = threading.Barrier(3, timeout=2.0)
    exec_order: list[str] = []
    lock = threading.Lock()

    class _ConcurrentTools:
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
            if name in {"wp_list_products", "wp_list_pages", "wp_playbook"}:
                # Only succeeds if all 3 run concurrently!
                barrier.wait()
            with lock:
                exec_order.append(name)
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop", "tool": name}, site_id="mock-shop")

    events: list[Any] = []

    def _on_progress(ev: Any) -> None:
        events.append(ev)

    _on_progress.accepts_progress_event = True  # type: ignore[attr-defined]

    batch_msg = (
        '<tool_calls>[\n'
        '  {"name":"wp_list_products","arguments":{"site_id":"mock-shop"}},\n'
        '  {"name":"wp_list_pages","arguments":{"site_id":"mock-shop"}},\n'
        '  {"name":"wp_playbook","arguments":{"topic":"child_theme_edit"}}\n'
        "]</tool_calls>"
    )
    replies = iter([("Alla tre lästes parallellt.", 0.0)])
    captured_msgs: list[list[dict[str, str]]] = []

    def _complete(msgs: list[dict[str, str]]) -> tuple[str, float]:
        captured_msgs.append([dict(m) for m in msgs])
        return next(replies)

    res = run_bounded_file_tool_loop(
        batch_msg,
        [{"role": "user", "content": "Kör tre läsningar"}],
        complete=_complete,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:55",
        tools=_ConcurrentTools(),  # type: ignore[arg-type]
        on_progress=_on_progress,
    )
    assert res.handled is True
    assert res.calls == 3
    assert len(exec_order) == 3
    assert "parallellt" in res.content

    # First 3 events must all be immediate "started" before any "completed"
    assert [e.phase for e in events[:3]] == ["started", "started", "started"]
    assert [e.phase for e in events[3:6]] == ["completed", "completed", "completed"]
    assert {e.step_id for e in events[:3]} == {e.step_id for e in events[3:6]}
    # Single assistant message + 3 tool result messages appended before next LLM call
    assert len(captured_msgs[0]) == 5
    assert captured_msgs[0][1]["role"] == "assistant"

    # Also test WP drift loop parallel execution
    wp_barrier = threading.Barrier(2, timeout=2.0)

    class _ConcurrentWpTools:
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
            wp_barrier.wait()
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop"}, site_id="mock-shop")

    wp_res = run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_site_status","arguments":{"site_id":"mock-shop"}}</tool_call>\n'
        '<tool_call>{"name":"wp_backup_status","arguments":{"site_id":"mock-shop"}}</tool_call>',
        [{"role": "user", "content": "status och backup"}],
        complete=lambda _m: ("Driftstatus klar.", 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:56",
        tools=_ConcurrentWpTools(),  # type: ignore[arg-type]
        wp_intent=True,
    )
    assert wp_res.handled is True
    assert wp_res.calls == 2
    assert wp_res.content == "Driftstatus klar."


def test_progress_event_builder_filters_optional_fields_pre_and_post_merge() -> None:
    @dataclass(frozen=True)
    class _LegacyEvent:
        step_id: str
        tool: str
        label: str
        phase: str

    @dataclass(frozen=True)
    class _ExtendedEvent:
        step_id: str
        tool: str
        label: str
        phase: str
        batch_id: str | None = None
        batch_size: int | None = None
        retry_count: int = 0

    legacy = _build_progress_event(
        _LegacyEvent,
        step_id="s1",
        tool="wp_list_sites",
        label="Lista",
        phase="started",
        batch_id="b1",
        batch_size=2,
        retry_count=1,
    )
    assert legacy == _LegacyEvent(step_id="s1", tool="wp_list_sites", label="Lista", phase="started")

    ext = _build_progress_event(
        _ExtendedEvent,
        step_id="s1",
        tool="wp_list_sites",
        label="Lista",
        phase="started",
        batch_id="b1",
        batch_size=2,
        retry_count=1,
    )
    assert ext.batch_id == "b1"
    assert ext.batch_size == 2
    assert ext.retry_count == 1


# ---------------------------------------------------------------------------
# 4. Wall-Clock Fix + Smart Multi-Strategy Retries + Stable step_id
# ---------------------------------------------------------------------------


def test_wall_clock_budget_allows_slow_llm_thinking_and_bounds_at_wall_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert FILE_LOOP_MAX_SECONDS == 60.0
    assert FILE_LOOP_MAX_WALL_SECONDS == 240.0
    assert WP_TOOL_MAX_WALL_SECONDS == 90.0
    assert FILE_LOOP_MAX_CONTINUATION_NUDGES == 3

    svc = _setup_env(tmp_path, monkeypatch)
    tools = WpAgentTools(svc)

    # Simulate LLM taking 75s wall time while tool execution is only ~0.1s (< 60s tool_seconds)
    perf_ticks = iter([1000.0, 1075.0, 1076.0, 1077.0])
    monkeypatch.setattr(time, "perf_counter", lambda: next(perf_ticks))

    replies = iter(
        [
            '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
            "Färdig trots lång modelltänkning!",
        ]
    )
    res = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_playbook","arguments":{"topic":"child_theme_edit"}}</tool_call>',
        [],
        complete=lambda _m: (next(replies), 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:70",
        tools=tools,
    )
    assert res.handled is True
    assert res.calls == 2
    assert res.content == "Färdig trots lång modelltänkning!"

    # Exceeding FILE_LOOP_MAX_WALL_SECONDS (240s) aborts cleanly
    wall_over = iter([2000.0, 2245.0])
    monkeypatch.setattr(time, "perf_counter", lambda: next(wall_over))
    res_wall = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_playbook","arguments":{"topic":"child_theme_edit"}}</tool_call>',
        [],
        complete=lambda _m: ("Sammanfattning efter väggklockstak.", 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:71",
        tools=tools,
    )
    assert res_wall.handled is True
    assert res_wall.results[-1]["error_class"] == "ToolTimeBudgetExceeded"


def test_file_loop_strategy_shift_3_nudges_and_stable_recovery_step_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _setup_env(tmp_path, monkeypatch)
    tools = WpAgentTools(svc)

    @dataclass(frozen=True)
    class _RetryAwareEvent:
        step_id: str
        tool: str
        label: str
        phase: str
        step_index: int | None = None
        step_total: int | None = None
        elapsed_ms: int | None = None
        provenance: str | None = None
        detail: str | None = None
        outcome: str | None = None
        error_class: str | None = None
        legacy_text: str | None = None
        retry_count: int = 0
        batch_id: str | None = None
        batch_size: int | None = None

        def sanitized(self) -> _RetryAwareEvent:
            return self

    monkeypatch.setattr(_progress_events, "ProgressEvent", _RetryAwareEvent)
    events: list[_RetryAwareEvent] = []

    def _capture_progress(ev: Any) -> None:
        events.append(ev)

    _capture_progress.accepts_progress_event = True  # type: ignore[attr-defined]

    # 1) Same step_id wp-file-step-1 + retry_count increments on recovery errors
    seq_recovery = iter(
        [
            '<tool_call>{"name":"wp_fetch_page_html","arguments":{}}</tool_call>',
            '<tool_call>{"name":"wp_playbook","arguments":{"topic":"child_theme_edit"}}</tool_call>',
            "Klart efter återhämtning.",
        ]
    )
    msgs_rec: list[dict[str, str]] = []
    rec_res = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_fetch_page_html","arguments":{}}</tool_call>',
        msgs_rec,
        complete=lambda _m: (next(seq_recovery), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:80",
        tools=tools,
        on_progress=_capture_progress,
    )
    assert rec_res.handled is True
    assert rec_res.calls == 1
    step1_events = [e for e in events if e.step_id == "wp-file-step-1"]
    assert len(step1_events) == 6  # 2 fails + 1 success (started + completed/failed each)
    assert step1_events[1].phase == "failed" and step1_events[1].retry_count == 1
    assert step1_events[3].phase == "failed" and step1_events[3].retry_count == 2
    assert step1_events[5].phase == "completed" and step1_events[5].retry_count == 2
    assert any("Strategiskifte" in m["content"] and "wp_inspect_element" in m["content"] for m in msgs_rec)

    # 2) Up to 3 continuation nudges while budget remains
    nudge_replies = iter(
        [
            "Jag kontrollerar produkten nu.",  # nudge 1
            "Jag fortsätter nu med nästa steg.",  # nudge 2
            "Jag återkommer med en kontroll.",  # nudge 3
            '<tool_call>{"name":"wp_list_products","arguments":{"site_id":"mock-shop"}}</tool_call>',
            "Produkten hittades.",
        ]
    )
    nudge_res = run_bounded_file_tool_loop(
        '<tool_call>{"name":"wp_playbook","arguments":{"topic":"child_theme_edit"}}</tool_call>',
        [{"role": "user", "content": "Gör en ändring i sandlådan"}],
        complete=lambda _m: (next(nudge_replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:81",
        tools=tools,
    )
    assert nudge_res.handled is True
    assert nudge_res.calls == 2
    assert nudge_res.content == "Produkten hittades."


# ---------------------------------------------------------------------------
# 5. Smart wp_list_products & wp_fetch_page_html
# ---------------------------------------------------------------------------


def test_smart_list_products_retries_with_distinctive_tokens_and_ranks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _setup_env(tmp_path, monkeypatch, mock="0")
    tools = WpAgentTools(svc)

    seen_searches: list[str | None] = []

    class _FakeWoo:
        def list_products(self, *, per_page: int = 10, search: str | None = None, **_kw: Any) -> list[dict[str, Any]]:
            del per_page
            seen_searches.append(search)
            if search and "multimedia" in search.lower():
                return []
            return [
                {
                    "id": 3370,
                    "name": "Toyota Corolla 2002-2006 Standard",
                    "slug": "toyota-corolla-2002",
                    "permalink": "https://mock-shop.example.test/produkt/toyota-corolla-2002/",
                    "price": "3990",
                },
                {
                    "id": 3379,
                    "name": "AZOM DNX Toyota Corolla Auris 2007 2011",
                    "slug": "azom-dnx-toyota-corolla-auris-2007-2011",
                    "permalink": "https://mock-shop.example.test/produkt/azom-dnx-toyota-corolla-auris-2007-2011/",
                    "price": "4990",
                },
            ]

    monkeypatch.setattr(tools, "_try_woo_client_read", lambda _site: _FakeWoo())
    res = tools.execute(
        "wp_list_products",
        {
            "site_id": "mock-shop",
            "search": "AZOM DNX Multimedia Spiller TOYOTA COROLLA AURIS 2007 2011",
        },
        actor="jonatan",
    )
    assert res.data["ok"] is True
    assert len(seen_searches) == 2
    assert seen_searches[1] == "toyota corolla"
    assert res.data["products"][0]["id"] == 3379


def test_fetch_page_html_suggests_landmark_selectors_when_unmatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _setup_env(tmp_path, monkeypatch, mock="0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")
    tools = WpAgentTools(svc)

    html = (
        "<html><body>"
        '<header id="masthead" class="site-header">'
        '<nav class="main-navigation"></nav></header>'
        '<main id="primary" class="site-main">'
        '<button class="single_add_to_cart_button">Köp</button></main>'
        '<footer id="colophon" class="site-footer"></footer>'
        "</body></html>"
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/": {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": html,
            "bytes": len(html),
        },
    )
    res = tools.execute(
        "wp_fetch_page_html",
        {"site_id": "mock-shop", "path": "/", "selector": ".nonexistent-class"},
        actor="jonatan",
    )
    assert res.data["ok"] is True
    assert res.data["selector_matched"] is False
    assert "#masthead" in res.data["suggested_selectors"]
    assert ".site-footer" in res.data["suggested_selectors"]
    assert "#masthead" in res.data["hint"]
    assert "wp_inspect_element" in res.data["hint"]


# ---------------------------------------------------------------------------
# 6. Single-Site Live Auto-Resolve & SiteRequired Preservation
# ---------------------------------------------------------------------------


def test_single_site_live_autoresolve_and_site_required_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single_reg = tmp_path / "single.yaml"
    single_reg.write_text(
        (ROOT / "config" / "wp_sites.mock.yaml")
        .read_text(encoding="utf-8")
        .split("  - id: mock-staging")[0]
        .replace("    staging_site_id: mock-staging\n", ""),
        encoding="utf-8",
    )
    # 1. Mock mode preserves SiteRequired even with 1 site
    svc_mock = _setup_env(tmp_path, monkeypatch, mock="1")
    svc_mock = WpOpsService(registry_path=single_reg, data_dir=tmp_path)
    tools_mock = WpAgentTools(svc_mock)
    req = tools_mock.execute("wp_site_status", {}, actor="oscar")
    assert req.data["error_class"] == "SiteRequired"

    # 2. Live mode with 1 authorized site auto-resolves site_id
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    tools_live = WpAgentTools(svc_mock)
    auto_status = tools_live.execute("wp_site_status", {}, actor="oscar")
    assert auto_status.data["ok"] is True
    assert auto_status.data["site_id"] == "mock-shop"

    _write_theme(tmp_path, "mock-shop", "azom-child", "style.css", "/*\nTheme Name: Azom\n*/\n")
    auto_open = tools_live.execute("wp_open_review_workspace", {"kind": "theme"}, actor="oscar")
    assert auto_open.data["ok"] is True
    assert auto_open.data["site_id"] == "mock-shop"

    # 3. Live mode with 2 sites still requires explicit site_id
    tools_multi = WpAgentTools(WpOpsService(registry_path=REGISTRY, data_dir=tmp_path))
    multi_req = tools_multi.execute("wp_site_status", {}, actor="oscar")
    assert multi_req.data["error_class"] == "SiteRequired"

    # 4. Unauthorized actor does not auto-resolve
    monkeypatch.setitem(ROLE_PERMISSIONS, "viewer", frozenset({Permission.READ}))
    clear_rbac_cache()
    denied = tools_live.execute("wp_site_status", {}, actor="jonatan")
    assert denied.data["error_class"] == "SiteRequired"


# ---------------------------------------------------------------------------
# 7. Cross-Task page_draft Isolation & Guide Budget
# ---------------------------------------------------------------------------


def test_open_workspace_skips_page_draft_unless_requested_and_guide_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _setup_env(tmp_path, monkeypatch)
    tools = WpAgentTools(svc)
    _write_theme(tmp_path, "mock-staging", "azom-child", "style.css", "/*\nTheme Name: Azom\n*/\n")

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child", "summary": "Sida 1"},
        actor="oscar",
    )
    plan1 = opened.data["plan_id"]
    draft = tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-staging",
            "plan_id": plan1,
            "slug": "tack-1",
            "title": "Tack 1",
            "body_html": "<p>Tack för ordern</p>",
        },
        actor="oscar",
    )
    assert draft.data["ok"] is True
    # Simulate standalone preview_path stored on plan1
    rows = tools._review_plans()._load()
    for row in rows:
        if row.get("plan_id") == plan1:
            row["preview_path"] = f"/wp/mock-staging/reviews/{plan1}/preview"
    tools._review_plans()._save(rows)

    # wp_open_review_workspace(base_plan_id=plan1) without copy_page_draft does NOT inherit page_draft
    opened2 = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "base_plan_id": plan1, "summary": "Ny uppgift"},
        actor="oscar",
    )
    assert opened2.data["ok"] is True
    plan2 = opened2.data["plan_id"]
    assert not (workspace_root(tmp_path, "mock-staging", plan2) / "work" / "page_draft.json").exists()
    plan2_row = tools._review_plans().get(plan2, site_id="mock-staging")
    assert plan2_row is not None
    assert plan2_row.get("page_draft") is None
    assert plan2_row["preview_path"] == ""

    # wp_workspace_fork keeps copying page_draft.json & preview_path
    p_draft = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child", "summary": "Draft source"},
        actor="oscar",
    ).data["plan_id"]
    tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-staging",
            "plan_id": p_draft,
            "slug": "tack-2",
            "title": "Tack 2",
            "body_html": "<p>Hej</p>",
        },
        actor="oscar",
    )
    forked = tools.execute(
        "wp_workspace_fork",
        {"site_id": "mock-staging", "plan_id": p_draft, "summary": "Variant"},
        actor="oscar",
    )
    assert forked.data["ok"] is True
    fork_id = forked.data["plan_id"]
    assert (workspace_root(tmp_path, "mock-staging", fork_id) / "work" / "page_draft.json").is_file()

    # Also test copy_page_draft=True on wp_open_review_workspace
    opened_copy = tools.execute(
        "wp_open_review_workspace",
        {
            "site_id": "mock-staging",
            "kind": "theme",
            "base_plan_id": fork_id,
            "copy_page_draft": True,
            "summary": "Copy draft",
        },
        actor="oscar",
    )
    assert opened_copy.data["ok"] is True
    copy_id = opened_copy.data["plan_id"]
    assert (workspace_root(tmp_path, "mock-staging", copy_id) / "work" / "page_draft.json").is_file()

    # Guide lengths & parallel documentation
    assert len(WP_TOOL_GUIDE) <= 7000
    assert "<tool_calls>" in WP_TOOL_GUIDE
    assert "<tool_calls>" in WP_DRIFT_TOOL_GUIDE
    wp_prompt, _ = build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(wp_prompt) < 12986
    assert agent_tools.parse_tool_calls is parse_tool_calls
