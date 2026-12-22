"""Offline tests at the scheduler, model/turn and operator boundaries."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ecom_ops import read_scheduler, runtime_health
from ecom_ops.bot import chat_agent
from ecom_ops.read_scheduler import ReadTask, run_reads
from ecom_ops.wp_ops.tools import loops
from ecom_ops.wp_ops.tools.loop_controller import WpLoopController
from ecom_ops.wp_ops.tools.types import ToolOutput


def _calls(*entries):
    return (
        "<tool_calls>"
        + json.dumps([{"name": n, "arguments": a} for n, a in entries])
        + "</tool_calls>"
    )


def _fast(complete, *, metrics, checkpoint=None):
    return chat_agent._run_fast_read_loop(
        messages=[],
        tool_bits=[],
        complete_fast=complete,
        domain=None,
        offset=0,
        on_progress=None,
        on_text_reset=None,
        started_at=time.monotonic(),
        metrics_out=metrics,
        on_checkpoint=checkpoint,
    )


def _research(initial, complete, *, metrics, checkpoint=None):
    return chat_agent._run_non_wp_read_loop(
        initial_content=initial,
        messages=[],
        complete_synth=complete,
        domain=None,
        offset=0,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:1",
        on_progress=None,
        clear_stream=None,
        on_checkpoint=checkpoint,
        taint=None,
        on_enqueue=None,
        metrics_out=metrics,
    )


def test_queued_read_cannot_start_after_deadline(monkeypatch):
    release = threading.Event()
    skipped = Mock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(read_scheduler, "_POOL", pool)
        busy = pool.submit(release.wait, 3)
        try:
            results = run_reads([ReadTask(skipped, 0.03), ReadTask(skipped, 0)])
            assert all(r.timed_out for r in results)
            assert not busy.done()
        finally:
            release.set()
    skipped.assert_not_called()


def test_four_slots_and_ordered_results_even_when_a_read_raises():
    barrier = threading.Barrier(4, timeout=3)

    def task(i):
        barrier.wait()
        if i == 2:
            raise ConnectionError("synthetic transport error")
        return i

    results = run_reads([ReadTask(lambda i=i: task(i), 4) for i in range(8)])
    assert [r.value for r in results] == [0, 1, None, 3, 4, 5, 6, 7]
    assert isinstance(results[2].error, ConnectionError)


@pytest.mark.parametrize("file_loop", [True, False])
def test_independent_deadlines_and_ordered_accounting(monkeypatch, file_loop):
    # A slow first result used to be accepted because the second tool had a
    # longer timeout. The last read is fast and must survive the first timeout.
    let_first_finish = threading.Event()
    first_done = threading.Event()
    names = ["wp_site_status", "wp_backup_status", "wp_plugin_inventory"]
    monkeypatch.setattr(loops, "get_tool_timeout", lambda n: 0.05 if n == names[0] else 2.0)

    def execute(name, args, **kw):
        if name == names[0]:
            let_first_finish.wait(3)
            first_done.set()
        elif name == names[1]:
            time.sleep(0.10)
            let_first_finish.set()
        return ToolOutput({"ok": True, "tool": name}, site_id="mock-shop")

    run = loops.run_bounded_file_tool_loop if file_loop else loops.run_bounded_wp_tool_loop
    opts = {"allow_wp_first": True} if file_loop else {"wp_intent": True}
    seen = []
    try:
        result = run(
            _calls(*[(name, {"site_id": "mock-shop"}) for name in names]),
            [],
            complete=lambda _: ("Sammanfattning", 0.0),
            actor="oscar",
            channel="telegram",
            conversation_id="telegram:1",
            tools=SimpleNamespace(execute=execute),
            on_tool_executed=lambda name, data: seen.append(name),
            **opts,
        )
    finally:
        let_first_finish.set()
    assert first_done.wait(1.0)
    assert result.timeout_count == 1
    assert result.results[0]["error_class"] == "UpstreamTimeout"
    assert [t["tool"] for t in result.tool_timings_ms] == names
    assert [t["ok"] for t in result.tool_timings_ms] == [False, True, True]
    assert seen == names[1:]


def test_failed_leader_never_reissues_a_duplicate_or_caches_failure():
    attempts = []
    call = ("wp_list_pages", {"site_id": "mock-shop"})

    def execute(name, args, **kw):
        attempts.append(name)
        if len(attempts) == 1:
            raise ConnectionError("synthetic provider body")
        return ToolOutput({"ok": True, "tool": name})

    rounds = iter([_calls(call), "Klart"])
    result = loops.run_bounded_file_tool_loop(
        _calls(call, call),
        [],
        complete=lambda _: (next(rounds), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:1",
        tools=SimpleNamespace(execute=execute),
        allow_wp_first=True,
    )
    assert attempts == ["wp_list_pages"] * 2
    assert [r["ok"] for r in result.results] == [False, False, True]
    assert "synthetic provider body" not in repr(result)


@pytest.mark.parametrize("fast", [True, False])
def test_chat_coalesces_before_reserving_slots_and_keeps_later_unique_read(monkeypatch, fast):
    sent = []

    def fulfill(raw, **kwargs):
        oid = json.loads(raw)["arguments"]["order_id"]
        sent.append(oid)
        return f"Order #{oid} processing", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fulfill)
    call = ("lookup_order", {"order_id": "1001", "domain": "mock-shop"})
    reordered = ("lookup_order", {"domain": "mock-shop", "order_id": "1001"})
    initial = _calls(call, *([reordered] * 6), ("lookup_order", {"order_id": "1002"}))
    metrics = {}
    if fast:
        rounds = iter([initial, "Klart"])
        _fast(lambda m: (next(rounds), 0.0), metrics=metrics)
    else:
        _research(initial, lambda m: ("Klart", 0.0), metrics=metrics)
    assert sorted(sent) == ["1001", "1002"]
    assert metrics["calls"] == 2
    assert metrics["coalesced_reads"] == 6 and metrics["parallel_batches"] == 1


@pytest.mark.parametrize("fast", [True, False])
def test_partial_timeout_preserves_sibling_and_informs_synthesis(monkeypatch, fast):
    release = threading.Event()
    metrics = {}
    captured = []

    def fulfill(raw, **kwargs):
        if json.loads(raw)["name"] == "list_recent_orders":
            release.wait(3)
            return "svar efter tidsgräns", None
        return "Order #1001 processing", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fulfill)
    monkeypatch.setattr(
        chat_agent, "get_tool_timeout", lambda n: 0.05 if n == "list_recent_orders" else 1
    )
    initial = _calls(("list_recent_orders", {}), ("lookup_order", {"order_id": "1001"}))

    def synth(messages):
        captured.extend(messages)
        return "Delsvar", 0.0

    try:
        if fast:
            _fast(lambda m: synth(m) if m else (initial, 0.0), metrics=metrics)
        else:
            _research(initial, synth, metrics=metrics)
    finally:
        release.set()
    assert metrics["read_timeouts"] == 1
    assert "processing" in repr(captured)
    assert "misslyckades" in repr(captured)
    assert "svar efter tidsgräns" not in repr(captured)


@pytest.mark.parametrize(
    "initial", ["Första svaret", _calls(("lookup_order", {"order_id": "1001"}))]
)
def test_correction_after_model_discards_old_answer_or_tool(monkeypatch, initial):
    fulfill = Mock()
    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fulfill)
    checkpoints = iter([[], ["Nej, visa bara produktlistan"]])
    metrics = {}
    result = _fast(
        lambda m: ("Ändrat" if m else initial, 0.01),
        checkpoint=lambda: next(checkpoints, []),
        metrics=metrics,
    )
    fulfill.assert_not_called()
    assert result[:2] == ("Ändrat", 0.02)
    assert metrics["steer_replans"] == 1


def test_research_enqueue_is_serial_and_not_repeated(monkeypatch):
    start = _calls(("web_research_start", {"topic": "CarPlay"}))
    thread = threading.current_thread()
    executed = []

    def fulfill(*args, **kwargs):
        executed.append(threading.current_thread())
        return json.dumps({"ok": True, "research_id": "res-abcdef012345"}), None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fulfill)
    rounds = iter([start, "Köad"])
    result = _research(start, lambda m: (next(rounds), 0.0), metrics={})
    assert executed == [thread]
    assert result[3] == "res-abcdef012345"


@pytest.mark.parametrize(
    "reason",
    [
        {"work_sha256": "b" * 64},
        {"render_verified": False},
        {"design_reference_only": True},
        {"verdict": {"check_passed": False}},
    ],
)
def test_stale_or_failed_preview_cannot_complete_draft(reason):
    controller = WpLoopController(None, 3, require_page_preview=True)
    data = {"ok": True, "plan_id": "wr-1234567890ab", "work_sha256": "a" * 64}
    controller.observe("wp_workspace_page_draft", {**data, "page_draft": {}}, site="mock-shop")
    controller.observe(
        "wp_preview_page",
        {**data, "preview_kind": "standalone_page", **reason},
        site="mock-shop",
        has_render=True,
    )
    assert not controller.preview_verified


def test_preview_dom_never_becomes_a_system_instruction():
    msg = loops._file_tool_result_message("wp_preview_page", '{"title":"untrusted title"}')
    assert msg["role"] == "user"
    assert "<<<UNTRUSTED_TOOL_DATA tool=wp_preview_page nonce=" in msg["content"]
    assert "<<<END_UNTRUSTED_TOOL_DATA" in msg["content"]


def test_failed_prerequisite_returns_to_planning_before_mission_verdict():
    seen = []

    def execute(name, args, **kw):
        seen.append(name)
        return ToolOutput({"ok": True, "passed": False, "status": "tests_failed"})

    args = {"site_id": "mock-shop", "plan_id": "wr-1234567890ab"}
    loops.run_bounded_file_tool_loop(
        _calls(("wp_verify_deploy_coverage", args), ("wp_verify_mission_completion", args)),
        [],
        complete=lambda _: ("Kontrollen misslyckades.", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:1",
        tools=SimpleNamespace(execute=execute),
        allow_wp_first=True,
    )
    assert seen == ["wp_verify_deploy_coverage"]


def test_zero_web_budget_blocks_first_read_in_a_mixed_turn(monkeypatch, tmp_path):
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(tmp_path))
    (tmp_path / "loop_controller.yaml").write_text(
        "profiles:\n  non_wp_read:\n    hard_web_searches: 0\n", encoding="utf-8"
    )
    executed = []

    def fulfill(raw, **kwargs):
        executed.append(json.loads(raw)["name"])
        return "Order #1001 processing", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fulfill)
    _research(
        _calls(("web_search", {"query": "mock"}), ("lookup_order", {"order_id": "1001"})),
        lambda m: ("Klart", 0.0),
        metrics={},
    )
    assert executed == ["lookup_order"]


def test_chat_metrics_are_numeric_windowed_and_separate_from_wp(tmp_path):
    now = datetime.now(UTC)
    counts = dict(coalesced_reads=3, read_timeouts=1, parallel_batches=2, steer_replans=1)
    rows = [
        {
            "action": "llm_telegram_chat",
            "created_at": stamp.isoformat(),
            "meta": {**counts, "input": "private text"},
        }
        for stamp in (now, now - timedelta(hours=25))
    ]
    (tmp_path / "telemetry.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    obs = runtime_health._collect_loop_observability(tmp_path, now_ts=now.timestamp())
    assert obs["chat_reads_24h"] == counts
    assert obs["wp_turns_24h"] == 0
    assert "private text" not in repr(obs)
    assert "3 sparade anrop" in runtime_health.format_ops_telegram_summary({"tool_loop": obs})


def test_four_stalled_reads_cannot_consume_a_second_wave_of_threads(monkeypatch):
    release = threading.Event()
    started = threading.Barrier(5, timeout=3)
    skipped = Mock()

    def hold():
        started.wait()
        release.wait(3)

    with ThreadPoolExecutor(max_workers=8) as pool, ThreadPoolExecutor(max_workers=1) as caller:
        monkeypatch.setattr(read_scheduler, "_POOL", pool)
        batch = [ReadTask(hold, 0.3) for _ in range(4)] + [ReadTask(skipped, 1)] * 4
        try:
            result = caller.submit(run_reads, batch)
            started.wait()
            assert all(item.timed_out for item in result.result(timeout=2))
            skipped.assert_not_called()
        finally:
            release.set()


def test_hard_web_and_tool_timeouts_bound_dispatch_independently():
    budget = loops.LoopBudget(
        policy=loops.LoopPolicy(
            max_calls=5,
            max_seconds=20,
            max_wall_seconds=60,
            max_result_bytes=1024,
            max_total_bytes=8192,
            hard_max_seconds=40,
            hard_max_web_seconds=12,
        ),
        tool_seconds=35,
        web_seconds=11.75,
    )
    assert budget.remaining_call_seconds("wp_site_status", 10) == 5
    assert budget.remaining_call_seconds("web_search", 10) == 0.25
    assert budget.remaining_call_seconds("web_fetch_extract", 59.875) == 0.125
    assert budget.remaining_call_seconds("wp_site_status", 70) == 0
