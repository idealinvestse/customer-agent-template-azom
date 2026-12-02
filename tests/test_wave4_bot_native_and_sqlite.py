"""Wave 4 tests: daemon read sessions, resumable WP checkpoints, compact status, and native tool parity."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops import llm
from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent, wp_turn
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import LiveStatusBoard, ProgressEvent
from ecom_ops.model_router.base import ModelRequest, ModelResult, RouteCapabilities
from ecom_ops.model_router.router import ModelRouter
from ecom_ops.research.models import ResearchSpec
from ecom_ops.research.store import ResearchStore
from ecom_ops.research.tools import RESEARCH_TOOL_NAMES
from ecom_ops.research.worker import ResearchWorkerPool
from ecom_ops.telemetry import Telemetry

# ---------------------------------------------------------------------------
# 1. Opt-in daemon_read_session() on TelegramJobStore & ResearchStore
# ---------------------------------------------------------------------------


def test_telegram_job_store_daemon_read_session_reuses_and_closes_ro_conn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "telegram_jobs.sqlite3"
    store = TelegramJobStore(path=db_path)

    ro_connects = 0
    rw_calls = 0
    orig_connect = sqlite3.connect
    orig_conn = store._connection

    def _spy_connect(target, *args, **kwargs):
        nonlocal ro_connects
        if isinstance(target, str) and "mode=ro" in target:
            ro_connects += 1
        return orig_connect(target, *args, **kwargs)

    def _spy_rw_conn():
        nonlocal rw_calls
        rw_calls += 1
        return orig_conn()

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(store, "_connection", _spy_rw_conn)

    # Outside daemon_read_session: transient open+close per call
    assert store.pending_reconciliation() == []
    assert store.undelivered_results(limit=5) == []
    assert store.pending_controls(limit=5) == []
    assert ro_connects == 3
    assert getattr(store._thread_local, "ro_conn", None) is None

    # Inside daemon_read_session: single cached ro_conn across repeated idle polls
    ro_connects = 0
    with store.daemon_read_session():
        for _ in range(5):
            assert store.pending_reconciliation() == []
            assert store.undelivered_results(limit=5) == []
            assert store.pending_controls(limit=5) == []
            assert store.claim_next() is None
        assert ro_connects == 1
        assert rw_calls == 0
        assert getattr(store._thread_local, "ro_conn", None) is not None

    # Closed cleanly on exit
    assert getattr(store._thread_local, "ro_conn", None) is None

    # Invalidation on sqlite3.Error / inode change & explicit close()
    with store.daemon_read_session():
        assert store.pending_controls(limit=5) == []
        assert ro_connects == 2
        cached = getattr(store._thread_local, "ro_conn", None)
        assert cached is not None
        store._thread_local.ro_stat = (-1, -1)
        assert store.pending_controls(limit=5) == []
        assert ro_connects == 3
        store.close()
        assert getattr(store._thread_local, "ro_conn", None) is None


def test_research_store_daemon_read_session_and_worker_loop_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "research_jobs.sqlite3"
    store = ResearchStore(path=db_path, artifacts_dir=tmp_path / "artifacts")

    ro_connects = 0
    rw_calls = 0
    orig_connect = sqlite3.connect
    orig_conn = store._connection

    def _spy_connect(target, *args, **kwargs):
        nonlocal ro_connects
        if isinstance(target, str) and "mode=ro" in target:
            ro_connects += 1
        return orig_connect(target, *args, **kwargs)

    def _spy_rw_conn():
        nonlocal rw_calls
        rw_calls += 1
        return orig_conn()

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(store, "_connection", _spy_rw_conn)

    # Outside session: transient
    assert store.claim_next("w1") is None
    assert store.claim_next("w1") is None
    assert ro_connects == 2
    assert getattr(store._thread_local, "ro_conn", None) is None

    # Inside session: reused
    ro_connects = 0
    with store.daemon_read_session():
        for _ in range(5):
            assert store.claim_next("w1") is None
        assert ro_connects == 1
        assert rw_calls == 0
        assert getattr(store._thread_local, "ro_conn", None) is not None

    assert getattr(store._thread_local, "ro_conn", None) is None

    # ResearchWorkerPool._worker_loop wraps loop in daemon_read_session()
    session_entered = 0
    session_exited = 0
    orig_session = store.daemon_read_session

    def _wrapped_session():
        ctx = orig_session()

        class _Ctx:
            def __enter__(self_c):
                nonlocal session_entered
                session_entered += 1
                return ctx.__enter__()

            def __exit__(self_c, *exc):
                nonlocal session_exited
                session_exited += 1
                return ctx.__exit__(*exc)

        return _Ctx()

    monkeypatch.setattr(store, "daemon_read_session", _wrapped_session)
    pool = ResearchWorkerPool(store=store, engine=SimpleNamespace(), poll_interval_s=0.05)
    ticks = 0
    orig_claim = store.claim_next

    def _stop_after_two(*_args, **_kwargs):
        nonlocal ticks
        ticks += 1
        if ticks >= 2:
            pool._stop.set()
        return None

    monkeypatch.setattr(store, "claim_next", _stop_after_two)
    pool._worker_loop()
    assert session_entered == 1
    assert session_exited == 1

    # Restore RW connection and claim_next and verify claiming still works when queued
    monkeypatch.setattr(store, "claim_next", orig_claim)
    monkeypatch.setattr(store, "_connection", orig_conn)
    spec = ResearchSpec(topic="CarPlay marknad", profile_id="deep_general", depth="quick")
    created = store.enqueue_job(actor="oscar", spec=spec, channel="cli", peer_id="local")
    claimed = store.claim_next("w2")
    assert claimed is not None and claimed.research_id == created.research_id


def test_bot_workers_enter_daemon_read_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = TelegramJobStore(tmp_path / "telegram_jobs.sqlite3")
    entered = 0
    exited = 0
    orig_session = store.daemon_read_session

    def _wrapped_session():
        ctx = orig_session()

        class _Ctx:
            def __enter__(self_c):
                nonlocal entered
                entered += 1
                return ctx.__enter__()

            def __exit__(self_c, *exc):
                nonlocal exited
                exited += 1
                return ctx.__exit__(*exc)

        return _Ctx()

    monkeypatch.setattr(store, "daemon_read_session", _wrapped_session)
    stop = threading.Event()

    def _stop_wait(*_args, **_kwargs):
        stop.set()
        return True

    monkeypatch.setattr(stop, "wait", _stop_wait)
    bot_main._delivery_worker("tok", store, stop, handler=None)
    assert entered == 1 and exited == 1

    stop2 = threading.Event()
    monkeypatch.setattr(store, "claim_next", lambda **_kw: None)
    monkeypatch.setattr(
        store,
        "wait_for_work",
        lambda **_kw: (stop2.set(), False)[1],
    )
    bot_main._worker("tok", SimpleNamespace(), store, stop2)
    assert entered == 2 and exited == 2


# ---------------------------------------------------------------------------
# 2. Resumable WP checkpoints & Pre-clarify discovery snapshots
# ---------------------------------------------------------------------------


def test_dispatch_wp_tool_loop_persists_checkpoint_and_pre_clarify_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    state = wp_turn.WpTurnState(
        wp_ops_context=None,
        has_wp_site_context=False,
        prior_active_review=None,
        explicit_site_id="mock-shop",
        site_id="mock-shop",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=False,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out=None,
        clarify_ctx_wp_code=False,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=True,
        has_wp_drift_intent=False,
        prompt_mode="chat_wp_file",
        default_profile_id="wp_tool_router",
    )

    fake_loop = SimpleNamespace(
        handled=True,
        calls=2,
        content='<clarify>{"question":"Vilken sektion?","options":[{"id":"a","label":"Header"}]}</clarify>',
        followup_cost_usd=0.0,
        site_id="mock-shop",
        operation_ids=("op-1",),
        stage_plan_id=None,
        review_stage_plan_id=None,
        attachments=(),
        model_error=False,
        tool_seconds=0.4,
        completed_tools=["wp_get_product", "wp_inspect_element"],
        stop_reason="max_calls",
        active_review_meta={
            "site_id": "mock-shop",
            "product_id": "42",
            "preview_path": "/produkt/carplay-box/",
            "focus_selector": ".buy-btn",
        },
        results=(
            {
                "ok": True,
                "tool": "wp_get_product",
                "product": {"id": 42, "name": "CarPlay Box", "path": "/produkt/carplay-box/"},
            },
            {
                "ok": True,
                "tool": "wp_inspect_element",
                "path": "/produkt/carplay-box/",
                "selector": ".buy-btn",
            },
        ),
    )

    outcome = wp_turn.dispatch_wp_tool_loop(
        content='<tool_call>{"name":"wp_get_product","arguments":{"site_id":"mock-shop","product_id":42}}</tool_call>',
        messages=[{"role": "user", "content": "Fixa köpknappen på CarPlay Box"}],
        state=state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:10",
        site="azom",
        session_max_tokens=1200,
        session_think_effort=None,
        complete_stream=lambda *_a, **_kw: ("", 0.0),
        run_file_loop_fn=lambda *_a, **_kw: fake_loop,
        run_wp_loop_fn=lambda *_a, **_kw: fake_loop,
        before_tool=lambda: [],
        telemetry=Telemetry(tmp_path / "tel.jsonl"),
        provenance="mock",
        read_only_only=True,
    )

    assert outcome.handled is True
    assert isinstance(outcome.wp_ops_context, dict)
    snap = outcome.wp_ops_context.get("pre_clarify_snapshot")
    assert isinstance(snap, dict)
    assert snap["site_id"] == "mock-shop"
    assert str(snap.get("product_id")) == "42"
    assert snap.get("preview_path") == "/produkt/carplay-box/"
    assert snap.get("focus_selector") == ".buy-btn"
    assert snap.get("matched_title") == "CarPlay Box"
    assert snap.get("completed_tools") == ["wp_get_product", "wp_inspect_element"]

    pending = outcome.wp_ops_context.get("pending_wp_task")
    assert isinstance(pending, dict)
    assert pending["site_id"] == "mock-shop"


def test_append_wp_context_blocks_renders_resumable_checkpoint_and_pre_clarify_snapshot() -> None:
    now_iso = datetime.now(UTC).isoformat()
    state = wp_turn.WpTurnState(
        wp_ops_context={
            "site_id": "mock-shop",
            "pre_clarify_snapshot": {
                "site_id": "mock-shop",
                "product_id": "42",
                "page_id": "99",
                "matched_title": "CarPlay Box",
                "preview_path": "/produkt/carplay-box/",
                "focus_selector": ".buy-btn",
                "completed_tools": ["wp_get_product", "wp_inspect_element"],
                "updated_at": now_iso,
            },
        },
        has_wp_site_context=True,
        prior_active_review=None,
        explicit_site_id="",
        site_id="mock-shop",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=False,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out=None,
        clarify_ctx_wp_code=True,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=True,
        has_wp_drift_intent=False,
        prompt_mode="chat_wp_file",
        default_profile_id="wp_tool_router",
        pending_wp_task={
            "site_id": "mock-shop",
            "prompt_mode": "chat_wp_file",
            "needs_sandbox": True,
            "last_tool": "wp_inspect_element",
            "completed_tools": ["wp_get_product", "wp_inspect_element"],
            "plan_id": "wr-abcdef123456",
            "product_id": "42",
            "preview_path": "/produkt/carplay-box/",
            "focus_selector": ".buy-btn",
            "stop_reason": "max_calls",
            "updated_at": now_iso,
        },
        is_wp_continuation=True,
    )

    block = wp_turn.append_wp_context_blocks("", state)
    assert "Resumable WP checkpoint" in block
    assert "plan_id=wr-abcdef123456" in block
    assert "completed_tools=wp_get_product,wp_inspect_element" in block
    assert "stop_reason=max_calls" in block
    assert "Pre-clarify discovery snapshot" in block
    assert "product_id=42" in block
    assert "preview_path=/produkt/carplay-box/" in block
    assert "focus_selector=.buy-btn" in block
    assert "matched_title=CarPlay Box" in block


# ---------------------------------------------------------------------------
# 3. LiveStatusBoard.compact_phase_summary() & throttled active-turn events
# ---------------------------------------------------------------------------


def test_live_status_board_compact_phase_summary_and_throttled_job_events(
    tmp_path: Path,
) -> None:
    board = LiveStatusBoard(job_id="job12345", kind="read_turn", started_at=100.0)
    for idx, label in enumerate(("Hämta produkt", "Läs tema", "Inspektera element"), start=1):
        board.record(
            ProgressEvent(
                step_id=f"s-{idx}",
                tool="wp_inspect_element" if idx == 3 else "wp_get_product",
                label=label,
                phase="started",
                step_index=idx,
                step_total=16,
                detail="azom-no",
                provenance="live",
                retry_count=1 if idx == 3 else 0,
                batch_id="batch-1",
                batch_size=3,
            )
        )

    assert (
        board.compact_phase_summary()
        == "[3/16] ⚡ Parallellt (3) · Inspektera element (azom-no · live · ↻1)"
    )

    store = TelegramJobStore(tmp_path / "telegram_jobs.sqlite3")
    with store._connection() as conn:
        now = time.time()
        conn.execute(
            "INSERT INTO bot_jobs(job_id,task_id,conversation_id,chat_id,kind,payload_json,"
            "state,sequence,created_at,updated_at) VALUES('job-active','job-active',"
            "'telegram:1','1','read_turn','{}','running',1,?,?)",
            (now, now),
        )

    turn = bot_main._LiveTelegramTurn("tok", "1", job_store=store, job_id="job-active")
    turn.timer.cancel()
    turn.on_progress(
        ProgressEvent(
            step_id="step-1",
            tool="wp_inspect_element",
            label="Inspektera element",
            phase="started",
            step_index=3,
            step_total=16,
            detail="azom-no",
            provenance="live",
            retry_count=1,
            batch_id="b1",
            batch_size=3,
        )
    )
    events = store.events("job-active", limit=10)
    assert len(events) == 1
    assert "[3/16] ⚡ Parallellt (3) · Inspektera element" in events[0]["summary"]

    # Non-urgent model phase change inside 1.5s throttle window is skipped
    turn.on_phase_change({"phase": "reasoning", "route_id": "chatgpt_oauth", "model": "gpt-5.2"})
    assert len(store.events("job-active", limit=10)) == 1

    # Once finished (idle), no events are recorded
    turn.finish(bot_main.BotReply(text="Klar"), ok=True)
    turn.on_progress(
        ProgressEvent(
            step_id="step-2",
            tool="wp_preview_page",
            label="Förhandsvisa",
            phase="started",
        )
    )
    assert len(store.events("job-active", limit=10)) == 1


# ---------------------------------------------------------------------------
# 4. Non-WP read loop native tools parity & token-free router telemetry
# ---------------------------------------------------------------------------


def test_non_wp_read_loop_native_tools_and_off_parity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "0")
    assert wp_turn.resolve_non_wp_read_native_tools() is None

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    schemas = wp_turn.resolve_non_wp_read_native_tools()
    assert schemas is not None
    assert [s["name"] for s in schemas] == list(RESEARCH_TOOL_NAMES)
    full_schemas = wp_turn.resolve_non_wp_read_native_tools(include_fast_reads=True)
    assert full_schemas is not None
    assert len(full_schemas) == (
        len(RESEARCH_TOOL_NAMES)
        + len(wp_turn._FAST_READ_TOOL_SCHEMAS)
        + len(wp_turn.CANONICAL_FAST_READ_WP_TOOLS)
    )

    seen_tools: list[Any] = []
    fulfilled_calls: list[str] = []

    def _fake_synth(msgs, *, tools=None):
        seen_tools.append(tools)
        if len(seen_tools) == 1:
            res = ModelResult(
                content="",
                provider="openai",
                route_id="chatgpt_oauth",
                model="gpt-5.2",
                tool_calls=[
                    {
                        "id": "call_1",
                        "name": "web_search",
                        "arguments": {"query": "nordisk carplay"},
                    }
                ],
            )
            llm._last_result.set(res)
            return "", 0.0
        return "Här är svaret [S1].", 0.01

    def _fake_fulfill(raw_content, **_kw):
        fulfilled_calls.append(raw_content)
        return (
            '{"ok":true,"provenance":"mock","evidence_status":"sufficient","hits":[{"title":"Test","url":"https://example.invalid"}]}',
            None,
        )

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", _fake_fulfill)
    # Trigger a steer so _run_non_wp_read_loop calls _call_synth, then runs web_search, then synthesizes
    turn_count = 0

    def _fake_cp():
        nonlocal turn_count
        turn_count += 1
        return ["kolla webben"] if turn_count == 1 else []

    text, cost, _shown, _rid = chat_agent._run_non_wp_read_loop(
        initial_content='<tool_call>{"name":"web_search","arguments":{"query":"carplay"}}</tool_call>',
        messages=[{"role": "user", "content": "Sök CarPlay"}],
        complete_synth=_fake_synth,
        domain=None,
        offset=0,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:1",
        on_progress=None,
        clear_stream=None,
        on_checkpoint=_fake_cp,
        taint=None,
        on_enqueue=None,
    )
    assert "Här är svaret" in text
    assert cost == pytest.approx(0.01)
    assert len(fulfilled_calls) == 1
    assert seen_tools[0] == full_schemas


def test_router_records_token_free_native_tool_telemetry(tmp_path: Path) -> None:
    class _FakeRoute:
        def __init__(self, rid: str, *, supports_tools: bool) -> None:
            self.route_id = rid
            self.capabilities = RouteCapabilities(
                supports_tools=supports_tools,
                supports_temperature=True,
                supports_reasoning_effort=False,
                supports_json_schema=False,
                supports_vision=False,
            )

        def is_configured(self) -> bool:
            return True

        def complete(self, req: ModelRequest, *, telemetry=None) -> ModelResult:
            del telemetry
            return ModelResult(
                content="ok",
                provider="test",
                route_id=self.route_id,
                model="test-model",
                tool_calls=(
                    [
                        {"id": "1", "name": "web_search", "arguments": {"query": "secret-query"}},
                        {"id": "2", "name": "web_fetch_extract", "arguments": {"url": "https://a.test"}},
                    ]
                    if req.tools
                    else []
                ),
            )

    tel = Telemetry(tmp_path / "router_tel.jsonl")
    router = ModelRouter()
    router.chatgpt = _FakeRoute("chatgpt_oauth", supports_tools=True)
    router.grok_build = _FakeRoute("xai_grok_build", supports_tools=False)

    sample_tools = [{"type": "function", "name": "web_search", "parameters": {"type": "object"}}]
    router.complete_route(
        "chatgpt_oauth",
        ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=sample_tools),
        telemetry=tel,
    )
    router.complete_route(
        "xai_grok_build",
        ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=sample_tools),
        telemetry=tel,
    )
    router.complete_route(
        "chatgpt_oauth",
        ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=None),
        telemetry=tel,
    )

    rows = [json.loads(line) for line in tel.path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 3
    m_with_tools, m_stripped, m_plain = rows[0]["meta"], rows[1]["meta"], rows[2]["meta"]
    assert m_with_tools["native_tools_used"] is True
    assert m_with_tools["tool_call_count"] == 2
    assert "secret-query" not in str(rows[0])

    assert m_stripped["native_tools_used"] is False
    assert m_stripped["tool_call_count"] == 0

    assert "native_tools_used" not in m_plain
    assert "tool_call_count" not in m_plain
