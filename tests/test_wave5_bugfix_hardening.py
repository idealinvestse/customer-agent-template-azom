"""Wave 5 regression tests covering 10 deep audit bug fixes across bot, WP loops, router SSE, and SQLite."""

from __future__ import annotations

import sqlite3
import types
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent, wp_turn
from ecom_ops.bot.change_clarifier import (
    has_tool_call_artifact,
    strip_clarify_tags,
    strip_tool_call_artifacts,
)
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import mark_event_consumer
from ecom_ops.bot.wp_session import build_pre_clarify_snapshot, valid_pre_clarify_snapshot
from ecom_ops.model_router.openai_chatgpt import OpenAIChatGPTOAuthRoute
from ecom_ops.research.store import ResearchStore
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.tools.loops import _has_tool_directive, run_bounded_wp_tool_loop
from ecom_ops.wp_ops.tools.pages import handle_build_sample_data
from ecom_ops.wp_ops.tools.types import ToolContext, ToolOutput
from ecom_ops.wp_ops.tools.validation import parse_tool_calls


def _clear_data_caches() -> None:
    return None


def test_wave5_bug1_plural_tool_calls_and_array_stripping() -> None:
    raw = (
        "quicklich\n"
        '<tool_calls>[{"name":"wp_list_products","arguments":{"limit":2}},'
        '{"name":"wp_list_pages","arguments":{"limit":2}}]</tool_calls>'
    )
    assert has_tool_call_artifact(raw) is True
    assert strip_tool_call_artifacts(raw) == ""
    assert strip_clarify_tags(raw) == ""

    bare_array = 'Klar:\n[{"name":"wp_list_products","arguments":{"limit":1}},{"name":"wp_list_pages","arguments":{"limit":1}}]'
    assert strip_tool_call_artifacts(bare_array) == "Klar:"

    # Prose mentioning "<tool_call>" does not suppress a trailing valid fenced JSON directive.
    mixed = 'Använd inte <tool_call> i texten</tool_call>\n```json\n{"name":"wp_list_products","arguments":{"limit":3}}\n```'
    parsed = parse_tool_calls(mixed, allowed_names=frozenset({"wp_list_products"}), allow_bare=True)
    assert parsed == [("wp_list_products", {"limit": 3})]


def test_wave5_bug2_safe_text_stream_holds_large_bare_and_plural_tool_calls() -> None:
    emitted: list[str] = []
    stream = chat_agent._SafeTextStream(emitted.append, None, lambda: emitted.clear())
    big_val = "x" * 1200
    payload = 'Förtext {"name":"wp_list_products","arguments":{"search":"' + big_val + '"}}'
    for idx in range(0, len(payload), 25):
        stream.push(payload[idx : idx + 25])
    stream.finish(payload)
    joined = "".join(emitted)
    assert joined.strip() == "Förtext"
    assert '"name"' not in joined
    assert big_val not in joined

    emitted_plural: list[str] = []
    stream2 = chat_agent._SafeTextStream(emitted_plural.append, None, lambda: emitted_plural.clear())
    plural_payload = 'Hej <tool_calls>[{"name":"wp_list_products","arguments":{}}]</tool_calls>'
    for idx in range(0, len(plural_payload), 7):
        stream2.push(plural_payload[idx : idx + 7])
    stream2.finish(plural_payload)
    assert "".join(emitted_plural).strip() == "Hej"


def test_wave5_bug3_wp_drift_loop_read_only_only_blocks_mutating_tools() -> None:
    calls_executed: list[str] = []

    class FakeTools:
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
            calls_executed.append(name)
            return ToolOutput({"ok": True, "status": "ok", "site_id": "mock-shop"}, "mock-shop")

    prompts = iter(
        [
            '<tool_call>{"name":"wp_prepare_update_plan","arguments":{"site_id":"mock-shop"}}</tool_call>',
            '<clarify>{"mode":"confirm","category":"wp_visual","target_summary":"Uppdatering mock-shop","understanding":"Vill förbereda uppdatering","question":"Bekräfta?","plan_steps":["Plan"]}</clarify>',
        ]
    )
    events: list[Any] = []

    @mark_event_consumer
    def _capture_event(ev: Any) -> None:
        events.append(ev)

    res = run_bounded_wp_tool_loop(
        next(prompts),
        [],
        complete=lambda _msgs: (next(prompts), 0.0),
        actor="agent",
        channel="telegram",
        conversation_id="telegram:w5-b3",
        tools=FakeTools(),
        wp_intent=True,
        on_progress=_capture_event,
        read_only_only=True,
    )
    assert res.handled is True
    assert res.calls == 0
    assert calls_executed == []
    assert any(row.get("error_class") == "ClarificationRequired" for row in res.results)
    assert any(getattr(ev, "error_class", None) == "ClarificationRequired" for ev in events)


def test_wave5_bug4_prose_directive_round2_and_chat_core_dispatch() -> None:
    assert _has_tool_directive("Jag körde inget <tool_call> eftersom det inte behövdes.", allowed_names=frozenset({"wp_list_sites"})) is False
    assert _has_tool_directive("<tool_call>{bad json</tool_call>", allowed_names=frozenset({"wp_list_sites"})) is True
    assert _has_tool_directive('<tool_call>{"name":"wp_list_', allowed_names=frozenset({"wp_list_sites"})) is True

    # Round 2 switching from a WP tool to a non-WP tool must preserve Round 1 results.
    class FakeTools:
        def execute(self, name: str, arguments: dict[str, Any], **kwargs: Any) -> ToolOutput:
            del arguments, kwargs
            assert name == "wp_list_sites"
            return ToolOutput({"ok": True, "status": "ok", "sites": [{"id": "mock-shop"}]}, "mock-shop")

    res = run_bounded_wp_tool_loop(
        '<tool_call>{"name":"wp_list_sites","arguments":{}}</tool_call>',
        [],
        complete=lambda _msgs: ('<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>', 0.0),
        actor="agent",
        channel="telegram",
        conversation_id="telegram:w5-b4",
        tools=FakeTools(),
        wp_intent=True,
    )
    assert res.handled is True
    assert res.calls == 1
    assert res.site_id == "mock-shop"

    # dispatch_wp_tool_loop must hand off chat_core read tools when not in WP turn.
    state = types.SimpleNamespace(
        prompt_mode="chat_core",
        has_wp_site_context=False,
        active_wp_review_out=None,
        wp_ops_context=None,
        prior_active_review=None,
        site_id=None,
        has_wp_drift_intent=False,
        has_wp_code_intent=False,
        default_profile_id="chat_general",
    )
    outcome = wp_turn.dispatch_wp_tool_loop(
        content='<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>',
        messages=[],
        state=state,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:w5-b4b",
        site="azom",
        session_max_tokens=1024,
        session_think_effort=None,
        complete_stream=lambda *_a, **_k: ("", 0.0),
        run_file_loop_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not run file loop")),
        run_wp_loop_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not run wp loop")),
        before_tool=lambda: [],
        telemetry=chat_agent.default_telemetry,
        provenance="mock",
    )
    assert outcome.handled is False


def test_wave5_bug5_openai_sse_output_index_zero_and_done_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    class _FakeResp:
        def __init__(self, lines: list[str]) -> None:
            self._lines = lines
            self.closed = False

        def iter_lines(self, decode_unicode: bool = True):
            del decode_unicode
            return iter(self._lines)

        def close(self) -> None:
            self.closed = True

    route = OpenAIChatGPTOAuthRoute()
    lines = [
        'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"fc_0","call_id":"call_0","type":"function_call","name":"lookup_order","arguments":""}}',
        'data: {"type":"response.function_call_arguments.delta","output_index":0,"delta":"{\\"order_id\\":"}',
        'data: {"type":"response.function_call_arguments.delta","output_index":0,"delta":"\\"1001\\"}"}',
        'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"fc_0","call_id":"call_0","type":"function_call","name":"lookup_order","arguments":""}}',
        'data: [DONE]',
    ]
    tool_calls_out: list[dict[str, Any]] = []
    text, _usage = route._read_sse(_FakeResp(lines), tool_calls_out=tool_calls_out)
    assert text == ""
    assert len(tool_calls_out) == 1
    assert tool_calls_out[0]["id"] == "call_0"
    assert tool_calls_out[0]["name"] == "lookup_order"
    assert tool_calls_out[0]["arguments"] == {"order_id": "1001"}


def test_wave5_bug6_native_tools_parity_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "0")
    assert wp_turn.resolve_non_wp_read_native_tools() is None

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    schemas = wp_turn.resolve_non_wp_read_native_tools(include_fast_reads=True) or []
    names = {item["name"] for item in schemas}
    assert "lookup_order" in names
    assert "list_recent_orders" in names
    assert "web_search" in names

    # Already bare JSON present -> do not duplicate with <tool_call> tag
    fake_res = types.SimpleNamespace(
        tool_calls=[{"name": "lookup_order", "arguments": {"order_id": "1001"}}]
    )
    bare = '{"name":"lookup_order","arguments":{"order_id":"1001"}}'
    merged = wp_turn.merge_native_tool_calls(bare, fake_res)
    assert merged == bare


def test_wave5_bug7_pre_clarify_snapshot_cleared_when_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_data_caches()
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-fake")

    snap = build_pre_clarify_snapshot(site_id="mock-shop", product_id=77, preview_path="/produkt/test")
    assert valid_pre_clarify_snapshot(snap, site_id="mock-shop") is not None

    monkeypatch.setattr(chat_agent, "chat_completion", lambda *_a, **_k: ("Klart, här är svaret.", 0.001))
    session = {
        "history": [],
        "wp_ops_context": {
            "actor_id": "jonatan",
            "channel": "telegram",
            "conversation_id": "telegram:w5-b7",
            "site_id": "mock-shop",
            "operation_ids": [],
            "pre_clarify_snapshot": snap,
        },
    }
    res = chat_agent.run_chat(
        "Fortsätt",
        session=session,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:w5-b7",
        clarification_confirmed=True,
        clarification_context="[Förtydligande: visa status]",
    )
    assert isinstance(res.wp_ops_context, dict)
    assert "pre_clarify_snapshot" not in res.wp_ops_context

    # Also verify append_wp_context_blocks skips pre_clarify_snapshot on new page/site switch.
    state = types.SimpleNamespace(
        explicit_site_id=None,
        active_wp_review_out=None,
        is_wp_continuation=False,
        pending_wp_task=None,
        site_id="mock-shop",
        prompt_mode="chat_wp_file",
        has_wp_site_context=True,
        wp_ops_context={"site_id": "mock-shop", "pre_clarify_snapshot": snap},
        site_switch=False,
        is_new_page_request=True,
    )
    ctx_block = wp_turn.append_wp_context_blocks("", state)
    assert "Pre-clarify discovery snapshot" not in ctx_block


def test_wave5_bug8_poller_timeout_error_does_not_record_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-test-token-123")
    monkeypatch.setattr(bot_main, "_register_commands", lambda _t: None)
    monkeypatch.setattr(bot_main, "ensure_research_worker_started", lambda **_k: None, raising=False)
    import ecom_ops.research.worker as rw

    monkeypatch.setattr(rw, "ensure_research_worker_started", lambda **_k: None)

    recorded: list[tuple[str, BaseException]] = []
    monkeypatch.setattr(bot_main, "_record_poller_error", lambda src, exc, **_k: recorded.append((src, exc)))

    monkeypatch.setattr(bot_main.signal, "signal", lambda _sig, _fn: None)

    poll_calls = {"n": 0}

    def _fake_api(_token: str, method: str, **kwargs: Any) -> dict[str, Any]:
        if method == "getUpdates":
            poll_calls["n"] += 1
            if poll_calls["n"] == 1:
                assert kwargs.get("_http_timeout") == 65
                raise TimeoutError("timed out")
            raise KeyboardInterrupt()
        return {"ok": True, "result": {}}

    monkeypatch.setattr(bot_main, "_api", _fake_api)
    rc = bot_main.main()
    assert rc == 0
    assert recorded == []


def test_wave5_bug9_daemon_read_session_releases_wal_read_marks(tmp_path: Path) -> None:
    store = TelegramJobStore(path=tmp_path / "telegram_jobs.sqlite3")
    rstore = ResearchStore(path=tmp_path / "research_jobs.sqlite3", artifacts_dir=tmp_path / "res_art")
    with store.daemon_read_session(), rstore.daemon_read_session():
        assert store.pending_reconciliation() == []
        assert store.undelivered_results(limit=5) == []
        assert rstore.claim_next("worker-1") is None
        with sqlite3.connect(store.path, isolation_level=None) as wconn:
            mode, log_frames, ckpt_frames = wconn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert mode == 0
            assert log_frames == 0 and ckpt_frames == 0
        with sqlite3.connect(rstore.path, isolation_level=None) as rconn:
            mode, log_frames, ckpt_frames = rconn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert mode == 0
            assert log_frames == 0 and ckpt_frames == 0


def test_wave5_bug10_wp_build_sample_data_survives_thread_errors() -> None:
    site_obj = types.SimpleNamespace(
        id="mock-shop",
        display_name="Mock Shop",
        canonical_url="https://mock.test",
        environment="staging",
    )

    class _BrokenTools(WpAgentTools):
        def __init__(self) -> None:
            super().__init__(service=None)

        def _site_for_preview(self, site_id: str, actor: str) -> tuple[Any, ToolOutput | None]:
            del site_id, actor
            return site_obj, None

        def _get_product(self, site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
            del site_id, actor
            if int(args.get("product_id", 0)) == 20:
                raise RuntimeError("boom")
            return ToolOutput({"ok": True, "product": {"id": 10, "name": "OK Prod", "price": "199", "image_url": "https://img/a.jpg"}}, "mock-shop")

        def _list_products(self, site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
            del site_id, args, actor
            return ToolOutput({"ok": True, "products": [{"id": 11, "name": "Fallback Prod", "price": "299", "image_url": "https://img/b.jpg"}]}, "mock-shop")

        def _list_pages(self, site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
            del site_id, actor
            if args.get("search") == "setup":
                raise RuntimeError("page fail")
            return ToolOutput({"ok": True, "pages": [{"title": "Guide", "slug": "guide", "path": "/guide", "link": "https://mock.test/guide", "excerpt": "ok"}]}, "mock-shop")

    out = handle_build_sample_data(
        _BrokenTools(),
        ToolContext(actor="jonatan", site_id="mock-shop"),
        {"site_id": "mock-shop", "product_count": 2, "product_ids": [10, 20]},
    )
    assert out.data["ok"] is True
    assert len(out.data["products"]) == 2
    assert len(out.data["guides"]) == 1
