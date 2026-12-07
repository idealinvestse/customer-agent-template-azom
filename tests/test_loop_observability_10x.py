"""Tests for Wave 2 loop observability & degraded runtime health metrics."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ecom_ops.runtime_health import (
    _collect_loop_observability,
    collect_runtime_snapshot,
    format_ops_telegram_summary,
)


def _write_telemetry(root: Path, rows: list[dict[str, Any]]) -> None:
    tel = root / "telemetry.jsonl"
    tel.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_collect_loop_observability_surfaces_stalls_errors_wall_p95_and_checks(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    now_iso = (now - timedelta(minutes=5)).isoformat()

    # Build a realistic prod-like 28-call stalled turn (233.4s, call_budget) with 25 timings (>20 cap!)
    long_timings = [
        {"tool": "wp_read_theme_plugin_file", "ms": 220, "ok": True, "error_class": "", "cached": False}
        for _ in range(20)
    ] + [
        {"tool": "wp_inspect_element", "ms": 6200, "ok": False, "error_class": "PreviewPathRefused", "cached": False},
        {"tool": "wp_build_sample_data", "ms": 140, "ok": False, "error_class": "InvalidToolArguments", "cached": False},
        {"tool": "wp_workspace_page_draft", "ms": 45, "ok": False, "error_class": "RealPiiRefused", "cached": False},
        {
            "tool": "wp_workspace_run_checks",
            "ms": 5400,
            "ok": True,
            "error_class": "",
            "status": "checks_incomplete",
            "cached": False,
        },
        {"tool": "wp_list_component_tree", "ms": 134, "ok": False, "error_class": "FileMissing", "cached": False},
    ]

    rows = [
        {
            "action": "llm_telegram_chat",
            "created_at": now_iso,
            "meta": {
                "wp_tool_calls": 28,
                "wp_tool_seconds": 19.1,
                "wp_wall_seconds": 233.448,
                "wp_stop_reason": "call_budget",
                "wp_budget_extensions": 2,
                "wp_recovery_retries": 2,
                "wp_timeout_count": 0,
                "wp_cache_hits": 0,
                "wp_breaker_tripped": "",
                "tool_timings_ms": long_timings,
            },
        },
        {
            "action": "llm_telegram_chat",
            "created_at": now_iso,
            "meta": {
                "wp_tool_calls": 12,
                "wp_tool_seconds": 7.5,
                "wp_wall_seconds": 62.5,
                "wp_stop_reason": "incomplete",
                "wp_tool_error_count": 2,
                "wp_tool_error_classes": {"InvalidToolArguments": 2},
                "wp_check_outcomes": {"checks_incomplete": 2, "tests_failed": 1},
                "tool_timings_ms": [
                    {"tool": "wp_code_index", "ms": 80, "ok": False, "error_class": "InvalidToolArguments", "cached": False},
                    {"tool": "wp_code_index", "ms": 90, "ok": False, "error_class": "InvalidToolArguments", "cached": False},
                ],
            },
        },
        {
            "action": "llm_telegram_chat",
            "created_at": now_iso,
            "meta": {
                "wp_tool_calls": 6,
                "wp_tool_seconds": 3.0,
                "wp_wall_seconds": 14.2,
                "wp_stop_reason": "",
                "wp_check_outcomes": {"tests_passed": 1},
                "tool_timings_ms": [
                    {"tool": "wp_preview_page", "ms": 2100, "ok": True, "error_class": "", "cached": False},
                ],
            },
        },
        {
            "action": "wp_turn_degraded",
            "created_at": now_iso,
            "meta": {
                "stop_reason": "call_budget",
                "wall_seconds": 233.448,
                "tool_calls": 28,
                "tool_error_count": 4,
            },
        },
    ]
    _write_telemetry(tmp_path, rows)

    obs = _collect_loop_observability(tmp_path, window_hours=24, now_ts=now.timestamp())
    assert obs["wp_turns_24h"] == 3
    assert obs["wp_tool_calls_24h"] == 46
    assert obs["degraded_events_24h"] == 1
    # Must read beyond old 20-item slice so late-turn errors (items 21..25) are counted!
    assert obs["tool_error_total"] == 6
    assert obs["tool_error_rate"] == round(6 / 46, 4)
    top_map = {item["error_class"]: item["count"] for item in obs["top_error_classes"]}
    assert top_map["InvalidToolArguments"] == 3
    assert top_map["PreviewPathRefused"] == 1
    assert top_map["RealPiiRefused"] == 1
    assert top_map["FileMissing"] == 1
    assert obs["stalled_turns"] == 2
    assert obs["stall_rate"] == round(2 / 3, 4)
    assert obs["stop_reason_counts"] == {"call_budget": 1, "incomplete": 1}
    assert obs["stop_reasons"] == obs["stop_reason_counts"]
    assert obs["wall_seconds_p50"] == 62.5
    assert obs["wall_seconds_p95"] == 233.448
    assert obs["wall_seconds_max"] == 233.448
    assert obs["check_outcome_counts"] == {
        "checks_incomplete": 3,
        "tests_failed": 1,
        "tests_passed": 1,
    }
    assert obs["slow_tools_over_5s"] == 2
    assert obs["degraded"] is True
    assert set(obs["degraded_reasons"]) == {"high_stall_rate", "max_wall_seconds_exceeded"}

    # Verify slowest_tools exposes error counts and /ops Telegram summary surfaces degraded health.
    inspect_row = next(t for t in obs["slowest_tools"] if t["tool"] == "wp_inspect_element")
    assert inspect_row["errors"] == 1

    snap = collect_runtime_snapshot(data_dir=tmp_path)
    summary = format_ops_telegram_summary(snap)
    assert "WP-loop hälsa (24h): VARNING (degraded)" in summary
    assert "InvalidToolArguments×3" in summary
    assert "max 233.4s" in summary


def test_collect_loop_observability_healthy_stream_not_degraded(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    now_iso = (now - timedelta(minutes=2)).isoformat()
    _write_telemetry(
        tmp_path,
        [
            {
                "action": "llm_telegram_chat",
                "created_at": now_iso,
                "meta": {
                    "wp_tool_calls": 4,
                    "wp_tool_seconds": 1.8,
                    "wp_wall_seconds": 9.4,
                    "wp_stop_reason": "",
                    "tool_timings_ms": [
                        {"tool": "wp_theme_overview", "ms": 320, "ok": True, "error_class": "", "cached": False},
                    ],
                },
            },
            {
                "action": "llm_telegram_chat",
                "created_at": now_iso,
                "meta": {
                    "wp_tool_calls": 5,
                    "wp_tool_seconds": 2.4,
                    "wp_wall_seconds": 12.1,
                    "wp_stop_reason": "",
                    "tool_timings_ms": [
                        {"tool": "wp_preview_page", "ms": 1400, "ok": True, "error_class": "", "cached": False},
                    ],
                },
            },
        ],
    )
    obs = _collect_loop_observability(tmp_path, window_hours=24, now_ts=now.timestamp())
    assert obs["wp_turns_24h"] == 2
    assert obs["stalled_turns"] == 0
    assert obs["stall_rate"] == 0.0
    assert obs["tool_error_total"] == 0
    assert obs["degraded"] is False
    assert obs["degraded_reasons"] == []
    assert obs["wall_seconds_max"] == 12.1


def test_collect_loop_observability_handles_degraded_only_stream(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    now_iso = (now - timedelta(minutes=1)).isoformat()
    _write_telemetry(
        tmp_path,
        [
            {
                "action": "wp_turn_degraded",
                "created_at": now_iso,
                "meta": {
                    "stop_reason": "time_budget",
                    "wall_seconds": 145.0,
                    "tool_calls": 18,
                    "tool_error_count": 3,
                    "tool_error_classes": {"UpstreamTimeout": 3},
                    "check_outcomes": {"checks_incomplete": 1},
                    "slow_tool_count": 2,
                },
            }
        ],
    )
    obs = _collect_loop_observability(tmp_path, window_hours=24, now_ts=now.timestamp())
    assert obs["wp_turns_24h"] == 1
    assert obs["stalled_turns"] == 1
    assert obs["tool_error_total"] == 3
    assert obs["top_error_classes"] == [{"error_class": "UpstreamTimeout", "count": 3}]
    assert obs["wall_seconds_max"] == 145.0
    assert obs["degraded"] is True
    assert "max_wall_seconds_exceeded" in obs["degraded_reasons"]
