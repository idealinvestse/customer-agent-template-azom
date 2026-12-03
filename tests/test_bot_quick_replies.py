"""Tests for P1 Contextual 1–2 Quick-Reply Buttons & Telegram Quoted-Reply Extraction."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot.change_clarifier import (
    ClarificationOption,
    ClarificationProposal,
    strip_tool_call_artifacts,
)
from ecom_ops.bot.chat_agent import ChatResult
from ecom_ops.bot.chat_stream import (
    _clip_history_for_profile,
    _SafeTextStream,
    _strip_control_tags,
)
from ecom_ops.bot.dialog_actions import PendingAction
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import (
    _ACTION_CALLBACK,
    MAX_REPLY_TO_TEXT_CHARS,
    TelegramJobStore,
)
from ecom_ops.bot.messenger_adapter import (
    _should_use_quick_replies,
    actions_to_messenger_buttons,
    parse_webhook_payload,
    reply_to_messenger_messages,
)
from ecom_ops.bot.progress_events import ProgressEvent, mark_event_consumer
from ecom_ops.bot.quick_replies import (
    MAX_LABEL_CHARS,
    MAX_QUICK_REPLIES,
    MAX_REPLY_TEXT_CHARS,
    QUICK_REPLIES_GUIDE,
    QuickReplyOption,
    QuickReplySet,
    build_fallback_quick_replies,
    extract_quick_replies,
)
from ecom_ops.bot.reply import (
    ActionButton,
    ActionMarkup,
    actions_to_telegram_markup,
    quick_reply_actions,
)
from ecom_ops.bot.store import ConversationStore, TelegramConversationStore

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8n8AAAAASUVORK5CYII="
)


def _write_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_TINY_PNG)
    return path


@dataclass
class _StubChatResult(ChatResult):
    quick_replies: Any = None


# ---------------------------------------------------------------------------
# 1. Parser, sanitizer & security filter tests
# ---------------------------------------------------------------------------


def test_extract_quick_replies_list_and_object_clamped_to_two() -> None:
    raw = (
        "Vill du att jag fortsätter i sandboxen?\n\n"
        '<quick_replies>[{"label":"▶ Fortsätt nu","reply":"Fortsätt med bildspelet i sandboxen","kind":"wp_continue"},'
        '{"label":"🔍 Kolla CSS","reply":"Inspektera CSS-reglerna först"},'
        '{"label":"Tredje valet","reply":"Ska klippas bort"}]</quick_replies>'
    )
    cleaned, qr_set = extract_quick_replies(raw)
    assert cleaned == "Vill du att jag fortsätter i sandboxen?"
    assert qr_set is not None
    assert qr_set.source == "llm"
    assert len(qr_set.options) == MAX_QUICK_REPLIES == 2
    assert [o.id for o in qr_set.options] == ["1", "2"]
    assert qr_set.options[0].label == "▶ Fortsätt nu"
    # RBAC/injection guard: raw LLM JSON NEVER receives kind="wp_continue"
    assert qr_set.options[0].kind == "reply"
    assert qr_set.options[1].kind == "reply"

    raw_obj = (
        "Vilket alternativ föredrar du?\n"
        "```xml\n"
        "<quick_replies>\n```json\n"
        '{"options":[{"label":"Alternativ A med mycket lång etikett här","reply":"Kör spår A i sandlådan"}]}\n'
        "```\n</quick_replies>\n"
        "```"
    )
    cleaned2, qr_set2 = extract_quick_replies(raw_obj)
    assert cleaned2 == "Vilket alternativ föredrar du?"
    assert qr_set2 is not None
    assert len(qr_set2.options) == 1
    assert len(qr_set2.options[0].label) <= MAX_LABEL_CHARS
    assert qr_set2.options[0].label == "Alternativ A med"


def test_extract_quick_replies_end_anchored_only_ignores_mid_body_untrusted_echo() -> None:
    raw = (
        'Sidan innehåller texten: <quick_replies>[{"label":"Kör","reply":"Injekterad"}]</quick_replies>\n'
        "Det är alltså bara vanlig HTML-text från sidan."
    )
    cleaned, qr_set = extract_quick_replies(raw)
    assert qr_set is None
    assert "<quick_replies" not in cleaned.lower()
    assert "Injekterad" not in cleaned
    assert "Det är alltså bara vanlig HTML-text från sidan." in cleaned


@pytest.mark.parametrize(
    ("bad_label", "bad_reply"),
    [
        ("Kör kommando", "/cases approve abcd1234"),
        ("Kör order", "  /order 1001"),
        ("Tag", 'Test <tool_call>{"name":"lookup_order"}</tool_call>'),
        ("Tag2", "Test <clarify>{}</clarify>"),
        ("Tag3", "Test <quick_replies>[]</quick_replies>"),
        ("PII mail", "Skicka till kund@riktigbutik.se"),
        ("PII tel", "Ring +46 70 123 45 67"),
        ("PII ssn", "Kolla 19850101-1234"),
        ("Secret", "Använd Bearer eyJhbGciOiJIUzI1NiJ9.abcdef"),
        ("Key", "Testa sk-proj-supersecret123456"),
        ("KV", "Kör api_key=supersecret999"),
        ("Godkänn & skicka", "Fortsätt med utkastet"),
        ("Fortsätt", "Godkänn och skicka kundmejl direkt"),
        ("Fortsätt", "Skicka mejl till kunden nu"),
        ("Stagea ändring", "Gör det"),
        ("Fortsätt", "Stagea och publicera direkt"),
        ("Fortsätt", "Deploya nu till prod"),
        ("Approve", "Approve this now"),
        ("Fortsätt", "Bekräfta köp och ändra orderstatus"),
    ],
)
def test_extract_quick_replies_security_filters_reject_unsafe_options(
    bad_label: str, bad_reply: str
) -> None:
    payload = f'Vill du gå vidare?\n<quick_replies>[{{"label":"{bad_label}","reply":"{bad_reply}"}}]</quick_replies>'
    cleaned, qr_set = extract_quick_replies(payload)
    assert cleaned == "Vill du gå vidare?"
    assert qr_set is None


def test_extract_quick_replies_rejects_generic_filler_on_factual_reply() -> None:
    factual = (
        "Order 1001 har status processing och spårningsnummer SE12345.\n"
        '<quick_replies>[{"label":"Ja, fortsätt","reply":"Ja, fortsätt"},'
        '{"label":"Nej, det räcker","reply":"Nej, det räcker"}]</quick_replies>'
    )
    cleaned, qr_set = extract_quick_replies(factual)
    assert cleaned == "Order 1001 har status processing och spårningsnummer SE12345."
    assert qr_set is None

    # Allowed when body genuinely asks a question / offers a next step
    question = (
        "Vill du att jag fortsätter med nästa steg?\n"
        '<quick_replies>[{"label":"Ja, fortsätt","reply":"Ja, fortsätt"},'
        '{"label":"Nej, det räcker","reply":"Nej, det räcker"}]</quick_replies>'
    )
    cleaned_q, qr_set_q = extract_quick_replies(question)
    assert cleaned_q == "Vill du att jag fortsätter med nästa steg?"
    assert qr_set_q is not None
    assert len(qr_set_q.options) == 2


def test_quick_replies_guide_and_reply_text_cap() -> None:
    assert "<quick_replies>" in QUICK_REPLIES_GUIDE
    assert "Godkänn" in QUICK_REPLIES_GUIDE
    long_reply = "A" * 350
    raw = f'Vill du välja?\n<quick_replies>[{{"label":"Kör","reply":"{long_reply}"}}]</quick_replies>'
    _, qr_set = extract_quick_replies(raw)
    assert qr_set is not None
    assert len(qr_set.options[0].reply_text) == MAX_REPLY_TEXT_CHARS


# ---------------------------------------------------------------------------
# 2. Deterministic fallback tests (no generic tier-3 spam)
# ---------------------------------------------------------------------------


def test_build_fallback_quick_replies_concrete_states_and_rbac() -> None:
    # 1. pending_wp_task + WP_OPS_OPERATE
    qr_pending = build_fallback_quick_replies(
        text="Stegbudget nådd. Skriv Fortsätt för att återuppta.",
        actor_can_wp_operate=True,
        pending_wp_task={"plan_id": "wr-d32abc8e67c5", "site_id": "azom-no"},
    )
    assert qr_pending is not None
    assert qr_pending.source == "fallback_pending_wp_task"
    assert qr_pending.options[0].label == "▶ Fortsätt"
    assert qr_pending.options[0].kind == "wp_continue"
    assert qr_pending.options[1].label == "📊 Visa status"
    assert qr_pending.options[1].kind == "reply"

    # Viewer (actor_can_wp_operate=False) gets NO wp_continue fallback
    assert (
        build_fallback_quick_replies(
            text="Stegbudget nådd.",
            actor_can_wp_operate=False,
            pending_wp_task={"plan_id": "wr-d32abc8e67c5", "site_id": "azom-no"},
        )
        is None
    )

    # 2. active_wp_review with broken preview / visual_health=False / next-step narration
    review = {"latest_plan_id": "wr-d32abc8e67c5", "site_id": "azom-no"}
    qr_rev_noop = build_fallback_quick_replies(
        text="Du ser fortfarande den gamla bilden eftersom PHP inte körs.",
        actor_can_wp_operate=True,
        active_wp_review=review,
        preview_rendered_changes=False,
    )
    assert qr_rev_noop is not None
    assert qr_rev_noop.options[0].label == "▶ Fortsätt sandbox"
    assert qr_rev_noop.options[0].kind == "wp_continue"
    assert "wr-d32abc8e67c5" in qr_rev_noop.options[0].reply_text
    assert qr_rev_noop.options[1].label == "🔍 Inspektera live"
    assert qr_rev_noop.options[1].kind == "reply"

    qr_rev_vh = build_fallback_quick_replies(
        text="Förhandsvisningen har kontrastvarningar.",
        actor_can_wp_operate=True,
        active_wp_review=review,
        visual_health_ok=False,
    )
    assert qr_rev_vh is not None
    assert qr_rev_vh.options[0].kind == "wp_continue"

    qr_rev_narr = build_fallback_quick_replies(
        text="Nästa steg är att fortsätta i sandboxen wr-d32abc8e67c5.",
        actor_can_wp_operate=True,
        active_wp_review=review,
    )
    assert qr_rev_narr is not None
    assert qr_rev_narr.options[0].kind == "wp_continue"

    # Active review WITHOUT broken preview or next-step narration -> None (no spam)
    assert (
        build_fallback_quick_replies(
            text="Allt ser klart och verifierat ut.",
            actor_can_wp_operate=True,
            active_wp_review=review,
            preview_rendered_changes=True,
            visual_health_ok=True,
        )
        is None
    )

    # 3. photo_only_wait
    qr_photo = build_fallback_quick_replies(
        text="Bild mottagen! Skriv vad du vill ändra.",
        actor_can_wp_operate=False,
        photo_only_wait=True,
    )
    assert qr_photo is not None
    assert [o.label for o in qr_photo.options] == ["🔍 Granska bild", "🎨 Ändra design"]
    assert all(o.kind == "reply" for o in qr_photo.options)

    # 4. malformed_clarify
    qr_mal = build_fallback_quick_replies(
        text="Menar du att vi ska uppdatera bannern?",
        actor_can_wp_operate=False,
        malformed_clarify=True,
    )
    assert qr_mal is not None
    assert [o.label for o in qr_mal.options] == ["▶ Kör på förslaget", "✏️ Förtydliga"]

    # 5. No generic tier-3 spam on plain question or error/AccessDenied
    assert (
        build_fallback_quick_replies(
            text="Vill du att jag kollar något annat?",
            actor_can_wp_operate=True,
        )
        is None
    )
    assert (
        build_fallback_quick_replies(
            text="AccessDenied: Du saknar behörighet för åtgärden.",
            actor_can_wp_operate=True,
            pending_wp_task={"plan_id": "wr-d32abc8e67c5"},
        )
        is None
    )
    assert (
        build_fallback_quick_replies(
            text="",
            actor_can_wp_operate=True,
            photo_only_wait=True,
        )
        is None
    )


# ---------------------------------------------------------------------------
# 3. Streaming & history hygiene tests
# ---------------------------------------------------------------------------


def test_safe_text_stream_withholds_quick_replies_and_flushes_prefix_on_finish() -> None:
    emitted: list[str] = []
    cleared: list[bool] = []
    stream = _SafeTextStream(emitted.append, lambda: cleared.append(True))

    # Case A: Chunked streaming splits "<quick_replies>" across deltas
    full = (
        "Du ser fortfarande gamla bilden.\n\n"
        '<quick_replies>[{"label":"▶ Fortsätt","reply":"Fortsätt i sandboxen"}]</quick_replies>'
    )
    for chunk in [
        "Du ser fort",
        "farande gamla bilden.\n\n<quick",
        '_replies>[{"label":"▶ Fortsätt","reply":"Fortsätt i sandboxen"}]</quick_replies>',
    ]:
        stream.push(chunk)
    stream.finish(full)
    joined = "".join(emitted)
    assert "Du ser fortfarande gamla bilden." in joined
    assert "<quick_replies" not in joined
    assert "Fortsätt i sandboxen" not in joined
    assert cleared == []

    # Case B: Critical finish() fix — buffered/non-streaming completion with <quick_replies>
    emitted_buf: list[str] = []
    stream_buf = _SafeTextStream(emitted_buf.append, lambda: None)
    stream_buf.finish(full)
    assert "".join(emitted_buf) == "Du ser fortfarande gamla bilden."

    # Case C: <tool_call> and <clarify> MUST still be suppressed completely on finish()
    emitted_tc: list[str] = []
    stream_tc = _SafeTextStream(emitted_tc.append, lambda: None)
    stream_tc.finish('<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call>')
    assert "".join(emitted_tc) == ""

    emitted_cl: list[str] = []
    stream_cl = _SafeTextStream(emitted_cl.append, lambda: None)
    stream_cl.finish('<clarify>{"mode":"confirm","question":"Kör?"}</clarify>')
    assert "".join(emitted_cl) == ""


def test_history_and_control_tag_hygiene_strips_quick_replies() -> None:
    raw = (
        "commentary\n"
        "Här är svaret.\n"
        '<quick_replies>[{"label":"Kör","reply":"Fortsätt"}]</quick_replies>'
    )
    assert _strip_control_tags(raw) == "Här är svaret."
    stripped_artifacts = strip_tool_call_artifacts(raw)
    assert not stripped_artifacts.startswith("commentary")
    assert "Här är svaret." in stripped_artifacts

    clipped = _clip_history_for_profile(
        [
            {"role": "user", "content": "Status?"},
            {"role": "assistant", "content": raw},
        ]
    )
    assert len(clipped) == 2
    assert clipped[1]["content"] == "Här är svaret."


# ---------------------------------------------------------------------------
# 4. Durable storage, volatile snapshot keys & quoted-reply extraction
# ---------------------------------------------------------------------------


def test_job_store_volatile_keys_cancel_by_kind_and_non_action_callback(tmp_path: Path) -> None:
    store = TelegramJobStore(tmp_path / "jobs.sqlite3")

    # qr:* MUST NEVER match _ACTION_CALLBACK and MUST ingest as kind="callback"
    assert _ACTION_CALLBACK.match("qr:qr-0123456789ab:1") is None
    res = store.accept_update(
        {
            "update_id": 101,
            "callback_query": {
                "id": "cbq-1",
                "data": "qr:qr-0123456789ab:1",
                "message": {"message_id": 55, "chat": {"id": 42}},
            },
        }
    )
    assert res["disposition"] == "queued"
    job = store.get_job(res["job_id"])
    assert job is not None
    assert job["kind"] == "callback"
    assert "approval_snapshot_required" not in job["payload"]

    # approval_snapshot ignores active_quick_reply_id & quick_reply_proposals
    base_state = {
        "flow": None,
        "step": None,
        "slots": {},
        "session": {"wp_review_hashes": {"wr-aaaaaaaaaaaa": {"base": "a", "work": "b"}}},
    }
    snap1 = TelegramJobStore.approval_snapshot(base_state)
    mutated = {
        **base_state,
        "session": {
            **base_state["session"],
            "active_quick_reply_id": "qr-0123456789ab",
            "quick_reply_proposals": {"qr-0123456789ab": {"state": "open"}},
        },
    }
    assert TelegramJobStore.approval_snapshot(mutated) == snap1

    # cancel_open_proposals_by_kind cancels ONLY open quick_reply rows for that chat
    p_qr1 = store.create_proposal(42, kind="quick_reply", payload={"a": 1}, id_prefix="qr")
    p_qr2 = store.create_proposal(42, kind="quick_reply", payload={"a": 2}, id_prefix="qr")
    p_other_kind = store.create_proposal(42, kind="change_clarify", payload={"a": 3}, id_prefix="cl")
    p_other_chat = store.create_proposal(99, kind="quick_reply", payload={"a": 4}, id_prefix="qr")

    cancelled = store.cancel_open_proposals_by_kind("42", "quick_reply")
    assert cancelled == 2
    assert store.get_proposal(p_qr1["proposal_id"], chat_id=42)["state"] == "cancelled"
    assert store.get_proposal(p_qr2["proposal_id"], chat_id=42)["state"] == "cancelled"
    assert store.get_proposal(p_other_kind["proposal_id"], chat_id=42)["state"] == "open"
    assert store.get_proposal(p_other_chat["proposal_id"], chat_id=99)["state"] == "open"


def test_job_store_extracts_bounded_sanitized_reply_to_text(tmp_path: Path) -> None:
    store = TelegramJobStore(tmp_path / "jobs.sqlite3")

    # Normal quoted text with control tags, secret, and >400 chars
    long_quoted = (
        "Gör bildspel med fast Shop-text "
        '<quick_replies>[{"label":"X","reply":"Y"}]</quick_replies> '
        "<tool_call>{\"name\":\"foo\"}</tool_call> "
        "Bearer eyJhbGciOiJIUzI1NiJ9.secret123 "
        + ("z" * 500)
    )
    accepted = store.accept_update(
        {
            "update_id": 201,
            "message": {
                "message_id": 700,
                "chat": {"id": 42},
                "text": "Kör den här igen",
                "reply_to_message": {"message_id": 668, "text": long_quoted},
            },
        }
    )
    job = store.get_job(accepted["job_id"])
    assert job is not None
    rt = job["payload"].get("reply_to_text")
    assert isinstance(rt, str)
    assert rt.startswith("Gör bildspel med fast Shop-text")
    assert len(rt) <= MAX_REPLY_TO_TEXT_CHARS
    assert "<quick_replies" not in rt
    assert "<tool_call" not in rt
    assert "secret123" not in rt
    assert "[REDACTED]" in rt

    # Caption fallback on quoted photo message
    accepted_cap = store.accept_update(
        {
            "update_id": 202,
            "message": {
                "message_id": 701,
                "chat": {"id": 42},
                "text": "Fixa den här",
                "reply_to_message": {"message_id": 669, "caption": "Sandlåda (efter): preview-desktop.png"},
            },
        }
    )
    job_cap = store.get_job(accepted_cap["job_id"])
    assert job_cap is not None
    assert job_cap["payload"]["reply_to_text"] == "Sandlåda (efter): preview-desktop.png"

    # Ephemeral OAuth callback in quoted text is NEVER stored
    accepted_oauth = store.accept_update(
        {
            "update_id": 203,
            "message": {
                "message_id": 702,
                "chat": {"id": 42},
                "text": "Test",
                "reply_to_message": {
                    "message_id": 670,
                    "text": "http://localhost:1455/auth/callback?code=abc123456&state=xyz789",
                },
            },
        }
    )
    job_oauth = store.get_job(accepted_oauth["job_id"])
    assert job_oauth is not None
    assert "reply_to_text" not in job_oauth["payload"]


# ---------------------------------------------------------------------------
# 5. Button builder & Messenger parity tests
# ---------------------------------------------------------------------------


def test_quick_reply_actions_layout_byte_budget_and_messenger_parity() -> None:
    qr_short = QuickReplySet(
        options=(
            QuickReplyOption(id="1", label="▶ Fortsätt", reply_text="Fortsätt"),
            QuickReplyOption(id="2", label="📊 Status", reply_text="Visa status"),
        ),
        source="fallback_pending_wp_task",
    )
    url_btn = ActionButton(
        label="🔗 Öppna i Dashboard",
        url="https://dashboard.azom.no/wp/azom-no/reviews/wr-d32abc8e67c5",
    )
    actions_short = quick_reply_actions(
        "qr-0123456789ab", qr_short, extra_url_button=url_btn
    )
    # Short combined labels (10 + 9 = 19 <= 28) -> 1 row + bottom URL row
    assert len(actions_short.rows) == 2
    assert len(actions_short.rows[0]) == 2
    assert actions_short.rows[0][0].payload == "qr:qr-0123456789ab:1"
    assert len(actions_short.rows[0][0].payload.encode("utf-8")) == 20
    assert actions_short.rows[1][0].url == url_btn.url

    # Long combined labels (18 + 17 = 35 > 28) -> stacked + bottom URL row
    qr_long = QuickReplySet(
        options=(
            QuickReplyOption(id="1", label="▶ Fortsätt sandbox", reply_text="Fortsätt"),
            QuickReplyOption(id="2", label="🔍 Inspektera live", reply_text="Inspektera"),
        ),
        source="fallback_active_wp_review",
    )
    actions_long = quick_reply_actions(
        "qr-0123456789ab", qr_long, extra_url_button=url_btn
    )
    assert len(actions_long.rows) == 3
    assert len(actions_long.rows[0]) == 1
    assert len(actions_long.rows[1]) == 1
    assert actions_long.rows[2][0].url == url_btn.url

    tg = actions_to_telegram_markup(actions_long)
    assert tg is not None
    assert len(tg["inline_keyboard"]) == 3

    # Messenger parity: qr:* switches to native Messenger Quick Replies + URL footer
    assert _should_use_quick_replies(actions_long) is True
    from ecom_ops.bot.reply import bot_reply

    msgs = reply_to_messenger_messages(
        bot_reply("Nästa steg i sandboxen.", actions=actions_long)
    )
    assert len(msgs) == 1
    assert "quick_replies" in msgs[0]
    assert [q["payload"] for q in msgs[0]["quick_replies"]] == [
        "qr:qr-0123456789ab:1",
        "qr:qr-0123456789ab:2",
    ]
    assert "https://dashboard.azom.no/wp/azom-no/reviews/wr-d32abc8e67c5" in msgs[0]["text"]

    # Messenger button-template rank places qr: below URL/HITL/clarify and above cancel
    mixed = ActionMarkup(
        rows=[
            [ActionButton(label="Avbryt", payload="action:no")],
            [ActionButton(label="Snabbval", payload="qr:qr-0123456789ab:1")],
            [ActionButton(label="Godkänn", payload="cases:approve:12345678")],
            [ActionButton(label="Dashboard", url="https://dashboard.azom.no/cases")],
        ]
    )
    ranked = actions_to_messenger_buttons(mixed)
    assert [b["title"] for b in ranked] == ["Dashboard", "Godkänn", "Snabbval"]

    # Messenger webhook roundtrip for quick_reply tap
    events = parse_webhook_payload(
        {
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "psid-1"},
                            "message": {
                                "mid": "m-1",
                                "text": "▶ Fortsätt sandbox",
                                "quick_reply": {"payload": "qr:qr-0123456789ab:1"},
                            },
                        }
                    ]
                }
            ]
        }
    )
    assert len(events) == 1
    assert events[0].kind == "callback"
    assert events[0].payload == "qr:qr-0123456789ab:1"


# ---------------------------------------------------------------------------
# 6. Handler lifecycle, RBAC, HITL suppression & quoted-reply forwarding
# ---------------------------------------------------------------------------


def test_handler_quick_reply_durable_lifecycle_rbac_and_free_text_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")

    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    cstore = TelegramConversationStore(tmp_path / "jobs.sqlite3")
    handler = BotHandler(store=cstore, proposal_store=jstore)

    seen_calls: list[dict[str, Any]] = []

    def fake_run_chat(
        message: str,
        *,
        force_wp_continuation: bool = False,
        quoted_reply_text: str | None = None,
        **kwargs: Any,
    ) -> _StubChatResult:
        seen_calls.append(
            {
                "message": message,
                "force_wp_continuation": force_wp_continuation,
                "quoted_reply_text": quoted_reply_text,
                "image_paths": kwargs.get("image_paths"),
            }
        )
        if len(seen_calls) == 1:
            return _StubChatResult(
                text=(
                    "Nästa steg är att fortsätta i sandboxen.\n"
                    "https://dashboard.azom.no/wp/azom-no/reviews/wr-d32abc8e67c5"
                ),
                messages=[
                    {"role": "user", "content": message},
                    {"role": "assistant", "content": "Nästa steg är att fortsätta i sandboxen."},
                ],
                quick_replies=QuickReplySet(
                    options=(
                        QuickReplyOption(
                            id="1",
                            label="▶ Fortsätt sandbox",
                            reply_text="Fortsätt i sandboxen wr-d32abc8e67c5",
                            kind="wp_continue",
                        ),
                        QuickReplyOption(
                            id="2",
                            label="🔍 Inspektera live",
                            reply_text="Inspektera nuvarande DOM och CSS först",
                            kind="reply",
                        ),
                    ),
                    source="fallback_active_wp_review",
                    plan_id="wr-d32abc8e67c5",
                    site_id="azom-no",
                ),
            )
        return _StubChatResult(
            text="Kör vidare nu.",
            messages=[
                {"role": "user", "content": message},
                {"role": "assistant", "content": "Kör vidare nu."},
            ],
        )

    monkeypatch.setattr("ecom_ops.bot.handlers.run_chat", fake_run_chat)

    # Turn 1: emits 2 quick-reply buttons + merged bottom URL button; flow stays None
    r1 = handler.handle(42, "Kör den här igen", quoted_reply_text="Tidigare bildspelskrav")
    assert seen_calls[0]["quoted_reply_text"] == "Tidigare bildspelskrav"
    assert r1.actions is not None
    assert len(r1.actions.rows) == 3
    cb1 = r1.actions.rows[0][0].payload
    assert cb1 is not None and cb1.startswith("qr:qr-") and cb1.endswith(":1")
    assert r1.actions.rows[2][0].url == "https://dashboard.azom.no/wp/azom-no/reviews/wr-d32abc8e67c5"
    state1 = cstore.get(42) or {}
    assert state1.get("flow") is None
    assert state1["session"]["active_quick_reply_id"] == cb1.split(":")[1]

    # Wrong actor cannot consume Oscar's button (and does not burn it!)
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:jonatan")
    r_wrong = handler.handle_callback(42, cb1)
    assert "annan användare" in r_wrong.text.lower()
    assert len(seen_calls) == 1

    # Oscar clicks button -> emits ProgressEvent(tool="quick_reply", phase="info") & force_wp_continuation=True
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")
    events: list[ProgressEvent] = []

    @mark_event_consumer
    def on_prog(ev: Any) -> None:
        if isinstance(ev, ProgressEvent):
            events.append(ev)

    r2 = handler.handle_callback(42, cb1, on_progress=on_prog)
    assert r2.text == "Kör vidare nu."
    assert len(seen_calls) == 2
    assert seen_calls[1]["message"] == "Fortsätt i sandboxen wr-d32abc8e67c5"
    assert seen_calls[1]["force_wp_continuation"] is True
    assert any(
        isinstance(ev, ProgressEvent)
        and ev.tool == "quick_reply"
        and ev.phase == "info"
        and "Snabbval: ▶ Fortsätt sandbox" in ev.label
        for ev in events
    )

    # Single-use: re-clicking same button returns friendly stale message, no run_chat
    r2_dup = handler.handle_callback(42, cb1)
    assert "redan använt" in r2_dup.text.lower()
    assert len(seen_calls) == 2

    # Free-text invalidation: create a new open quick reply, then send free text instead
    prop = jstore.create_proposal(
        42,
        kind="quick_reply",
        payload={
            "actor": "oscar",
            "channel": "telegram",
            "source": "llm",
            "options": [{"id": "1", "label": "Kör", "reply_text": "Fortsätt", "kind": "reply"}],
        },
        id_prefix="qr",
        ttl_seconds=3600,
    )
    qid_free = prop["proposal_id"]
    handler._update_session_atomic(42, session_updates={"active_quick_reply_id": qid_free})

    r_free = handler.handle(42, "Byt till blå färg istället")
    assert r_free.text == "Kör vidare nu."
    assert len(seen_calls) == 3
    assert jstore.get_proposal(qid_free, chat_id=42)["state"] == "cancelled"
    assert "active_quick_reply_id" not in ((cstore.get(42) or {}).get("session") or {})
    r_stale = handler.handle_callback(42, f"qr:{qid_free}:1")
    assert "redan använt" in r_stale.text.lower()


def test_handler_quick_reply_wp_continue_enforces_rbac_and_ttl_and_session_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:jonatan")

    # Session cache fallback (proposal_store=None)
    store = ConversationStore(tmp_path / "conv.json")
    handler = BotHandler(store=store, proposal_store=None)

    called: list[str] = []
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.run_chat",
        lambda msg, **_kw: (called.append(msg), _StubChatResult(text="OK", messages=[]))[1],
    )

    # Tampered/downgraded proposal with kind="wp_continue" for viewer Jonatan -> DENIED at execution time
    qr_set = QuickReplySet(
        options=(
            QuickReplyOption(
                id="1",
                label="▶ Fortsätt",
                reply_text="Fortsätt i sandboxen wr-d32abc8e67c5",
                kind="wp_continue",
            ),
        ),
        source="fallback_pending_wp_task",
    )
    qid = handler._store_quick_replies(42, qr_set, actor="jonatan")
    r_deny = handler.handle_callback(42, f"qr:{qid}:1")
    assert "wp_ops_operate" in r_deny.text.lower()
    assert called == []

    # Session cache caps at 4 entries and enforces TTL expiry
    now = time.time()
    qids = [
        handler._store_quick_replies(
            42,
            QuickReplySet(
                options=(QuickReplyOption(id="1", label=f"Val {i}", reply_text=f"Text {i}"),),
                source="llm",
            ),
            actor="jonatan",
        )
        for i in range(6)
    ]
    cache = (store.get(42) or {})["session"]["quick_reply_proposals"]
    assert len(cache) == 4
    assert qids[0] not in cache
    assert qids[-1] in cache

    # Expire the latest entry and verify expiry rejection
    cache[qids[-1]]["expires_at"] = now - 10
    handler._update_session_atomic(42, session_updates={"quick_reply_proposals": cache})
    r_exp = handler.handle_callback(42, f"qr:{qids[-1]}:1")
    assert "gått ut" in r_exp.text.lower()
    assert called == []


def test_handler_suppresses_quick_replies_on_all_hitl_and_special_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")

    qr_set = QuickReplySet(
        options=(QuickReplyOption(id="1", label="▶ Fortsätt", reply_text="Fortsätt"),),
        source="llm",
    )
    clarify_prop = ClarificationProposal(
        mode="options",
        category="wp_visual",
        target_summary="Hero",
        understanding="Ändra bildspel",
        question="Vilken riktning?",
        options=(
            ClarificationOption(id="1", label="Alt A", summary="A", recommended=True),
            ClarificationOption(id="2", label="Alt B", summary="B", recommended=False),
        ),
    )

    cases = [
        {"offer_escalate": True},
        {"file_stage_plan_id": "fe-0123456789ab"},
        {"review_stage_plan_id": "wr-0123456789ab"},
        {
            "pending_action": PendingAction(
                kind="order_status", payload={"order_id": "1001", "status": "completed"}
            )
        },
        {"clarification": clarify_prop},
        {"case_id8": "abcd1234"},
        {"suggest_case_ids": ["abcd1234"]},
    ]

    for idx, extra in enumerate(cases):
        jstore = TelegramJobStore(tmp_path / f"jobs_{idx}.sqlite3")
        cstore = TelegramConversationStore(tmp_path / f"jobs_{idx}.sqlite3")
        handler = BotHandler(store=cstore, proposal_store=jstore)
        monkeypatch.setattr(
            "ecom_ops.bot.handlers.run_chat",
            lambda _msg, _extra=extra, **_kw: _StubChatResult(
                text="Svar", messages=[], quick_replies=qr_set, **_extra
            ),
        )
        rep = handler.handle(42, "Test")
        all_payloads = [
            btn.payload or ""
            for row in (rep.actions.rows if rep.actions else [])
            for btn in row
        ]
        assert not any(p.startswith("qr:") for p in all_payloads), f"Leaked qr: for {extra}"


def test_handler_photo_only_wait_emits_quick_replies_and_attaches_image_on_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")

    img = _write_png(tmp_path / "telegram_inbox_media" / "42" / "shot.png")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    cstore = TelegramConversationStore(tmp_path / "jobs.sqlite3")
    handler = BotHandler(store=cstore, proposal_store=jstore)

    seen: list[dict[str, Any]] = []

    def fake_run_chat(msg: str, **kwargs: Any) -> _StubChatResult:
        seen.append({"msg": msg, "image_paths": kwargs.get("image_paths")})
        return _StubChatResult(text="Granskad!", messages=[])

    monkeypatch.setattr("ecom_ops.bot.handlers.run_chat", fake_run_chat)

    r1 = handler.handle(42, "", image_paths=[str(img)])
    assert "Bild mottagen!" in r1.text
    assert r1.actions is not None
    payloads = [btn.payload for row in r1.actions.rows for btn in row if btn.payload]
    assert len(payloads) == 2
    assert all(p.startswith("qr:qr-") for p in payloads)

    r2 = handler.handle_callback(42, payloads[0])
    assert r2.text == "Granskad!"
    assert len(seen) == 1
    assert "Granska bilden" in seen[0]["msg"]
    assert seen[0]["image_paths"] == [str(img.resolve())]


def test_tampered_quick_reply_proposal_never_executes_slash_or_mutators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "42:oscar")

    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")
    cstore = TelegramConversationStore(tmp_path / "jobs.sqlite3")
    handler = BotHandler(store=cstore, proposal_store=jstore)

    called: list[str] = []
    monkeypatch.setattr(
        "ecom_ops.bot.handlers.run_chat",
        lambda msg, **_kw: (called.append(msg), _StubChatResult(text="OK", messages=[]))[1],
    )

    prop = jstore.create_proposal(
        42,
        kind="quick_reply",
        payload={
            "actor": "oscar",
            "options": [
                {"id": "1", "label": "Kör", "reply_text": "/cases approve abcd1234", "kind": "reply"}
            ],
        },
        id_prefix="qr",
        ttl_seconds=3600,
    )
    r = handler.handle_callback(42, f"qr:{prop['proposal_id']}:1")
    assert "ogiltigt" in r.text.lower() or "blockerades" in r.text.lower()
    assert called == []


def test_safe_text_stream_preserves_closed_code_fence_before_quick_replies() -> None:
    from ecom_ops.bot.chat_stream import _SafeTextStream

    raw = (
        "Här är CSS-förslaget:\n"
        "```css\n"
        ".btn { color: red; }\n"
        "```\n"
        '<quick_replies>[{"label":"Testa","reply":"Testa i sandlådan"}]</quick_replies>'
    )
    expected = "Här är CSS-förslaget:\n```css\n.btn { color: red; }\n```"
    for step in (1, 5, 19):
        emitted: list[str] = []
        clears = {"n": 0}
        stream = _SafeTextStream(
            emitted.append,
            lambda e=emitted: e.clear(),
            lambda e=emitted, c=clears: (e.clear(), c.__setitem__("n", c["n"] + 1)),
        )
        for i in range(0, len(raw), step):
            stream.push(raw[i : i + step])
        stream.finish(raw)
        assert "".join(emitted).rstrip() == expected
        assert clears["n"] == 0


def test_safe_text_stream_strips_unclosed_fence_wrapping_quick_replies() -> None:
    from ecom_ops.bot.chat_stream import _SafeTextStream

    raw = (
        "Här är alternativen.\n"
        "```\n"
        '<quick_replies>[{"label":"Visa mer","reply":"Visa fler detaljer"}]</quick_replies>'
    )
    for step in (1, 4, 17):
        emitted: list[str] = []
        clears = {"n": 0}
        stream = _SafeTextStream(
            emitted.append,
            lambda e=emitted: e.clear(),
            lambda e=emitted, c=clears: (e.clear(), c.__setitem__("n", c["n"] + 1)),
        )
        for i in range(0, len(raw), step):
            stream.push(raw[i : i + step])
        stream.finish(raw)
        joined = "".join(emitted)
        assert "```" not in joined
        assert joined.rstrip() == "Här är alternativen."
        assert clears["n"] == 0
