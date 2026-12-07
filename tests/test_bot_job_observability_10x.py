"""Wave 2 10x bot_jobs duration, degraded_reason, and telemetry observability tests."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import ProgressEvent
from ecom_ops.bot.reply import BotReply, bot_reply
from ecom_ops.telemetry import Telemetry


def test_job_store_list_jobs_and_conversation_jobs_include_started_duration_and_degraded(
    tmp_path: Path,
) -> None:
    store = TelegramJobStore(path=tmp_path / "telegram_jobs.sqlite3")
    enq = store.accept_update(
        {
            "update_id": 1001,
            "message": {
                "message_id": 10,
                "chat": {"id": 438805461},
                "from": {"id": 438805461, "username": "oscar"},
                "text": "Fortsätt",
            },
        }
    )
    job_id = str(enq["job_id"])

    claimed = store.claim_next()
    assert claimed is not None
    assert claimed["job_id"] == job_id

    active = store.conversation_jobs("438805461")
    assert len(active) == 1
    assert active[0]["started_at"] is not None
    assert "failure_class" in active[0]
    assert active[0]["duration_ms"] is None

    time.sleep(0.02)
    store.complete_job(
        job_id,
        {"text": "Delvis klart", "degraded_reason": "wp_call_budget"},
        state="completed",
        failure_class="wp_call_budget",
    )

    jobs = store.list_jobs("438805461")
    assert len(jobs) == 1
    assert jobs[0]["started_at"] is not None
    assert jobs[0]["completed_at"] is not None
    assert jobs[0]["failure_class"] == "wp_call_budget"
    assert isinstance(jobs[0]["duration_ms"], int)
    assert jobs[0]["duration_ms"] >= 0

    evs = store.events(job_id)
    assert any("Delvis klart (wp_call_budget)" in str(e.get("summary") or "") for e in evs)


def test_bot_reply_degraded_reason_roundtrip_and_live_turn_detection() -> None:
    rep = bot_reply("Pausad.", degraded_reason="wp_incomplete")
    assert isinstance(rep, BotReply)
    assert rep.degraded_reason == "wp_incomplete"
    serialized = bot_main._result_for_reply(rep)
    assert serialized["degraded_reason"] == "wp_incomplete"
    restored = bot_main._reply_from_result(serialized)
    assert restored.degraded_reason == "wp_incomplete"

    # Verify _LiveTelegramTurn captures degraded_reason from ProgressEvent without hitting Telegram API
    live = object.__new__(bot_main._LiveTelegramTurn)
    live.finished = False
    live.lock = __import__("threading").RLock()
    live.board = bot_main.LiveStatusBoard(
        job_id="job-1",
        task_id="task-1",
        kind="read_turn",
        title="Test",
        started_at=time.monotonic(),
    )
    live.status_lines = []
    live.status_message_id = None
    live.answer_message_ids = []
    live.degraded_reason = ""
    live._record_job_phase_event_locked = lambda *, urgent=False: None  # type: ignore[assignment]
    live._refresh_status = lambda *, force=False: None  # type: ignore[assignment]

    live.on_progress(
        ProgressEvent(
            step_id="wp-file-budget-16",
            tool="wp_file_loop",
            label="Verktygsbudget nådd",
            phase="info",
            outcome="max 16 anrop",
        )
    )
    assert live.degraded_reason == "wp_call_budget"


def test_chat_agent_emits_wp_turn_degraded_and_runtime_error_on_hard_stall(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    tel = Telemetry(path=tmp_path / "telemetry.jsonl")

    fake_loop_res = SimpleNamespace(
        handled=True,
        content="Pausad efter verktygsgräns.",
        added_cost_usd=0.0,
        wp_ops_context={"site_id": "azom-dk"},
        active_wp_review_out=None,
        attachments=(),
        file_stage_plan_id=None,
        review_stage_plan_id=None,
        calls=16,
        tool_seconds=12.4,
        wall_seconds=95.2,
        workflow_phase="verification",
        stop_reason="call_budget",
        extensions_used=1,
        extension_reasons=("multi_step_discovery",),
        effective_max_calls=22,
        recovery_retries=2,
        breaker_tripped="",
        cache_hits=1,
        timeout_count=0,
        tool_error_count=3,
        tool_error_classes={"InvalidToolArguments": 2, "FileMissing": 1},
        slow_tool_count=1,
        max_tool_ms=6100,
        check_outcomes={"checks_incomplete": 2},
        non_retryable_blocker="host_check_unavailable:wpcs_php",
        tool_timings_ms=tuple(
            {"tool": f"t{i}", "ms": 100, "ok": True, "error_class": None, "cached": False}
            for i in range(25)
        ),
        last_research_id=None,
        task_scratchpad=None,
        preview_rendered_changes=None,
        visual_health_ok=None,
    )

    monkeypatch.setattr(
        chat_agent,
        "get_model_router",
        lambda: SimpleNamespace(
            has_any_route=lambda: True,
            any_configured=lambda: True,
            preferred_route_id=lambda: "chatgpt_oauth",
            route_order=("chatgpt_oauth",),
            _route=lambda _rid: None,
        ),
    )
    monkeypatch.setattr(chat_agent, "chat_completion", lambda *_a, **_kw: ("<tool_call>...</tool_call>", 0.0))
    monkeypatch.setattr(chat_agent, "dispatch_wp_tool_loop", lambda **_kw: fake_loop_res)
    monkeypatch.setattr(chat_agent, "get_last_result", lambda: None)

    res = chat_agent.run_chat(
        "Uppdatera sandbox-utkastet wr-6c710ce5275c på azom-dk",
        session={"wp_ops_context": {"actor_id": "oscar", "channel": "telegram", "conversation_id": "c1", "site_id": "azom-dk"}},
        telemetry=tel,
        actor="oscar",
        channel="telegram",
        conversation_id="c1",
        clarification_confirmed=True,
    )
    assert "Pausad" in res.text

    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    chat_rows = [r for r in rows if r["action"] == "llm_telegram_chat"]
    deg_rows = [r for r in rows if r["action"] == "wp_turn_degraded"]
    assert len(chat_rows) == 1
    meta = chat_rows[0]["meta"]
    assert len(meta["tool_timings_ms"]) == 25  # cap raised from 20 -> 40
    assert meta["wp_tool_error_count"] == 3
    assert meta["wp_tool_error_classes"] == {"InvalidToolArguments": 2, "FileMissing": 1}
    assert meta["wp_slow_tool_count"] == 1
    assert meta["wp_max_tool_ms"] == 6100
    assert meta["wp_check_outcomes"] == {"checks_incomplete": 2}
    assert meta["wp_non_retryable_blocker"] == "host_check_unavailable:wpcs_php"

    assert len(deg_rows) == 1
    assert deg_rows[0]["cost_usd"] == 0.0
    assert deg_rows[0]["meta"]["wp_stop_reason"] == "call_budget"

    err_file = tmp_path / "runtime_errors.jsonl"
    assert err_file.is_file()
    err_rows = [json.loads(line) for line in err_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r["source"] == "wp_turn" and r["error_class"] == "call_budget" for r in err_rows)
