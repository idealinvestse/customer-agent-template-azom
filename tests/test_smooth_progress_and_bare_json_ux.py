"""Tests for smooth status UX, bubble ordering, bare-JSON suppression, parallel reads, and dashboard buttons."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent, handlers, wp_turn
from ecom_ops.bot.change_clarifier import (
    parse_clarify_block,
    render_clarification_message,
    strip_clarify_tags,
)
from ecom_ops.bot.chat_agent import (
    ChatResult,
    _clip_history_for_profile,
    _fulfill_model_tool_call,
    _run_fast_read_loop,
    _run_non_wp_read_loop,
    _SafeTextStream,
    run_chat,
)
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.progress_events import (
    LiveStatusBoard,
    ProgressEvent,
    format_progress_line,
    mark_event_consumer,
)
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.store import ConversationStore
from ecom_ops.bot.telegram_transport import PerChatRateLimiter
from ecom_ops.wp_ops.tools.progress import provenance_for, review_notice, with_review_notice


@pytest.fixture()
def env_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100,200")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,200:jonatan")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "ecom_ops.bot.chat_agent.Telemetry.within_budget", lambda self, cap: True
    )
    return tmp_path


def test_live_turn_never_creates_status_below_existing_answer_bubble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []
    next_id = [100]

    def fake_api(_token: str, method: str, **params: object) -> dict:
        calls.append((method, dict(params)))
        if method == "sendMessage":
            next_id[0] += 1
            return {"ok": True, "result": {"message_id": next_id[0]}}
        return {"ok": True, "result": {}}

    monkeypatch.setattr(bot_main, "_api", fake_api)
    turn = bot_main._LiveTelegramTurn(
        "tok",
        42,
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn.timer.cancel()

    # Stream enough text to create an answer bubble first
    turn.on_text_delta("Här kommer ett långt svar som skickas direkt.")
    assert turn.answer_message_ids == [101]
    assert turn.status_message_id is None

    # A late tool/phase progress event MUST NOT create status_message_id below answer_message_ids
    turn.on_progress(
        ProgressEvent(
            step_id="late-tool",
            tool="lookup_order",
            label="Orderuppslag",
            phase="started",
        )
    )
    turn._refresh_status(force=True)
    assert turn.status_message_id is None
    assert [m for m, _p in calls if m == "sendMessage"] == ["sendMessage"]

    turn.finish(BotReply(text="Här kommer ett långt svar som skickas direkt."))


def test_live_turn_creates_status_immediately_on_tool_or_research_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []
    next_id = [200]

    def fake_api(_token: str, method: str, **params: object) -> dict:
        calls.append((method, dict(params)))
        if method == "sendMessage":
            next_id[0] += 1
            return {"ok": True, "result": {"message_id": next_id[0]}}
        return {"ok": True, "result": {}}

    monkeypatch.setattr(bot_main, "_api", fake_api)
    turn = bot_main._LiveTelegramTurn(
        "tok",
        77,
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn.timer.cancel()

    # model_router running event alone respects status_delay (does not force-send at t=0)
    turn.on_progress(
        ProgressEvent(
            step_id="model-draft",
            tool="model_router",
            label="Formulerar svar",
            phase="running",
        )
    )
    assert turn.status_message_id is None

    # Concrete tool started event immediately creates status_message_id without 1.5s wait
    turn.on_progress(
        ProgressEvent(
            step_id="tool-1",
            tool="wp_list_products",
            label="Produktlista",
            phase="started",
            detail="azom-no",
        )
    )
    assert turn.status_message_id == 201
    assert any(m == "sendMessage" and "Produktlista" in str(p.get("text")) for m, p in calls)
    turn.fail()

    # Research phase event also creates status_message_id immediately
    calls.clear()
    turn2 = bot_main._LiveTelegramTurn(
        "tok",
        78,
        kind="research",
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn2.timer.cancel()
    turn2.on_progress(
        ProgressEvent(
            step_id="res-search",
            tool="research",
            label="Söker externa källor",
            phase="research:searching",
        )
    )
    assert turn2.status_message_id == 202
    turn2.fail()


def test_dispatch_wp_tool_loop_suppresses_text_deltas_but_keeps_phase_change(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_setup
    deltas: list[str] = []
    phases: list[dict] = []

    def fake_chat_completion(
        messages,
        *,
        on_text_delta=None,
        on_text_reset=None,
        on_phase_change=None,
        **kwargs,
    ):
        del messages, on_text_reset, kwargs
        if on_phase_change:
            on_phase_change({"phase": "reasoning", "route_id": "test_route"})
        if on_text_delta:
            on_text_delta("SHOULD NOT STREAM")
        return "Slutligt WP-svar", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_chat_completion)

    calls_seen: list[str] = []

    def fake_wp_loop(content, messages, *, complete, complete_final=None, **kwargs):
        del content, messages, kwargs
        c_txt, _ = complete([{"role": "user", "content": "step"}])
        calls_seen.append(c_txt)
        if complete_final:
            f_txt, _ = complete_final([{"role": "user", "content": "final"}])
            calls_seen.append(f_txt)
        return type(
            "_Res",
            (),
            {
                "handled": True,
                "calls": 1,
                "content": "Färdigt svar från WP-loop",
                "followup_cost_usd": 0.0,
                "site_id": "mock-shop",
                "operation_ids": (),
                "stage_plan_id": None,
                "review_stage_plan_id": None,
                "attachments": (),
                "model_error": False,
                "active_review_meta": None,
                "results": [],
                "tool_seconds": 0.1,
            },
        )()

    monkeypatch.setattr(chat_agent, "run_bounded_wp_tool_loop", fake_wp_loop)

    # First call returns bare JSON tool call; intermediate loop calls must suppress text deltas!
    first_turn = {"done": False}

    def outer_chat(
        messages,
        *,
        on_text_delta=None,
        on_text_reset=None,
        on_phase_change=None,
        **kwargs,
    ):
        if not first_turn["done"]:
            first_turn["done"] = True
            return 'quicklich\n{"name":"wp_list_sites","arguments":{}}', 0.0
        return fake_chat_completion(
            messages,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_phase_change=on_phase_change,
            **kwargs,
        )

    monkeypatch.setattr(chat_agent, "chat_completion", outer_chat)

    res = run_chat(
        "Lista alla WordPress-sajter",
        actor="oscar",
        on_text_delta=deltas.append,
        on_phase_change=phases.append,
    )
    assert res.text == "Färdigt svar från WP-loop"
    assert deltas == []
    assert any(p.get("phase") == "reasoning" for p in phases)
    assert len(calls_seen) == 2


def test_dispatch_wp_tool_loop_normalizes_bare_and_fenced_file_tool_calls() -> None:
    seen_initial: list[str] = []
    state = wp_turn.prepare_wp_turn(
        user_message="Kolla tema i mock-shop",
        session={},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=chat_agent.CASES_INTENT_RE,
        marketing_intent_re=chat_agent.MARKETING_INTENT_RE,
    )

    def fake_file_loop(content, messages, **kwargs):
        del messages, kwargs
        seen_initial.append(content)
        return type(
            "_Res",
            (),
            {
                "handled": True,
                "calls": 1,
                "content": "Fil läst.",
                "followup_cost_usd": 0.0,
                "site_id": "mock-shop",
                "operation_ids": (),
                "stage_plan_id": None,
                "review_stage_plan_id": None,
                "attachments": (),
                "model_error": False,
                "active_review_meta": None,
                "results": [],
                "tool_seconds": 0.1,
            },
        )()

    fenced_bare = 'quicklich\n```json\n{"name":"wp_list_workspaces","arguments":{"site_id":"mock-shop"}}\n```'
    assert wp_turn.use_file_tool_loop(fenced_bare) is True
    outcome = wp_turn.dispatch_wp_tool_loop(
        content=fenced_bare,
        messages=[{"role": "user", "content": "Kolla tema"}],
        state=state,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        site="azom",
        session_max_tokens=1000,
        session_think_effort=None,
        complete_stream=lambda _m, **_k: ("ok", 0.0),
        run_file_loop_fn=fake_file_loop,
        run_wp_loop_fn=lambda *_a, **_k: None,
        before_tool=lambda: [],
        telemetry=chat_agent.default_telemetry,
        provenance="mock",
    )
    assert outcome.handled is True
    assert seen_initial and seen_initial[0].startswith("<tool_call>")
    assert '"wp_list_workspaces"' in seen_initial[0]


@pytest.mark.parametrize(
    ("raw", "expected_prefix"),
    [
        ('{"name":"wp_list_products","arguments":{"site_id":"azom-no"}}', ""),
        ('quicklich\n{"name":"lookup_order","arguments":{"order_id":"1001"}}', ""),
        (
            'Jag kollar först.\nquicklich\n```json\n{"name":"web_search","arguments":{"query":"volvo"}}\n```',
            "Jag kollar först.\n",
        ),
        (
            'quicklich\n<clarify>{"mode":"confirm","understanding":"u","question":"q"}</clarify>',
            "",
        ),
    ],
)
def test_safe_text_stream_withholds_bare_fenced_tool_json_and_preambles(
    raw: str, expected_prefix: str
) -> None:
    emitted: list[str] = []
    stream = _SafeTextStream(emitted.append, lambda: emitted.clear())
    for ch in raw:
        stream.push(ch)
    stream.finish(raw)
    joined = "".join(emitted)
    assert "quicklich" not in joined.lower()
    assert '{"name"' not in joined
    assert "<clarify" not in joined.lower()
    assert joined == expected_prefix


def test_safe_text_stream_allows_harmless_prose_json_and_css_fences() -> None:
    prose = 'Analysis av sidan visar: {"pris": 499, "valuta": "SEK"}'
    emitted1: list[str] = []
    s1 = _SafeTextStream(emitted1.append, None)
    for ch in prose:
        s1.push(ch)
    s1.finish(prose)
    assert "".join(emitted1) == prose

    css = "Här är CSS:\n```css\n.btn { color: red; }\n```"
    emitted2: list[str] = []
    s2 = _SafeTextStream(emitted2.append, None)
    for idx in range(0, len(css), 3):
        s2.push(css[idx : idx + 3])
    s2.finish(css)
    assert "".join(emitted2) == css


def test_strip_clarify_tags_and_parse_clarify_block_clean_preambles_and_bare_json() -> None:
    raw = (
        'quicklich\n'
        '{"name":"wp_list_products","arguments":{"site_id":"azom-no"}}\n\n'
        "Jag har kollat katalogen.\n"
        '<clarify>quicklich\n{"mode":"options","category":"wp_visual",'
        '"understanding":"Du vill justera knappen.",'
        '"question":"Vilken färg föredrar du?",'
        '"options":[{"id":"1","label":"Mörkblå","recommended":true},{"id":"2","label":"Grön"}]}'
        "</clarify>"
    )
    intro = strip_clarify_tags(raw)
    assert intro == "Jag har kollat katalogen."
    prop = parse_clarify_block(raw, original_request="Fixa knappen", round_num=1)
    assert prop is not None
    rendered = render_clarification_message(prop, intro=intro)
    assert "quicklich" not in rendered.lower()
    assert "wp_list_products" not in rendered
    assert "Jag har kollat katalogen." in rendered


def test_bare_json_fulfill_and_fast_read_loop(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_setup
    monkeypatch.setattr(
        chat_agent,
        "tool_lookup_order",
        lambda oid, domain=None: f"Order #{oid}\nStatus: completed",
    )

    fulfilled = _fulfill_model_tool_call(
        'quicklich\n{"name":"lookup_order","arguments":{"order_id":"1001"}}',
        domain="azom.se",
        offset=0,
    )
    assert fulfilled is not None
    assert "Order #1001" in fulfilled[0]

    calls = {"n": 0}

    def complete_fast(_msgs):
        calls["n"] += 1
        if calls["n"] == 1:
            return 'quicklich\n{"name":"lookup_order","arguments":{"order_id":"1001"}}', 0.0
        return "Order #1001 är klar.", 0.0

    reply, _cost, _shown = _run_fast_read_loop(
        messages=[{"role": "user", "content": "Kolla order 1001"}],
        tool_bits=[],
        complete_fast=complete_fast,
        domain="azom.se",
        offset=0,
        on_progress=None,
        on_text_reset=None,
        started_at=time.monotonic(),
    )
    assert reply == "Order #1001 är klar."

    # Unexecuted malformed bare tool call must never leak raw JSON
    reply2, _c2, _s2 = _run_fast_read_loop(
        messages=[{"role": "user", "content": "Test"}],
        tool_bits=[],
        complete_fast=lambda _m: ('quicklich\n{"name":"wp_list_sites","arguments":{}}', 0.0),
        domain="azom.se",
        offset=0,
        on_progress=None,
        on_text_reset=None,
        started_at=time.monotonic(),
    )
    assert '{"name"' not in reply2
    assert "quicklich" not in reply2.lower()


def test_non_wp_read_loop_parallel_reads_and_run_chat_bare_json(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_setup
    seen_threads: list[int] = []
    barrier = threading.Barrier(2, timeout=2.0)

    def fake_lookup(oid: str, domain: str | None = None) -> str:
        del domain
        seen_threads.append(threading.get_ident())
        barrier.wait()
        return f"Order #{oid}\nStatus: processing"

    monkeypatch.setattr(chat_agent, "tool_lookup_order", fake_lookup)
    monkeypatch.setattr(
        chat_agent._research_tools,
        "execute_research_tool",
        lambda name, args, **_k: {
            "ok": True,
            "provenance": "mock",
            "hits_count": 2,
            "content": "Träff 1",
        },
    )

    events: list[ProgressEvent] = []

    @mark_event_consumer
    def on_progress(ev: ProgressEvent) -> None:
        events.append(ev)

    initial_bare_multi = "\n".join(
        [
            'quicklich',
            json.dumps({"name": "lookup_order", "arguments": {"order_id": "1001"}}),
            json.dumps({"name": "lookup_order", "arguments": {"order_id": "1002"}}),
            json.dumps({"name": "web_search", "arguments": {"query": "carplay volvo"}}),
        ]
    )

    text, _cost, _shown, _rid = _run_non_wp_read_loop(
        initial_content=initial_bare_multi,
        messages=[{"role": "user", "content": "Kolla 1001, 1002 och sök carplay"}],
        complete_synth=lambda _msgs: ("Allt hämtat parallellt.", 0.0),
        domain="azom.se",
        offset=0,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        on_progress=on_progress,
        clear_stream=None,
        on_checkpoint=None,
        taint=None,
        on_enqueue=None,
    )
    assert text == "Allt hämtat parallellt."
    # Two lookup_order calls synchronized on Barrier(2) proving true concurrent execution
    assert len(set(seen_threads)) == 2
    batch_events = [e for e in events if e.batch_id is not None]
    assert len(batch_events) == 6  # 3 started + 3 completed
    assert len({e.batch_id for e in batch_events}) == 1
    assert all(e.batch_size == 3 for e in batch_events)

    # Also verify run_chat enters _run_non_wp_read_loop on bare JSON without <tool_call> tags
    responses = iter(
        [
            ('quicklich\n{"name":"web_search","arguments":{"query":"volvo carplay"}}', 0.0),
            ("Hittade 2 träffar.", 0.0),
        ]
    )
    monkeypatch.setattr(
        chat_agent, "chat_completion", lambda _msgs, **_kwargs: next(responses)
    )
    res = run_chat("Sök på webben om volvo carplay", actor="oscar")
    assert res.text == "Hittade 2 träffar."


def test_clip_history_for_profile_scrubs_raw_tool_json_turns() -> None:
    hist = [
        {"role": "user", "content": "Visa produkter"},
        {"role": "assistant", "content": 'quicklich\n{"name":"wp_list_products","arguments":{"site_id":"azom-no"}}'},
        {"role": "assistant", "content": '<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>'},
        {"role": "assistant", "content": 'Här är listan.\n{"name":"wp_list_sites","arguments":{}}'},
    ]
    clipped = _clip_history_for_profile(hist)
    assert len(clipped) == 2
    assert clipped[0]["role"] == "user"
    assert clipped[1] == {"role": "assistant", "content": "Här är listan."}


def test_progress_event_retry_batch_and_compact_finished_board() -> None:
    ev = ProgressEvent(
        step_id="s1",
        tool="wp_preview_page",
        label="Förhandsvisning",
        phase="completed",
        retry_count=2,
        batch_id="batch-abc",
        batch_size=3,
        elapsed_ms=420,
        provenance="arbetsyta",
        outcome="desktop + mobil klar",
    )
    line = format_progress_line(ev)
    assert "↻2" in line

    bad_ev = ProgressEvent(
        step_id="s2",
        tool="woo",
        label="Order",
        phase="started",
        retry_count=-5,
        batch_id="b" * 100,
        batch_size=0,
    ).sanitized()
    assert bad_ev.retry_count == 0
    assert len(bad_ev.batch_id or "") <= 48
    assert bad_ev.batch_size is None

    board = LiveStatusBoard(job_id="job12345", kind="page_review", started_at=100.0)
    board.model_route = "chatgpt_oauth"
    # Record 2 parallel steps + 6 sequential steps (8 total > 6) including 1 warning + 1 preview + retry
    board.record(
        ProgressEvent(
            step_id="p1",
            tool="wp_list_products",
            label="Produktlista",
            phase="completed",
            batch_id="b1",
            batch_size=2,
            outcome="5 produkter",
        )
    )
    board.record(
        ProgressEvent(
            step_id="p2",
            tool="wp_list_pages",
            label="Sidlista",
            phase="completed",
            batch_id="b1",
            batch_size=2,
            outcome="3 sidor",
        )
    )
    for i in range(1, 5):
        board.record(
            ProgressEvent(
                step_id=f"seq-{i}",
                tool="wp_read_theme_plugin_file",
                label=f"Läser fil {i}",
                phase="completed",
                retry_count=1 if i == 2 else 0,
                outcome="läst",
            )
        )
    board.record(
        ProgressEvent(
            step_id="warn-1",
            tool="wp_inspect_element",
            label="DOM-kontroll",
            phase="failed",
            outcome="selector saknas",
            error_class="NotFound",
        )
    )
    board.record(
        ProgressEvent(
            step_id="prev-1",
            tool="wp_preview_page",
            label="Förhandsvisning",
            phase="completed",
            outcome="wr-123456789abc klar",
        )
    )

    running_render = board.render(now=102.0)
    assert "⚡ Parallellt (2 verktyg)" in running_render
    assert "├─ " in running_render
    assert "└─ " in running_render
    assert "↻1" in running_render

    board.mark_finished(ok=True, now=104.5)
    finished_render = board.render(now=104.5)
    assert "8 steg" in finished_render
    assert "1 parallell" in finished_render
    assert "↻1" in finished_render
    assert "4.5s" in finished_render
    assert "chatgpt_oauth" in finished_render
    assert "… (" in finished_render
    assert "DOM-kontroll" in finished_render
    assert "Förhandsvisning" in finished_render


def test_wp_progress_provenance_and_review_notice_formatting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    assert provenance_for("wp_list_sites", {"live_calls": False}) == "mock"
    assert provenance_for("wp_list_workspaces", {"live_calls": False}) == "arbetsyta"

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert provenance_for("wp_list_sites", {"ok": False, "live_calls": False}) == ""
    assert provenance_for("wp_list_sites", {"ok": True, "live_calls": True}) == "live"

    results = [
        {
            "site_id": "azom-no",
            "plan_id": "wr-123456789abc",
            "review_path": "/wp/azom-no/reviews/wr-123456789abc",
            "risk": "low",
        }
    ]
    assert len(review_notice(results).splitlines()) == 1
    combined = with_review_notice(
        "Se [Öppna granskning](/wp/azom-no/reviews/wr-123456789abc) för diff.",
        results,
    )
    assert "(/wp/" not in combined
    assert "Se Öppna granskning för diff.\n\nGranskning wr-123456789abc" in combined


def test_handlers_attaches_dashboard_url_button_and_cleans_relative_links(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ConversationStore(env_setup / "state.json")
    bot = BotHandler(store=store)
    monkeypatch.setenv("AZOM_DASHBOARD_PUBLIC_URL", "https://dashboard.azom.no")

    monkeypatch.setattr(
        handlers,
        "run_chat",
        lambda *_args, **_kwargs: ChatResult(
            text=(
                "Se [Granskning](/wp/azom-no/reviews/wr-abcdef012345) "
                "på https://dashboard.azom.no/wp/azom-no/reviews/wr-abcdef012345"
            ),
            messages=[
                {"role": "user", "content": "status"},
                {"role": "assistant", "content": "ok"},
            ],
        ),
    )
    reply = bot.handle(100, "Kolla granskning")
    assert "(/wp/" not in reply.text
    assert "Se Granskning på https://dashboard.azom.no/wp/azom-no/reviews/wr-abcdef012345" in reply.text
    assert reply.actions is not None
    btn = reply.actions.rows[0][0]
    assert btn.label == "🔗 Öppna i Dashboard"
    assert btn.url == "https://dashboard.azom.no/wp/azom-no/reviews/wr-abcdef012345"

    # Untrusted host when AZOM_DASHBOARD_PUBLIC_URL is set must NOT produce a button
    monkeypatch.setattr(
        handlers,
        "run_chat",
        lambda *_args, **_kwargs: ChatResult(
            text="Kolla https://evil.example.com/wp/azom-no/reviews/wr-abcdef012345",
            messages=[],
        ),
    )
    reply_untrusted = bot.handle(100, "Kolla annan länk")
    assert reply_untrusted.actions is None
