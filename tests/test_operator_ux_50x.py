"""Tests for Pillar 4: Callback Dedup, Clarification Velocity, Live Status Card & Operator Observability."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent
from ecom_ops.bot.change_clarifier import (
    CLARIFY_PROTOCOL_GUIDE,
    MAX_CLARIFY_ROUNDS,
    build_clarified_request_message,
    detect_change_ambiguity,
    has_explicit_clarify_target,
)
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.progress_events import (
    LiveStatusBoard,
    ProgressEvent,
    format_progress_line,
)
from ecom_ops.bot.store import ConversationStore
from ecom_ops.bot.wp_turn import WpLoopOutcome, _sanitize_tool_timings_ms
from ecom_ops.runtime_health import (
    _collect_loop_observability,
    collect_runtime_snapshot,
    format_ops_telegram_summary,
)


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_TELEMETRY_PATH", str(tmp_path / "telemetry.jsonl"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-operator-ux")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")
    return tmp_path


def _cb_update(
    update_id: int,
    *,
    chat_id: int = 100,
    data: str,
    message_id: int = 718,
    cb_id: str | None = None,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id or f"cbq-{update_id}",
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id}},
        },
    }


# ---------------------------------------------------------------------------
# 1. Double-Click Callback Dedup & Immediate UX Feedback
# ---------------------------------------------------------------------------


def test_clarify_go_double_click_dedup_toast_markup_and_telemetry(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    cstore = ConversationStore(env_setup / "state.json")
    bot = BotHandler(store=cstore, proposal_store=store)

    prop = store.create_proposal(
        100,
        kind="change_clarify",
        payload={
            "proposal": {
                "target_summary": "Volvo-kategorisida",
                "original_request": "Uppdatera Volvo-kategorisidan",
            },
            "original_request": "Uppdatera Volvo-kategorisidan",
            "round": 1,
        },
        site_id="azom-no",
        id_prefix="cl",
    )
    cid = prop["proposal_id"]
    cb_data = f"clarify:go:{cid}"

    api_calls: list[tuple[str, dict[str, Any]]] = []
    sent_replies: list[str] = []

    def fake_api(token: str, method: str, **params: Any) -> dict[str, Any]:
        api_calls.append((method, params))
        return {"ok": True, "result": True}

    monkeypatch.setattr(bot_main, "_api", fake_api)
    monkeypatch.setattr(
        bot_main,
        "_send_reply",
        lambda token, chat_id, reply, **kw: sent_replies.append(reply.text),
    )

    # First tap -> queued with human display_title, kind stays "callback"
    u1 = _cb_update(1001, data=cb_data, message_id=718, cb_id="cb-1")
    a1 = store.accept_update(u1)
    assert a1["disposition"] == "queued"
    job1 = store.get_job(a1["job_id"])
    assert job1 is not None
    assert job1["kind"] == "callback"
    assert job1["payload"]["display_title"] == "Volvo-kategorisida (azom-no)"

    bot_main._handle_accepted_update_feedback("tok", bot, store, u1, a1)
    # Toast "Startar…", inline buttons removed, no parallel-job spam
    assert any(
        m == "answerCallbackQuery" and p.get("text") == "Startar…"
        for m, p in api_calls
    )
    assert any(
        m == "editMessageReplyMarkup"
        and p.get("message_id") == 718
        and p.get("reply_markup") == {"inline_keyboard": []}
        for m, p in api_calls
    )
    assert sent_replies == []

    # Second tap on same button/message -> duplicate_callback, single job in DB
    api_calls.clear()
    u2 = _cb_update(1002, data=cb_data, message_id=718, cb_id="cb-2")
    a2 = store.accept_update(u2)
    assert a2["disposition"] == "duplicate_callback"
    assert a2["job_id"] == a1["job_id"]
    assert len(store.conversation_jobs("100")) == 1

    bot_main._handle_accepted_update_feedback("tok", bot, store, u2, a2)
    assert any(
        m == "answerCallbackQuery" and p.get("text") == "Redan startad — pågår…"
        for m, p in api_calls
    )
    assert sent_replies == []

    # Verify zero-PII telegram_callback_dedup telemetry event
    tel_file = env_setup / "telemetry.jsonl"
    assert tel_file.is_file()
    events = [json.loads(ln) for ln in tel_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    dedup_events = [e for e in events if e.get("action") == "telegram_callback_dedup"]
    assert len(dedup_events) == 1
    assert dedup_events[0]["meta"] == {"kind": "clarify", "reason": "duplicate_callback"}
    assert cid not in json.dumps(dedup_events[0])


def test_single_use_cb_dedup_while_running_and_after_recent_completion(
    env_setup: Path,
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    prop = store.create_proposal(
        100,
        kind="change_clarify",
        payload={"original_request": "Byt knappfärg"},
        id_prefix="cl",
    )
    cid = prop["proposal_id"]

    # Tap 1 queued and claimed (now running)
    a1 = store.accept_update(_cb_update(2001, data=f"clarify:go:{cid}", message_id=800))
    assert a1["disposition"] == "queued"
    claimed = store.claim_next(lease_seconds=60)
    assert claimed is not None and claimed["job_id"] == a1["job_id"]

    # Tap 2 on a different clarify action for the same proposal while job 1 is running -> deduped!
    a2 = store.accept_update(_cb_update(2002, data=f"clarify:pick:{cid}:opt1", message_id=801))
    assert a2["disposition"] == "duplicate_callback"
    assert a2["job_id"] == a1["job_id"]

    # Consume proposal & complete job 1 -> tap 3 within 15s is also deduped!
    assert store.consume_proposal(cid, chat_id=100) is not None
    store.complete_job(a1["job_id"], {"text": "Klar"}, state="completed")
    a3 = store.accept_update(_cb_update(2003, data=f"clarify:other:{cid}", message_id=802))
    assert a3["disposition"] == "duplicate_callback"
    assert a3["job_id"] == a1["job_id"]


def test_qr_and_wpreview_staging_callbacks_dedup_and_titles(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    cstore = ConversationStore(env_setup / "state.json")
    bot = BotHandler(store=cstore, proposal_store=store)

    # Quick reply dedup + clean option label display_title
    qr = store.create_proposal(
        100,
        kind="quick_reply",
        payload={
            "options": [
                {"label": "Rendera förhandsvisning", "text": "Rendera nu"},
                {"label": "Visa diff", "text": "Visa diff"},
            ]
        },
        id_prefix="qr",
    )
    qid = qr["proposal_id"]
    q1 = store.accept_update(_cb_update(3001, data=f"qr:{qid}:1", message_id=900))
    assert q1["disposition"] == "queued"
    qjob = store.get_job(q1["job_id"])
    assert qjob is not None
    assert qjob["kind"] == "callback"
    assert qjob["payload"]["display_title"] == "Rendera förhandsvisning"

    q2 = store.accept_update(_cb_update(3002, data=f"qr:{qid}:1", message_id=900))
    assert q2["disposition"] == "duplicate_callback"

    # Staging callbacks protected in _ACTION_CALLBACK + human titles
    for idx, (action, expected_title) in enumerate(
        (
            ("stg_push", "Staging wr-aaaaaaaaaaaa"),
            ("stg_ok", "Godkänn staging wr-aaaaaaaaaaaa"),
            ("stg_no", "Avvisa staging wr-aaaaaaaaaaaa"),
        ),
        start=1,
    ):
        cb = f"wpreview:{action}:wr-aaaaaaaaaaaa"
        u_first = _cb_update(3100 + idx * 10, data=cb, message_id=910 + idx)
        r_first = store.accept_update(u_first)
        assert r_first["disposition"] == "queued"
        j_first = store.get_job(r_first["job_id"])
        assert j_first is not None
        assert j_first["kind"] == "action"
        assert j_first["payload"]["display_title"] == expected_title

        u_dup = _cb_update(3101 + idx * 10, data=cb, message_id=910 + idx)
        r_dup = store.accept_update(u_dup)
        assert r_dup["disposition"] == "duplicate_action"

        toasts: list[str] = []
        monkeypatch.setattr(
            bot_main,
            "_api",
            lambda tok, m, _buf=toasts, **p: _buf.append(str(p.get("text") or "")) or {"ok": True},
        )
        bot_main._handle_accepted_update_feedback("tok", bot, store, u_dup, r_dup)
        assert toasts == ["Redan startad — pågår…"]


def test_parallel_job_spam_suppressed_for_clarify_callbacks(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    cstore = ConversationStore(env_setup / "state.json")
    bot = BotHandler(store=cstore, proposal_store=store)

    # Start an unrelated running job first so parallel=True on next callback
    j_base = store.accept_update(
        {"update_id": 4000, "message": {"message_id": 10, "chat": {"id": 100}, "text": "Hej"}}
    )
    assert store.claim_next(lease_seconds=60)["job_id"] == j_base["job_id"]

    prop = store.create_proposal(100, kind="change_clarify", payload={}, id_prefix="cl")
    u_cl = _cb_update(4001, data=f"clarify:go:{prop['proposal_id']}", message_id=720)
    a_cl = store.accept_update(u_cl)
    assert a_cl["disposition"] == "queued"

    sent: list[str] = []
    monkeypatch.setattr(bot_main, "_api", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        bot_main, "_send_reply", lambda tok, cid, rep, **kw: sent.append(rep.text)
    )
    bot_main._handle_accepted_update_feedback("tok", bot, store, u_cl, a_cl)
    assert not any("parallell uppgift" in s.lower() for s in sent)


# ---------------------------------------------------------------------------
# 2. Clarification Velocity (Explicit URL / Path Auto-Confirm)
# ---------------------------------------------------------------------------


def test_explicit_url_and_path_target_recognition_and_guide() -> None:
    assert MAX_CLARIFY_ROUNDS == 3
    assert has_explicit_clarify_target("https://azom.no/product-category/volvo/")
    assert has_explicit_clarify_target("Kolla /product-category/volvo/ och ändra")
    assert has_explicit_clarify_target("Ändra /product/carplay-bmw/ knappen")
    assert has_explicit_clarify_target("Uppdatera themes/azom/style.css")
    assert not has_explicit_clarify_target("Den blå köpknappen på produktsidan")

    assessment = detect_change_ambiguity(
        "Ändra rubriken på https://azom.no/product-category/volvo/ till Volvo CarPlay"
    )
    assert assessment.is_change_request is True
    assert assessment.is_ambiguous is False

    assert "wr-*" in CLARIFY_PROTOCOL_GUIDE
    msg = build_clarified_request_message(
        "Ändra layouten på kategorisidan",
        [{"id": "1", "label": "Volvo", "summary": "Kategorisida", "action_hint": "sandbox"}],
        extra_note="https://azom.no/product-category/volvo/",
        confirmed=False,
    )
    assert "BÖRJA ARBETA DIREKT" in msg


def test_clarify_round1_url_reply_auto_confirms_without_step3(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cstore = ConversationStore(env_setup / "state.json")
    jstore = TelegramJobStore(env_setup / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)
    monkeypatch.setattr(chat_agent, "_use_read_tool_loop", lambda *a, **k: False)

    seen_confirmed: list[bool] = []
    orig_exec = bot._execute_clarified_step

    def spy_exec(*args: Any, **kwargs: Any) -> Any:
        seen_confirmed.append(bool(kwargs.get("confirmed")))
        return orig_exec(*args, **kwargs)

    call_count = [0]

    def fake_completion(messages: Any, **kwargs: Any) -> tuple[str, float]:
        del messages, kwargs
        call_count[0] += 1
        if call_count[0] == 1:
            return (
                '<clarify>{"mode":"options","category":"wp_visual",'
                '"target_summary":"Kategorisida","understanding":"Du vill ändra en kategorisida.",'
                '"question":"Vilken URL gäller det?","plan_steps":["Inspektera","Bygg i sandlåda"],'
                '"options":[{"id":"1","label":"Startsida","summary":"Startsidan","action_hint":"home","recommended":true},'
                '{"id":"2","label":"Kategorisida","summary":"En kategori","action_hint":"cat","recommended":false}]}'
                "</clarify>",
                0.0,
            )
        return "Bygger nu i isolerad wr-sandlåda.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", fake_completion)
    monkeypatch.setattr(bot, "_execute_clarified_step", spy_exec)

    # Round 1: ambiguous request opens clarification flow
    r1 = bot.handle(100, "Gör kategorisidan bättre")
    assert r1.actions is not None
    assert (cstore.get(100) or {}).get("flow") == "change_clarify"

    # Round 1 free-text reply with explicit URL -> auto-confirms immediately without steg 2/3 or steg 3/3!
    r2 = bot.handle(100, "https://azom.no/product-category/volvo/")
    assert seen_confirmed[-1] is True
    assert r2.actions is None
    assert "steg 2/3" not in r2.text
    assert "steg 3/3" not in r2.text
    assert (cstore.get(100) or {}).get("flow") is None


def test_clarify_round2_concrete_freetext_auto_confirms(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cstore = ConversationStore(env_setup / "state.json")
    jstore = TelegramJobStore(env_setup / "jobs.sqlite3")
    bot = BotHandler(store=cstore, proposal_store=jstore)

    # Seed state at round 2 await_choice
    cstore.set(
        100,
        {
            "flow": "change_clarify",
            "step": "await_choice",
            "slots": {
                "clarify_id": "cl-111111111111",
                "original_request": "Förbättra Volvo-sidan",
                "picks": [{"id": "1", "label": "Layout"}],
                "round": 2,
                "dialog_kind": "change",
            },
            "messages": [],
            "session": {},
        },
    )

    seen_confirmed: list[bool] = []

    def spy_exec(chat_id: Any, **kwargs: Any) -> Any:
        seen_confirmed.append(bool(kwargs.get("confirmed")))
        from ecom_ops.bot.reply import BotReply

        return BotReply(text="Utför nu direkt.")

    monkeypatch.setattr(bot, "_execute_clarified_step", spy_exec)
    reply = bot.handle(100, "Gör produktkorten två kolumner med tydlig köpknapp")
    assert "Utför nu direkt" in reply.text
    assert seen_confirmed == [True]


# ---------------------------------------------------------------------------
# 3. Human-Readable Live Status Card, Phase Pills, Cache Tag & /status
# ---------------------------------------------------------------------------


def test_live_status_board_phase_pill_cache_tag_time_budget_and_kind_upgrade() -> None:
    board = LiveStatusBoard(
        job_id="ab12cd34",
        kind="callback",
        title="Volvo-kategorisida (azom-no)",
        started_at=100.0,
    )
    # Before tools arrive, callback shows Snabbval
    initial = board.render(now=105.0)
    assert "Snabbval" in initial
    assert "Uppgift: Volvo-kategorisida (azom-no)" in initial
    assert "clarify:go:" not in initial

    # WP tool with discovery phase + cache hit + time budget
    ev1 = ProgressEvent(
        step_id="wp-1",
        tool="wp_fetch_page_html",
        label="Läser kategorisida",
        phase="completed",
        step_index=1,
        step_total=12,
        elapsed_ms=40,
        outcome="hämtad",
        workflow_phase="discovery",
        cache_hit=True,
        time_budget_s=80,
    )
    line1 = format_progress_line(ev1)
    assert "⚡ cache" in line1
    board.record(ev1, now=142.0)

    rendered1 = board.render(now=142.0)
    assert "WordPress-sandlåda" in rendered1
    assert "Snabbval" not in rendered1
    assert "🧭 Inspektion" in rendered1
    assert "tid 42s/80s" in rendered1
    assert "⚡ cache" in rendered1

    # Advance to authoring -> 🛠 Bygger, then verification -> 🧪 Verifierar
    board.record(
        ProgressEvent(
            step_id="wp-2",
            tool="wp_workspace_patch_file",
            label="Uppdaterar style.css",
            phase="running",
            workflow_phase="authoring",
        ),
        now=150.0,
    )
    assert "🛠 Bygger" in board.render(now=150.0)

    board.record(
        ProgressEvent(
            step_id="wp-3",
            tool="wp_preview_page",
            label="Förhandsgranskar",
            phase="running",
            workflow_phase="verification",
        ),
        now=160.0,
    )
    assert "🧪 Verifierar" in board.render(now=160.0)

    # Invalid sanitization values cleanly dropped
    bad = ProgressEvent(
        step_id="x",
        tool="t",
        label="L",
        phase="info",
        workflow_phase="invalid_phase",
        time_budget_s=-5,
    ).sanitized()
    assert bad.workflow_phase is None
    assert bad.time_budget_s is None


def test_resolve_job_display_title_never_exposes_raw_clarify_token(
    env_setup: Path,
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    title = bot_main._resolve_job_display_title(
        {"type": "callback", "data": "clarify:go:cl-403f66973b91"},
        store,
        "100",
    )
    assert title == "Bekräftad uppgift"
    assert "clarify:go:" not in title


def test_telegram_status_active_jobs_displays_human_title_elapsed_and_phase(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(env_setup / "jobs.sqlite3")
    cstore = ConversationStore(env_setup / "state.json")
    bot = BotHandler(store=cstore, proposal_store=store)

    prop = store.create_proposal(
        100,
        kind="change_clarify",
        payload={"proposal": {"target_summary": "Volvo-kategorisida"}},
        site_id="azom-no",
        id_prefix="cl",
    )
    store.accept_update(
        _cb_update(5001, data=f"clarify:go:{prop['proposal_id']}", message_id=777)
    )
    claimed = store.claim_next(lease_seconds=60)
    assert claimed is not None

    board = LiveStatusBoard(job_id=claimed["job_id"], kind="callback", title="Volvo-kategorisida (azom-no)")
    board.record(
        ProgressEvent(
            step_id="wp-preview",
            tool="wp_preview_page",
            label="Förhandsgranskar sida",
            phase="running",
            step_index=3,
            step_total=12,
        )
    )
    with bot_main._ACTIVE_LIVE_BOARDS_LOCK:
        bot_main._ACTIVE_LIVE_BOARDS[claimed["job_id"]] = board

    sent: list[str] = []
    monkeypatch.setattr(
        bot_main, "_send_reply", lambda tok, cid, rep, **kw: sent.append(rep.text)
    )
    try:
        bot_main._control_reply(
            "tok",
            bot,
            store,
            {"action": "status", "args": "", "chat_id": "100", "update_id": 5002},
        )
    finally:
        with bot_main._ACTIVE_LIVE_BOARDS_LOCK:
            bot_main._ACTIVE_LIVE_BOARDS.pop(claimed["job_id"], None)

    assert len(sent) == 1
    assert "Volvo-kategorisida (azom-no)" in sent[0]
    assert "clarify:go:" not in sent[0]
    assert "[3/12] Förhandsgranskar sida" in sent[0]
    assert "s):" in sent[0]


# ---------------------------------------------------------------------------
# 4. Operator Observability (Telemetry, Parallel Timings, Runtime & Dashboard)
# ---------------------------------------------------------------------------


def test_sanitize_tool_timings_ms_enforces_zero_pii_and_cap() -> None:
    raw = [
        {
            "tool": "wp_fetch_page_html",
            "ms": 312.6,
            "ok": True,
            "error_class": "",
            "cached": True,
            "url": "https://secret.example.com/token=abc",
            "args": {"email": "customer@example.com"},
        }
        for _ in range(50)
    ]
    cleaned = _sanitize_tool_timings_ms(raw)
    assert len(cleaned) == 40
    assert len(_sanitize_tool_timings_ms(raw, max_items=20)) == 20
    assert set(cleaned[0].keys()) == {"tool", "ms", "ok", "error_class", "cached"}
    assert cleaned[0]["ms"] == 313
    assert cleaned[0]["cached"] is True
    assert "secret.example.com" not in json.dumps(cleaned)
    assert "customer@example.com" not in json.dumps(cleaned)


def test_chat_agent_emits_extended_wp_loop_telemetry(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat_agent, "_use_read_tool_loop", lambda *a, **k: False)
    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda messages, **kwargs: (
            '<tool_call>{"name":"wp_site_status","arguments":{"site_id":"mock-shop"}}</tool_call>',
            0.0,
        ),
    )

    fake_outcome = WpLoopOutcome(
        handled=True,
        calls=4,
        content="Klart i sandlådan.",
        added_cost_usd=0.0,
        wp_ops_context=None,
        active_wp_review_out=None,
        stop_reason="completed",
        effective_max_calls=16,
        extensions_used=1,
        extension_reasons=("progress_in_workspace",),
        recovery_retries=2,
        breaker_tripped=None,
        tool_seconds=12.4,
        wall_seconds=18.9,
        workflow_phase="verification",
        cache_hits=3,
        timeout_count=1,
        tool_timings_ms=(
            {
                "tool": "wp_preview_page",
                "ms": 1450,
                "ok": True,
                "error_class": "",
                "cached": False,
            },
        ),
    )
    monkeypatch.setattr(
        chat_agent,
        "dispatch_wp_tool_loop",
        lambda **kwargs: fake_outcome,
    )

    chat_agent.run_chat(
        "Kolla status på mock-shop",
        history=[],
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
    )

    tel_file = env_setup / "telemetry.jsonl"
    rows = [json.loads(ln) for ln in tel_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    chat_rows = [r for r in rows if r.get("action") == "llm_telegram_chat"]
    assert len(chat_rows) == 1
    meta = chat_rows[0]["meta"]
    assert meta["wp_tool_calls"] == 4
    assert meta["wp_tool_seconds"] == 12.4
    assert meta["wp_wall_seconds"] == 18.9
    assert meta["wp_phase"] == "verification"
    assert meta["wp_extension_reasons"] == ["progress_in_workspace"]
    assert meta["wp_cache_hits"] == 3
    assert meta["wp_timeout_count"] == 1
    assert meta["tool_timings_ms"] == [
        {
            "tool": "wp_preview_page",
            "ms": 1450,
            "ok": True,
            "error_class": "",
            "cached": False,
        }
    ]


def test_fast_read_parallel_per_item_elapsed_ms_is_independent(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls_made = [0]

    def fake_complete(messages: list[dict[str, str]]) -> tuple[str, float]:
        calls_made[0] += 1
        if calls_made[0] == 1:
            return (
                '<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>\n'
                '<tool_call>{"name":"list_recent_orders","arguments":{"limit":5}}</tool_call>',
                0.0,
            )
        return "Här är ordrarna.", 0.0

    def fake_fulfill(call_json: str, **kwargs: Any) -> tuple[str, int | None]:
        parsed = json.loads(call_json)
        if parsed["name"] == "list_recent_orders":
            time.sleep(0.18)
            return "Order 1001, 1002", 2
        return "Order 1001: processing", None

    monkeypatch.setattr(chat_agent, "_fulfill_model_tool_call", fake_fulfill)

    recorded: list[ProgressEvent] = []

    def on_prog(ev: Any) -> None:
        if isinstance(ev, ProgressEvent):
            recorded.append(ev)

    on_prog.accepts_progress_event = True  # type: ignore[attr-defined]

    chat_agent._run_fast_read_loop(
        messages=[{"role": "user", "content": "Visa order 1001 och senaste"}],
        tool_bits=[],
        complete_fast=fake_complete,
        domain="azom.se",
        offset=0,
        on_progress=on_prog,
        on_text_reset=None,
        started_at=time.monotonic(),
        actor="oscar",
    )

    done_by_tool = {
        ev.tool: ev.elapsed_ms
        for ev in recorded
        if ev.phase == "completed" and ev.tool in {"lookup_order", "list_recent_orders"}
    }
    assert set(done_by_tool.keys()) == {"lookup_order", "list_recent_orders"}
    assert done_by_tool["list_recent_orders"] >= 140
    assert done_by_tool["lookup_order"] < 100


def test_loop_observability_ops_summary_and_dashboard_views(
    env_setup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_iso = datetime.now(UTC).isoformat()
    sample_events = [
        {
            "created_at": now_iso,
            "action": "llm_telegram_chat",
            "site": "azom.no",
            "cost_usd": 0.02,
            "meta": {
                "route_id": "chatgpt_oauth",
                "model": "gpt-5.4",
                "prompt_tokens": 1000,
                "completion_tokens": 250,
                "wp_tool_calls": 6,
                "wp_tool_seconds": 14.5,
                "wp_wall_seconds": 21.0,
                "wp_phase": "verification",
                "wp_stop_reason": "timeout_tool_budget",
                "wp_budget_extensions": 2,
                "wp_recovery_retries": 1,
                "wp_breaker_tripped": "repeat_call",
                "wp_cache_hits": 4,
                "wp_timeout_count": 1,
                "tool_timings_ms": [
                    {
                        "tool": "wp_preview_page",
                        "ms": 2100,
                        "ok": False,
                        "error_class": "UpstreamTimeout",
                        "cached": False,
                    },
                    {
                        "tool": "wp_fetch_page_html",
                        "ms": 45,
                        "ok": True,
                        "error_class": "",
                        "cached": True,
                    },
                ],
            },
        },
        {
            "created_at": now_iso,
            "action": "telegram_callback_dedup",
            "site": "telegram",
            "cost_usd": 0.0,
            "meta": {"kind": "clarify", "reason": "duplicate_callback"},
        },
    ]
    (env_setup / "telemetry.jsonl").write_text(
        "\n".join(json.dumps(e) for e in sample_events) + "\n",
        encoding="utf-8",
    )

    obs = _collect_loop_observability(env_setup, window_hours=24)
    assert obs["wp_turns_24h"] == 1
    assert obs["extensions_24h"] == 2
    assert obs["retries_24h"] == 1
    assert obs["timeouts_24h"] == 1
    assert obs["breakers_24h"] == 1
    assert obs["cache_hits_24h"] == 4
    assert obs["callback_dedups_24h"] == 1
    assert obs["stop_reasons"] == {"timeout_tool_budget": 1}
    assert obs["slowest_tools"][0]["tool"] == "wp_preview_page"
    assert obs["slowest_tools"][0]["p95_ms"] == 2100
    assert obs["slowest_tools"][0]["timeouts"] == 1

    snap = collect_runtime_snapshot(data_dir=env_setup)
    assert snap["tool_loop"]["wp_turns_24h"] == 1
    summary_txt = format_ops_telegram_summary(snap)
    assert "WP-loop (24h): 1 körningar · 2 utökningar · 1 omförsök · 1 timeouts · 1 breakers · 4 cache · 1 dubbelklick" in summary_txt
    assert "Långsammaste verktyg (24h): wp_preview_page p95 2100ms" in summary_txt

    # Verify Dashboard /data/telemetry & /ops/runtime render cleanly
    import base64

    dash_dir = Path(__file__).resolve().parents[1] / "infrastructure" / "dashboard"
    if str(dash_dir) not in sys.path:
        sys.path.insert(0, str(dash_dir))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatanpass")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscarpass123")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-secret-key-for-ux")
    monkeypatch.chdir(dash_dir)

    import app as dashboard_app

    flask_app = dashboard_app.app
    flask_app.config["TESTING"] = True
    oscar_auth = {
        "Authorization": "Basic "
        + base64.b64encode(b"oscar:oscarpass123").decode()
    }
    with flask_app.test_client() as client:
        resp_tel = client.get(
            "/data/telemetry?stop_reason=timeout_tool_budget",
            headers=oscar_auth,
        )
        assert resp_tel.status_code == 200
        body_tel = resp_tel.get_data(as_text=True)
        assert "Loop / Verktyg" in body_tel
        assert "timeout_tool_budget" in body_tel
        assert "6 anrop" in body_tel
        assert "⚡4" in body_tel
        assert "⏱1" in body_tel

        resp_rt = client.get("/ops/runtime", headers=oscar_auth)
        assert resp_rt.status_code == 200
        body_rt = resp_rt.get_data(as_text=True)
        assert 'data-runtime-card="tool-loop"' in body_rt
        assert "wp_preview_page" in body_rt
        assert "timeout_tool_budget" in body_rt
        assert "Dubbelklick dedup" in body_rt
