"""Clarification rounds (`<clarify>`) and inbound image/media handling mixin."""

from __future__ import annotations

import re
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any

from ecom_ops.bot.actors import ChannelActorDenied, TelegramActorDenied
from ecom_ops.bot.change_clarifier import (
    CLARIFY_TTL_SECONDS,
    MAX_CLARIFY_ROUNDS,
    ChangeAssessment,
    ClarificationProposal,
    build_clarified_request_message,
    build_fallback_clarification,
    build_recent_clarification_record,
    detect_change_ambiguity,
    has_explicit_clarify_target,
    render_clarification_message,
)
from ecom_ops.bot.chat_agent import (
    CAPABILITIES_RE,
    CASES_INTENT_RE,
    FALLBACK_BUDGET,
    FALLBACK_ERROR,
    FALLBACK_NO_KEY,
    MARKETING_INTENT_RE,
    OPS_INTENT_RE,
    RECENT_ORDERS_RE,
    _accepts_kwarg,
    _is_allowed_chat_image_path,
)
from ecom_ops.bot.handlers_cases_mail import ORDER_FAST_RE
from ecom_ops.bot.progress_events import ProgressCallback
from ecom_ops.bot.reply import BotReply, bot_reply, clarification_actions
from ecom_ops.bot.seo_handlers import SEO_INTENT_RE
from ecom_ops.bot.shop_intel_handlers import SHOP_INTEL_INTENT_RE
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission
from ecom_ops.research.clarifier import (
    build_research_spec,
    is_research_clarify_category,
)

_MAX_CLARIFY_SESSION_CACHE = 6
_CLARIFY_ID_RE = re.compile(r"^cl-[0-9a-f]{12}$", re.I)
_CLARIFY_PICK_RE = re.compile(
    r"^clarify:pick:(cl-[0-9a-f]{12}):([a-z0-9_-]{1,12})$", re.I
)
_CLARIFY_GO_RE = re.compile(r"^clarify:go:(cl-[0-9a-f]{12})$", re.I)
_CLARIFY_OTHER_RE = re.compile(r"^clarify:other:(cl-[0-9a-f]{12})$", re.I)
_CLARIFY_CANCEL_RE = re.compile(r"^clarify:cancel:(cl-[0-9a-f]{12})$", re.I)
_CLARIFY_CANCEL_WORDS = frozenset(
    {"avbryt", "cancel", "nej", "no", "n", "skippa", "glöm det", "stopp"}
)
_CLARIFY_CONFIRM_WORDS = frozenset(
    {
        "ja",
        "yes",
        "y",
        "j",
        "stämmer",
        "stammer",
        "ok",
        "okej",
        "kör",
        "kor",
        "bekräfta",
        "bekrafta",
    }
)
_OFFLINE_READ_OPTION_PROMPTS: dict[str, str] = {
    "inspect": "visa sajten",
    "read_first": "lista teman och plugins",
    "list_pages": "lista sidor",
    "find_prod": "lista produkter",
    "show_site": "visa sajten",
    "show_order": "visa senaste ordrar",
    "list_orders": "lista senaste ordrar",
}

_PHOTO_WAIT_REPLY = (
    "Bild mottagen! Skriv vad du vill ändra på det som är inringat så fixar jag det i sandlådan."
)
_MAX_TURN_IMAGES = 4

_UNSET = object()
_ORIG_TIME = time
_ORIG_UUID = uuid
_ORIG_ORDER_FAST_RE = ORDER_FAST_RE
_ORIG_DETECT_CHANGE_AMBIGUITY = detect_change_ambiguity
_ORIG_IS_ALLOWED_CHAT_IMAGE_PATH = _is_allowed_chat_image_path
_ORIG_BUILD_CLARIFIED_REQUEST_MESSAGE = build_clarified_request_message
_ORIG_BUILD_FALLBACK_CLARIFICATION = build_fallback_clarification
_ORIG_RENDER_CLARIFICATION_MESSAGE = render_clarification_message
_ORIG_CLARIFICATION_PROPOSAL = ClarificationProposal
_ORIG_CHANGE_ASSESSMENT = ChangeAssessment
_ORIG_CLARIFY_TTL_SECONDS = CLARIFY_TTL_SECONDS
_ORIG_MAX_CLARIFY_ROUNDS = MAX_CLARIFY_ROUNDS
_ORIG_MAX_TURN_IMAGES = _MAX_TURN_IMAGES
_ORIG_PHOTO_WAIT_REPLY = _PHOTO_WAIT_REPLY
_ORIG_MAX_CLARIFY_SESSION_CACHE = _MAX_CLARIFY_SESSION_CACHE
_ORIG_CLARIFY_ID_RE = _CLARIFY_ID_RE
_ORIG_CLARIFY_PICK_RE = _CLARIFY_PICK_RE
_ORIG_CLARIFY_GO_RE = _CLARIFY_GO_RE
_ORIG_CLARIFY_OTHER_RE = _CLARIFY_OTHER_RE
_ORIG_CLARIFY_CANCEL_RE = _CLARIFY_CANCEL_RE
_ORIG_CLARIFY_CANCEL_WORDS = _CLARIFY_CANCEL_WORDS
_ORIG_CLARIFY_CONFIRM_WORDS = _CLARIFY_CONFIRM_WORDS
_ORIG_OFFLINE_READ_OPTION_PROMPTS = _OFFLINE_READ_OPTION_PROMPTS
_ORIG_BOT_REPLY_CLS = BotReply
_ORIG_BOT_REPLY = bot_reply
_ORIG_CLARIFICATION_ACTIONS = clarification_actions
_ORIG_ACCEPTS_KWARG = _accepts_kwarg
_ORIG_REQUIRE_PERMISSION = require_permission
_ORIG_BUILD_RESEARCH_SPEC = build_research_spec
_ORIG_IS_RESEARCH_CLARIFY_CATEGORY = is_research_clarify_category
_ORIG_FALLBACK_NO_KEY = FALLBACK_NO_KEY
_ORIG_FALLBACK_BUDGET = FALLBACK_BUDGET
_ORIG_FALLBACK_ERROR = FALLBACK_ERROR
_ORIG_CASES_INTENT_RE = CASES_INTENT_RE
_ORIG_MARKETING_INTENT_RE = MARKETING_INTENT_RE
_ORIG_SEO_INTENT_RE = SEO_INTENT_RE
_ORIG_SHOP_INTEL_INTENT_RE = SHOP_INTEL_INTENT_RE
_ORIG_RECENT_ORDERS_RE = RECENT_ORDERS_RE
_ORIG_OPS_INTENT_RE = OPS_INTENT_RE
_ORIG_CAPABILITIES_RE = CAPABILITIES_RE


def _resolve_handler_attr(name: str, local_val: Any, orig_val: Any = _UNSET) -> Any:
    """Prefer a monkeypatched attribute on ``ecom_ops.bot.handlers`` when patched."""
    mod = sys.modules.get("ecom_ops.bot.handlers")
    if mod is not None and hasattr(mod, name):
        mod_val = getattr(mod, name)
        if orig_val is _UNSET or mod_val is not orig_val:
            return mod_val
    return local_val


def _is_unrelated_lookup(
    text: str, *, dialog_kind: str = "change", has_images: bool = False
) -> bool:
    """Return True if ``text`` is a standalone read/lookup unrelated to clarification."""
    if has_images:
        return False
    raw = (text or "").strip()
    if not raw:
        return False
    order_re = _resolve_handler_attr("ORDER_FAST_RE", ORDER_FAST_RE, _ORIG_ORDER_FAST_RE)
    if order_re.match(raw) or re.fullmatch(r"#?\d{4,12}", raw):
        return True
    if str(dialog_kind or "change").strip().lower() == "research":
        return raw.startswith("/")
    detect_fn = _resolve_handler_attr(
        "detect_change_ambiguity", detect_change_ambiguity, _ORIG_DETECT_CHANGE_AMBIGUITY
    )
    assess = detect_fn(raw)
    if assess.is_change_request:
        return False
    cases_re = _resolve_handler_attr(
        "CASES_INTENT_RE", CASES_INTENT_RE, _ORIG_CASES_INTENT_RE
    )
    mkt_re = _resolve_handler_attr(
        "MARKETING_INTENT_RE", MARKETING_INTENT_RE, _ORIG_MARKETING_INTENT_RE
    )
    seo_re = _resolve_handler_attr("SEO_INTENT_RE", SEO_INTENT_RE, _ORIG_SEO_INTENT_RE)
    shop_re = _resolve_handler_attr(
        "SHOP_INTEL_INTENT_RE", SHOP_INTEL_INTENT_RE, _ORIG_SHOP_INTEL_INTENT_RE
    )
    recent_re = _resolve_handler_attr(
        "RECENT_ORDERS_RE", RECENT_ORDERS_RE, _ORIG_RECENT_ORDERS_RE
    )
    ops_re = _resolve_handler_attr("OPS_INTENT_RE", OPS_INTENT_RE, _ORIG_OPS_INTENT_RE)
    cap_re = _resolve_handler_attr(
        "CAPABILITIES_RE", CAPABILITIES_RE, _ORIG_CAPABILITIES_RE
    )
    return bool(
        cases_re.search(raw)
        or mkt_re.search(raw)
        or seo_re.search(raw)
        or shop_re.search(raw)
        or recent_re.search(raw)
        or ops_re.search(raw)
        or cap_re.search(raw)
        or re.match(
            r"^\s*(?:visa|lista|kolla|h[äa]mta|vad\s+[äa]r|hur\s+m[åa]nga|hur\s+g[åa]r|granska)\b",
            raw,
            re.I,
        )
    )


def _normalize_inbound_image_paths(
    paths: Iterable[Any] | None,
    *,
    limit: int = _MAX_TURN_IMAGES,
) -> list[str]:
    """Keep unique, existing, non-symlink PNG/JPEG/WEBP files inside AZOM_DATA_DIR."""
    allowed_fn = _resolve_handler_attr(
        "_is_allowed_chat_image_path",
        _is_allowed_chat_image_path,
        _ORIG_IS_ALLOWED_CHAT_IMAGE_PATH,
    )
    out: list[str] = []
    seen: set[str] = set()
    for item in paths or ():
        resolved = allowed_fn(item)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    if len(out) > limit:
        out = out[-limit:]
    return out


def _append_clarify_note(
    picks: list[dict[str, Any]], note: str
) -> list[dict[str, Any]]:
    cleaned = " ".join(str(note or "").split())[:240]
    if not cleaned:
        return list(picks)
    return [
        *picks,
        {"id": "note", "label": "Eget tillägg", "summary": cleaned},
    ]


def _format_clarify_history_tag(
    *,
    extra_note: str = "",
    pick_labels: Iterable[str] = (),
    confirmed: bool = False,
) -> str:
    if extra_note.strip():
        clean = " ".join(extra_note.split())
        snippet = f"{clean[:95].rstrip()}…" if len(clean) > 96 else clean
        return f"[Förtydligande: {snippet}]"
    labels = list(pick_labels)
    if labels:
        clean_picks = " / ".join(labels[-2:])
        snippet = f"{clean_picks[:99].rstrip()}…" if len(clean_picks) > 100 else clean_picks
        return f"[Valt förtydligande: {snippet}]"
    if confirmed:
        return "[Bekräftat förtydligande]"
    return ""


_ORIG_IS_UNRELATED_LOOKUP = _is_unrelated_lookup
_ORIG_NORMALIZE_INBOUND_IMAGE_PATHS = _normalize_inbound_image_paths
_ORIG_APPEND_CLARIFY_NOTE = _append_clarify_note
_ORIG_FORMAT_CLARIFY_HISTORY_TAG = _format_clarify_history_tag


class ClarifyMediaMixin:
    """Clarification dialog rounds (`<clarify>`) and inbound image/media intake."""

    def _stage_pending_inbound_images(
        self, chat_id: str | int, incoming_images: list[str]
    ) -> BotReply:
        norm_fn = _resolve_handler_attr(
            "_normalize_inbound_image_paths",
            _normalize_inbound_image_paths,
            _ORIG_NORMALIZE_INBOUND_IMAGE_PATHS,
        )
        wait_reply = _resolve_handler_attr(
            "_PHOTO_WAIT_REPLY", _PHOTO_WAIT_REPLY, _ORIG_PHOTO_WAIT_REPLY
        )
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        prev = self.store.get(chat_id) or {}
        prev_session = dict(prev.get("session") or {})
        existing_pending = norm_fn(prev_session.get("pending_image_paths"))
        combined = norm_fn([*existing_pending, *incoming_images])
        self._update_session_atomic(
            chat_id,
            session_updates={"pending_image_paths": combined},
        )
        return reply_cls(text=wait_reply)

    def _resolve_turn_images(
        self, session_dict: dict[str, Any], incoming_images: list[str]
    ) -> list[str]:
        norm_fn = _resolve_handler_attr(
            "_normalize_inbound_image_paths",
            _normalize_inbound_image_paths,
            _ORIG_NORMALIZE_INBOUND_IMAGE_PATHS,
        )
        pending_images = norm_fn(session_dict.get("pending_image_paths"))
        return norm_fn([*pending_images, *incoming_images])

    def _handle_clarify_callback(
        self,
        chat_id: str | int,
        raw: str,
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
    ) -> BotReply | None:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        prop_cls = _resolve_handler_attr(
            "ClarificationProposal",
            ClarificationProposal,
            _ORIG_CLARIFICATION_PROPOSAL,
        )
        norm_fn = _resolve_handler_attr(
            "_normalize_inbound_image_paths",
            _normalize_inbound_image_paths,
            _ORIG_NORMALIZE_INBOUND_IMAGE_PATHS,
        )
        max_rounds = _resolve_handler_attr(
            "MAX_CLARIFY_ROUNDS", MAX_CLARIFY_ROUNDS, _ORIG_MAX_CLARIFY_ROUNDS
        )
        is_res_cat = _resolve_handler_attr(
            "is_research_clarify_category",
            is_research_clarify_category,
            _ORIG_IS_RESEARCH_CLARIFY_CATEGORY,
        )
        pick_re = _resolve_handler_attr(
            "_CLARIFY_PICK_RE", _CLARIFY_PICK_RE, _ORIG_CLARIFY_PICK_RE
        )
        go_re = _resolve_handler_attr(
            "_CLARIFY_GO_RE", _CLARIFY_GO_RE, _ORIG_CLARIFY_GO_RE
        )
        other_re = _resolve_handler_attr(
            "_CLARIFY_OTHER_RE", _CLARIFY_OTHER_RE, _ORIG_CLARIFY_OTHER_RE
        )
        cancel_re = _resolve_handler_attr(
            "_CLARIFY_CANCEL_RE", _CLARIFY_CANCEL_RE, _ORIG_CLARIFY_CANCEL_RE
        )

        clarify_pick = pick_re.fullmatch(raw)
        if clarify_pick:
            cid = clarify_pick.group(1).lower()
            opt_id = clarify_pick.group(2).lower()
            prop = self._consume_clarification(chat_id, cid)
            if prop is None:
                return reply_cls(
                    text="Förtydligandet är redan hanterat eller utgånget. Skriv din fråga igen om du vill börja om."
                )
            payload = dict(prop.get("payload") or {})
            proposal = prop_cls.from_dict(payload.get("proposal"))
            opt = (
                next((o for o in proposal.options if o.id == opt_id), None)
                if proposal is not None
                else None
            )
            self._clear_clarify_flow(chat_id, clarify_id=cid)
            if proposal is None or opt is None:
                return reply_cls(
                    text="Alternativet är inte längre giltigt. Skriv din fråga igen om du vill börja om."
                )
            prior_picks = list(payload.get("picks") or [])
            picks = [*prior_picks, opt.to_dict()]
            stored_images = norm_fn(payload.get("image_paths"))
            original_request = str(
                payload.get("original_request") or proposal.original_request or ""
            )
            round_num = int(payload.get("round") or proposal.round_num or 1)
            next_round = round_num + 1
            confirmed = next_round > max_rounds
            return self._execute_clarified_step(
                chat_id,
                message=original_request or opt.label,
                original_request=original_request,
                picks=picks,
                round_num=next_round,
                confirmed=confirmed,
                picked_option_id=opt.id,
                proposal=proposal,
                image_paths=stored_images or None,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
            )

        clarify_go = go_re.fullmatch(raw)
        if clarify_go:
            cid = clarify_go.group(1).lower()
            prop = self._consume_clarification(chat_id, cid)
            if prop is None:
                return reply_cls(
                    text="Förtydligandet är redan hanterat eller utgånget. Skriv din fråga igen om du vill börja om."
                )
            payload = dict(prop.get("payload") or {})
            proposal = prop_cls.from_dict(payload.get("proposal"))
            picks = list(payload.get("picks") or [])
            stored_images = norm_fn(payload.get("image_paths"))
            original_request = str(
                payload.get("original_request")
                or (proposal.original_request if proposal else "")
                or ""
            )
            round_num = int(
                payload.get("round") or (proposal.round_num if proposal else 1) or 1
            )
            self._clear_clarify_flow(chat_id, clarify_id=cid)
            msg = original_request or (
                proposal.understanding if proposal else "Fortsätt enligt bekräftad plan"
            )
            return self._execute_clarified_step(
                chat_id,
                message=msg,
                original_request=original_request,
                picks=picks,
                round_num=round_num + 1,
                confirmed=True,
                proposal=proposal,
                image_paths=stored_images or None,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
            )

        clarify_other = other_re.fullmatch(raw)
        if clarify_other:
            cid = clarify_other.group(1).lower()
            prop = self._consume_clarification(chat_id, cid)
            if prop is None:
                return reply_cls(
                    text="Förtydligandet är redan hanterat eller utgånget. Skriv din fråga igen om du vill börja om."
                )
            payload = dict(prop.get("payload") or {})
            proposal_dict = dict(payload.get("proposal") or {})
            original_request = str(
                payload.get("original_request")
                or proposal_dict.get("original_request")
                or ""
            )
            picks = list(payload.get("picks") or [])
            stored_images = norm_fn(payload.get("image_paths"))
            round_num = int(
                payload.get("round") or proposal_dict.get("round_num") or 1
            )
            other_slots: dict[str, Any] = {
                "clarify_id": cid,
                "proposal": proposal_dict,
                "original_request": original_request,
                "picks": picks,
                "round": round_num,
            }
            if stored_images:
                other_slots["image_paths"] = stored_images
            self._set_clarify_flow(
                chat_id,
                flow="change_clarify",
                step="await_other_text",
                slots=other_slots,
            )
            prop_kind = str(proposal_dict.get("dialog_kind") or "").strip().lower()
            prop_cat = str(proposal_dict.get("category") or "").strip().lower()
            if prop_kind == "research" or is_res_cat(prop_cat):
                return reply_cls(
                    text=(
                        "Beskriv kort vad du vill ändra eller lägga till i researchen "
                        "(t.ex. djup, marknad SE/NO/DK eller fokusområde), "
                        "så anpassar jag uppdraget. Skriv /stop eller avbryt för att avbryta."
                    )
                )
            return reply_cls(
                text=(
                    "Beskriv kort med egna ord vad du vill ändra "
                    "(t.ex. vilken sida/del, vad som ska ändras och till vad), "
                    "så anpassar jag förslaget. Skriv /stop eller avbryt för att avbryta."
                )
            )

        clarify_cancel = cancel_re.fullmatch(raw)
        if clarify_cancel:
            cid = clarify_cancel.group(1).lower()
            is_research = self._is_research_clarify_id(chat_id, cid)
            cancelled = self._cancel_clarification(chat_id, cid)
            if not cancelled:
                return reply_cls(
                    text=(
                        "Förtydligandet är redan hanterat eller utgånget. Ingen research startad."
                        if is_research
                        else "Förtydligandet är redan hanterat eller utgånget. Ingen ändring utförd."
                    )
                )
            return reply_cls(
                text=(
                    "Avbrutet — ingen research startad."
                    if is_research
                    else "Avbrutet — ingen ändring påbörjad."
                )
            )

        return None

    def _continue_clarify_flow(
        self,
        chat_id: str | int,
        text: str,
        step: str | None,
        slots: dict[str, Any],
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
        image_paths: list[str] | tuple[str, ...] | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        make_reply = _resolve_handler_attr("bot_reply", bot_reply, _ORIG_BOT_REPLY)
        clarify_actions_fn = _resolve_handler_attr(
            "clarification_actions",
            clarification_actions,
            _ORIG_CLARIFICATION_ACTIONS,
        )
        prop_cls = _resolve_handler_attr(
            "ClarificationProposal",
            ClarificationProposal,
            _ORIG_CLARIFICATION_PROPOSAL,
        )
        norm_fn = _resolve_handler_attr(
            "_normalize_inbound_image_paths",
            _normalize_inbound_image_paths,
            _ORIG_NORMALIZE_INBOUND_IMAGE_PATHS,
        )
        unrelated_fn = _resolve_handler_attr(
            "_is_unrelated_lookup", _is_unrelated_lookup, _ORIG_IS_UNRELATED_LOOKUP
        )
        append_note_fn = _resolve_handler_attr(
            "_append_clarify_note", _append_clarify_note, _ORIG_APPEND_CLARIFY_NOTE
        )
        is_res_cat = _resolve_handler_attr(
            "is_research_clarify_category",
            is_research_clarify_category,
            _ORIG_IS_RESEARCH_CLARIFY_CATEGORY,
        )
        max_rounds = _resolve_handler_attr(
            "MAX_CLARIFY_ROUNDS", MAX_CLARIFY_ROUNDS, _ORIG_MAX_CLARIFY_ROUNDS
        )
        clarify_id_re = _resolve_handler_attr(
            "_CLARIFY_ID_RE", _CLARIFY_ID_RE, _ORIG_CLARIFY_ID_RE
        )
        cancel_words = _resolve_handler_attr(
            "_CLARIFY_CANCEL_WORDS", _CLARIFY_CANCEL_WORDS, _ORIG_CLARIFY_CANCEL_WORDS
        )
        confirm_words = _resolve_handler_attr(
            "_CLARIFY_CONFIRM_WORDS", _CLARIFY_CONFIRM_WORDS, _ORIG_CLARIFY_CONFIRM_WORDS
        )

        clarify_id = str(slots.get("clarify_id") or "").strip().lower()
        proposal = prop_cls.from_dict(slots.get("proposal"))
        active_dialog_kind = (
            "research"
            if (
                (proposal is not None and proposal.dialog_kind == "research")
                or str((slots.get("proposal") or {}).get("dialog_kind") or "").strip().lower()
                == "research"
                or is_res_cat(
                    proposal.category if proposal is not None else (slots.get("proposal") or {}).get("category")
                )
            )
            else "change"
        )
        original_request = str(
            slots.get("original_request")
            or (proposal.original_request if proposal else "")
            or ""
        )
        prior_picks = list(slots.get("picks") or [])
        stored_images = norm_fn(
            [*(slots.get("image_paths") or ()), *(image_paths or ())]
        )
        try:
            round_num = max(
                1,
                int(slots.get("round") or (proposal.round_num if proposal else 1) or 1),
            )
        except (TypeError, ValueError):
            round_num = 1
        answer = text.strip().lower()

        if answer in cancel_words:
            if clarify_id:
                self._cancel_clarification(chat_id, clarify_id)
            self._clear_clarify_flow(chat_id)
            return reply_cls(
                text=(
                    "Avbrutet — ingen research startad."
                    if active_dialog_kind == "research"
                    else "Avbrutet — ingen ändring påbörjad."
                )
            )

        if step == "await_choice":
            if re.fullmatch(r"[1-4]", answer):
                idx = int(answer)
                if proposal is not None and 1 <= idx <= len(proposal.options):
                    opt = proposal.options[idx - 1]
                    if clarify_id:
                        self._consume_clarification(chat_id, clarify_id)
                    self._clear_clarify_flow(chat_id)
                    picks = [*prior_picks, opt.to_dict()]
                    next_round = round_num + 1
                    return self._execute_clarified_step(
                        chat_id,
                        message=original_request or opt.label,
                        original_request=original_request,
                        picks=picks,
                        round_num=next_round,
                        confirmed=next_round > max_rounds,
                        picked_option_id=opt.id,
                        proposal=proposal,
                        image_paths=stored_images or None,
                        on_progress=on_progress,
                        on_text_delta=on_text_delta,
                        on_text_reset=on_text_reset,
                        on_stream_clear=on_stream_clear,
                        on_phase_change=on_phase_change,
                        on_checkpoint=on_checkpoint,
                        task_id=task_id,
                    )
                if proposal is not None:
                    actions = (
                        clarify_actions_fn(clarify_id, proposal)
                        if clarify_id_re.fullmatch(clarify_id)
                        else None
                    )
                    return make_reply(
                        f"Välj 1–{len(proposal.options)}, skriv med egna ord eller avbryt.",
                        actions=actions,
                    )
            if unrelated_fn(
                text, dialog_kind=active_dialog_kind, has_images=bool(image_paths)
            ):
                return self._clarify_lookup_breakout(
                    chat_id,
                    text,
                    clarify_id=clarify_id,
                    image_paths=image_paths,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                )
            if answer in confirm_words and len(answer) <= 8:
                actions = (
                    clarify_actions_fn(clarify_id, proposal)
                    if (proposal is not None and clarify_id_re.fullmatch(clarify_id))
                    else None
                )
                return make_reply(
                    "Välj ett av alternativen ovan (1–4 eller knapp), eller skriv med egna ord vad du vill ändra.",
                    actions=actions,
                )
            if clarify_id:
                self._consume_clarification(chat_id, clarify_id)
            self._clear_clarify_flow(chat_id)
            auto_confirmed = (
                round_num >= max_rounds
                or (
                    active_dialog_kind != "research"
                    and (
                        (round_num >= 1 and has_explicit_clarify_target(text))
                        or (round_num >= 2 and len((text or "").strip()) >= 12)
                    )
                )
            )
            return self._execute_clarified_step(
                chat_id,
                message=text,
                original_request=original_request,
                picks=append_note_fn(prior_picks, text),
                round_num=round_num + 1,
                confirmed=auto_confirmed,
                extra_note=text,
                proposal=proposal,
                image_paths=stored_images or None,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
            )

        if step == "await_confirm":
            if answer in confirm_words:
                if clarify_id:
                    self._consume_clarification(chat_id, clarify_id)
                self._clear_clarify_flow(chat_id)
                msg = original_request or (
                    proposal.understanding
                    if proposal
                    else "Fortsätt enligt bekräftad plan"
                )
                return self._execute_clarified_step(
                    chat_id,
                    message=msg,
                    original_request=original_request,
                    picks=prior_picks,
                    round_num=round_num + 1,
                    confirmed=True,
                    proposal=proposal,
                    image_paths=stored_images or None,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                )
            if unrelated_fn(
                text, dialog_kind=active_dialog_kind, has_images=bool(image_paths)
            ):
                return self._clarify_lookup_breakout(
                    chat_id,
                    text,
                    clarify_id=clarify_id,
                    image_paths=image_paths,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                )
            if clarify_id:
                self._consume_clarification(chat_id, clarify_id)
            self._clear_clarify_flow(chat_id)
            auto_confirmed = (
                round_num >= max_rounds
                or (
                    active_dialog_kind != "research"
                    and (
                        (round_num >= 1 and has_explicit_clarify_target(text))
                        or (round_num >= 2 and len((text or "").strip()) >= 12)
                    )
                )
            )
            return self._execute_clarified_step(
                chat_id,
                message=text,
                original_request=original_request,
                picks=append_note_fn(prior_picks, text),
                round_num=round_num + 1,
                confirmed=auto_confirmed,
                extra_note=text,
                proposal=proposal,
                image_paths=stored_images or None,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
            )

        if step == "await_other_text":
            if unrelated_fn(
                text, dialog_kind=active_dialog_kind, has_images=bool(image_paths)
            ):
                return self._clarify_lookup_breakout(
                    chat_id,
                    text,
                    clarify_id=clarify_id,
                    image_paths=image_paths,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                )
            self._clear_clarify_flow(chat_id)
            auto_confirmed = (
                round_num >= max_rounds
                or (
                    active_dialog_kind != "research"
                    and (
                        (round_num >= 1 and has_explicit_clarify_target(text))
                        or (round_num >= 2 and len((text or "").strip()) >= 12)
                    )
                )
            )
            return self._execute_clarified_step(
                chat_id,
                message=text,
                original_request=original_request,
                picks=append_note_fn(prior_picks, text),
                round_num=round_num + 1,
                confirmed=auto_confirmed,
                extra_note=text,
                proposal=proposal,
                image_paths=stored_images or None,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
            )

        self._clear_clarify_flow(chat_id)
        return self._run_llm_chat(
            chat_id,
            text,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
            image_paths=image_paths,
        )

    def _clarify_lookup_breakout(
        self,
        chat_id: str | int,
        text: str,
        *,
        clarify_id: str,
        image_paths: list[str] | tuple[str, ...] | None = None,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        order_re = _resolve_handler_attr("ORDER_FAST_RE", ORDER_FAST_RE, _ORIG_ORDER_FAST_RE)
        if clarify_id:
            self._cancel_clarification(chat_id, clarify_id)
        self._clear_clarify_flow(chat_id)
        fast = order_re.match(text)
        if fast:
            oid = fast.group(1)
            self._touch_session_order(chat_id, oid)
            return reply_cls(
                text=self._lookup_order_with_progress(
                    chat_id, oid, on_progress=on_progress
                )
            )
        return self._run_llm_chat(
            chat_id,
            text,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
            image_paths=image_paths,
        )

    def _set_clarify_flow(
        self,
        chat_id: str | int,
        *,
        flow: str | None,
        step: str | None,
        slots: dict[str, Any],
    ) -> None:
        if hasattr(self.store, "append_turn_atomic"):
            self.store.append_turn_atomic(
                chat_id,
                flow_updates={"flow": flow, "step": step, "slots": slots},
            )
            return
        prev = self.store.get(chat_id) or {}
        self._merge_state(
            chat_id,
            flow=flow,
            step=step,
            slots=slots,
            session=dict(prev.get("session") or {}),
            messages=prev.get("messages"),
            tool_digest=prev.get("tool_digest"),
        )

    def _clear_clarify_flow(
        self, chat_id: str | int, *, clarify_id: str | None = None
    ) -> None:
        prev = self.store.get(chat_id) or {}
        if prev.get("flow") != "change_clarify":
            return
        if clarify_id is not None:
            stored_cid = str((prev.get("slots") or {}).get("clarify_id") or "").strip().lower()
            if stored_cid and stored_cid != clarify_id.strip().lower():
                return
        self._set_clarify_flow(chat_id, flow=None, step=None, slots={})

    def _store_session_clarification(
        self,
        chat_id: str | int,
        clarify_id: str,
        payload: dict[str, Any],
        domain: str | None,
        site_id: str | None,
    ) -> None:
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        max_cache = _resolve_handler_attr(
            "_MAX_CLARIFY_SESSION_CACHE",
            _MAX_CLARIFY_SESSION_CACHE,
            _ORIG_MAX_CLARIFY_SESSION_CACHE,
        )
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        cache = dict(session.get("clarify_proposals") or {})
        cache.pop(clarify_id, None)
        cache[clarify_id] = {
            "kind": "change_clarify",
            "state": "open",
            "created_at": time_mod.time(),
            "payload": payload,
            "domain": domain,
            "site_id": site_id,
        }
        while len(cache) > max_cache:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
        self._update_session_atomic(chat_id, session_updates={"clarify_proposals": cache})

    def _consume_clarification(
        self, chat_id: str | int, clarify_id: str
    ) -> dict[str, Any] | None:
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        ttl_secs = _resolve_handler_attr(
            "CLARIFY_TTL_SECONDS", CLARIFY_TTL_SECONDS, _ORIG_CLARIFY_TTL_SECONDS
        )
        cid = clarify_id.strip().lower()
        if self.proposal_store is not None:
            prop = self.proposal_store.consume_proposal(cid, chat_id=chat_id)
            if prop is None or str(prop.get("kind") or "") != "change_clarify":
                return None
            return prop
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        cache = dict(session.get("clarify_proposals") or {})
        entry = cache.get(cid)
        if isinstance(entry, dict):
            if entry.get("state") != "open":
                return None
            created_at = float(entry.get("created_at") or 0)
            if created_at and (time_mod.time() - created_at) > ttl_secs:
                cache[cid] = {**entry, "state": "expired"}
                self._update_session_atomic(
                    chat_id, session_updates={"clarify_proposals": cache}
                )
                return None
            cache[cid] = {**entry, "state": "consumed"}
            self._update_session_atomic(
                chat_id, session_updates={"clarify_proposals": cache}
            )
            return dict(entry)
        slots = dict(prev.get("slots") or {})
        if (
            prev.get("flow") == "change_clarify"
            and str(slots.get("clarify_id") or "").strip().lower() == cid
        ):
            return {
                "kind": "change_clarify",
                "payload": {
                    "proposal": slots.get("proposal"),
                    "original_request": slots.get("original_request") or "",
                    "picks": list(slots.get("picks") or []),
                    "round": slots.get("round") or 1,
                },
            }
        return None

    def _is_research_clarify_id(self, chat_id: str | int, clarify_id: str) -> bool:
        is_res_cat = _resolve_handler_attr(
            "is_research_clarify_category",
            is_research_clarify_category,
            _ORIG_IS_RESEARCH_CLARIFY_CATEGORY,
        )
        cid = clarify_id.strip().lower()
        prev = self.store.get(chat_id) or {}
        slots = dict(prev.get("slots") or {})
        proposal_raw: Any = None
        if str(slots.get("clarify_id") or "").strip().lower() == cid:
            proposal_raw = slots.get("proposal")
        if not isinstance(proposal_raw, dict):
            cache = dict((prev.get("session") or {}).get("clarify_proposals") or {})
            entry = cache.get(cid)
            if isinstance(entry, dict):
                proposal_raw = (entry.get("payload") or {}).get("proposal")
        if not isinstance(proposal_raw, dict) and self.proposal_store is not None:
            try:
                prop = self.proposal_store.get_proposal(cid, chat_id=chat_id)
                if isinstance(prop, dict):
                    proposal_raw = (prop.get("payload") or {}).get("proposal")
            except Exception:
                proposal_raw = None
        if not isinstance(proposal_raw, dict):
            return False
        prop_kind = str(proposal_raw.get("dialog_kind") or "").strip().lower()
        prop_cat = str(proposal_raw.get("category") or "").strip().lower()
        return prop_kind == "research" or is_res_cat(prop_cat)

    def _cancel_clarification(self, chat_id: str | int, clarify_id: str) -> bool:
        cid = clarify_id.strip().lower()
        cancelled = False
        if self.proposal_store is not None:
            cancelled = bool(self.proposal_store.cancel_proposal(cid, chat_id=chat_id))
        else:
            prev = self.store.get(chat_id) or {}
            cache = dict((prev.get("session") or {}).get("clarify_proposals") or {})
            entry = cache.get(cid)
            if isinstance(entry, dict) and entry.get("state") == "open":
                cache[cid] = {**entry, "state": "cancelled"}
                self._update_session_atomic(
                    chat_id, session_updates={"clarify_proposals": cache}
                )
                cancelled = True
            else:
                slots = dict(prev.get("slots") or {})
                if (
                    prev.get("flow") == "change_clarify"
                    and str(slots.get("clarify_id") or "").strip().lower() == cid
                ):
                    cancelled = True
        self._clear_clarify_flow(chat_id, clarify_id=cid)
        return cancelled

    def _start_clarification(
        self,
        chat_id: str | int,
        proposal: ClarificationProposal,
        text: str,
        *,
        original_request: str = "",
        picks: list[dict[str, Any]] | None = None,
        round_num: int = 1,
        task_id: str | None = None,
        attachments: tuple[str, ...] = (),
        image_paths: list[str] | tuple[str, ...] | None = None,
    ) -> BotReply:
        norm_fn = _resolve_handler_attr(
            "_normalize_inbound_image_paths",
            _normalize_inbound_image_paths,
            _ORIG_NORMALIZE_INBOUND_IMAGE_PATHS,
        )
        accepts_fn = _resolve_handler_attr(
            "_accepts_kwarg", _accepts_kwarg, _ORIG_ACCEPTS_KWARG
        )
        uuid_mod = _resolve_handler_attr("uuid", uuid, _ORIG_UUID)
        clarify_id_re = _resolve_handler_attr(
            "_CLARIFY_ID_RE", _CLARIFY_ID_RE, _ORIG_CLARIFY_ID_RE
        )
        make_reply = _resolve_handler_attr("bot_reply", bot_reply, _ORIG_BOT_REPLY)
        clarify_actions_fn = _resolve_handler_attr(
            "clarification_actions",
            clarification_actions,
            _ORIG_CLARIFICATION_ACTIONS,
        )
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        orig = (original_request or proposal.original_request or "").strip()
        prior_picks = list(picks or [])
        clean_images = norm_fn(image_paths)
        try:
            rnum = max(1, int(round_num or proposal.round_num or 1))
        except (TypeError, ValueError):
            rnum = 1
        proposal.original_request = orig
        proposal.round_num = rnum
        payload_data: dict[str, Any] = {
            "proposal": proposal.to_dict(),
            "original_request": orig,
            "picks": prior_picks,
            "round": rnum,
        }
        if clean_images:
            payload_data["image_paths"] = clean_images
        domain = self._session_market(chat_id)
        wp_ctx = session.get("wp_ops_context")
        site_id = (
            str(wp_ctx.get("site_id")).strip()
            if isinstance(wp_ctx, dict) and wp_ctx.get("site_id")
            else None
        )
        cid = ""
        if self.proposal_store is not None:
            create_kwargs: dict[str, Any] = {
                "kind": "change_clarify",
                "payload": payload_data,
                "task_id": task_id,
                "domain": domain,
                "site_id": site_id,
            }
            if accepts_fn(self.proposal_store.create_proposal, "id_prefix"):
                create_kwargs["id_prefix"] = "cl"
            prop = self.proposal_store.create_proposal(chat_id, **create_kwargs)
            cid = str(prop.get("proposal_id") or "").strip().lower()
        if not clarify_id_re.fullmatch(cid):
            cid = f"cl-{uuid_mod.uuid4().hex[:12]}"
            self._store_session_clarification(chat_id, cid, payload_data, domain, site_id)
        elif self.proposal_store is None:
            self._store_session_clarification(chat_id, cid, payload_data, domain, site_id)

        step = (
            "await_confirm"
            if (proposal.mode == "confirm" or not proposal.options)
            else "await_choice"
        )
        slots: dict[str, Any] = {
            "clarify_id": cid,
            "proposal": proposal.to_dict(),
            "original_request": orig,
            "picks": prior_picks,
            "round": rnum,
        }
        if clean_images:
            slots["image_paths"] = clean_images
        self._set_clarify_flow(
            chat_id,
            flow="change_clarify",
            step=step,
            slots=slots,
        )
        attachment_kwargs = {"attachments": attachments} if attachments else {}
        return make_reply(
            text,
            actions=clarify_actions_fn(cid, proposal),
            needs_typing=True,
            **attachment_kwargs,
        )

    def _execute_clarified_step(
        self,
        chat_id: str | int,
        *,
        message: str,
        original_request: str,
        picks: list[dict[str, Any]],
        round_num: int,
        confirmed: bool,
        extra_note: str = "",
        picked_option_id: str = "",
        proposal: ClarificationProposal | None = None,
        image_paths: list[str] | tuple[str, ...] | None = None,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        is_res_cat = _resolve_handler_attr(
            "is_research_clarify_category",
            is_research_clarify_category,
            _ORIG_IS_RESEARCH_CLARIFY_CATEGORY,
        )
        build_msg_fn = _resolve_handler_attr(
            "build_clarified_request_message",
            build_clarified_request_message,
            _ORIG_BUILD_CLARIFIED_REQUEST_MESSAGE,
        )
        fmt_tag_fn = _resolve_handler_attr(
            "_format_clarify_history_tag",
            _format_clarify_history_tag,
            _ORIG_FORMAT_CLARIFY_HISTORY_TAG,
        )
        render_fn = _resolve_handler_attr(
            "render_clarification_message",
            render_clarification_message,
            _ORIG_RENDER_CLARIFICATION_MESSAGE,
        )
        prop_cls = _resolve_handler_attr(
            "ClarificationProposal",
            ClarificationProposal,
            _ORIG_CLARIFICATION_PROPOSAL,
        )
        max_rounds = _resolve_handler_attr(
            "MAX_CLARIFY_ROUNDS", MAX_CLARIFY_ROUNDS, _ORIG_MAX_CLARIFY_ROUNDS
        )
        fb_no_key = _resolve_handler_attr(
            "FALLBACK_NO_KEY", FALLBACK_NO_KEY, _ORIG_FALLBACK_NO_KEY
        )
        fb_budget = _resolve_handler_attr(
            "FALLBACK_BUDGET", FALLBACK_BUDGET, _ORIG_FALLBACK_BUDGET
        )
        fb_error = _resolve_handler_attr(
            "FALLBACK_ERROR", FALLBACK_ERROR, _ORIG_FALLBACK_ERROR
        )
        offline_prompts = _resolve_handler_attr(
            "_OFFLINE_READ_OPTION_PROMPTS",
            _OFFLINE_READ_OPTION_PROMPTS,
            _ORIG_OFFLINE_READ_OPTION_PROMPTS,
        )

        is_research = bool(
            proposal is not None
            and (
                proposal.dialog_kind == "research"
                or is_res_cat(proposal.category)
            )
        )
        if is_research and proposal is not None:
            return self._execute_research_clarified_step(
                chat_id,
                proposal=proposal,
                original_request=original_request,
                picks=picks,
                round_num=round_num,
                confirmed=confirmed,
                extra_note=extra_note,
                task_id=task_id,
            )

        clarify_ctx = build_msg_fn(
            original_request,
            picks,
            extra_note=extra_note,
            confirmed=confirmed,
            dialog_kind="research" if is_research else "change",
        )
        # Persist the user's clarification choice in session (15-min TTL) so that if this
        # turn pauses/fails before opening a workspace and the user re-submits or clicks
        # "Fortsätt", we NEVER force a redundant second <clarify> round.
        prev_state = self.store.get(chat_id) or {}
        prev_session = dict(prev_state.get("session") or {})
        wp_ctx_prev = prev_session.get("wp_ops_context")
        rec_site_id = (
            str(wp_ctx_prev.get("site_id") or "").strip() or None
            if isinstance(wp_ctx_prev, dict)
            else None
        )
        if not rec_site_id and proposal is not None:
            raw_target = str(getattr(proposal, "target_summary", "") or "")
            m_site = re.search(r"\b(?:site_id=|sajt:\s*)([a-z0-9][a-z0-9-]{1,31})\b", raw_target, re.I)
            if m_site:
                rec_site_id = m_site.group(1).lower()
        recent_rec = build_recent_clarification_record(
            original_request=original_request or message,
            site_id=rec_site_id,
            picks=picks,
            context=clarify_ctx,
            confirmed=True,
        )
        if recent_rec is not None:
            self._update_session_atomic(
                chat_id,
                session_updates={"recent_clarification": recent_rec},
            )
        pick_labels = [
            str(p.get("label") or p.get("id") or "").strip()
            for p in picks
            if isinstance(p, dict) and str(p.get("label") or p.get("id") or "").strip()
        ]
        history_label = fmt_tag_fn(
            extra_note=extra_note,
            pick_labels=pick_labels,
            confirmed=confirmed,
        )
        reply = self._run_llm_chat(
            chat_id,
            message,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
            clarification_confirmed=confirmed,
            clarification_round=round_num,
            clarification_context=clarify_ctx,
            clarification_history_label=history_label,
            original_request=original_request,
            prior_picks=picks,
            image_paths=image_paths,
        )
        if reply.actions is None and reply.text in {fb_no_key, fb_budget, fb_error}:
            read_prompt = offline_prompts.get(picked_option_id)
            if read_prompt:
                return self._run_llm_chat(
                    chat_id,
                    read_prompt,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                    clarification_confirmed=True,
                    clarification_round=round_num,
                    clarification_context=clarify_ctx,
                    original_request=original_request,
                    prior_picks=picks,
                    image_paths=image_paths,
                )
            if not confirmed and round_num <= max_rounds and picks:
                picked = picks[-1]
                label = str(picked.get("label") or picked.get("id") or "Valt spår")
                summary = str(picked.get("summary") or "").strip()
                understanding = (
                    f"Valt spår: {label}" + (f" — {summary}" if summary and summary != label else "")
                )
                confirm_prop = prop_cls(
                    understanding=understanding,
                    question="Ska jag gå vidare med detta spår eller vill du lägga till exakta värden/ID?",
                    options=(),
                    mode="confirm",
                    original_request=original_request,
                    round_num=round_num,
                    source="fallback",
                )
                return self._start_clarification(
                    chat_id,
                    confirm_prop,
                    render_fn(confirm_prop),
                    original_request=original_request,
                    picks=picks,
                    round_num=round_num,
                    task_id=task_id,
                    image_paths=image_paths,
                )
            return reply_cls(
                text=(
                    "Ingen LLM-route är konfigurerad just nu, men din inriktning är registrerad.\n"
                    "Skriv en exakt ändring (t.ex. «sätt order 1001 till completed», "
                    "«ändra produkt 501 pris till 999» eller «ändra sidan 2 titel till Ny rubrik») "
                    "så skapar jag ett bekräftelseförslag."
                )
            )
        return reply

    def _start_research_clarify_dialog(
        self,
        chat_id: str | int,
        *,
        actor_obj: Actor,
        topic: str,
        task_id: str | None = None,
    ) -> BotReply:
        build_fb_fn = _resolve_handler_attr(
            "build_fallback_clarification",
            build_fallback_clarification,
            _ORIG_BUILD_FALLBACK_CLARIFICATION,
        )
        assess_cls = _resolve_handler_attr(
            "ChangeAssessment", ChangeAssessment, _ORIG_CHANGE_ASSESSMENT
        )
        render_fn = _resolve_handler_attr(
            "render_clarification_message",
            render_clarification_message,
            _ORIG_RENDER_CLARIFICATION_MESSAGE,
        )
        clean_topic = " ".join((topic or "").split())
        cat = self._infer_research_category(clean_topic)
        site_id, _plan_id = self._research_wp_context_for_actor(chat_id, actor_obj)
        proposal = build_fb_fn(
            clean_topic or "Allmän research",
            assess_cls(
                is_change_request=True,
                is_ambiguous=True,
                category=cat,
                reasons=("Brett research-ämne som behöver avgränsas",),
                mentions_screenshot_or_annotation=False,
            ),
            site_id=site_id,
        )
        if clean_topic:
            proposal.target_summary = clean_topic[:120]
            proposal.spec = {"topic": clean_topic[:240], "category": cat}
        else:
            proposal.understanding = "Du vill starta djupare webbresearch, men ämne och omfattning behöver anges."
            proposal.question = "Vilket spår gäller det? Välj ett spår eller beskriv ämnet med egna ord."
            proposal.spec = {"category": cat}
        return self._start_clarification(
            chat_id,
            proposal,
            render_fn(proposal),
            original_request=clean_topic,
            round_num=1,
            task_id=task_id,
        )

    def _execute_research_clarified_step(
        self,
        chat_id: str | int,
        *,
        proposal: ClarificationProposal,
        original_request: str,
        picks: list[dict[str, Any]],
        round_num: int,
        confirmed: bool,
        extra_note: str = "",
        task_id: str | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        req_perm = _resolve_handler_attr(
            "require_permission", require_permission, _ORIG_REQUIRE_PERMISSION
        )
        build_spec_fn = _resolve_handler_attr(
            "build_research_spec", build_research_spec, _ORIG_BUILD_RESEARCH_SPEC
        )
        prop_cls = _resolve_handler_attr(
            "ClarificationProposal",
            ClarificationProposal,
            _ORIG_CLARIFICATION_PROPOSAL,
        )
        render_fn = _resolve_handler_attr(
            "render_clarification_message",
            render_clarification_message,
            _ORIG_RENDER_CLARIFICATION_MESSAGE,
        )
        max_rounds = _resolve_handler_attr(
            "MAX_CLARIFY_ROUNDS", MAX_CLARIFY_ROUNDS, _ORIG_MAX_CLARIFY_ROUNDS
        )
        try:
            actor_obj = self._actor_obj(chat_id)
            req_perm(actor_obj, Permission.RESEARCH_RUN)
        except (TelegramActorDenied, ChannelActorDenied):
            return self._deny_actor()
        except AccessDenied:
            return reply_cls(text="Åtkomst nekad: kräver RESEARCH_RUN.")

        site_id, active_plan_id = self._research_wp_context_for_actor(chat_id, actor_obj)
        notes = [extra_note] if extra_note.strip() else []
        merged_spec_dict = dict(proposal.spec or {})
        merged_spec_dict.setdefault("category", proposal.category)
        if original_request.strip() and not merged_spec_dict.get("topic"):
            merged_spec_dict["topic"] = original_request.strip()
        spec = build_spec_fn(
            original_request,
            picks,  # type: ignore[arg-type]
            notes,
            spec=merged_spec_dict,
            site_id=site_id,
            active_review_plan_id=active_plan_id,
        )

        if confirmed or round_num > max_rounds:
            return self._enqueue_research_spec(chat_id, actor_obj=actor_obj, spec=spec)

        markets_txt = ",".join(spec.markets) if spec.markets else spec.country
        focus_txt = f" · Fokus: {', '.join(spec.queries_seed[:2])}" if spec.queries_seed else ""
        confirm_prop = prop_cls(
            understanding=(
                f"Ämne: {spec.topic}\n"
                f"Profil: {spec.profile_id} · Marknad: {markets_txt} · Djup: {spec.depth}{focus_txt}"
            ),
            question="Stämmer uppdraget, eller vill du justera något innan jag startar?",
            options=(),
            mode="confirm",
            category=proposal.category,
            original_request=original_request or spec.topic,
            target_summary=spec.topic[:120],
            round_num=round_num,
            source="clarifier",
            dialog_kind="research",
            spec=spec.to_dict(),
        )
        return self._start_clarification(
            chat_id,
            confirm_prop,
            render_fn(confirm_prop),
            original_request=original_request or spec.topic,
            picks=picks,
            round_num=round_num,
            task_id=task_id,
        )
