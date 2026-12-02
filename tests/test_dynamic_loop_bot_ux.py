"""Tests for Phase 1 dynamic loop Bot Progress UX & Session Checkpoint layer."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent, wp_turn
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import (
    LiveStatusBoard,
    ProgressEvent,
    format_progress_line,
    mark_event_consumer,
)
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.telegram_transport import PerChatRateLimiter
from ecom_ops.bot.wp_session import (
    build_pending_wp_task,
    build_pre_clarify_snapshot,
    valid_pending_wp_task,
    valid_pre_clarify_snapshot,
)
from ecom_ops.wp_ops.agent_tools import ToolLoopResult, context_for_storage


def _fake_telegram_api(calls: list[tuple[str, dict]]):
    next_id = [500]

    def _api(_token: str, method: str, **params: object) -> dict:
        calls.append((method, dict(params)))
        if method == "sendMessage":
            next_id[0] += 1
            return {"ok": True, "result": {"message_id": next_id[0]}}
        return {"ok": True, "result": {}}

    return _api


def test_progress_event_budget_extended_to_sanitization_and_formatting() -> None:
    ok_ev = ProgressEvent(
        step_id="wp-budget-ext-1",
        tool="wp_loop_controller",
        label="Stegbudget utökad",
        phase="info",
        outcome="16 → 22",
        budget_extended_to=22,
    ).sanitized()
    assert ok_ev.budget_extended_to == 22
    assert format_progress_line(ok_ev) == "➕ Stegbudget utökad (16 → 22)"

    # Outcome with parenthetical context stays clean (no nested double parens)
    ctx_ev = ProgressEvent(
        step_id="wp-budget-ext-2",
        tool="wp_loop_controller",
        label="Stegbudget utökad",
        phase="info",
        outcome="16 → 22 (framsteg i arbetsyta)",
        budget_extended_to=22,
    )
    assert format_progress_line(ctx_ev) == "➕ Stegbudget utökad: 16 → 22 (framsteg i arbetsyta)"

    # Fallback formatting when only budget_extended_to is provided
    minimal_ev = ProgressEvent(
        step_id="wp-budget-ext-3",
        tool="wp_loop_controller",
        label="Stegbudget utökad",
        phase="info",
        budget_extended_to=28,
    )
    assert format_progress_line(minimal_ev) == "➕ Stegbudget utökad (→ 28)"

    # Invalid / out-of-range budget_extended_to sanitizes cleanly
    assert ProgressEvent(
        step_id="s1", tool="t", label="L", phase="info", budget_extended_to=0
    ).sanitized().budget_extended_to is None
    assert ProgressEvent(
        step_id="s1", tool="t", label="L", phase="info", budget_extended_to=-3
    ).sanitized().budget_extended_to is None
    assert ProgressEvent(
        step_id="s1", tool="t", label="L", phase="info", budget_extended_to=True  # type: ignore[arg-type]
    ).sanitized().budget_extended_to is None
    assert ProgressEvent(
        step_id="s1", tool="t", label="L", phase="info", budget_extended_to=5000
    ).sanitized().budget_extended_to == 999


def test_live_status_board_dynamic_step_total_growth_preserves_order_batches_and_retries() -> None:
    board = LiveStatusBoard(job_id="job99999", kind="read_turn", started_at=100.0)
    board.model_route = "chatgpt_oauth"

    # Parallel batch at steps 14 & 15 (step_total=16), step 15 with retry_count=2
    board.record(
        ProgressEvent(
            step_id="s-14",
            tool="wp_read_theme_plugin_file",
            label="Läser style.css",
            phase="completed",
            step_index=14,
            step_total=16,
            batch_id="batch-read",
            batch_size=2,
            outcome="läst",
        )
    )
    board.record(
        ProgressEvent(
            step_id="s-15",
            tool="wp_read_theme_plugin_file",
            label="Läser functions.php",
            phase="running",
            step_index=15,
            step_total=16,
            retry_count=2,
            batch_id="batch-read",
            batch_size=2,
            outcome="försöker igen",
        )
    )
    board.record(
        ProgressEvent(
            step_id="s-16",
            tool="wp_workspace_patch_file",
            label="Uppdaterar fil",
            phase="completed",
            step_index=16,
            step_total=16,
            outcome="patch sparad",
        )
    )
    assert board.effective_step_total == 16
    assert board.budget_extensions == 0

    # Budget expands dynamically 16 -> 22 via controller info event
    board.record(
        ProgressEvent(
            step_id="wp-budget-ext-1",
            tool="wp_loop_controller",
            label="Stegbudget utökad",
            phase="info",
            outcome="16 → 22",
            budget_extended_to=22,
        )
    )
    assert board.effective_step_total == 22
    assert board.budget_extensions == 1

    # Late completion of step 15 still carrying old step_total=16 must NOT regress back to /16
    board.record(
        ProgressEvent(
            step_id="s-15",
            tool="wp_read_theme_plugin_file",
            label="Läser functions.php",
            phase="completed",
            step_index=15,
            step_total=16,
            retry_count=2,
            batch_id="batch-read",
            batch_size=2,
            outcome="läst efter omförsök",
        )
    )

    # Next step arrives with expanded step_total=22 (must NOT double-count budget_extensions)
    board.record(
        ProgressEvent(
            step_id="s-17",
            tool="wp_preview_page",
            label="Förhandsvisning",
            phase="completed",
            step_index=17,
            step_total=22,
            outcome="wr-123456789abc klar",
        )
    )
    assert board.effective_step_total == 22
    assert board.budget_extensions == 1
    assert board.step_order == ["s-14", "s-15", "s-16", "wp-budget-ext-1", "s-17"]

    rendered = board.render(now=103.0)
    assert "[14/22]" in rendered
    assert "[15/22]" in rendered
    assert "[16/22]" in rendered
    assert "[17/22]" in rendered
    assert "/16]" not in rendered
    assert "⚡ Parallellt (2 verktyg)" in rendered
    assert "↻2" in rendered
    assert "➕ Stegbudget utökad (16 → 22)" in rendered

    # Second dynamic expansion directly via higher step_total (22 -> 28) without explicit ext event
    board.record(
        ProgressEvent(
            step_id="s-23",
            tool="wp_workspace_run_checks",
            label="Kör kontroller",
            phase="completed",
            step_index=23,
            step_total=28,
            outcome="alla gröna",
        )
    )
    assert board.effective_step_total == 28
    assert board.budget_extensions == 2
    rendered2 = board.render(now=105.0)
    assert "[15/28]" in rendered2
    assert "[16/28]" in rendered2
    assert "[17/28]" in rendered2
    assert "[23/28]" in rendered2
    assert "/22]" not in rendered2

    # Extra steps to trigger compact finished card (> 6 steps)
    board.record(
        ProgressEvent(
            step_id="s-24",
            tool="wp_list_pages",
            label="Sidlista",
            phase="completed",
            step_index=24,
            step_total=28,
            outcome="klar",
        )
    )
    board.mark_finished(ok=True, now=106.5)
    assert board.finished_ok is True
    finished = board.render(now=106.5)
    assert "✓ Svar klart" in finished
    assert "7 steg" in finished
    assert "1 parallell" in finished
    assert "↻2" in finished
    assert "➕ Stegbudget utökad (16 → 22)" in finished


def test_live_status_board_new_loop_phase_does_not_rewrite_prior_prefetch_totals() -> None:
    board = LiveStatusBoard(job_id="job-phase", kind="read_turn", started_at=10.0)
    board.record(
        ProgressEvent(
            step_id="prefetch-1",
            tool="lookup_order",
            label="Order 1001",
            phase="completed",
            step_index=1,
            step_total=3,
            outcome="klar",
        )
    )
    # New independent loop starts at step 1/16
    board.record(
        ProgressEvent(
            step_id="wp-1",
            tool="wp_list_products",
            label="Produktlista",
            phase="completed",
            step_index=1,
            step_total=16,
            outcome="5 produkter",
        )
    )
    assert board.effective_step_total == 16
    assert board.budget_extensions == 0
    rendered = board.render(now=11.0)
    assert "[1/3] Order 1001" in rendered
    assert "[1/16] Produktlista" in rendered


@pytest.mark.parametrize(
    ("step_id", "label", "detail", "outcome", "error_class"),
    [
        ("wp-file-controller", "Loop-skydd", None, "stagnation: upprepade samma läsning", None),
        ("wp-file-controller", "Uppgiften avbruten", "anti_loop", "Inga framsteg", None),
        ("wp-loop-guard", "Avbröt loop", None, "oscillation detekterad", "AntiLoop"),
        ("wp-file-controller", "Uppgiften stoppad", None, "Stoppad av loop-skydd", None),
    ],
)
def test_live_status_board_anti_loop_vs_normal_incomplete_finished_cards(
    step_id: str,
    label: str,
    detail: str | None,
    outcome: str,
    error_class: str | None,
) -> None:
    board = LiveStatusBoard(job_id="job-loop", kind="read_turn", started_at=50.0)
    board.record(
        ProgressEvent(
            step_id="s-1",
            tool="wp_read_theme_plugin_file",
            label="Läser style.css",
            phase="completed",
            step_index=1,
            step_total=16,
            outcome="läst",
        )
    )
    board.record(
        ProgressEvent(
            step_id=step_id,
            tool="wp_loop_controller",
            label=label,
            phase="failed",
            detail=detail,
            outcome=outcome,
            error_class=error_class,
        )
    )
    board.mark_finished(ok=True, now=54.2)
    assert board.finished_ok is False
    assert board.terminal_line == "⚠️ Avbröts av loop-skydd · 4.2s"
    assert "⚠️ Avbröts av loop-skydd · 4.2s" in board.render(now=54.2)
    assert "✓ Svar klart" not in board.render(now=54.2)


def test_live_status_board_preserves_normal_incomplete_and_success_lines() -> None:
    incomplete_board = LiveStatusBoard(job_id="job-inc", kind="read_turn", started_at=10.0)
    incomplete_board.record(
        ProgressEvent(
            step_id="wp-file-controller",
            tool="wp_loop_controller",
            label="Uppgiften inte klar",
            phase="failed",
            outcome="Nästa: Rendera en förhandsvisning av det sparade sidutkastet.",
        )
    )
    incomplete_board.mark_finished(ok=True, now=13.0)
    assert incomplete_board.finished_ok is False
    assert incomplete_board.terminal_line == "⚠️ WordPress-uppgiften är inte klar · 3.0s"

    # Budget extension info event alone MUST NOT mark board failed
    ok_board = LiveStatusBoard(job_id="job-ok", kind="read_turn", started_at=10.0)
    ok_board.record(
        ProgressEvent(
            step_id="wp-budget-ext-1",
            tool="wp_loop_controller",
            label="Stegbudget utökad",
            phase="info",
            outcome="16 → 22",
            budget_extended_to=22,
        )
    )
    ok_board.mark_finished(ok=True, now=12.5)
    assert ok_board.finished_ok is True
    assert ok_board.terminal_line.startswith("✓ Svar klart")


def test_live_telegram_turn_controller_events_urgent_and_status_lines_aligned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(bot_main, "_api", _fake_telegram_api(calls))

    store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    with store._connection() as conn:
        now = time.time()
        conn.execute(
            "INSERT INTO bot_jobs(job_id,task_id,conversation_id,chat_id,kind,payload_json,"
            "state,sequence,created_at,updated_at) VALUES('job-ctrl','job-ctrl',"
            "'telegram:1','1','read_turn','{}','running',1,?,?)",
            (now, now),
        )

    turn = bot_main._LiveTelegramTurn(
        "tok",
        1,
        job_store=store,
        job_id="job-ctrl",
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn.timer.cancel()

    # Step 1 flushes immediately (first step)
    turn.on_progress(
        ProgressEvent(
            step_id="s-1",
            tool="wp_read_theme_plugin_file",
            label="Läser fil",
            phase="started",
            step_index=1,
            step_total=16,
        )
    )
    assert len(store.events("job-ctrl", limit=10)) == 1

    # Immediate controller budget-extension info event MUST flush inside the 1.5s throttle window!
    turn.on_progress(
        ProgressEvent(
            step_id="wp-budget-ext-1",
            tool="wp_loop_controller",
            label="Stegbudget utökad",
            phase="info",
            outcome="16 → 22",
            budget_extended_to=22,
        )
    )
    events_after_ext = store.events("job-ctrl", limit=10)
    assert len(events_after_ext) == 2
    assert "Stegbudget utökad" in events_after_ext[-1]["summary"]
    assert "16 → 22" in events_after_ext[-1]["summary"]

    # Immediate anti-loop controller failure also flushes immediately
    turn.on_progress(
        ProgressEvent(
            step_id="wp-file-controller",
            tool="wp_loop_controller",
            label="Loop-skydd",
            phase="failed",
            outcome="anti_loop: upprepat verktygsanrop",
        )
    )
    events_after_stop = store.events("job-ctrl", limit=10)
    assert len(events_after_stop) == 3
    assert "Loop-skydd" in events_after_stop[-1]["summary"]

    # finish(ok=True) MUST NOT append misleading "✓ Svar klart" when board.finished_ok is False
    turn.finish(BotReply(text="Avbröts av loop-skydd."), ok=True)
    assert turn.board.finished_ok is False
    assert "✓ Svar klart" not in turn.status_lines
    assert turn.status_lines[-1].startswith("⚠️ Avbröts av loop-skydd")


@pytest.mark.parametrize(
    "reason",
    [
        "time_budget",
        "call_budget",
        "wall_budget",
        "incomplete",
        "cancelled",
        "anti_loop",
        "stagnation",
        "model_error",
        "",
    ],
)
def test_wp_session_valid_stop_reasons_and_unknown_dropped(reason: str) -> None:
    task = build_pending_wp_task(site_id="mock-shop", stop_reason=reason)
    assert task is not None
    assert task["stop_reason"] == reason
    validated = valid_pending_wp_task(task, site_id="mock-shop")
    assert validated is not None
    assert validated["stop_reason"] == reason

    bad = build_pending_wp_task(site_id="mock-shop", stop_reason="unknown_reason")
    assert bad is not None
    assert bad["stop_reason"] is None


def test_wp_session_discovery_fields_bounds_sanitization_and_legacy_compat() -> None:
    raw_files = [
        "./templates\\taxonomy-product_cat.php",
        "templates/taxonomy-product_cat.php",  # duplicate after normalization
        "../wp-config.php",  # traversal -> dropped
        "/etc/passwd",  # absolute -> dropped
        "C:\\Windows\\win.ini",  # drive letter -> dropped
        "<b>style.css</b>",  # HTML -> dropped
        "users/anna@realshop.se.php",  # PII -> dropped
        "x" * 121 + ".php",  # > 120 chars -> dropped
        *[f"inc/file_{i}.php" for i in range(15)],  # bounded to tail 12
    ]
    raw_notes = [
        "<b>taxonomy-product_cat.php</b> (36 KB, archive template)",
        "Kund anna@realshop.se klagade på knappen",  # PII email -> dropped
        "Ring +46 70 123 45 67 för detaljer",  # PII phone -> dropped
        "Personnummer 19900101-1234",  # PII SSN -> dropped
        "<script>alert(1)</script>",  # stripped to "alert(1)" -> wait, check non-HTML clean
        "Note with " + ("a" * 200),  # clipped to 160 chars
        *[f"Finding {i}: template hook active" for i in range(10)],  # bounded to tail 8
    ]

    snap = build_pre_clarify_snapshot(
        site_id="mock-shop",
        product_id=501,
        theme_slug="azom-child",
        read_files=raw_files,
        discovery_notes=raw_notes,
    )
    assert snap is not None
    assert snap["theme_slug"] == "azom-child"
    assert len(snap["read_files"]) == 12
    assert snap["read_files"][-1] == "inc/file_14.php"
    assert all(".." not in p and not p.startswith("/") and "<" not in p for p in snap["read_files"])
    assert all("anna@realshop.se" not in p for p in snap["read_files"])
    assert all(len(p) <= 120 for p in snap["read_files"])

    assert len(snap["discovery_notes"]) == 8
    assert all(len(n) <= 160 for n in snap["discovery_notes"])
    assert all(
        "<" not in n and ">" not in n and "anna@realshop.se" not in n and "19900101-1234" not in n
        for n in snap["discovery_notes"]
    )

    valid_snap = valid_pre_clarify_snapshot(snap, site_id="mock-shop")
    assert valid_snap is not None
    assert valid_snap["theme_slug"] == "azom-child"
    assert valid_snap["read_files"] == snap["read_files"]
    assert valid_snap["discovery_notes"] == snap["discovery_notes"]

    # Specific HTML stripping + normalization check without overflow eviction
    small_snap = build_pre_clarify_snapshot(
        site_id="mock-shop",
        theme_slug="azom-child",
        read_files=["./woocommerce\\archive-product.php", "style.css"],
        discovery_notes=["<b>archive-product.php</b> 36 KB", "<b>anna@realshop.se</b>", "Note " + "z" * 180],
    )
    assert small_snap is not None
    assert small_snap["read_files"] == ["woocommerce/archive-product.php", "style.css"]
    assert small_snap["discovery_notes"][0] == "archive-product.php 36 KB"
    assert len(small_snap["discovery_notes"]) == 2
    assert len(small_snap["discovery_notes"][1]) == 160

    # Invalid theme slugs are dropped to None
    for bad_slug in ("../etc", "a/b", "<b>bad</b>", "a" * 81, "anna@realshop.se", ""):
        s = build_pre_clarify_snapshot(site_id="mock-shop", theme_slug=bad_slug)
        assert s is not None and s["theme_slug"] is None

    # pending_wp_task supports the exact same discovery fields
    task = build_pending_wp_task(
        site_id="mock-shop",
        stop_reason="anti_loop",
        theme_slug="azom-child",
        read_files=["./templates/taxonomy-product_cat.php", "../secret.php"],
        discovery_notes=["<i>taxonomy-product_cat.php</i> (36 KB)", "Ring 070-123 45 67"],
    )
    assert task is not None
    assert task["stop_reason"] == "anti_loop"
    assert task["theme_slug"] == "azom-child"
    assert task["read_files"] == ["templates/taxonomy-product_cat.php"]
    assert task["discovery_notes"] == ["taxonomy-product_cat.php (36 KB)"]

    valid_task = valid_pending_wp_task(task, site_id="mock-shop")
    assert valid_task is not None
    assert valid_task["theme_slug"] == "azom-child"
    assert valid_task["read_files"] == ["templates/taxonomy-product_cat.php"]
    assert valid_task["discovery_notes"] == ["taxonomy-product_cat.php (36 KB)"]

    # Legacy snapshots & checkpoints missing new keys validate cleanly
    legacy_snap = {
        "site_id": "mock-shop",
        "product_id": "501",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    val_legacy_snap = valid_pre_clarify_snapshot(legacy_snap, site_id="mock-shop")
    assert val_legacy_snap is not None
    assert val_legacy_snap["theme_slug"] is None
    assert val_legacy_snap["read_files"] == []
    assert val_legacy_snap["discovery_notes"] == []

    legacy_task = {
        "site_id": "mock-shop",
        "prompt_mode": "chat_wp_file",
        "needs_sandbox": False,
        "last_tool": "wp_get_product",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    val_legacy_task = valid_pending_wp_task(legacy_task, site_id="mock-shop")
    assert val_legacy_task is not None
    assert val_legacy_task["theme_slug"] is None
    assert val_legacy_task["read_files"] == []
    assert val_legacy_task["discovery_notes"] == []


def _tc(name: str, args: dict[str, Any] | None = None) -> str:
    return f'<tool_call>{json.dumps({"name": name, "arguments": args or {}}, ensure_ascii=False)}</tool_call>'


def test_fast_read_loop_dynamic_extension_and_override_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 7 distinct forward order lookups: extends 5 -> 8 automatically
    seen_ids: list[str] = []

    def fake_fulfill(raw_call: str, **_kw: Any) -> tuple[str, int | None]:
        parsed = chat_agent._parse_model_tool_call(raw_call)
        assert parsed is not None
        oid = str(parsed[1].get("order_id") or "")
        seen_ids.append(oid)
        return f"Order #{oid}\nStatus: processing", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fake_fulfill)

    turns = iter(
        [
            *(_tc("lookup_order", {"order_id": str(1000 + i)}) for i in range(1, 8)),
            "Alla 7 ordrar hämtade.",
        ]
    )
    events: list[ProgressEvent] = []
    board = LiveStatusBoard(job_id="fast-ext", kind="read_turn", started_at=10.0)

    @mark_event_consumer
    def on_progress(ev: ProgressEvent) -> None:
        events.append(ev)
        board.record(ev)

    metrics: dict[str, Any] = {}
    text, _cost, _shown = chat_agent._run_fast_read_loop(
        messages=[{"role": "user", "content": "Kolla 7 ordrar"}],
        tool_bits=[],
        complete_fast=lambda _m: (next(turns), 0.0),
        domain="azom.se",
        offset=0,
        on_progress=on_progress,
        on_text_reset=None,
        started_at=time.monotonic(),
        metrics_out=metrics,
    )
    assert text == "Alla 7 ordrar hämtade."
    assert len(seen_ids) == 7
    assert metrics["calls"] == 7
    assert metrics["extensions_used"] == 1
    assert metrics["effective_max_calls"] == 8
    ext_events = [e for e in events if e.tool == "wp_loop_controller" and e.budget_extended_to == 8]
    assert len(ext_events) == 1
    assert board.effective_step_total == 8
    assert board.budget_extensions == 1
    rendered = board.render(now=12.0)
    assert "[7/8]" in rendered
    assert "/5]" not in rendered
    assert "➕ Stegbudget utökad" in rendered

    # Monkeypatched _READ_LOOP_MAX_CALLS=2 locks calls at 2 (no dynamic extension)
    monkeypatch.setattr(chat_agent, "_READ_LOOP_MAX_CALLS", 2)
    seen_locked: list[str] = []
    locked_events: list[ProgressEvent] = []

    @mark_event_consumer
    def on_locked(ev: ProgressEvent) -> None:
        locked_events.append(ev)

    monkeypatch.setattr(
        chat_agent,
        "_fulfill_model_tool_call",
        lambda raw_call, **_kw: (seen_locked.append(raw_call) or "Order #1001\nStatus: completed", None),
    )
    locked_turns = iter(
        [
            _tc("lookup_order", {"order_id": "2001"}),
            _tc("lookup_order", {"order_id": "2002"}),
            _tc("lookup_order", {"order_id": "2003"}),
        ]
    )
    chat_agent._run_fast_read_loop(
        messages=[{"role": "user", "content": "Kolla ordrar"}],
        tool_bits=[],
        complete_fast=lambda _m: (next(locked_turns), 0.0),
        domain="azom.se",
        offset=0,
        on_progress=on_locked,
        on_text_reset=None,
        started_at=time.monotonic(),
    )
    assert len(seen_locked) == 2
    limit_ev = [e for e in locked_events if e.step_id == "read-loop-max-calls"]
    assert len(limit_ev) == 1
    assert "2 läsningar" in (limit_ev[0].outcome or "")


def test_fast_read_loop_anti_loop_breaker_trips_and_marks_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        chat_agent,
        "_fulfill_model_tool_call",
        lambda _raw, **_kw: ("Order #1001\nStatus: processing", None),
    )
    events: list[ProgressEvent] = []
    board = LiveStatusBoard(job_id="fast-loop", kind="read_turn", started_at=20.0)

    @mark_event_consumer
    def on_progress(ev: ProgressEvent) -> None:
        events.append(ev)
        board.record(ev)

    metrics: dict[str, Any] = {}
    calls_n = {"n": 0}

    def repeat_same(_msgs: list[dict[str, str]]) -> tuple[str, float]:
        calls_n["n"] += 1
        return _tc("lookup_order", {"order_id": "1001"}), 0.0

    text, _cost, _shown = chat_agent._run_fast_read_loop(
        messages=[{"role": "user", "content": "Kolla 1001"}],
        tool_bits=[],
        complete_fast=repeat_same,
        domain="azom.se",
        offset=0,
        on_progress=on_progress,
        on_text_reset=None,
        started_at=time.monotonic(),
        metrics_out=metrics,
    )
    assert "1001" in text
    assert calls_n["n"] == 3  # stopped on 3rd identical call instead of burning all 5
    assert metrics["breaker_tripped"] == "anti_loop"
    board.mark_finished(ok=True, now=22.5)
    assert board.finished_ok is False
    assert board.terminal_line == "⚠️ Avbröts av loop-skydd · 2.5s"


def test_non_wp_read_loop_dynamic_extension_and_anti_loop_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []

    def fake_fulfill(raw_call: str, **_kw: Any) -> tuple[str, int | None]:
        parsed = chat_agent._parse_model_tool_call(raw_call)
        assert parsed is not None
        tname, targs = parsed
        q = str(targs.get("query") or "")
        executed.append(f"{tname}:{q}")
        return json.dumps({"ok": True, "provenance": "mock", "hits_count": 2, "content": f"Träff {q}"}), None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fake_fulfill)

    # 4 distinct web_search calls: base web cap is 3, dynamic extension raises 3 -> 4 (total 8 -> 11)
    turns = iter(
        [
            _tc("web_search", {"query": "q2"}),
            _tc("web_search", {"query": "q3"}),
            _tc("web_search", {"query": "q4"}),
            "Sammanställt svar efter 4 sökningar.",
        ]
    )
    events: list[ProgressEvent] = []
    board = LiveStatusBoard(job_id="nonwp-ext", kind="read_turn", started_at=30.0)

    @mark_event_consumer
    def on_progress(ev: ProgressEvent) -> None:
        events.append(ev)
        board.record(ev)

    metrics: dict[str, Any] = {}
    text, _cost, _shown, _rid = chat_agent._run_non_wp_read_loop(
        initial_content=_tc("web_search", {"query": "q1"}),
        messages=[{"role": "user", "content": "Sök 4 ämnen"}],
        complete_synth=lambda _m: (next(turns), 0.0),
        domain=None,
        offset=0,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:nonwp-1",
        on_progress=on_progress,
        clear_stream=None,
        on_checkpoint=None,
        taint=None,
        on_enqueue=None,
        metrics_out=metrics,
    )
    assert "Sammanställt svar" in text
    assert len(executed) == 4
    assert metrics["calls"] == 4
    assert metrics["extensions_used"] == 1
    assert any(e.tool == "wp_loop_controller" and e.budget_extended_to == 11 for e in events)
    assert all(e.step_total is not None for e in events if e.tool == "web_search")
    assert "[4/11]" in board.render(now=32.0)

    # Anti-loop breaker in _run_non_wp_read_loop on repeated failing search
    monkeypatch.setattr(
        chat_agent,
        "_fulfill_model_tool_call",
        lambda _raw, **_kw: (json.dumps({"ok": False, "error": "search failed"}), None),
    )
    loop_events: list[ProgressEvent] = []
    loop_board = LiveStatusBoard(job_id="nonwp-loop", kind="read_turn", started_at=40.0)

    @mark_event_consumer
    def on_loop_progress(ev: ProgressEvent) -> None:
        loop_events.append(ev)
        loop_board.record(ev)

    synth_calls = {"n": 0}

    def fake_synth(msgs: list[dict[str, Any]], *, tools: Any = None) -> tuple[str, float]:
        del msgs
        synth_calls["n"] += 1
        if tools == []:
            return "Sammanfattning efter loop-skydd.", 0.0
        return _tc("web_search", {"query": "broken"}), 0.0

    loop_metrics: dict[str, Any] = {}
    loop_text, _c, _s, _r = chat_agent._run_non_wp_read_loop(
        initial_content=_tc("web_search", {"query": "broken"}),
        messages=[{"role": "user", "content": "Sök trasig"}],
        complete_synth=fake_synth,
        domain=None,
        offset=0,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:nonwp-2",
        on_progress=on_loop_progress,
        clear_stream=None,
        on_checkpoint=None,
        taint=None,
        on_enqueue=None,
        metrics_out=loop_metrics,
    )
    assert "loop-skydd" in loop_text.lower() or "Sammanfattning" in loop_text
    assert loop_metrics["breaker_tripped"] == "anti_loop"
    loop_board.mark_finished(ok=True, now=43.0)
    assert loop_board.finished_ok is False
    assert loop_board.terminal_line == "⚠️ Avbröts av loop-skydd · 3.0s"


def test_wp_turn_pre_clarify_profile_handoff_outcome_metrics_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-key")

    ctx = context_for_storage(
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        site_id="mock-shop",
        operation_ids=(),
    )
    state_t2 = wp_turn.prepare_wp_turn(
        user_message="Gör om kategorisidan för mock-shop",
        session={"wp_ops_context": ctx},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=chat_agent.CASES_INTENT_RE,
        marketing_intent_re=chat_agent.MARKETING_INTENT_RE,
    )

    seen_profiles: list[str | None] = []

    def fake_file_loop_t2(
        content: str,
        messages: list[dict[str, Any]],
        *,
        read_only_only: bool = False,
        loop_profile: str | None = None,
        **_kw: Any,
    ) -> ToolLoopResult:
        del content, messages
        assert read_only_only is True
        seen_profiles.append(loop_profile)
        return ToolLoopResult(
            handled=True,
            content="Läste kategorimallen.",
            results=[{"ok": True, "tool": "wp_read_theme_plugin_file", "path": "templates/taxonomy-product_cat.php"}],
            site_id="mock-shop",
            operation_ids=(),
            calls=4,
            tool_seconds=1.2,
            followup_cost_usd=0.0,
            model_error=False,
            completed_tools=("wp_theme_overview", "wp_read_theme_plugin_file"),
            effective_max_calls=8,
            extensions_used=0,
            extension_reasons=(),
            recovery_retries=1,
            breaker_tripped=None,
            read_files=("templates/taxonomy-product_cat.php", "style.css"),
            theme_slug="azom-child",
            discovery_notes=("templates/taxonomy-product_cat.php (36 KB)",),
        )

    outcome_t2 = wp_turn.dispatch_wp_tool_loop(
        content=_tc("wp_read_theme_plugin_file", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "path": "templates/taxonomy-product_cat.php"}),
        messages=[{"role": "user", "content": "Gör om kategorisidan"}],
        state=state_t2,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        site="azom",
        session_max_tokens=1000,
        session_think_effort=None,
        complete_stream=lambda _m, **_k: ("ok", 0.0),
        run_file_loop_fn=fake_file_loop_t2,
        run_wp_loop_fn=lambda *_a, **_k: None,
        before_tool=lambda: [],
        telemetry=chat_agent.default_telemetry,
        provenance="mock",
        read_only_only=True,
    )
    assert seen_profiles == ["wp_file_pre_clarify"]
    assert outcome_t2.effective_max_calls == 8
    assert outcome_t2.recovery_retries == 1
    assert outcome_t2.wp_ops_context is not None
    snap = outcome_t2.wp_ops_context["pre_clarify_snapshot"]
    assert snap["theme_slug"] == "azom-child"
    assert snap["read_files"] == ["templates/taxonomy-product_cat.php", "style.css"]
    assert snap["discovery_notes"] == ["templates/taxonomy-product_cat.php (36 KB)"]

    # Turn 3 prompt context renders theme_slug, read_files, and discovery_notes
    state_t3 = wp_turn.prepare_wp_turn(
        user_message="Kör vidare på kategorisidan",
        session={"wp_ops_context": outcome_t2.wp_ops_context},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        image_paths=None,
        clarification_context="Använd modern kortlayout",
        extract_order_id=lambda _t: None,
        cases_intent_re=chat_agent.CASES_INTENT_RE,
        marketing_intent_re=chat_agent.MARKETING_INTENT_RE,
    )
    ctx_block = wp_turn.append_wp_context_blocks("", state_t3)
    assert "Pre-clarify discovery snapshot" in ctx_block
    assert "theme_slug=azom-child" in ctx_block
    assert "read_files=templates/taxonomy-product_cat.php,style.css" in ctx_block
    assert "discovery_notes=templates/taxonomy-product_cat.php (36 KB)" in ctx_block

    # Turn 3 hits a budget/anti-loop stop -> carries discovery fields forward into pending_wp_task
    def fake_file_loop_t3(
        content: str,
        messages: list[dict[str, Any]],
        **_kw: Any,
    ) -> ToolLoopResult:
        del content, messages
        return ToolLoopResult(
            handled=True,
            content="Pausad efter utökad budget.",
            results=[{"ok": True, "tool": "wp_open_review_workspace", "plan_id": "wr-1234567890ab"}],
            site_id="mock-shop",
            operation_ids=(),
            calls=22,
            tool_seconds=18.0,
            followup_cost_usd=0.0,
            model_error=False,
            stop_reason="call_budget",
            completed_tools=("wp_open_review_workspace",),
            effective_max_calls=22,
            extensions_used=1,
            extension_reasons=("workspace_opened",),
            recovery_retries=2,
            breaker_tripped=None,
            read_files=("functions.php",),
            theme_slug=None,
            discovery_notes=("workspace wr-1234567890ab opened",),
        )

    outcome_t3 = wp_turn.dispatch_wp_tool_loop(
        content=_tc("wp_open_review_workspace", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Kategorisida"}),
        messages=[{"role": "user", "content": "Kör vidare på kategorisidan"}],
        state=state_t3,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        site="azom",
        session_max_tokens=1000,
        session_think_effort=None,
        complete_stream=lambda _m, **_k: ("ok", 0.0),
        run_file_loop_fn=fake_file_loop_t3,
        run_wp_loop_fn=lambda *_a, **_k: None,
        before_tool=lambda: [],
        telemetry=chat_agent.default_telemetry,
        provenance="mock",
        read_only_only=False,
        require_action=True,
    )
    assert outcome_t3.stop_reason == "call_budget"
    assert outcome_t3.effective_max_calls == 22
    assert outcome_t3.extensions_used == 1
    assert outcome_t3.extension_reasons == ("workspace_opened",)
    assert outcome_t3.recovery_retries == 2
    assert outcome_t3.wp_ops_context is not None
    ptask = outcome_t3.wp_ops_context["pending_wp_task"]
    assert ptask["theme_slug"] == "azom-child"
    assert ptask["read_files"] == ["templates/taxonomy-product_cat.php", "style.css", "functions.php"]
    assert "templates/taxonomy-product_cat.php (36 KB)" in ptask["discovery_notes"]
    assert "workspace wr-1234567890ab opened" in ptask["discovery_notes"]

    # Turn 4 continuation renders Resumable WP checkpoint with carried-forward discovery fields
    state_t4 = wp_turn.prepare_wp_turn(
        user_message="fortsätt",
        session={"wp_ops_context": outcome_t3.wp_ops_context},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=chat_agent.CASES_INTENT_RE,
        marketing_intent_re=chat_agent.MARKETING_INTENT_RE,
    )
    t4_block = wp_turn.append_wp_context_blocks("", state_t4)
    assert "Resumable WP checkpoint" in t4_block
    assert "theme_slug=azom-child" in t4_block
    assert "read_files=templates/taxonomy-product_cat.php,style.css,functions.php" in t4_block

    # Verify llm_telegram_chat telemetry logs controller metrics + non_wp_tool_calls
    recorded_telemetry: list[dict[str, Any]] = []

    class _SpyTelemetry:
        def within_budget(self, cap: float) -> bool:
            del cap
            return True

        def sum_cost_usd(self) -> float:
            return 0.0

        def record(self, **kwargs: Any) -> None:
            recorded_telemetry.append(kwargs)

    router = SimpleNamespace(
        any_configured=lambda: True,
        has_route_outside_openrouter_budget=lambda: True,
        preferred_route_id=lambda: "chatgpt_oauth",
    )
    monkeypatch.setattr(chat_agent, "get_model_router", lambda: router)
    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda *_a, **_kw: (_tc("wp_open_review_workspace", {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Test"}), 0.0),
    )
    monkeypatch.setattr(chat_agent, "run_bounded_file_tool_loop", fake_file_loop_t3)

    res = chat_agent.run_chat(
        "Uppdatera kategorisidan i mock-shop",
        session={"wp_ops_context": outcome_t2.wp_ops_context},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:phase2-handoff",
        clarification_confirmed=True,
        clarification_context="Modern layout",
        telemetry=_SpyTelemetry(),
    )
    assert res.wp_ops_context is not None
    assert "pre_clarify_snapshot" not in res.wp_ops_context
    assert res.wp_ops_context["pending_wp_task"]["theme_slug"] == "azom-child"
    assert "templates/taxonomy-product_cat.php" in res.wp_ops_context["pending_wp_task"]["read_files"]

    chat_tel = [r for r in recorded_telemetry if r.get("action") == "llm_telegram_chat"]
    assert len(chat_tel) == 1
    meta = chat_tel[0]["meta"]
    assert meta["wp_tool_calls"] == 22
    assert meta["wp_stop_reason"] == "call_budget"
    assert meta["wp_budget_extensions"] == 1
    assert meta["wp_effective_max_calls"] == 22
    assert meta["wp_recovery_retries"] == 2
    assert meta["wp_breaker_tripped"] == ""
    assert meta["non_wp_tool_calls"] == 0
