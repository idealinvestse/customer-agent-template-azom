"""Regression tests for P0-P2 WordPress toolchain, continuity, hints, compaction, and loop fixes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from _helpers import MOCK_REGISTRY as REGISTRY
from _helpers import REPO_ROOT as ROOT

from ecom_ops.bot.change_clarifier import (
    ChangeAssessment,
    build_clarification_prompt_hint,
    build_clarified_request_message,
)
from ecom_ops.bot.wp_intents import WP_AFFIRMATIVE_CONTINUE_RE
from ecom_ops.bot.wp_session import build_pending_wp_task, valid_pending_wp_task
from ecom_ops.bot.wp_turn import (
    append_wp_context_blocks,
    build_system_prompt,
    dispatch_wp_tool_loop,
    prepare_wp_turn,
)
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.seo.research_bridge import _site_taint_context
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.agent_tools import (
    WP_TOOL_GUIDE,
    WP_TOOL_SCHEMAS,
    WpAgentTools,
    context_for_storage,
    render_wp_tool_guide,
    run_bounded_file_tool_loop,
    run_bounded_wp_tool_loop,
)
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.loop_state import LoopBudget, LoopPolicy, ReviewMetaTracker
from ecom_ops.wp_ops.tools.loops import _PhaseCompleter
from ecom_ops.wp_ops.tools.types import (
    FILE_LOOP_MAX_SECONDS,
    RECOVERY_ERROR_CLASSES,
    ToolOutput,
)


def _call(name: str, arguments: dict | None = None) -> str:
    return f'<tool_call>{json.dumps({"name": name, "arguments": arguments or {}})}</tool_call>'


def _tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mock: str = "1",
    files_ssh: str = "0",
    live_preview: str = "0",
    shop_intel_live: str = "0",
) -> WpAgentTools:
    monkeypatch.setenv("AZOM_USE_MOCK", mock)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", files_ssh)
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", live_preview)
    monkeypatch.setenv("AZOM_SHOP_INTEL_LIVE_ENABLED", shop_intel_live)
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()
    return WpAgentTools(WpOpsService(registry_path=REGISTRY, data_dir=tmp_path))


# ---------------------------------------------------------------------------
# P0.1: ReviewMetaTracker, pending_wp_task persistence, affirmative continuity
# ---------------------------------------------------------------------------


def test_review_meta_tracker_extracts_product_and_path_from_list_and_get() -> None:
    empty = ReviewMetaTracker()
    assert empty.build(site_id="mock-shop", attachments=[]) is None

    # 1 matching product from wp_list_products populates product_id & preview_path and builds non-None
    single = ReviewMetaTracker()
    single.record(
        "wp_list_products",
        {"site_id": "mock-shop", "search": "headset"},
        {
            "ok": True,
            "products": [{"id": 501, "sku": "AZ-501", "path": "/produkt/azom-pro-headset/"}],
        },
        site_id="mock-shop",
    )
    built_single = single.build(site_id="mock-shop", attachments=[])
    assert built_single is not None
    assert built_single["product_id"] == 501
    assert built_single["preview_path"] == "/produkt/azom-pro-headset/"
    assert built_single["latest_plan_id"] is None

    # Multiple results with unambiguous SKU match
    sku_match = ReviewMetaTracker()
    sku_match.record(
        "wp_list_products",
        {"site_id": "mock-shop", "search": "AZ-777"},
        {
            "ok": True,
            "products": [
                {"id": 501, "sku": "AZ-501", "path": "/produkt/a/"},
                {"id": 777, "sku": "AZ-777", "path": "/produkt/b/"},
            ],
        },
        site_id="mock-shop",
    )
    assert sku_match.product_id == 777
    assert sku_match.preview_path == "/produkt/b/"

    # Ambiguous multiple results without exact SKU/ID match do not guess
    ambig = ReviewMetaTracker()
    ambig.record(
        "wp_list_products",
        {"site_id": "mock-shop", "search": "carplay"},
        {
            "ok": True,
            "products": [
                {"id": 501, "sku": "AZ-501", "path": "/produkt/a/"},
                {"id": 502, "sku": "AZ-502", "path": "/produkt/b/"},
            ],
        },
        site_id="mock-shop",
    )
    assert ambig.build(site_id="mock-shop", attachments=[]) is None

    # wp_get_product populates product_id and preview_path from product.path
    by_get = ReviewMetaTracker()
    by_get.record(
        "wp_get_product",
        {"site_id": "mock-shop", "product_id": 501},
        {"ok": True, "product": {"id": 501, "path": "/produkt/azom-pro-headset/"}},
        site_id="mock-shop",
    )
    assert by_get.product_id == 501
    assert by_get.preview_path == "/produkt/azom-pro-headset/"


def test_pending_wp_task_ttl_and_affirmative_continue_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tools(tmp_path, monkeypatch)

    # Validations & 2h TTL
    task = build_pending_wp_task(
        site_id="mock-shop",
        prompt_mode="chat_wp_file",
        needs_sandbox=True,
        last_tool="wp_list_products",
    )
    assert task is not None
    assert valid_pending_wp_task(task, site_id="mock-shop") is not None
    assert valid_pending_wp_task(task, site_id="other-site") is None

    expired_task = dict(task)
    expired_task["updated_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    assert valid_pending_wp_task(expired_task, site_id="mock-shop") is None

    # Regex matches short continuations and never matches stage/approve verbs
    for ok_phrase in ("ok", "okej", "kör", "kör på", "fortsätt", "fortsätt enligt plan", "gör det", "gå vidare"):
        assert WP_AFFIRMATIVE_CONTINUE_RE.fullmatch(ok_phrase), ok_phrase
    for forbidden in ("godkänn", "approve", "skicka", "wpreview:stage:wr-0123456789ab", "ja"):
        assert not WP_AFFIRMATIVE_CONTINUE_RE.fullmatch(forbidden), forbidden

    # prepare_wp_turn keeps chat_wp_file + appends continuation reminder
    ctx = context_for_storage(
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:42",
        site_id="mock-shop",
        operation_ids=(),
    )
    assert ctx is not None
    ctx["pending_wp_task"] = task
    state = prepare_wp_turn(
        user_message="fortsätt enligt plan",
        session={"wp_ops_context": ctx},
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:42",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=__import__("re").compile(r"\b(?:ärende|case)\b", __import__("re").I),
        marketing_intent_re=__import__("re").compile(r"\b(?:ads|ga4)\b", __import__("re").I),
    )
    assert state.is_wp_continuation is True
    assert state.prompt_mode == "chat_wp_file"
    assert state.default_profile_id == "wp_tool_router"
    block = append_wp_context_blocks("", state)
    assert "WP-fortsättning aktiv" in block
    assert "wpreview:stage" in block

    # Dominant order intent clears pending_wp_task
    order_state = prepare_wp_turn(
        user_message="kolla order #1001",
        session={"wp_ops_context": dict(ctx)},
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:42",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda t: "1001" if "1001" in t else None,
        cases_intent_re=__import__("re").compile(r"\b(?:ärende|case)\b", __import__("re").I),
        marketing_intent_re=__import__("re").compile(r"\b(?:ads|ga4)\b", __import__("re").I),
    )
    assert order_state.is_wp_continuation is False
    assert order_state.wp_ops_context is not None
    assert "pending_wp_task" not in order_state.wp_ops_context


def test_dispatch_wp_tool_loop_sets_and_clears_pending_wp_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tools(tmp_path, monkeypatch)
    tel = Telemetry(path=tmp_path / "tel.jsonl")
    state = prepare_wp_turn(
        user_message="visa produkt i sandbox på mock-shop",
        session={},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:99",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=__import__("re").compile(r"$^"),
        marketing_intent_re=__import__("re").compile(r"$^"),
    )
    # 1) Discovery-only turn -> pending_wp_task persisted
    outcome_read = dispatch_wp_tool_loop(
        content=_call("wp_list_products", {"site_id": "mock-shop"}),
        messages=[{"role": "user", "content": "visa produkt i sandbox på mock-shop"}],
        state=state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:99",
        site="azom-se",
        session_max_tokens=2048,
        session_think_effort=None,
        complete_stream=lambda *_a, **_kw: ("Jag hämtade listan.", 0.0),
        run_file_loop_fn=lambda *_a, **_kw: SimpleNamespace(
            handled=True,
            calls=1,
            content="Produkterna är hämtade.",
            followup_cost_usd=0.0,
            site_id="mock-shop",
            operation_ids=(),
            stage_plan_id=None,
            review_stage_plan_id=None,
            attachments=(),
            results=({"ok": True, "products": [{"id": 501, "path": "/produkt/x/"}]},),
            model_error=False,
            active_review_meta={"site_id": "mock-shop", "product_id": 501},
        ),
        run_wp_loop_fn=lambda *_a, **_kw: SimpleNamespace(handled=False),
        before_tool=lambda: [],
        telemetry=tel,
        provenance="mock",
    )
    assert outcome_read.handled is True
    assert outcome_read.wp_ops_context is not None
    pending = outcome_read.wp_ops_context.get("pending_wp_task")
    assert isinstance(pending, dict)
    assert pending["site_id"] == "mock-shop"
    assert pending["needs_sandbox"] is True
    assert pending["last_tool"] == "wp_list_products"

    # 2) Turn creating wr-* plan -> pending_wp_task cleared
    outcome_plan = dispatch_wp_tool_loop(
        content=_call("wp_open_review_workspace", {"site_id": "mock-shop", "kind": "theme"}),
        messages=[{"role": "user", "content": "fortsätt"}],
        state=state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:99",
        site="azom-se",
        session_max_tokens=2048,
        session_think_effort=None,
        complete_stream=lambda *_a, **_kw: ("Klar.", 0.0),
        run_file_loop_fn=lambda *_a, **_kw: SimpleNamespace(
            handled=True,
            calls=2,
            content="Arbetsyta wr-0123456789ab klar.",
            followup_cost_usd=0.0,
            site_id="mock-shop",
            operation_ids=(),
            stage_plan_id=None,
            review_stage_plan_id=None,
            attachments=(),
            results=({"ok": True, "plan_id": "wr-0123456789ab"},),
            model_error=False,
            active_review_meta={"site_id": "mock-shop", "plan_ids": ["wr-0123456789ab"]},
        ),
        run_wp_loop_fn=lambda *_a, **_kw: SimpleNamespace(handled=False),
        before_tool=lambda: [],
        telemetry=tel,
        provenance="mock",
    )
    assert outcome_plan.wp_ops_context is not None
    assert "pending_wp_task" not in outcome_plan.wp_ops_context


# ---------------------------------------------------------------------------
# P0.2: _PhaseCompleter promotion, bounded nudge, empty next_content fallback
# ---------------------------------------------------------------------------


def test_phase_completer_promotes_on_catalog_and_dom_tools() -> None:
    phases: list[dict] = []
    fast = lambda _m: ("fast", 0.0)  # noqa: E731
    deep = lambda _m: ("deep", 0.0)  # noqa: E731
    for tool in (
        "wp_list_products",
        "wp_get_product",
        "wp_list_pages",
        "wp_get_page",
        "wp_inspect_element",
        "wp_fetch_page_html",
    ):
        pc = _PhaseCompleter(fast, deep, phases.append)
        chosen = pc.select(tool, reads=0, calls=1)
        assert chosen is deep
        assert pc.in_deep_phase is True


def test_file_loop_bounded_nudge_and_empty_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _tools(tmp_path, monkeypatch)

    # 1) Nudge runs once when model promises next action without <tool_call>
    deep_calls: list[int] = []
    fast_iter = iter(["Jag kontrollerar produkten innan jag öppnar arbetsytan."])
    deep_iter = iter(
        [
            _call("wp_get_product", {"site_id": "mock-shop", "product_id": 501}),
            "Produkt 501 inspekterad.",
        ]
    )

    def _fast(_msgs):
        return next(fast_iter), 0.0

    def _deep(_msgs):
        deep_calls.append(1)
        return next(deep_iter), 0.0

    res = run_bounded_file_tool_loop(
        _call("wp_list_products", {"site_id": "mock-shop", "limit": 2}),
        [{"role": "user", "content": "ändra knappen i sandbox"}],
        complete=_fast,
        complete_deep=_deep,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:200",
        tools=tools,
    )
    assert res.handled is True
    assert res.calls == 2
    assert len(deep_calls) >= 1
    assert "Produkt 501" in res.content

    # 2) <clarify> suppresses nudge
    clarify_calls: list[int] = []

    def _deep_clarify(_msgs):
        clarify_calls.append(1)
        if len(clarify_calls) > 1:
            raise AssertionError("nudge must not run after <clarify>")
        return '<clarify>{"mode":"pick","understanding":"u","question":"q","options":[]}</clarify>', 0.0

    res_clarify = run_bounded_file_tool_loop(
        _call("wp_list_products", {"site_id": "mock-shop", "limit": 2}),
        [{"role": "user", "content": "ändra knappen i sandbox"}],
        complete=lambda _m: ("unexpected fast", 0.0),
        complete_deep=_deep_clarify,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:201",
        tools=tools,
    )
    assert "<clarify>" in res_clarify.content
    assert len(clarify_calls) == 1

    # 3) Empty/whitespace final content falls back to Swedish summary in both loops
    empty_file = run_bounded_file_tool_loop(
        _call("wp_list_products", {"site_id": "mock-shop", "limit": 1}),
        [{"role": "user", "content": "lista produkter"}],
        complete=lambda _m: ("   \n  ", 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:202",
        tools=tools,
    )
    assert empty_file.content.strip() != ""
    assert "Filverktyg" in empty_file.content

    empty_wp = run_bounded_wp_tool_loop(
        _call("wp_list_sites", {}),
        [{"role": "user", "content": "lista sajter"}],
        complete=lambda _m: ("   ", 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:203",
        tools=tools,
        wp_intent=True,
    )
    assert empty_wp.content.strip() != ""
    assert "WordPress" in empty_wp.content


# ---------------------------------------------------------------------------
# P1.5 & P1.6: Guide rendering, recovery hints, clarifier, research_bridge
# ---------------------------------------------------------------------------


def test_render_wp_tool_guide_and_prompt_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(WP_TOOL_GUIDE) <= 7000
    no_web = render_wp_tool_guide(web_available=False, is_mock=True)
    assert "- Webb/research" not in no_web

    live_gates = render_wp_tool_guide(
        web_available=True,
        is_mock=False,
        shop_intel_live=False,
        live_preview=False,
        wporg_live=False,
    )
    assert "Live av:" in live_gates
    assert "AZOM_SHOP_INTEL_LIVE_ENABLED=0" in live_gates
    assert "AZOM_WP_LIVE_PREVIEW=0" in live_gates
    assert "AZOM_WPORG_INTEL=0" in live_gates

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_SHOP_INTEL_LIVE_ENABLED", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_WPORG_INTEL", "0")
    monkeypatch.setenv("AZOM_WEB_SEARCH_ENABLED", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    full_live_prompt, _ = build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(full_live_prompt) < 12986


def test_recovery_hints_live_gates_drift_args_ssh_and_research_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "LivePreviewDisabled" in RECOVERY_ERROR_CLASSES
    assert "ShopIntelLiveDisabled" in RECOVERY_ERROR_CLASSES

    # Drift InvalidToolArguments includes hint
    tools_mock = _tools(tmp_path, monkeypatch, mock="1")
    bad_drift = tools_mock.execute(
        "wp_site_status",
        {"site_id": "mock-shop", "unknown_arg": "x"},
        actor="jonatan",
    )
    assert bad_drift.data["error_class"] == "InvalidToolArguments"
    assert "unknown_arg" in bad_drift.data["hint"]

    # research_bridge _site_taint_context handles load_sites + site_by_id cleanly
    taint = _site_taint_context("mock-shop")
    assert taint is None or hasattr(taint, "secrets")

    # Live mode hints for LivePreviewDisabled, ShopIntelLiveDisabled, and AZOM_WP_FILES_SSH=0
    tools_live = _tools(
        tmp_path,
        monkeypatch,
        mock="0",
        files_ssh="0",
        live_preview="0",
        shop_intel_live="0",
    )
    monkeypatch.setattr(
        tools_live.service,
        "registry_path",
        ROOT / "config" / "wp_sites.yaml",
    )

    pv_disabled = tools_live.execute("wp_fetch_page_html", {"site_id": "azom-no", "path": "/"}, actor="oscar")
    assert pv_disabled.data["error_class"] == "LivePreviewDisabled"
    assert "AZOM_WP_LIVE_PREVIEW=1" in pv_disabled.data["hint"]

    si_disabled = tools_live.execute("wp_shop_intel_run", {"site_id": "azom-no"}, actor="oscar")
    assert si_disabled.data["error_class"] == "ShopIntelLiveDisabled"
    assert "AZOM_SHOP_INTEL_LIVE_ENABLED=1" in si_disabled.data["hint"]
    assert si_disabled.data["recovery_tool"] == "wp_shop_intel_query"

    ws_open = tools_live.execute(
        "wp_open_review_workspace",
        {"site_id": "azom-no", "kind": "theme"},
        actor="oscar",
    )
    assert ws_open.data.get("ssh_disabled") is True
    assert "AZOM_WP_FILES_SSH=0" in ws_open.data.get("hint", "")


def test_clarifier_hints_support_lookup_and_full_sandbox_chain() -> None:
    assessment = ChangeAssessment(
        is_change_request=True,
        is_ambiguous=True,
        category="wp_visual",
        reasons=("Saknar selektor",),
        mentions_screenshot_or_annotation=False,
    )
    hint = build_clarification_prompt_hint(assessment, site_id="mock-shop")
    assert "wp_list_products" in hint
    assert "blanda aldrig <tool_call> inuti <clarify>-JSON" in hint

    clarified = build_clarified_request_message(
        "Gör köpknappen grön på produktsidan i sandbox",
        [{"label": "CSS i barntema", "summary": "Styla .single_add_to_cart_button", "action_hint": "sandbox"}],
        confirmed=True,
    )
    assert "wp_open_review_workspace" in clarified
    assert "wp_preview_page" in clarified
    assert "preview_url" in clarified


# ---------------------------------------------------------------------------
# P2.9 & P2.10: Payload compaction, timeout auto-preview, shop_intel_run in drift
# ---------------------------------------------------------------------------


def test_enforce_result_size_compacts_bulky_fields_and_keeps_tool_result_too_large() -> None:
    budget = LoopBudget(
        LoopPolicy(
            max_calls=5,
            max_seconds=30.0,
            max_result_bytes=450,
            max_total_bytes=4096,
        )
    )
    bulky_products = [
        {"id": idx, "name": f"Product {idx}", "description": "desc " * 30}
        for idx in range(15)
    ]
    compacted_out, encoded = budget.enforce_result_size(
        ToolOutput({"ok": True, "products": bulky_products}, site_id="mock-shop"),
        fallback_site_id="mock-shop",
        tool_name="wp_list_products",
    )
    assert compacted_out.data["ok"] is True
    assert compacted_out.data["truncated"] is True
    assert len(encoded.encode("utf-8")) <= 450

    uncompactable, _ = budget.enforce_result_size(
        ToolOutput({"ok": True, "blob": "x" * 600}, site_id="mock-shop"),
        fallback_site_id="mock-shop",
    )
    assert uncompactable.data["error_class"] == "ToolResultTooLarge"


def test_post_call_timeout_triggers_auto_preview_when_within_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _tools(tmp_path, monkeypatch, live_preview="0")
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "summary": "Timeout preview test"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]

    # Fake live_preview_enabled=True and wp_preview_page handler inside tools.execute
    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.live_preview_enabled", lambda: True)
    seen_tools: list[str] = []
    orig_execute = tools.execute

    def _wrapped_execute(name, arguments, *, actor, sticky_site_id=None, channel="", conversation_id=""):
        seen_tools.append(name)
        if name == "wp_preview_page":
            return ToolOutput(
                {"ok": True, "status": "preview", "plan_id": plan_id, "site_id": "mock-shop", "screenshots": []},
                site_id="mock-shop",
            )
        return orig_execute(
            name,
            arguments,
            actor=actor,
            sticky_site_id=sticky_site_id,
            channel=channel,
            conversation_id=conversation_id,
        )

    monkeypatch.setattr(tools, "execute", _wrapped_execute)
    ticks = iter([100.0, 100.0 + FILE_LOOP_MAX_SECONDS + 2.0, 200.0, 200.2])
    monkeypatch.setattr("ecom_ops.wp_ops.tools.loops._monotonic", lambda: next(ticks))

    res = run_bounded_file_tool_loop(
        _call(
            "wp_workspace_page_draft",
            {
                "site_id": "mock-shop",
                "plan_id": plan_id,
                "slug": "tack-test",
                "title": "Tack",
                "body_html": "<section><h1>Tack</h1></section>",
            },
        ),
        [{"role": "user", "content": "skapa tacksida i sandbox"}],
        complete=lambda _m: ("Timeout sammanfattning.", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:300",
        tools=tools,
    )
    assert res.handled is True
    assert res.results[0]["ok"] is True
    assert "wp_preview_page" in seen_tools
    assert any(r.get("error_class") == "ToolTimeBudgetExceeded" for r in res.results)


def test_drift_loop_executes_all_four_shop_intel_tools_without_growing_wp_schemas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(WP_TOOL_SCHEMAS) == 16
    assert "wp_shop_intel_run" not in WP_TOOL_SCHEMAS
    tools = _tools(tmp_path, monkeypatch)
    seeded = tools.execute("wp_shop_intel_run", {"site_id": "mock-shop", "mode": "full"}, actor="oscar")
    assert seeded.data["ok"] is True
    responses = iter(
        [
            _call("wp_shop_intel_query", {"site_id": "mock-shop", "domain": "policies_legal"}),
            _call("wp_shop_intel_security_audit", {"site_id": "mock-shop"}),
            "Shop Intel kontrollerad.",
        ]
    )
    res = run_bounded_wp_tool_loop(
        _call("wp_shop_intel_status", {"site_id": "mock-shop"}),
        [{"role": "user", "content": "kolla shop intel"}],
        complete=lambda _m: (next(responses), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:400",
        tools=tools,
        wp_intent=True,
    )
    assert res.handled is True
    assert res.calls == 3
    assert all(row["ok"] is True for row in res.results)
    assert "Shop Intel" in res.content

    blocked = run_bounded_wp_tool_loop(
        _call("wp_shop_intel_run", {"site_id": "mock-shop", "mode": "full"}),
        [{"role": "user", "content": "kör full shop intel"}],
        complete=lambda _m: ("ska inte anropas", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:401",
        tools=tools,
        wp_intent=True,
    )
    assert blocked.handled is False
    assert blocked.calls == 0
