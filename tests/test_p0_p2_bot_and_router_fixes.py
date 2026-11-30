"""Regression tests for P0.3, P1.7, and P1.8 bot & model-router fixes."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent
from ecom_ops.bot.chat_agent import FALLBACK_ERROR, ChatResult, run_chat
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.reply import BotReply
from ecom_ops.bot.store import TelegramConversationStore
from ecom_ops.bot.telegram_transport import PerChatRateLimiter, TelegramApiError
from ecom_ops.model_router.base import ModelRequest
from ecom_ops.model_router.errors import (
    ModelAuthError,
    ModelRateLimitError,
    ModelUnavailableError,
)
from ecom_ops.model_router.xai_grok_build import XaiGrokBuildRoute, _event_files
from ecom_ops.telemetry import Telemetry


def _write_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde")
    return path


# ---------------------------------------------------------------------------
# P0.3: TelegramJobStore claim_next + Condition wakeup + _worker wait_for_work
# ---------------------------------------------------------------------------


def test_claim_next_skips_begin_immediate_when_empty_and_claims_when_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    begin_calls = 0
    orig_begin = store._begin

    def spy_begin(conn: sqlite3.Connection) -> None:
        nonlocal begin_calls
        begin_calls += 1
        orig_begin(conn)

    monkeypatch.setattr(store, "_begin", spy_begin)

    # Empty queue: plain SELECT only, zero BEGIN IMMEDIATE calls.
    assert store.claim_next() is None
    assert begin_calls == 0

    # Queue one job (accept_update calls _begin once), then claim_next calls _begin once.
    store.accept_update(
        {"update_id": 1, "message": {"message_id": 10, "chat": {"id": 42}, "text": "hej"}}
    )
    assert begin_calls == 1
    claimed = store.claim_next()
    assert claimed is not None
    assert begin_calls == 2

    # Empty again -> no _begin call.
    assert store.claim_next() is None
    assert begin_calls == 2


def test_wait_for_work_wakes_on_accept_recover_and_race_and_worker_uses_wait_for_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    stop = threading.Event()

    # Race check: claim_next returns None, then accept_update happens BEFORE wait_for_work.
    assert store.claim_next() is None
    store.accept_update(
        {"update_id": 10, "message": {"message_id": 1, "chat": {"id": 5}, "text": "order 1001"}}
    )
    t0 = time.monotonic()
    assert store.wait_for_work(timeout=2.0, stop_event=stop) is True
    assert (time.monotonic() - t0) < 0.5
    claimed = store.claim_next()
    assert claimed is not None

    # Recover after restart wakes waiter.
    with store._connection() as conn:
        conn.execute("UPDATE bot_jobs SET lease_until=1 WHERE job_id=?", (claimed["job_id"],))
    woke = []
    ready = threading.Event()

    def _waiter() -> None:
        ready.set()
        woke.append(store.wait_for_work(timeout=2.0, stop_event=stop))

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    ready.wait(timeout=1.0)
    time.sleep(0.03)
    rec = store.recover_after_restart()
    assert rec["queued"] == 1
    t.join(timeout=1.0)
    assert woke == [True]

    # Timeout / stop_event returns False cleanly.
    stop.set()
    assert store.wait_for_work(timeout=2.0, stop_event=stop) is False

    # _worker uses wait_for_work when claim_next returns None.
    worker_stop = threading.Event()
    wait_calls: list[float] = []
    monkeypatch.setattr(store, "claim_next", lambda **_kw: None)

    def fake_wait(timeout: float = 2.0, stop_event: threading.Event | None = None) -> bool:
        wait_calls.append(timeout)
        if stop_event is not None:
            stop_event.set()
        return False

    monkeypatch.setattr(store, "wait_for_work", fake_wait)
    bot_main._worker("tok", SimpleNamespace(), store, worker_stop)
    assert wait_calls == [2.0]


# ---------------------------------------------------------------------------
# P1.7/P1.8: accept_update cross-DB lock ordering + volatile approval keys
# ---------------------------------------------------------------------------


def test_accept_update_releases_sqlite_lock_around_research_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")
    store = TelegramJobStore(tmp_path / "telegram_jobs.sqlite3")

    tx_states: dict[str, bool] = {}
    orig_begin = store._begin
    active_conn: list[sqlite3.Connection] = []

    def track_begin(conn: sqlite3.Connection) -> None:
        active_conn.clear()
        active_conn.append(conn)
        orig_begin(conn)

    monkeypatch.setattr(store, "_begin", track_begin)

    def fake_research_for_steer(_data_dir: Path, _chat_id: str) -> list[dict]:
        # Must run BEFORE self._begin(conn), so no active write transaction exists.
        tx_states["before_begin"] = bool(active_conn and active_conn[-1].in_transaction)
        return [
            {
                "job_id": "res-112233445566",
                "task_id": "res-112233445566",
                "research_id": "res-112233445566",
                "kind": "research",
                "payload": {"text": "test"},
                "status_message_id": 99,
                "answer_message_ids": [],
                "steer_used": 0,
                "steer_pending": 0,
            }
        ]

    monkeypatch.setattr(
        "ecom_ops.bot.job_store._active_research_jobs_for_steer",
        fake_research_for_steer,
    )

    steered: list[tuple[str, str, str]] = []

    class FakeResearchService:
        def steer_research(self, job_id: str, text: str, *, actor: str) -> None:
            # telegram_jobs.sqlite3 write lock MUST be committed/released before calling steer_research!
            tx_states["during_steer_research"] = bool(
                active_conn and active_conn[-1].in_transaction
            )
            steered.append((job_id, text, actor))

    monkeypatch.setattr(
        "ecom_ops.research.get_research_service",
        lambda _dir=None: FakeResearchService(),
    )

    out = store.accept_update(
        {
            "update_id": 77,
            "message": {
                "message_id": 15,
                "chat": {"id": 42},
                "reply_to_message": {"message_id": 99},
                "text": "Fokusera på Norge",
            },
        }
    )
    assert out["disposition"] == "steer"
    assert out["job_id"] == "res-112233445566"
    assert tx_states["before_begin"] is False
    assert tx_states["during_steer_research"] is False
    assert steered == [("res-112233445566", "Fokusera på Norge", "oscar")]


def test_volatile_approval_keys_include_new_keys_but_preserve_wp_review_hashes() -> None:
    base_state = {
        "flow": None,
        "step": None,
        "slots": {},
        "session": {
            "wp_review_hashes": {"wr-112233445566": {"base_sha256": "a" * 64}},
            "last_market": "se",
            "wp_ops_context": {"site_id": "azom-se"},
            "model": "gpt-5.4",
            "think": "high",
            "verbose": "on",
            "usage": "cost",
        },
    }
    snap1 = TelegramJobStore.approval_snapshot(base_state)
    mutated_volatile = {
        **base_state,
        "session": {
            **base_state["session"],
            "last_market": "no",
            "wp_ops_context": {"site_id": "azom-no"},
            "model": "grok-4",
            "think": "low",
            "verbose": "off",
            "usage": "off",
        },
    }
    assert TelegramJobStore.approval_snapshot(mutated_volatile) == snap1

    mutated_hashes = {
        **base_state,
        "session": {
            **base_state["session"],
            "wp_review_hashes": {"wr-112233445566": {"base_sha256": "b" * 64}},
        },
    }
    assert TelegramJobStore.approval_snapshot(mutated_hashes) != snap1


# ---------------------------------------------------------------------------
# P1.7/P1.8: chat_agent tool parsing, fast loop safety, _complete_stream, clarify fallback
# ---------------------------------------------------------------------------


def test_tool_call_parsing_handles_fenced_and_nested_json_and_fast_loop_never_leaks_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    fenced_nested = (
        '<tool_call>\n```json\n'
        '{"name": "list_recent_orders", "arguments": {"store": "azom.no", "meta": {"nested": {"k": 1}}, "limit": 1, "offset": 1}}\n'
        '```\n</tool_call>'
    )
    fulfilled = chat_agent._fulfill_model_tool_call(fenced_nested, domain=None, offset=0)
    assert fulfilled is not None
    assert "1002" in fulfilled[0]
    assert fulfilled[1] == 2

    # Fast read loop must never return raw JSON when tool is outside _READ_LOOP_TOOLS (e.g. web_search).
    with monkeypatch.context() as m:
        m.setattr(
            "ecom_ops.bot.chat_agent._fulfill_model_tool_call",
            lambda *_a, **_kw: ('{"ok": true, "secret_json": 1}', None),
        )
        text, _cost, _shown = chat_agent._run_fast_read_loop(
            messages=[{"role": "user", "content": "order"}],
            tool_bits=[],
            complete_fast=lambda _m: (
                '<tool_call>```json\n{"name": "web_search", "arguments": {"query": "test"}}\n```</tool_call>',
                0.0,
            ),
            domain=None,
            offset=0,
            on_progress=None,
            on_text_reset=None,
            started_at=time.monotonic(),
        )
        assert not text.lstrip().startswith("{")
        assert "secret_json" not in text
        assert "<tool_call>" not in text

    # Non-WP read loop parses fenced nested JSON tool call cleanly.
    monkeypatch.setattr(
        "ecom_ops.research.tools.execute_research_tool",
        lambda name, args, **_kw: {"ok": True, "content": f"found {args.get('nested', {}).get('q', 'ok')}"},
    )
    synth_seen: list[str] = []

    def fake_synth(msgs):
        synth_seen.append(str(msgs[-1]["content"]))
        return "Sammanfattat svar på svenska.", 0.01

    out_text, out_cost, _s, _rid = chat_agent._run_non_wp_read_loop(
        initial_content=(
            '<tool_call>\n```json\n'
            '{"name": "web_search", "arguments": {"query": "carplay", "nested": {"q": "volvo"}}}\n'
            '```\n</tool_call>'
        ),
        messages=[{"role": "user", "content": "sök på webben"}],
        complete_synth=fake_synth,
        domain=None,
        offset=0,
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:1",
        on_progress=None,
        clear_stream=None,
        on_checkpoint=None,
        taint=None,
        on_enqueue=None,
    )
    assert out_text == "Sammanfattat svar på svenska."
    assert out_cost == pytest.approx(0.01)
    assert synth_seen and "found volvo" in synth_seen[0]


def test_complete_stream_defers_to_profile_defaults_unless_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setattr("ecom_ops.bot.chat_agent.Telemetry.within_budget", lambda self, cap: True)
    recorded: list[dict] = []

    def spy_chat(_messages, **kwargs):
        recorded.append(kwargs)
        return "Svar!", 0.0

    monkeypatch.setattr("ecom_ops.bot.chat_agent.chat_completion", spy_chat)

    # Telegram default session -> timeout=None, temperature=None, max_tokens=None
    run_chat("Hej där!", channel="telegram", session={}, telemetry=Telemetry(path=tmp_path / "t.jsonl"))
    assert recorded[-1]["timeout"] is None
    assert recorded[-1]["temperature"] is None
    assert recorded[-1]["max_tokens"] is None

    # Messenger chat_general -> max_tokens=650 cap when not set in session
    run_chat("Hej där!", channel="messenger", session={}, telemetry=Telemetry(path=tmp_path / "t.jsonl"))
    assert recorded[-1]["timeout"] is None
    assert recorded[-1]["temperature"] is None
    assert recorded[-1]["max_tokens"] == 650

    # Session overrides think + max_tokens take precedence
    run_chat(
        "Hej där!",
        channel="telegram",
        session={"think": "high", "max_tokens": "1200"},
        telemetry=Telemetry(path=tmp_path / "t.jsonl"),
    )
    assert recorded[-1]["temperature"] == 0.55
    assert recorded[-1]["max_tokens"] == 1200


def test_ambiguous_change_uses_fallback_clarifier_on_llm_error_and_handles_fallback_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")
    monkeypatch.setattr("ecom_ops.bot.chat_agent.Telemetry.within_budget", lambda self, cap: True)

    def boom(*_args, **_kwargs):
        raise ModelUnavailableError("down")

    monkeypatch.setattr("ecom_ops.bot.chat_agent.chat_completion", boom)
    res = run_chat(
        "ändra priset i butiken",
        actor="oscar",
        telemetry=Telemetry(path=tmp_path / "tel.jsonl"),
    )
    assert res.clarification is not None
    assert res.text != FALLBACK_ERROR

    # Now verify handlers._execute_clarified_step treats FALLBACK_ERROR like FALLBACK_NO_KEY/FALLBACK_BUDGET
    cstore = TelegramConversationStore(tmp_path / "jobs.sqlite3")
    bot = BotHandler(store=cstore)
    monkeypatch.setattr(
        bot,
        "_run_llm_chat",
        lambda *_a, **_kw: BotReply(text=FALLBACK_ERROR),
    )
    reply = bot._execute_clarified_step(
        42,
        message="ändra något på sidan",
        original_request="ändra något på sidan",
        picks=[{"id": "opt1", "label": "Startsida", "summary": "Byt rubrik"}],
        round_num=2,
        confirmed=False,
        picked_option_id="unknown_opt",
    )
    assert reply.text != FALLBACK_ERROR
    assert "Valt spår" in reply.text


# ---------------------------------------------------------------------------
# P1.7/P1.8: pending_image_paths preservation on error / FALLBACK_ERROR
# ---------------------------------------------------------------------------


def test_pending_image_paths_preserved_on_error_and_cleared_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")

    img = _write_png(tmp_path / "telegram_inbox_media" / "42" / "shot.png")
    cstore = TelegramConversationStore(tmp_path / "jobs.sqlite3")
    handler = BotHandler(store=cstore)

    # Photo-only message saves pending_image_paths
    r1 = handler.handle(42, "", image_paths=[str(img)])
    assert "Bild mottagen" in r1.text
    assert (cstore.get(42) or {})["session"]["pending_image_paths"] == [str(img.resolve())]

    # 1) run_chat raises -> pending_image_paths preserved
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.run_chat",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError):
        handler.handle(42, "Byt rubrik")
    assert (cstore.get(42) or {})["session"]["pending_image_paths"] == [str(img.resolve())]

    # 2) run_chat returns FALLBACK_ERROR -> pending_image_paths preserved
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.run_chat",
        lambda *_a, **_kw: ChatResult(text=FALLBACK_ERROR, messages=[]),
    )
    r_err = handler.handle(42, "Byt rubrik")
    assert r_err.text == FALLBACK_ERROR
    assert (cstore.get(42) or {})["session"]["pending_image_paths"] == [str(img.resolve())]

    # 3) run_chat succeeds -> pending_image_paths cleared
    seen_images: list = []

    def ok_chat(_msg, **kwargs):
        seen_images.append(kwargs.get("image_paths"))
        return ChatResult(text="Klart!", messages=[{"role": "assistant", "content": "Klart!"}])

    monkeypatch.setattr("ecom_ops.bot.handlers.run_chat", ok_chat)
    r_ok = handler.handle(42, "Byt rubrik")
    assert r_ok.text == "Klart!"
    assert seen_images == [[str(img.resolve())]]
    assert "pending_image_paths" not in ((cstore.get(42) or {}).get("session") or {})


# ---------------------------------------------------------------------------
# P1.7/P1.8: _LiveTelegramTurn _safe_api timeout=10 & attachment failure recording/notice
# ---------------------------------------------------------------------------


def test_live_turn_safe_api_timeout_records_transport_errors_and_attachment_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    timeouts: list[object] = []

    def transport_boom(_token, _method, **params):
        timeouts.append(params.get("_http_timeout"))
        raise OSError("https://api.telegram.org/bot123456:SECRET_TOK/sendMessage timed out")

    monkeypatch.setattr(bot_main, "_api", transport_boom)
    turn = bot_main._LiveTelegramTurn(
        "123456:SECRET_TOK",
        42,
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn.timer.cancel()
    assert turn._safe_api("sendMessage", chat_id=42, text="hej") == {}
    assert timeouts == [10]
    turn.fail()

    # Attachment failure -> records runtime_error and appends Swedish notice in finish()
    png = _write_png(tmp_path / "wp_workspaces" / "azom-se" / "wr-123456abcdef" / "artifacts" / "work-desktop.png")
    edited_texts: list[str] = []

    def api_ok_msg(_token, method, **params):
        if method == "sendMessage":
            edited_texts.append(str(params.get("text") or ""))
            return {"ok": True, "result": {"message_id": 801}}
        if method == "editMessageText":
            edited_texts.append(str(params.get("text") or ""))
            return {"ok": True, "result": {}}
        return {"ok": True, "result": {}}

    def photo_fail(*_a, **_kw):
        raise TelegramApiError(502, "Bad Gateway bot123456:SECRET_TOK", method="sendPhoto")

    monkeypatch.setattr(bot_main, "_api", api_ok_msg)
    monkeypatch.setattr(bot_main, "_send_photo", photo_fail)

    turn2 = bot_main._LiveTelegramTurn(
        "123456:SECRET_TOK",
        42,
        rate_limiter=PerChatRateLimiter(private_min_interval=0.0),
        heartbeat_interval=0,
    )
    turn2.timer.cancel()
    synced = turn2.finish(
        BotReply(text="Förhandsgranskning klar.", attachments=(str(png),))
    )
    assert synced is True
    assert any("kunde inte skickas" in t.lower() for t in edited_texts)

    err_log = tmp_path / "runtime_errors.jsonl"
    assert err_log.is_file()
    raw_log = err_log.read_text(encoding="utf-8")
    assert "SECRET_TOK" not in raw_log
    entries = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
    sources = {e["source"] for e in entries}
    assert "telegram_live_turn" in sources
    assert "telegram_attachments" in sources


# ---------------------------------------------------------------------------
# P1.7/P1.8: xai_grok_build AZOM_DATA_DIR sessions + sanitized reason_code
# ---------------------------------------------------------------------------


def test_grok_event_files_checks_azom_data_dir_and_attaches_reason_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    work = tmp_path / "azom-grok-xyz"
    work.mkdir()
    ev = data_dir / ".grok" / "sessions" / f"sess-{work.name}" / "events.jsonl"
    ev.parent.mkdir(parents=True)
    ev.write_text('{"type":"phase_changed","phase":"streaming_text"}\n', encoding="utf-8")

    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty_home")
    found = _event_files(work)
    assert ev in found

    # Verify sanitized reason_code attributes without leaking stderr/tokens and preserving .code
    monkeypatch.setenv("XAI_GROK_BIN", "grok")
    route = XaiGrokBuildRoute()
    tel = Telemetry(path=tmp_path / "tel.jsonl")

    class StubProc:
        def __init__(self, code: int, stderr: str) -> None:
            self.returncode = code
            self.stdout_data = ""
            self.stderr_data = stderr
            self.pid = 999

        def poll(self) -> int:
            return self.returncode

    # Rate limit
    monkeypatch.setattr(
        "ecom_ops.model_router.xai_grok_build.spawn_grok",
        lambda *_a, **_kw: StubProc(1, "429 too many requests xai-secret-token"),
    )
    with pytest.raises(ModelRateLimitError) as rate_exc:
        route.complete(ModelRequest(messages=[{"role": "user", "content": "hej"}], timeout=5), telemetry=tel)
    assert rate_exc.value.code == "exit_1"
    assert getattr(rate_exc.value, "reason_code", None) == "rate_limit"
    assert "xai-secret-token" not in str(rate_exc.value)

    # Auth
    monkeypatch.setattr(
        "ecom_ops.model_router.xai_grok_build.spawn_grok",
        lambda *_a, **_kw: StubProc(1, "unauthorized xai-secret-token"),
    )
    with pytest.raises(ModelAuthError) as auth_exc:
        route.complete(ModelRequest(messages=[{"role": "user", "content": "hej"}], timeout=5), telemetry=tel)
    assert auth_exc.value.code == "exit_1"
    assert getattr(auth_exc.value, "reason_code", None) == "auth"

    # Generic rc=3
    monkeypatch.setattr(
        "ecom_ops.model_router.xai_grok_build.spawn_grok",
        lambda *_a, **_kw: StubProc(3, "internal crash Bearer tok-abc"),
    )
    with pytest.raises(ModelUnavailableError) as cli_exc:
        route.complete(ModelRequest(messages=[{"role": "user", "content": "hej"}], timeout=5), telemetry=tel)
    assert cli_exc.value.code == "exit_3"
    assert getattr(cli_exc.value, "reason_code", None) == "cli_error_rc_3"

    tel_text = tel.path.read_text(encoding="utf-8")
    assert "xai-secret-token" not in tel_text
    assert "tok-abc" not in tel_text
    assert "cli_error_rc_3" in tel_text
