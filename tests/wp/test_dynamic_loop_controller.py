"""Unit and integration tests for the Dynamic Agent Loop Controller and WP loop integration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.agent_loop_controller import (
    DEFAULT_LOOP_PROFILES,
    SOFT_RECOVERY_ERROR_CLASSES,
    TRANSIENT_READ_ERROR_CLASSES,
    DynamicLoopController,
    LoopProfileConfig,
    get_loop_profile,
    load_loop_profiles,
)
from ecom_ops.bot.progress_events import LiveStatusBoard, mark_event_consumer
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops import agent_tools
from ecom_ops.wp_ops.agent_tools import (
    FILE_LOOP_HARD_MAX_CALLS,
    FILE_LOOP_MAX_CALLS,
    WP_TOOL_HARD_MAX_CALLS,
    WP_TOOL_MAX_CALLS,
    ToolOutput,
    run_bounded_file_tool_loop,
    run_bounded_wp_tool_loop,
)
from ecom_ops.wp_ops.tools.guides import WP_TOOL_GUIDE
from ecom_ops.wp_ops.tools.registry import READ_ONLY_TOOLS, WORKSPACE_MUTATING_TOOLS


def _tc(name: str, arguments: dict[str, Any]) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': arguments}, ensure_ascii=False)}</tool_call>"


def _setup_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()


# ---------------------------------------------------------------------------
# 1. Profile Config Loading & Defaults
# ---------------------------------------------------------------------------


def test_load_loop_profiles_reads_yaml_and_falls_back_cleanly(tmp_path: Path) -> None:
    profiles = load_loop_profiles()
    assert set(profiles) >= {"wp_file", "wp_file_pre_clarify", "wp_drift", "fast_read", "non_wp_read"}

    wp_file = profiles["wp_file"]
    assert (wp_file.base_calls, wp_file.ext_calls, wp_file.hard_calls, wp_file.max_extensions) == (16, 6, 88, 12)
    assert (wp_file.base_reads, wp_file.ext_reads, wp_file.hard_reads) == (10, 4, 58)
    assert (wp_file.base_searches, wp_file.ext_searches, wp_file.hard_searches) == (8, 2, 29)
    assert (wp_file.base_web_searches, wp_file.ext_web_searches, wp_file.hard_web_searches) == (3, 1, 12)
    assert (wp_file.base_web_fetches, wp_file.ext_web_fetches, wp_file.hard_web_fetches) == (2, 1, 10)
    assert (wp_file.base_web_seconds, wp_file.ext_web_seconds, wp_file.hard_web_seconds) == (18.0, 6.0, 72.0)
    assert (wp_file.base_tool_seconds, wp_file.ext_tool_seconds, wp_file.hard_tool_seconds) == (60.0, 20.0, 300.0)
    assert (wp_file.base_wall_seconds, wp_file.ext_wall_seconds, wp_file.hard_wall_seconds) == (240.0, 60.0, 720.0)
    assert (wp_file.base_total_bytes, wp_file.ext_total_bytes, wp_file.hard_total_bytes) == (81_920, 40_960, 573_440)
    assert (wp_file.base_recovery_retries, wp_file.ext_recovery_retries, wp_file.hard_recovery_retries) == (4, 2, 12)
    assert wp_file.max_total_attempts == 112

    pre = profiles["wp_file_pre_clarify"]
    assert (pre.base_calls, pre.ext_calls, pre.hard_calls, pre.max_extensions) == (10, 4, 22, 5)
    assert (pre.base_reads, pre.hard_reads) == (6, 16)
    assert (pre.base_searches, pre.hard_searches) == (4, 9)
    assert pre.max_total_attempts == 26

    drift = profiles["wp_drift"]
    assert (drift.base_calls, drift.ext_calls, drift.hard_calls, drift.max_extensions) == (3, 2, 15, 6)
    assert drift.max_total_attempts == 24

    fast = profiles["fast_read"]
    assert (fast.base_calls, fast.ext_calls, fast.hard_calls, fast.max_extensions) == (5, 3, 23, 6)
    assert fast.max_total_attempts == 32

    non_wp = profiles["non_wp_read"]
    assert (non_wp.base_read_calls, non_wp.hard_read_calls) == (5, 17)
    assert (non_wp.base_web_calls, non_wp.hard_web_calls) == (3, 9)
    assert (non_wp.base_fetches, non_wp.hard_fetches) == (2, 8)
    assert (non_wp.base_wall_seconds, non_wp.hard_wall_seconds) == (25.0, 85.0)
    assert non_wp.max_total_attempts == 36

    # Missing config falls back to compiled defaults
    missing_profiles = load_loop_profiles(tmp_path / "does_not_exist.yaml")
    assert missing_profiles["wp_file"] == DEFAULT_LOOP_PROFILES["wp_file"]
    assert get_loop_profile("pre_clarify").name == "wp_file_pre_clarify"


# ---------------------------------------------------------------------------
# 2. DynamicLoopController Unit Tests
# ---------------------------------------------------------------------------


def test_dynamic_controller_milestones_and_synthetic_case_b_guard() -> None:
    # Synthetic Case B (15x identical wp_playbook + 1 patch) MUST NEVER extend!
    ctrl_b = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS, authoring_tools=WORKSPACE_MUTATING_TOOLS)
    for _ in range(15):
        ctrl_b.record_call("wp_playbook", {"topic": "child_theme_edit"}, ok=True, data={"ok": True})
    ctrl_b.record_call(
        "wp_workspace_patch_file",
        {"site_id": "mock-staging", "plan_id": "wr-1234567890ab", "path": "page.php"},
        ok=True,
        data={"ok": True, "plan_id": "wr-1234567890ab"},
        is_mutating=True,
    )
    assert ctrl_b.distinct_successful_tools_before_authoring == 1
    assert ctrl_b.maybe_extend("calls") is None
    assert ctrl_b.effective_max_calls == 16

    # Genuine multi-tool progress + workspace_opened -> extends cleanly!
    ctrl = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS, authoring_tools=WORKSPACE_MUTATING_TOOLS)
    ctrl.record_call("wp_site_status", {"site_id": "mock-shop"}, ok=True, data={"ok": True})
    ctrl.record_call("wp_theme_overview", {"site_id": "mock-shop", "slug": "azom-child"}, ok=True, data={"ok": True})
    ctrl.record_call(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child"},
        ok=True,
        data={"ok": True, "plan_id": "wr-ebc788781bff"},
    )
    assert ctrl.phase == "workspace_open"
    ext1 = ctrl.maybe_extend("calls")
    assert ext1 is not None
    assert ext1.reason == "workspace_opened"
    assert (ext1.old_max_calls, ext1.new_max_calls) == (16, 22)
    assert ctrl.effective_max_reads == 14
    assert ctrl.effective_max_searches == 10
    assert ctrl.effective_max_tool_seconds == 80.0
    assert ctrl.effective_max_wall_seconds == 300.0
    assert ctrl.effective_max_total_bytes == 122_880

    # Authoring milestone -> second extension
    ctrl.record_call(
        "wp_workspace_patch_file",
        {"site_id": "mock-shop", "plan_id": "wr-ebc788781bff", "path": "taxonomy-product_cat.php"},
        ok=True,
        data={"ok": True, "plan_id": "wr-ebc788781bff"},
        is_mutating=True,
    )
    assert ctrl.phase == "authoring"
    ext2 = ctrl.maybe_extend("calls")
    assert ext2 is not None
    assert ext2.reason == "authored_needs_verify"
    assert (ext2.old_max_calls, ext2.new_max_calls) == (22, 28)

    snap = ctrl.snapshot_metrics()
    assert snap["profile"] == "wp_file"
    assert snap["phase"] == "authoring"
    assert snap["extensions_used"] == 2
    assert snap["extension_reasons"] == ["workspace_opened", "authored_needs_verify"]
    assert snap["effective_max_calls"] == 28
    assert snap["hard_max_calls"] == 88
    assert snap["breaker_tripped"] is None


def test_dynamic_controller_anti_loop_oscillation_stagnation_and_transient_read_only() -> None:
    # 1. Repeated identical failing call -> 1st recovers (if soft), 2nd burns + hint, 3rd trips anti_loop
    ctrl = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS, authoring_tools=WORKSPACE_MUTATING_TOOLS)
    assert "InvalidFileTarget" in SOFT_RECOVERY_ERROR_CLASSES
    d1 = ctrl.record_call("wp_read_theme_plugin_file", {"path": "bad.php"}, ok=False, error_class="InvalidFileTarget", is_read_only=True)
    assert d1.counted_as_recovery is True
    assert d1.allow_continue is True

    d2 = ctrl.record_call("wp_read_theme_plugin_file", {"path": "bad.php"}, ok=False, error_class="InvalidFileTarget", is_read_only=True)
    assert d2.counted_as_recovery is False
    assert d2.allow_continue is True
    assert "Strategiskifte" in d2.strategy_hint

    d3 = ctrl.record_call("wp_read_theme_plugin_file", {"path": "bad.php"}, ok=False, error_class="InvalidFileTarget", is_read_only=True)
    assert d3.allow_continue is False
    assert d3.breaker_reason == "anti_loop"
    assert ctrl.breaker_tripped == "anti_loop"
    assert ctrl.maybe_extend("calls") is None

    # 2. Transient read-only retry vs mutating tool (NEVER auto-retry mutating tools!)
    ctrl_tr = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS, authoring_tools=WORKSPACE_MUTATING_TOOLS)
    assert "SshFailed" in TRANSIENT_READ_ERROR_CLASSES
    r_ro = ctrl_tr.record_call("wp_read_theme_plugin_file", {"path": "a.php"}, ok=False, error_class="SshFailed", is_read_only=True)
    assert r_ro.counted_as_recovery is True
    assert r_ro.is_transient_retry is True

    r_mut = ctrl_tr.record_call(
        "wp_workspace_patch_file",
        {"plan_id": "wr-1234567890ab", "path": "a.php"},
        ok=False,
        error_class="SshFailed",
        is_read_only=False,
        is_mutating=True,
    )
    assert r_mut.counted_as_recovery is False
    assert r_mut.is_transient_retry is False

    # 3. A-B-A-B-A-B oscillation (cycle 3) trips anti_loop (and hints at cycle 2)
    ctrl_osc = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS)
    decisions = []
    for cycle in range(3):
        decisions.append(
            ctrl_osc.record_call("wp_search_component", {"query": "q"}, ok=True, is_empty=True, data={"ok": True, "hits": []})
        )
        decisions.append(
            ctrl_osc.record_call("wp_inspect_element", {"selector": ".missing"}, ok=True, is_empty=True, data={"ok": True, "found": False})
        )
        if cycle == 1:
            assert "Strategiskifte" in decisions[-1].strategy_hint
            assert decisions[-1].allow_continue is True
    assert decisions[-1].allow_continue is False
    assert decisions[-1].breaker_reason == "anti_loop"

    # 4. 5 consecutive zero-progress failing/empty calls -> stagnation
    ctrl_stag = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS)
    for i in range(5):
        dec = ctrl_stag.record_call(
            "wp_search_component",
            {"query": f"miss-{i}"},
            ok=True,
            is_empty=True,
            data={"ok": True, "hits": []},
        )
        if i < 4:
            assert dec.allow_continue is True
        else:
            assert dec.allow_continue is False
            assert dec.breaker_reason == "stagnation"


def test_dynamic_controller_chunked_reads_and_override_locks() -> None:
    ctrl = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS)
    base_args = {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "path": "taxonomy-product_cat.php"}
    d0 = ctrl.record_call(
        "wp_read_theme_plugin_file",
        base_args,
        ok=True,
        data={"ok": True, "truncated": True, "next_offset": 8192},
        site_id="mock-shop",
    )
    assert d0.is_continuation_chunk is False
    assert d0.counted_as_progress is True

    # Up to 10 continuation chunks per file are free of read-slot charge
    for chunk_idx in range(1, 11):
        c_args = {**base_args, "offset": chunk_idx * 8192}
        assert ctrl.is_continuation_read("wp_read_theme_plugin_file", c_args, site_id="mock-shop") is True
        dc = ctrl.record_call(
            "wp_read_theme_plugin_file",
            c_args,
            ok=True,
            data={
                "ok": True,
                "truncated": chunk_idx < 10,
                "next_offset": (chunk_idx + 1) * 8192 if chunk_idx < 10 else None,
            },
            site_id="mock-shop",
        )
        assert dc.is_continuation_chunk is True
        assert dc.counted_as_progress is True

    # 11th chunk of the same file exceeds per-file continuation cap (10)
    assert ctrl.is_continuation_read("wp_read_theme_plugin_file", {**base_args, "offset": 90112}, site_id="mock-shop") is False

    # Override locks pin hard ceiling == effective base
    locked = DynamicLoopController("wp_file", override_locks={"calls"}, base_calls=2)
    assert locked.effective_max_calls == 2
    assert locked.hard_max_calls == 2
    for i in range(4):
        locked.record_call(f"tool_{i}", {"k": i}, ok=True, data={"ok": True})
    assert locked.maybe_extend("calls") is None


# ---------------------------------------------------------------------------
# 3. Replay of Oscar's 2026-12-02 Telegram Slider Scenario
# ---------------------------------------------------------------------------


def test_oscar_slider_scenario_extends_dynamically_past_16_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay the 2026-12-02 Telegram slider trace:
    2 InvalidToolArguments retries + 4-chunk large file read + discovery +
    workspace open wr-ebc788781bff + multi-file patch + preview/checks (>16 calls).
    """
    _setup_mock(tmp_path, monkeypatch)
    plan_id = "wr-ebc788781bff"
    site = "azom-se"
    executed: list[tuple[str, dict[str, Any]]] = []

    class _SliderFakeTools:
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
            executed.append((name, dict(arguments)))
            if arguments.get("bogus"):
                return ToolOutput({"ok": False, "error_class": "InvalidToolArguments", "hint": "Ta bort bogus"}, site_id=site)
            if name == "wp_theme_overview":
                return ToolOutput({"ok": True, "status": "overview", "site_id": site, "active_theme": "azom-child", "component_kind": "theme", "component_slug": "azom-child"}, site_id=site)
            if name == "wp_read_theme_plugin_file":
                off = int(arguments.get("offset") or 0)
                path = str(arguments.get("path") or "")
                trunc = path == "taxonomy-product_cat.php" and off < 24576
                return ToolOutput(
                    {
                        "ok": True,
                        "status": "read",
                        "site_id": site,
                        "path": path,
                        "content": f"// chunk offset={off} of {path}",
                        "truncated": trunc,
                        "next_offset": off + 8192 if trunc else None,
                    },
                    site_id=site,
                )
            if name == "wp_open_review_workspace":
                return ToolOutput({"ok": True, "status": "opened", "site_id": site, "plan_id": plan_id}, site_id=site)
            if name in {"wp_workspace_patch_file", "wp_workspace_apply_changes"}:
                return ToolOutput({"ok": True, "status": "patched", "site_id": site, "plan_id": plan_id, "path": arguments.get("path", "style.css")}, site_id=site)
            if name == "wp_preview_page":
                return ToolOutput(
                    {
                        "ok": True,
                        "status": "preview",
                        "site_id": site,
                        "plan_id": plan_id,
                        "preview_path": f"/wp/{site}/reviews/{plan_id}/preview",
                        "preview_html_ready": True,
                    },
                    site_id=site,
                )
            if name == "wp_workspace_run_checks":
                return ToolOutput({"ok": True, "status": "passed", "site_id": site, "plan_id": plan_id}, site_id=site)
            return ToolOutput({"ok": True, "status": "ok", "site_id": site}, site_id=site)

    seq = [
        # Discovery + 2 InvalidToolArguments retries
        _tc("wp_site_status", {"site_id": site}),
        _tc("wp_theme_overview", {"site_id": site, "slug": "azom-child"}),
        _tc("wp_list_component_tree", {"site_id": site, "kind": "theme", "slug": "azom-child", "bogus": 1}),
        _tc("wp_list_component_tree", {"site_id": site, "kind": "theme", "slug": "azom-child"}),
        _tc("wp_search_component", {"site_id": site, "kind": "theme", "slug": "azom-child", "query": "slider", "bogus": 2}),
        _tc("wp_search_component", {"site_id": site, "kind": "theme", "slug": "azom-child", "query": "slider"}),
        # 4-chunk read of large 36 KB file (only 1 read-slot charged, 3 free continuations!)
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "taxonomy-product_cat.php"}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "taxonomy-product_cat.php", "offset": 8192}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "taxonomy-product_cat.php", "offset": 16384}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "taxonomy-product_cat.php", "offset": 24576}),
        # Additional real discovery files & DOM checks bringing us to 15 main calls
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "functions.php"}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "style.css"}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "inc/slider.php"}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "assets/css/slider.css"}),
        _tc("wp_read_theme_plugin_file", {"site_id": site, "kind": "theme", "slug": "azom-child", "path": "assets/js/slider.js"}),
        _tc("wp_fetch_page_html", {"site_id": site, "path": "/produkt-kategori/carplay/"}),
        _tc("wp_inspect_element", {"site_id": site, "path": "/produkt-kategori/carplay/", "selector": ".azom-cat-slider"}),
        # Call 16: workspace opens right at the old 16/16 wall!
        _tc("wp_open_review_workspace", {"site_id": site, "kind": "theme", "slug": "azom-child", "summary": "Uppdatera kategorislider"}),
        # Calls 17..20: dynamic extension kicks in (16 -> 22) so authoring + preview + checks finish!
        _tc("wp_workspace_patch_file", {"site_id": site, "plan_id": plan_id, "path": "taxonomy-product_cat.php", "old_text": "a", "new_text": "b"}),
        _tc("wp_workspace_patch_file", {"site_id": site, "plan_id": plan_id, "path": "assets/css/slider.css", "old_text": "c", "new_text": "d"}),
        _tc("wp_preview_page", {"site_id": site, "plan_id": plan_id, "path": "/produkt-kategori/carplay/"}),
        _tc("wp_workspace_run_checks", {"site_id": site, "plan_id": plan_id}),
        f"Kategorislidern är uppdaterad och förhandsvisad i {plan_id}.",
    ]
    replies = iter(seq[1:])
    events: list[Any] = []

    @mark_event_consumer
    def on_progress(ev: Any) -> None:
        events.append(ev)

    res = run_bounded_file_tool_loop(
        seq[0],
        [{"role": "user", "content": "Bygg om slidern på produktkategorisidan i en sandbox"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:oscar-slider",
        tools=_SliderFakeTools(),  # type: ignore[arg-type]
        on_progress=on_progress,
        allow_wp_first=True,
    )

    assert res.handled is True
    assert res.stop_reason is None
    assert res.breaker_tripped is None
    assert res.calls == 20
    assert res.calls > FILE_LOOP_MAX_CALLS
    assert res.extensions_used >= 1
    assert res.effective_max_calls is not None and res.effective_max_calls >= 22
    assert res.recovery_retries == 2
    assert "workspace_opened" in res.extension_reasons
    assert "taxonomy-product_cat.php" in res.read_files
    assert "functions.php" in res.read_files
    assert res.theme_slug == "azom-child"
    assert any(n.startswith(f"workspace:{plan_id}") for n in res.discovery_notes)
    assert plan_id in res.content

    ext_events = [e for e in events if e.tool == "wp_loop_controller" and e.step_id.startswith("wp-budget-ext-")]
    assert len(ext_events) >= 1
    assert ext_events[0].step_total == 22
    assert "16 → 22" in (ext_events[0].outcome or "")


# ---------------------------------------------------------------------------
# 4. File Loop Integration: Override Locks, Anti-Loop, Pre-Clarify, Parallel Retries
# ---------------------------------------------------------------------------


def test_file_loop_override_lock_and_pre_clarify_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)

    class _OkTools:
        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop", "tool": name}, site_id="mock-shop")

    # 1. Monkeypatching FILE_LOOP_MAX_CALLS=2 locks calls ceiling to 2 (zero extension)
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_CALLS", 2)
    replies = iter([
        _tc("wp_theme_overview", {"site_id": "mock-shop", "slug": "azom-child"}),
        _tc("wp_list_products", {"site_id": "mock-shop"}),
        "Stannade vid monkeypatchad gräns 2.",
    ])
    res_locked = run_bounded_file_tool_loop(
        _tc("wp_site_status", {"site_id": "mock-shop"}),
        [{"role": "user", "content": "Kolla allt"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:lock-test",
        tools=_OkTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res_locked.calls == 2
    assert res_locked.extensions_used == 0
    assert res_locked.effective_max_calls == 2
    assert res_locked.stop_reason == "call_budget"

    # 2. read_only_only=True defaults to wp_file_pre_clarify (base 10, ext 4, hard 22)
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_CALLS", FILE_LOOP_MAX_CALLS)
    ro_seq = [
        _tc("wp_list_products", {"site_id": "mock-shop", "search": f"q{i}"})
        for i in range(25)
    ]
    ro_seq.append("Sammanfattning före clarify.")
    ro_iter = iter(ro_seq[1:])
    res_pre = run_bounded_file_tool_loop(
        ro_seq[0],
        [{"role": "user", "content": "Inspektera före clarify"}],
        complete=lambda _m: (next(ro_iter), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:pre-clarify",
        tools=_OkTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
        read_only_only=True,
    )
    assert res_pre.effective_max_calls == 22
    assert res_pre.calls == 22
    assert res_pre.extensions_used == 3
    assert res_pre.stop_reason == "call_budget"


def test_file_loop_anti_loop_and_stagnation_breakers_stop_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)

    class _FailTools:
        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            if name == "wp_inspect_element":
                return ToolOutput({"ok": False, "error_class": "InvalidTarget", "site_id": "mock-shop"}, site_id="mock-shop")
            if name == "wp_search_component":
                return ToolOutput({"ok": True, "hits": [], "site_id": "mock-shop"}, site_id="mock-shop")
            return ToolOutput({"ok": False, "error_class": "ToolFailed", "site_id": "mock-shop"}, site_id="mock-shop")

    # 1. 3 identical failing calls trip anti_loop well before 16!
    bad = _tc("wp_inspect_element", {"site_id": "mock-shop", "selector": ".ghost"})
    replies_anti = iter([bad, bad, "Sammanfattning efter loop-skydd."])
    res_anti = run_bounded_file_tool_loop(
        bad,
        [{"role": "user", "content": "Inspektera .ghost"}],
        complete=lambda _m: (next(replies_anti), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:anti-loop",
        tools=_FailTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res_anti.breaker_tripped == "anti_loop"
    assert res_anti.stop_reason == "anti_loop"
    assert res_anti.calls < 4
    assert res_anti.recovery_retries == 1

    # 2. 5 distinct empty searches trip stagnation well before 16!
    stag_seq = [
        _tc("wp_search_component", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "query": f"nope-{i}"})
        for i in range(5)
    ]
    stag_seq.append("Sammanfattning efter stagnation.")
    stag_iter = iter(stag_seq[1:])
    res_stag = run_bounded_file_tool_loop(
        stag_seq[0],
        [{"role": "user", "content": "Sök efter obefintlig kod"}],
        complete=lambda _m: (next(stag_iter), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:stag",
        tools=_FailTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res_stag.breaker_tripped == "stagnation"
    assert res_stag.stop_reason == "stagnation"
    assert res_stag.calls == 5

    # 3. Alternating A-B-A-B-A failing/empty oscillation trips anti_loop well before 16!
    osc_a = _tc("wp_search_component", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "query": "loop-a"})
    osc_b = _tc("wp_inspect_element", {"site_id": "mock-shop", "selector": ".loop-b"})
    osc_iter = iter([osc_b, osc_a, osc_b, osc_a, "Sammanfattning efter oscillation."])
    res_osc = run_bounded_file_tool_loop(
        osc_a,
        [{"role": "user", "content": "Oscillerande fel"}],
        complete=lambda _m: (next(osc_iter), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:osc",
        tools=_FailTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res_osc.breaker_tripped == "anti_loop"
    assert res_osc.stop_reason == "anti_loop"
    assert res_osc.calls <= 5


def test_file_loop_transient_read_retry_vs_mutating_no_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)

    class _TransientTools:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            self.seen.append(name)
            if name == "wp_read_theme_plugin_file" and len(self.seen) == 1:
                return ToolOutput({"ok": False, "error_class": "SshFailed", "site_id": "mock-shop"}, site_id="mock-shop")
            if name == "wp_workspace_patch_file":
                return ToolOutput({"ok": False, "error_class": "SshFailed", "site_id": "mock-shop"}, site_id="mock-shop")
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop", "path": "style.css"}, site_id="mock-shop")

    tools = _TransientTools()
    read_tc = _tc("wp_read_theme_plugin_file", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "path": "style.css"})
    patch_tc = _tc("wp_workspace_patch_file", {"site_id": "mock-shop", "plan_id": "wr-1234567890ab", "path": "style.css", "old_text": "a", "new_text": "b"})
    replies = iter([read_tc, patch_tc, "Klart."])
    res = run_bounded_file_tool_loop(
        read_tc,
        [{"role": "user", "content": "Läs och patcha style.css"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:transient",
        tools=tools,  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    # 1st read SshFailed -> recovered (0 calls, 1 recovery retry); 2nd read ok (1 call);
    # mutating patch SshFailed -> NEVER recovered (burns call #2, recovery_retries stays 1!)
    assert res.recovery_retries == 1
    assert res.calls == 2


def test_parallel_batch_recovery_updates_step_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)

    class _BatchFailOnce:
        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            if name == "wp_list_pages":
                return ToolOutput({"ok": False, "error_class": "InvalidToolArguments", "site_id": "mock-shop"}, site_id="mock-shop")
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop"}, site_id="mock-shop")

    events: list[Any] = []

    @mark_event_consumer
    def capture(ev: Any) -> None:
        events.append(ev)

    batch = (
        '<tool_calls>['
        '{"name":"wp_list_products","arguments":{"site_id":"mock-shop"}},'
        '{"name":"wp_list_pages","arguments":{"site_id":"mock-shop"}}'
        ']</tool_calls>'
    )
    res = run_bounded_file_tool_loop(
        batch,
        [{"role": "user", "content": "Lista parallellt"}],
        complete=lambda _m: ("Klart.", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:batch-retry",
        tools=_BatchFailOnce(),  # type: ignore[arg-type]
        on_progress=capture,
        allow_wp_first=True,
    )
    assert res.handled is True
    assert res.calls == 1
    assert res.recovery_retries == 1
    failed_pages = [e for e in events if e.tool == "wp_list_pages" and e.phase == "failed"]
    assert len(failed_pages) == 1
    assert failed_pages[0].retry_count == 1


# ---------------------------------------------------------------------------
# 5. Drift Loop Integration: Dynamic Extension, Recovery Retry, Anti-Loop & Override Lock
# ---------------------------------------------------------------------------


def test_drift_loop_dynamic_extension_recovery_anti_loop_and_override_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    assert WP_TOOL_MAX_CALLS == 3
    assert WP_TOOL_HARD_MAX_CALLS == 15
    assert FILE_LOOP_HARD_MAX_CALLS == 88
    assert len(WP_TOOL_GUIDE) <= 7000

    class _DriftTools:
        def __init__(self, *, fail_first_status: bool = False, always_fail: bool = False) -> None:
            self.fail_first_status = fail_first_status
            self.always_fail = always_fail
            self.count = 0

        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            self.count += 1
            if self.always_fail:
                return ToolOutput({"ok": False, "error_class": "InvalidTarget", "site_id": "mock-shop"}, site_id="mock-shop")
            if self.fail_first_status and name == "wp_site_status" and self.count == 1:
                return ToolOutput({"ok": False, "error_class": "SshFailed", "site_id": "mock-shop"}, site_id="mock-shop")
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop", "tool": name}, site_id="mock-shop")

    # 1. Dynamic extension past 3 base calls (1 transient recovery + 5 distinct drift calls)
    events: list[Any] = []

    @mark_event_consumer
    def on_prog(ev: Any) -> None:
        events.append(ev)

    drift_seq = [
        _tc("wp_site_status", {"site_id": "mock-shop"}),  # transient SshFailed -> recovered (0 calls)
        _tc("wp_site_status", {"site_id": "mock-shop"}),  # call 1
        _tc("wp_backup_status", {"site_id": "mock-shop"}),  # call 2
        _tc("wp_security_findings", {"site_id": "mock-shop"}),  # call 3 -> triggers extension 3 -> 5
        _tc("wp_list_open_operations", {"site_id": "mock-shop"}),  # call 4
        _tc("wp_bridge_health", {"site_id": "mock-shop"}),  # call 5
        "Alla 5 driftkontroller genomförda.",
    ]
    d_iter = iter(drift_seq[1:])
    res_ext = run_bounded_wp_tool_loop(
        drift_seq[0],
        [{"role": "user", "content": "Kör full driftcheck"}],
        complete=lambda _m: (next(d_iter), 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:drift-ext",
        tools=_DriftTools(fail_first_status=True),  # type: ignore[arg-type]
        wp_intent=True,
        on_progress=on_prog,
    )
    assert res_ext.handled is True
    assert res_ext.calls == 5
    assert res_ext.recovery_retries == 1
    assert res_ext.extensions_used == 1
    assert res_ext.effective_max_calls == 5
    assert any(e.tool == "wp_loop_controller" and e.step_id == "wp-budget-ext-1" for e in events)

    # 2. Drift loop anti-loop stop
    bad_drift = _tc("wp_site_status", {"site_id": "mock-shop"})
    anti_iter = iter([bad_drift, bad_drift, "Stoppad av loop-skydd."])
    res_anti = run_bounded_wp_tool_loop(
        bad_drift,
        [{"role": "user", "content": "Status"}],
        complete=lambda _m: (next(anti_iter), 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:drift-anti",
        tools=_DriftTools(always_fail=True),  # type: ignore[arg-type]
        wp_intent=True,
    )
    assert res_anti.breaker_tripped == "anti_loop"
    assert res_anti.stop_reason == "anti_loop"

    # 3. Override lock pins WP_TOOL_MAX_CALLS=2 with zero extension
    monkeypatch.setattr(agent_tools, "WP_TOOL_MAX_CALLS", 2)
    lock_iter = iter([
        _tc("wp_backup_status", {"site_id": "mock-shop"}),
        _tc("wp_security_findings", {"site_id": "mock-shop"}),
        "Stannade vid 2.",
    ])
    res_lock = run_bounded_wp_tool_loop(
        _tc("wp_site_status", {"site_id": "mock-shop"}),
        [{"role": "user", "content": "Status"}],
        complete=lambda _m: (next(lock_iter), 0.0),
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:drift-lock",
        tools=_DriftTools(),  # type: ignore[arg-type]
        wp_intent=True,
    )
    assert res_lock.calls == 2
    assert res_lock.extensions_used == 0
    assert res_lock.effective_max_calls == 2
    assert res_lock.stop_reason == "call_budget"


def test_require_action_anti_loop_preserves_live_status_board_terminal_line_and_atomic_extend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)

    # 1. Atomic maybe_extend: when ext_<dim> == 0, returning None must NOT mutate any other dimension
    custom_cfg = LoopProfileConfig(
        name="wp_file",
        base_calls=16,
        ext_calls=6,
        hard_calls=32,
        max_extensions=3,
        base_reads=10,
        ext_reads=0,
        hard_reads=20,
        base_tool_seconds=60.0,
        ext_tool_seconds=20.0,
        hard_tool_seconds=120.0,
    )
    ctrl = DynamicLoopController(custom_cfg, read_only_tools=READ_ONLY_TOOLS)
    for idx in range(4):
        ctrl.record_call(f"tool_{idx}", {"k": idx}, ok=True, data={"ok": True})
    assert ctrl.maybe_extend("reads") is None
    assert ctrl.effective_max_calls == 16
    assert ctrl.effective_max_reads == 10
    assert ctrl.effective_max_tool_seconds == 60.0
    assert ctrl.extensions_used == 0

    # 2. require_action=True anti-loop preserves LiveStatusBoard anti-loop terminal line without duplicate rows
    class _AlwaysInvalidTarget:
        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            return ToolOutput({"ok": False, "error_class": "InvalidTarget", "site_id": "mock-shop"}, site_id="mock-shop")

    board = LiveStatusBoard()
    seen_events: list[Any] = []

    @mark_event_consumer
    def on_progress(ev: Any) -> None:
        seen_events.append(ev)
        board.record(ev)

    bad = _tc("wp_inspect_element", {"site_id": "mock-shop", "selector": ".ghost"})
    replies = iter([bad, bad, "Sammanfattning efter loop-skydd."])
    res = run_bounded_file_tool_loop(
        bad,
        [{"role": "user", "content": "Ändra .ghost i en sandbox"}],
        complete=lambda _m: (next(replies), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:req-action-anti-loop",
        tools=_AlwaysInvalidTarget(),  # type: ignore[arg-type]
        on_progress=on_progress,
        allow_wp_first=True,
        require_action=True,
    )
    assert res.breaker_tripped == "anti_loop"
    assert res.stop_reason == "anti_loop"

    board.mark_finished()
    assert board.finished_ok is False
    assert (board.terminal_line or "").startswith("⚠️ Avbröts av loop-skydd")
    assert "WordPress-uppgiften är inte klar" not in (board.terminal_line or "")
    # No duplicate wp-file-breaker-* event emitted alongside wp-file-controller
    assert not any(ev.step_id.startswith("wp-file-breaker-") for ev in seen_events)
    ctrl_ev = board.events_by_id.get("wp-file-controller")
    assert ctrl_ev is not None
    assert ctrl_ev.phase == "failed"
    assert ctrl_ev.error_class == "anti_loop"
    assert ctrl_ev.label == "Loop-skydd aktiverat"


def test_dynamic_budget_scales_past_32_on_sustained_progress_and_sub_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Productive multi-step WP runs dynamically scale past 32 calls while stalls still stop at base cap."""
    _setup_mock(tmp_path, monkeypatch)

    # 1. Sub-budget extension triggers smoothly after 1 productive call following a prior extension
    sub_ctrl = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS)
    for i in range(4):
        sub_ctrl.record_call(f"tool_{i}", {"idx": i}, ok=True, data={"ok": True}, is_read_only=True)
    ext1 = sub_ctrl.maybe_extend("calls")
    assert ext1 is not None and ext1.new_max_calls == 22
    sub_ctrl.record_call("wp_search_component", {"query": "thankyou_kco"}, ok=True, data={"ok": True}, is_read_only=True)
    ext2 = sub_ctrl.maybe_extend("searches")
    assert ext2 is not None
    assert ext2.old_max_searches == 10
    assert ext2.new_max_searches == 12

    # 2. Full file-loop scales cleanly past the legacy 32-call wall on 44 distinct productive reads/searches
    class _DeepInspectTools:
        def execute(self, name: str, arguments: dict[str, Any], **_kw: Any) -> ToolOutput:
            return ToolOutput(
                {"ok": True, "site_id": "mock-staging", "hits": [{"line": 1, "excerpt": str(arguments.get("query") or "")}]},
                site_id="mock-staging",
            )

    calls = [
        _tc("wp_search_component", {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child", "query": f"hook_{i}"})
        if i % 3 == 0
        else _tc("wp_inspect_element", {"site_id": "mock-staging", "selector": f".sec-{i}"})
        for i in range(44)
    ]
    calls_iter = iter(calls[1:] + ["Djup kodgranskning slutförd efter alla 44 unika steg."])
    res_deep = run_bounded_file_tool_loop(
        calls[0],
        [{"role": "user", "content": "Granska hela kassa- och orderbekräftelseflödet på mock-staging"}],
        complete=lambda _m: (next(calls_iter), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:deep-44",
        tools=_DeepInspectTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
    )
    assert res_deep.handled is True
    assert res_deep.calls == 44
    assert res_deep.stop_reason is None
    assert res_deep.extensions_used >= 5
    assert res_deep.effective_max_calls >= 46

    # 3. Stalling / duplicate calls still fail to earn extensions above base cap (16)
    stall_ctrl = DynamicLoopController("wp_file", read_only_tools=READ_ONLY_TOOLS)
    for _i in range(16):
        # First call succeeds, remaining 15 repeat identical read -> calls_since_last_progress > 0 -> no extension
        stall_ctrl.record_call("wp_site_status", {"site_id": "mock-shop"}, ok=True, data={"ok": True}, is_read_only=True)
    assert stall_ctrl.maybe_extend("calls") is None
    assert stall_ctrl.effective_max_calls == 16


@pytest.mark.parametrize("clock", ["wall", "tool"])
def test_hard_timeout_counts_the_attempt_without_advertising_a_retry(clock):
    ctrl = DynamicLoopController("wp_drift", read_only_tools=READ_ONLY_TOOLS)
    limit = ctrl.hard_max_wall_seconds if clock == "wall" else ctrl.hard_max_tool_seconds
    assert limit is not None
    outcome = ctrl.record_call(
        "wp_list_sites",
        {},
        ok=False,
        error_class="UpstreamTimeout",
        is_read_only=True,
        wall_elapsed_s=limit if clock == "wall" else 0,
        tool_elapsed_s=limit if clock == "tool" else 0,
    )
    assert not outcome.allow_continue and outcome.breaker_reason == "time_budget"
    assert not outcome.counted_as_recovery and not outcome.is_transient_retry
    assert ctrl.recovery_retries_used == 0 and ctrl.total_attempts == 1
