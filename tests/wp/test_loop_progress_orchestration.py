"""Progress, evidence and budget regression tests for the shared turn controller."""

import json

import pytest

from ecom_ops import agent_loop_controller as loops
from ecom_ops.agent_loop_controller import DynamicLoopController

PLAN = "wr-111111111111"
OTHER = "wr-222222222222"
VERIFY = "wp_verify_mission_completion"
PATCH = "wp_workspace_patch_file"


def test_config_shared_by_content_and_reloaded_on_same_size_edit(tmp_path, monkeypatch):
    config = tmp_path / "loop_controller.yaml"
    template = (
        "profiles:\n  wp_file:\n    base_calls: {n}\ntool_timeouts_seconds:\n  default: {n}\n"
    )
    config.write_text(template.format(n=7))
    parse = loops.yaml.safe_load
    reads = []

    def counted(source):
        reads.append(source)
        return parse(source)

    monkeypatch.setattr(loops.yaml, "safe_load", counted)
    loops._parse_config.cache_clear()
    for n in (7, 9):
        config.write_text(template.format(n=n))
        assert loops.get_tool_timeout("other", config) == n
        loops.load_tool_timeouts(config)["default"] = 20
        assert loops.get_tool_timeout("other", config) == n
        assert loops.get_loop_profile("wp_file", config).base_calls == n
    assert len(reads) == 2
    config.unlink()
    assert loops.get_tool_timeout("other", config) == loops.DEFAULT_TOOL_TIMEOUTS_SECONDS["default"]


def test_hard_caps_win_over_defaults_and_explicit_overrides(tmp_path):
    config = tmp_path / "loop_controller.yaml"
    config.write_text(
        "profiles:\n  wp_file:\n    hard_calls: 3\n    hard_reads: 1\n    hard_web_seconds: 0\n"
        "    hard_wall_seconds: 10\n    max_total_attempts: 2\n    hard_recovery_retries: 0\n"
    )
    ctrl = DynamicLoopController(
        config_path=config,
        base_calls=99,
        base_reads=20,
        max_total_attempts=100,
        override_locks={"reads"},
    )
    assert ctrl.effective_max_calls == ctrl.hard_max_calls == 3
    assert ctrl.effective_max_reads == ctrl.hard_max_reads == 1
    assert ctrl.effective_max_web_seconds == 0
    assert ctrl.effective_max_wall_seconds == 10
    assert ctrl.max_total_attempts == 2
    first = ctrl.record_call("read", ok=False, error_class="TimeoutError", is_read_only=True)
    assert not first.counted_as_recovery
    assert ctrl.record_call("read", ok=True).breaker_reason == "hard_ceiling"
    assert ctrl.snapshot_metrics()["remaining_attempts"] == 0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 720.0])
def test_clock_cutoff_agrees_before_and_after_dispatch(value):
    ctrl = DynamicLoopController()
    assert ctrl.check_hard_ceilings(wall_elapsed_s=value) == "time_budget"
    assert ctrl.record_call("read", ok=True, wall_elapsed_s=value).breaker_reason == "time_budget"
    assert ctrl.maybe_extend("calls", wall_elapsed_s=value) is None


def test_pagination_full_target_and_site_are_distinct_but_presentation_knobs_are_not():
    ctrl = DynamicLoopController("fast_read")
    args = {"query": "q" * 100, "page": 1}
    for site, query, page in (("x", "a", 1), ("x", "a", 2), ("x", "b", 2), ("y", "b", 2)):
        call = {**args, "page": page, "query": args["query"] + query}
        assert ctrl.record_call("list", call, site_id=site, ok=True).counted_as_progress
    repeated = ctrl.record_call("list", {**call, "limit": 4, "site_id": "Y"}, ok=True)
    assert repeated.is_duplicate and not repeated.counted_as_progress
    assert ctrl.snapshot_metrics()["unique_progress_count"] == 4
    for site in ("x", "y"):
        retry = ctrl.record_call(
            "read", {}, site_id=site, ok=False, is_read_only=True, error_class="TimeoutError"
        )
        assert retry.is_transient_retry


def test_new_revision_can_earn_progress_for_same_read_but_stale_verdict_cannot():
    ctrl = DynamicLoopController()
    args = {"plan_id": PLAN, "path": "index.php"}
    ctrl.require_mission_verdict(PLAN)
    for char in "ab":
        payload = {"work_sha256": char * 64}
        assert ctrl.record_call(PATCH, args, data=payload, ok=True).counted_as_progress
        read = "wp_workspace_read_file"
        assert ctrl.record_call(read, args, ok=True).counted_as_progress
        assert ctrl.record_call(read, args, ok=True, is_cache_hit=True).is_duplicate
        if char == "b":
            stale = ctrl.record_call(
                VERIFY, args, ok=True, data={"ready_for_staging": True, "work_sha256": "a" * 64}
            )
            assert not stale.counted_as_progress and ctrl.unmet_mission_plans == {PLAN}
        verdict = ctrl.record_call(
            VERIFY, args, ok=True, data={**payload, "ready_for_staging": True}
        )
        assert verdict.counted_as_progress and not ctrl.unmet_mission_plans
    assert ctrl.snapshot_metrics()["cache_hits"] == 2


@pytest.mark.parametrize(
    ("name", "ok", "data"),
    [
        ("wp_workspace_run_checks", True, {"status": "checks_incomplete", "retryable": False}),
        ("wp_workspace_run_checks", True, {"status": "tests_failed"}),
        ("wp_preview_page", True, {"preview_rendered_changes": False}),
        ("wp_browser_interact", True, {"console_error_count": "unknown"}),
        (VERIFY, True, {"ready_for_staging": True, "verdict": {"check_passed": False}}),
        (VERIFY, True, {"ready_for_staging": True, "execution_status": "unavailable"}),
        (VERIFY, True, {"ready_for_staging": True, "plan_id": OTHER}),
        (VERIFY, True, {"ready_for_staging": True, "ok": False}),
        (VERIFY, False, {}),
    ],
)
def test_failed_recheck_revokes_prior_verification(name, ok, data):
    ctrl = DynamicLoopController()
    args = {"plan_id": PLAN}
    ctrl.require_mission_verdict(PLAN)
    ctrl.record_call(PATCH, args, ok=True)
    ctrl.record_call(VERIFY, args, ok=True, data={"ready_for_staging": True})
    assert ctrl.verification_completed
    decision = ctrl.record_call(name, args, ok=ok, data=data)
    assert not decision.counted_as_progress
    assert not ctrl.verification_completed
    assert ctrl.unverified_plans == ctrl.unmet_mission_plans == {PLAN}
    assert not ctrl.mission_verified_plans
    assert ctrl.snapshot_metrics()["verification_failures"] == 1
    if data.get("retryable") is False:
        assert decision.non_retryable_blocker == "host_check_unavailable"


def test_identical_repair_causes_do_not_spend_other_plan_budget_or_echo_payload():
    ctrl = DynamicLoopController()
    secret = "synthetic@example.test"
    for plan in (PLAN, OTHER, PLAN, OTHER, PLAN):
        decision = ctrl.record_call(VERIFY, {"plan_id": plan}, ok=True, data={"reason": secret})
        assert secret not in decision.strategy_hint
        if ctrl.total_attempts < 5:
            assert decision.allow_continue
    assert decision.breaker_reason == "repair_cap_reached"
    assert secret not in ctrl.breaker_detail
    ctrl.require_mission_verdict(secret)
    ctrl.record_semantic_signal(secret)
    assert secret not in json.dumps(ctrl.snapshot_metrics())


@pytest.mark.parametrize(
    ("name", "field", "response"),
    [
        ("wp_read_theme_plugin_file", "offset", "next_offset"),
        ("wp_workspace_read_file", "start_line", "next_line"),
    ],
)
def test_only_next_cursor_is_free_and_terminal_chunk_closes_file(name, field, response):
    ctrl = DynamicLoopController()
    args = {"plan_id": PLAN, "path": "content.php"}
    ctrl.record_call(name, args, ok=True, data={response: 20})
    assert not ctrl.is_continuation_read(name, {**args, field: 5})
    assert not ctrl.is_continuation_read(name, {**args, field: 90})
    first = {**args, field: 20}
    assert ctrl.is_continuation_read(name, first)
    assert ctrl.record_call(name, first, ok=True, data={response: 40}).is_continuation_chunk
    assert not ctrl.is_continuation_read(name, first)
    last = {**args, field: 40}
    assert ctrl.record_call(name, last, ok=True, data={"truncated": False}).is_continuation_chunk
    assert not ctrl.is_continuation_read(name, last)
    ctrl.record_call(name, args, ok=True, data={response: 20}, is_cache_hit=True)
    assert not ctrl.is_continuation_read(name, first)
    assert ctrl.snapshot_metrics()["chunk_continuations"] == 2


def test_workspace_edit_discards_only_its_own_cursor():
    ctrl = DynamicLoopController()
    read = "wp_workspace_read_file"
    args = {"path": "content.php"}
    for plan in (PLAN, OTHER):
        ctrl.record_call(read, {**args, "plan_id": plan}, ok=True, data={"next_line": 8})
    ctrl.record_call(PATCH, {"plan_id": PLAN}, ok=True)
    for plan in (PLAN, OTHER):
        assert ctrl.is_continuation_read(read, {**args, "plan_id": plan, "start_line": 8}) == (
            plan == OTHER
        )


def test_backend_replays_stop_even_when_every_call_reports_success():
    ctrl = DynamicLoopController()
    for name in ("fetch", "inspect", "fetch", "inspect", "fetch"):
        decision = ctrl.record_call(
            name, {"query": "synthetic@example.test"}, ok=True, is_read_only=True
        )
    assert decision.breaker_reason == "anti_loop"
    assert ctrl.snapshot_metrics()["duplicate_count"] == 3
    assert ctrl.maybe_extend("calls") is None
    assert "synthetic@example.test" not in repr(ctrl.call_fingerprints)
    assert "synthetic@example.test" not in repr(ctrl.recent_window)
