"""End-to-end integration tests verifying all 4 cross-module seams (A, B, C, D)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ecom_ops.bot import __main__ as bot_main
from ecom_ops.bot import chat_agent
from ecom_ops.bot.dialog_state import DialogMode, build_task_scratchpad
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.quick_replies import (
    QUICK_REPLIES_GUIDE,
    QuickReplyOption,
    QuickReplySet,
)
from ecom_ops.bot.store import ConversationStore
from ecom_ops.wp_ops.tools.loops import (
    _resolve_safe_workspace_image,
    run_bounded_file_tool_loop,
)
from ecom_ops.wp_ops.tools.types import ToolOutput

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _mock_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        chat_agent,
        "get_model_router",
        lambda: SimpleNamespace(
            any_configured=lambda: True,
            has_route_outside_openrouter_budget=lambda: True,
            preferred_route_id=lambda: "chatgpt_oauth",
        ),
    )


def _fresh_review(site_id: str = "mock-shop", plan_id: str = "wr-a1b2c3d4e5f6") -> dict[str, Any]:
    return {
        "actor_id": "oscar",
        "channel": "telegram",
        "conversation_id": "telegram:100",
        "site_id": site_id,
        "plan_ids": [plan_id],
        "latest_plan_id": plan_id,
        "preview_path": "/butikk/",
        "focus_selector": ".hero-banner",
        "theme_slug": "azom-child",
        "changed_files": ["functions.php"],
        "preview_images": [],
        "updated_at": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# Seam A: loops.py <-> preview.py / preview_coordinator.py -> chat_agent.py -> quick_replies.py
# ---------------------------------------------------------------------------


def test_seam_a_relative_self_check_path_preview_modes_and_fallback_qr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    _mock_router(monkeypatch)

    plan_id = "wr-a1b2c3d4e5f6"
    art_dir = tmp_path / "wp_workspaces" / "mock-shop" / plan_id / "artifacts"
    art_dir.mkdir(parents=True)
    png = art_dir / "compare-desktop.png"
    png.write_bytes(_TINY_PNG)
    outside = tmp_path / "outside.png"
    outside.write_bytes(_TINY_PNG)

    rel_path = f"wp_workspaces/mock-shop/{plan_id}/artifacts/compare-desktop.png"
    assert _resolve_safe_workspace_image(rel_path) == png.resolve()
    assert _resolve_safe_workspace_image(str(png.resolve())) == png.resolve()
    assert _resolve_safe_workspace_image("../outside.png") is None
    assert _resolve_safe_workspace_image(str(outside.resolve())) is None

    # 1. Loop reacts to preview_mode="overlay_noop" and resolves workspace-relative self_check_image_path on shim render
    class _FakeTools:
        def __init__(self) -> None:
            self.calls = 0

        def execute(self, name: str, args: dict[str, Any], **kw: Any) -> ToolOutput:
            self.calls += 1
            if self.calls == 1:
                return ToolOutput(
                    {
                        "ok": True,
                        "site_id": "mock-shop",
                        "plan_id": plan_id,
                        "preview_path": "/butikk/",
                        "preview_mode": "overlay_noop",
                        "preview_noop_reason": "php_not_executed_in_static_overlay",
                        "preview_hint": "Använd preview_shim för att rendera visuellt.",
                    },
                    site_id="mock-shop",
                )
            return ToolOutput(
                {
                    "ok": True,
                    "site_id": "mock-shop",
                    "plan_id": plan_id,
                    "preview_path": "/butikk/",
                    "preview_mode": "sandbox_html_css_shim",
                    "preview_rendered_changes": True,
                    "visual_health_ok": True,
                    "self_check_image_path": rel_path,
                },
                site_id="mock-shop",
                attachments=(str(png),),
            )

    seen_msgs: list[list[dict[str, Any]]] = []
    model_replies = iter(
        [
            f'<tool_call>{{"name":"wp_preview_page","arguments":{{"site_id":"mock-shop","plan_id":"{plan_id}","path":"/butikk/","preview_shim":{{"selector":".hero","position":"replace_inner","html":"<div>OK</div>"}}}}}}</tool_call>',
            "Förhandsvisningen uppdaterades med shim och är nu verifierad.",
        ]
    )

    def _complete(msgs: list[dict[str, Any]]) -> tuple[str, float]:
        seen_msgs.append([dict(m) for m in msgs])
        return next(model_replies), 0.0

    pad = build_task_scratchpad(plan_id=plan_id, site_id="mock-shop")
    loop_res = run_bounded_file_tool_loop(
        f'<tool_call>{{"name":"wp_preview_page","arguments":{{"site_id":"mock-shop","plan_id":"{plan_id}","path":"/butikk/"}}}}</tool_call>',
        [{"role": "system", "content": "WP"}, {"role": "user", "content": "Rendera /butikk/"}],
        complete=_complete,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        context={
            "actor_id": "oscar",
            "channel": "telegram",
            "conversation_id": "telegram:100",
            "site_id": "mock-shop",
            "operation_ids": [],
            "updated_at": datetime.now(UTC).isoformat(),
        },
        tools=_FakeTools(),  # type: ignore[arg-type]
        allow_wp_first=True,
        task_scratchpad=pad,
        vision_capable=True,
    )
    assert loop_res.handled is True
    assert any("php_not_executed_in_static_overlay" in str(m.get("content") or "") for m in seen_msgs[0])
    mm_msgs = [
        m for m in seen_msgs[1] if m.get("role") == "user" and isinstance(m.get("content"), list)
    ]
    assert len(mm_msgs) == 1
    assert any(p.get("type") == "image_url" for p in mm_msgs[0]["content"])
    assert not any("self_check_image_path" in str(m.get("content") or "") for m in seen_msgs[1])
    assert [a["outcome"] for a in pad["attempts_log"]] == ["noop", "ok"]

    # 2. WpLoopOutcome(preview_rendered_changes=False) -> chat_agent -> build_fallback_quick_replies (RBAC gated)
    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda msgs, **kw: ("Ingen ändring syntes i förhandsvisningen.", 0.0),
    )
    monkeypatch.setattr(
        chat_agent,
        "dispatch_wp_tool_loop",
        lambda **kw: chat_agent.wp_turn.WpLoopOutcome(
            handled=True,
            calls=1,
            content="Förhandsvisningen visade inga ändringar ännu.",
            added_cost_usd=0.0,
            wp_ops_context=None,
            active_wp_review_out=_fresh_review(),
            preview_rendered_changes=False,
            visual_health_ok=True,
        ),
    )

    res_oscar = chat_agent.run_chat(
        "Ser fortfarande samma bild i wr-a1b2c3d4e5f6",
        session={"active_wp_review": _fresh_review()},
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
    )
    assert isinstance(res_oscar.quick_replies, QuickReplySet)
    assert res_oscar.quick_replies.source == "fallback_active_wp_review"
    assert res_oscar.quick_replies.options[0].kind == "wp_continue"

    res_jonatan = chat_agent.run_chat(
        "Ser fortfarande samma bild i wr-a1b2c3d4e5f6",
        session={"active_wp_review": _fresh_review()},
        actor="jonatan",
        channel="telegram",
        conversation_id="telegram:100",
    )
    assert res_jonatan.quick_replies is None


# ---------------------------------------------------------------------------
# Seam B: job_store.py -> bot/__main__.py -> handlers.py -> chat_agent.py -> wp_turn.py
# ---------------------------------------------------------------------------


def test_seam_b_telegram_reply_to_text_flows_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")
    _mock_router(monkeypatch)

    job_store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    update = {
        "update_id": 5001,
        "message": {
            "message_id": 88,
            "chat": {"id": 100},
            "text": "Ändra den rubriken",
            "reply_to_message": {
                "message_id": 77,
                "text": "Sandlåda wr-a1b2c3d4e5f6 klar för /butikk/ med röd hero-rubrik",
            },
        },
    }
    accepted = job_store.accept_update(update)
    assert accepted["disposition"] == "queued"
    job = job_store.claim_next()
    assert job is not None
    assert "wr-a1b2c3d4e5f6" in str((job.get("payload") or {}).get("reply_to_text") or "")

    captured_messages: list[list[dict[str, Any]]] = []

    def _fake_completion(msgs: list[dict[str, Any]], **kw: Any) -> tuple[str, float]:
        captured_messages.append([dict(m) for m in msgs])
        return "Jag tar med den citerade kontexten för wr-a1b2c3d4e5f6.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", _fake_completion)
    monkeypatch.setattr(bot_main, "_api", lambda token, method, **params: {"ok": True, "result": {"message_id": 99}})

    handler = BotHandler(store=ConversationStore(tmp_path / "conv.json"), proposal_store=job_store)
    bot_main._process_job("fake-token", handler, job_store, job)

    assert captured_messages, "Expected chat_completion to be invoked"
    joined = "\n".join(str(m.get("content") or "") for m in captured_messages[0])
    assert "<<<UNTRUSTED_QUOTED_REPLY nonce=" in joined
    assert "wr-a1b2c3d4e5f6" in joined


# ---------------------------------------------------------------------------
# Seam C: quick_replies.py <-> chat_agent.py <-> wp_turn.py <-> handlers_callbacks.py
# ---------------------------------------------------------------------------


def test_seam_c_quick_replies_guide_single_and_wp_continue_callback_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100,200")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,200:jonatan")
    _mock_router(monkeypatch)

    seen_prompts: list[str] = []

    def _fake_completion(msgs: list[dict[str, Any]], **kw: Any) -> tuple[str, float]:
        seen_prompts.append("\n".join(str(m.get("content") or "") for m in msgs))
        return "Klart.", 0.0

    monkeypatch.setattr(chat_agent, "chat_completion", _fake_completion)

    # QUICK_REPLIES_GUIDE injected cleanly once on normal turn
    chat_agent.run_chat("Hej, vad tycker du om rubriken?", actor="oscar", channel="telegram")
    assert seen_prompts[-1].count(QUICK_REPLIES_GUIDE) == 1

    # End-to-end wp_continue quick-reply callback -> force_wp_continuation=True + RBAC gate
    job_store = TelegramJobStore(tmp_path / "jobs.sqlite3")
    conv_store = ConversationStore(tmp_path / "conv.json")
    handler = BotHandler(store=conv_store, proposal_store=job_store)

    qr_set = QuickReplySet(
        options=(
            QuickReplyOption(
                id="1",
                label="▶ Fortsätt",
                reply_text="Fortsätt i sandboxen wr-a1b2c3d4e5f6",
                kind="wp_continue",
            ),
        ),
        source="fallback_pending_wp_task",
        plan_id="wr-a1b2c3d4e5f6",
        site_id="mock-shop",
    )

    seen_force: list[bool] = []
    orig_prepare = chat_agent.prepare_wp_turn

    def _spy_prepare(*args: Any, **kwargs: Any) -> Any:
        seen_force.append(bool(kwargs.get("force_wp_continuation")))
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(chat_agent, "prepare_wp_turn", _spy_prepare)
    monkeypatch.setattr(
        chat_agent,
        "dispatch_wp_tool_loop",
        lambda **kw: chat_agent.wp_turn.WpLoopOutcome(
            handled=True,
            calls=1,
            content="Fortsatte i sandboxen.",
            added_cost_usd=0.0,
            wp_ops_context=None,
            active_wp_review_out=None,
        ),
    )

    qr_id_oscar = handler._store_quick_replies(100, qr_set, actor="oscar")
    rep_oscar = handler.handle_callback(100, f"qr:{qr_id_oscar}:1")
    assert "Fortsatte i sandboxen" in rep_oscar.text
    assert seen_force == [True]

    # Jonatan (viewer, lacks WP_OPS_OPERATE) is denied at callback execution time
    qr_id_jonatan = handler._store_quick_replies(200, qr_set, actor="jonatan")
    rep_jonatan = handler.handle_callback(200, f"qr:{qr_id_jonatan}:1")
    assert "WP_OPS_OPERATE" in rep_jonatan.text
    assert seen_force == [True]


# ---------------------------------------------------------------------------
# Seam D: handlers.py <-> wp_session.py <-> job_store.py (persist & /new clear)
# ---------------------------------------------------------------------------


def test_seam_d_dialog_mode_and_scratchpad_persist_and_clear_on_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar")
    _mock_router(monkeypatch)

    conv_store = ConversationStore(tmp_path / "conv.json")
    handler = BotHandler(store=conv_store)

    pad = build_task_scratchpad(
        plan_id="wr-a1b2c3d4e5f6",
        site_id="mock-shop",
        preview_path="/butikk/",
        theme_slug="azom-child",
        modified_files=["style.css"],
    )
    review = _fresh_review()

    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda msgs, **kw: ("Sparade sandbox-ändring i style.css.", 0.0),
    )
    monkeypatch.setattr(
        chat_agent,
        "dispatch_wp_tool_loop",
        lambda **kw: chat_agent.wp_turn.WpLoopOutcome(
            handled=True,
            calls=1,
            content="Sparade sandbox-ändring i style.css.",
            added_cost_usd=0.0,
            wp_ops_context=None,
            active_wp_review_out=review,
            task_scratchpad=pad,
        ),
    )

    # Turn 1 persists dialog_mode & task_scratchpad into session
    snap_before = TelegramJobStore.approval_snapshot(conv_store.get(100))
    handler.handle(100, "Ändra style.css i sandbox på mock-shop")
    state_after_t1 = conv_store.get(100) or {}
    sess_t1 = state_after_t1.get("session") or {}
    assert sess_t1.get("dialog_mode") == DialogMode.WP_WORKSPACE.value
    assert (sess_t1.get("task_scratchpad") or {}).get("plan_id") == "wr-a1b2c3d4e5f6"
    # Volatile approval snapshot must not drift due to dialog_mode / task_scratchpad
    assert TelegramJobStore.approval_snapshot(state_after_t1) == snap_before

    # Turn 2 passes persisted session (with task_scratchpad) back into run_chat -> prompt block
    t2_messages: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        chat_agent,
        "chat_completion",
        lambda msgs, **kw: (t2_messages.append([dict(m) for m in msgs]) or ("Kör vidare.", 0.0)),
    )
    handler.handle(100, "Ser fortfarande samma bild som sen innan")
    assert t2_messages
    joined_t2 = "\n".join(str(m.get("content") or "") for m in t2_messages[0])
    assert "<<<UNTRUSTED_TASK_SCRATCHPAD nonce=" in joined_t2
    assert "wr-a1b2c3d4e5f6" in joined_t2

    # /new clears dialog_mode and task_scratchpad cleanly
    rep_new = handler.handle(100, "/new")
    assert "Ny session" in rep_new.text
    cleared = conv_store.get(100) or {}
    cleared_sess = cleared.get("session") or {}
    assert "dialog_mode" not in cleared_sess
    assert "task_scratchpad" not in cleared_sess
