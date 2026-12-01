"""Compatibility and monkeypatch-contract tests for Wave 4 monolith extractions."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.bot import chat_agent, chat_stream
from ecom_ops.bot.progress_events import ProgressEvent
from ecom_ops.wp_ops import agent_tools
from ecom_ops.wp_ops import tools as wp_tools_pkg
from ecom_ops.wp_ops.tools import drift_loop, loops
from ecom_ops.wp_ops.tools.types import ToolOutput


def test_chat_stream_reexports_identity_from_chat_agent() -> None:
    expected_symbols = (
        "_SafeTextStream",
        "_CONTROL_TAG_BLOCK_RE",
        "_CONTROL_TAG_STRIP_RE",
        "_HTTP_ERR_PREFIX_RE",
        "_HTTP_ERR_RE",
        "_SOFT_ERROR_PATTERNS",
        "_STREAM_CONTROL_TAG_ANY_RE",
        "_STREAM_CONTROL_TAG_PUSH_RE",
        "_STREAM_PREAMBLE_TAIL_RE",
        "_STREAM_PREAMBLE_TOKENS",
        "_STREAM_PREAMBLE_TO_RE",
        "_TOOL_CALL_RE",
        "_clip_history_for_profile",
        "_extract_result_text",
        "_inspect_research_tool_outcome",
        "_inspect_tool_outcome",
        "_parse_all_model_tool_calls",
        "_parse_model_tool_call",
        "_provenance",
        "_report_tool",
        "_say",
        "_strip_control_tags",
        "_strip_redundant_xml_tool_instructions",
    )
    for name in expected_symbols:
        assert getattr(chat_agent, name) is getattr(chat_stream, name), name

    assert callable(chat_stream._SafeTextStream._inspect_bare_tool_json)
    assert callable(chat_stream._SafeTextStream._confirmed_tool_json_start)
    assert callable(chat_stream._SafeTextStream._could_be_bare_tool_json_prefix)


def test_drift_loop_reexports_identity_from_loops_and_agent_tools() -> None:
    expected_symbols = (
        "_BRIDGE_READ_TOOLS",
        "_WP_DRIFT_ALLOWED_TOOLS",
        "_append_wp_tool_message",
        "_synthesize_wp_limit",
        "_wp_loop_policy",
        "_wp_tool_result_message",
        "run_bounded_wp_tool_loop",
    )
    for name in expected_symbols:
        assert getattr(loops, name) is getattr(drift_loop, name), name

    assert agent_tools.run_bounded_wp_tool_loop is drift_loop.run_bounded_wp_tool_loop
    assert wp_tools_pkg.run_bounded_wp_tool_loop is drift_loop.run_bounded_wp_tool_loop
    assert chat_agent.run_bounded_wp_tool_loop is drift_loop.run_bounded_wp_tool_loop


def test_safe_text_stream_and_tool_call_parsing_honor_chat_agent_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[str] = []
    stream = chat_stream._SafeTextStream(emitted.append, lambda: emitted.clear())

    stream.push("Hej ")
    stream.push('{"name": "lookup_')
    assert "".join(emitted) == "Hej "
    stream.push('order", "arguments": {"order_id": "1001"}}')
    assert stream.blocked is True
    assert "".join(emitted) == "Hej "
    stream.finish('Hej {"name": "lookup_order", "arguments": {"order_id": "1001"}}')
    assert "".join(emitted) == "Hej "

    assert (
        chat_stream._SafeTextStream._inspect_bare_tool_json('{"name":"lookup_order"}')
        == "confirmed"
    )
    assert chat_stream._SafeTextStream._could_be_bare_tool_json_prefix('{"name":"look') is True
    assert (
        chat_stream._SafeTextStream._confirmed_tool_json_start(
            'Text\n```json\n{"name":"lookup_order","arguments":{}}\n```'
        )
        == 5
    )

    monkeypatch.setattr(chat_agent, "known_tool_names", lambda: frozenset({"custom_probe_tool"}))
    assert (
        chat_stream._SafeTextStream._inspect_bare_tool_json('{"name":"custom_probe_tool"}')
        == "confirmed"
    )
    assert (
        chat_stream._SafeTextStream._inspect_bare_tool_json('{"name":"lookup_order"}') == "no"
    )
    assert chat_agent._parse_model_tool_call(
        '<tool_call>{"name":"custom_probe_tool","arguments":{"x":1}}</tool_call>'
    ) == ("custom_probe_tool", {"x": 1})
    assert chat_agent._parse_all_model_tool_calls(
        '<tool_calls>[{"name":"custom_probe_tool","arguments":{"a":2}}]</tool_calls>'
    ) == [("custom_probe_tool", {"a": 2})]


def test_report_tool_and_strip_helpers_honor_chat_agent_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[ProgressEvent] = []
    monkeypatch.setattr(chat_agent, "_provenance", lambda: "mock")
    monkeypatch.setattr(
        chat_agent,
        "emit_progress",
        lambda _cb, ev: events.append(ev),
    )
    monkeypatch.setattr(
        chat_agent,
        "_inspect_tool_outcome",
        lambda tool, _txt: (True, f"patched:{tool}"),
    )

    out = chat_agent._report_tool(
        lambda _ev: None,
        "Hämtar order",
        lambda: "ok-body",
        tool="lookup_order",
    )
    assert out == "ok-body"
    assert [ev.phase for ev in events] == ["started", "completed"]
    assert events[-1].provenance == "mock"
    assert events[-1].outcome == "patched:lookup_order"

    ok_res, summary_res, prov_res = chat_agent._inspect_research_tool_outcome(
        "web_search",
        json.dumps({"ok": True, "hits_count": 3}),
    )
    assert (ok_res, summary_res, prov_res) == (True, "3 träffar (mock)", "mock")
    assert chat_agent._strip_control_tags('Hej <tool_call>{"name":"x"}</tool_call>!') == "Hej !"


def test_run_bounded_wp_tool_loop_honors_agent_tools_and_loops_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks_facade = iter([10.0, 15.0])
    monkeypatch.setattr(agent_tools, "WP_TOOL_MAX_SECONDS", 1.0)
    monkeypatch.setattr(agent_tools.time, "monotonic", lambda: next(ticks_facade))

    calls_seen: list[str] = []

    def _fake_execute(name: str, *_args: Any, **_kwargs: Any) -> ToolOutput:
        calls_seen.append(name)
        return ToolOutput({"ok": True, "sites": ["mock-shop"]}, site_id="mock-shop")

    monkeypatch.setattr(agent_tools, "WpAgentTools", lambda: SimpleNamespace(execute=_fake_execute))

    res_facade = drift_loop.run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
        [{"role": "user", "content": "lista sajter"}],
        complete=lambda _m: ("klart", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="c-facade",
        wp_intent=True,
    )
    assert res_facade.handled is True
    assert calls_seen == ["wp_list_sites"]
    assert res_facade.results[-1]["error_class"] == "ToolTimeBudgetExceeded"
    assert res_facade.tool_seconds == pytest.approx(5.0)

    ticks_loops = iter([100.0, 102.5])
    monkeypatch.setattr(loops, "_monotonic", lambda: next(ticks_loops))
    res_loops = loops.run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
        [{"role": "user", "content": "lista sajter igen"}],
        complete=lambda _m: ("klart", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="c-loops",
        wp_intent=True,
    )
    assert res_loops.handled is True
    assert res_loops.results[-1]["error_class"] == "ToolTimeBudgetExceeded"
    assert res_loops.tool_seconds == pytest.approx(2.5)


def test_run_bounded_wp_tool_loop_honors_max_calls_and_read_only_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loops, "WP_TOOL_MAX_CALLS", 1)
    monkeypatch.setattr(loops, "_monotonic", lambda: 1.0)
    fake_tools = SimpleNamespace(
        execute=lambda *_a, **_kw: ToolOutput({"ok": True, "sites": ["mock-shop"]}, site_id="mock-shop")
    )
    responses = iter(
        [
            '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
            "Sammanfattad efter gräns.",
        ]
    )
    msgs: list[dict[str, str]] = [{"role": "user", "content": "lista"}]
    res = drift_loop.run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
        msgs,
        complete=lambda _m: (next(responses), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="c-cap",
        tools=fake_tools,
        wp_intent=True,
    )
    assert res.handled is True
    assert res.calls == 1
    assert "Sammanfattad" in res.content

    blocked_msgs: list[dict[str, str]] = [{"role": "user", "content": "uppdatera"}]
    ro_res = drift_loop.run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_prepare_update_plan","arguments":{"site_id":"mock-shop"}}</tool_call>',
        blocked_msgs,
        complete=lambda _m: ("Bekräfta först via clarify.", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="c-ro",
        tools=fake_tools,
        wp_intent=True,
        read_only_only=True,
    )
    assert ro_res.handled is True
    assert ro_res.results[0]["error_class"] == "ClarificationRequired"
