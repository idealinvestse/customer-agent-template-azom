"""Telegram/Messenger message handlers — OpenClaw-style multi-turn + write rails."""

from __future__ import annotations

import logging
import re
import time  # noqa: F401  # compatibility re-export
import uuid  # noqa: F401  # compatibility re-export
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

from ecom_ops.bot.actors import (
    ChannelActorDenied,
    TelegramActorDenied,
    channel_peer_allowed,
    messenger_mutations_allowed,
    resolve_channel_actor,
)
from ecom_ops.bot.catalog import execute_page_update, execute_product_update  # noqa: F401
from ecom_ops.bot.change_clarifier import (  # noqa: F401
    CLARIFY_TTL_SECONDS,
    MAX_CLARIFY_ROUNDS,
    ChangeAssessment,
    ClarificationProposal,
    build_clarified_request_message,
    build_fallback_clarification,
    detect_change_ambiguity,
    render_clarification_message,
)
from ecom_ops.bot.chat_agent import (  # noqa: F401
    CAPABILITIES_RE,
    CASES_INTENT_RE,
    FALLBACK_BUDGET,
    FALLBACK_ERROR,
    FALLBACK_NO_KEY,
    MARKETING_INTENT_RE,
    OPS_INTENT_RE,
    RECENT_ORDERS_RE,
    SOFT_ESCALATE_NUDGE,
    ChatResult,
    _accepts_kwarg,
    _inspect_tool_outcome,
    _is_allowed_chat_image_path,
    _provenance,
    run_chat,
    tool_lookup_order,
    wants_escalate,
    wants_hard_escalate_confirm,
)
from ecom_ops.bot.dashboard_links import (  # noqa: F401
    _https_dashboard_origin,
    research_brief_url,
    review_plan_url,
)
from ecom_ops.bot.dialog_actions import (  # noqa: F401
    PendingAction,
    execute_case_regenerate,
    execute_order_status,
    execute_product_desc,
)
from ecom_ops.bot.handlers_callbacks import (  # noqa: F401
    _BOUND_LEGACY_CALLBACK_RE,
    _FILE_PLAN_ID,
    _PENDING_PROGRESS_LABELS,
    _PROPOSAL_NO_RE,
    _PROPOSAL_YES_RE,
    _QUICK_REPLY_CB_RE,
    _QUICK_REPLY_ID_RE,
    _REVIEW_PLAN_ID,
    CallbacksMixin,
)
from ecom_ops.bot.handlers_cases_mail import (  # noqa: F401
    _RESEARCH_ID_PREFIX_RE,
    _RESEARCH_TERMINAL_STATUSES,
    ORDER_FAST_RE,
    CasesMailMixin,
    _reply_text,
    _slash_command_meta,
)
from ecom_ops.bot.handlers_clarify_media import (  # noqa: F401
    _CLARIFY_CANCEL_RE,
    _CLARIFY_CANCEL_WORDS,
    _CLARIFY_CONFIRM_WORDS,
    _CLARIFY_GO_RE,
    _CLARIFY_ID_RE,
    _CLARIFY_OTHER_RE,
    _CLARIFY_PICK_RE,
    _MAX_CLARIFY_SESSION_CACHE,
    _MAX_TURN_IMAGES,
    _OFFLINE_READ_OPTION_PROMPTS,
    _PHOTO_WAIT_REPLY,
    ClarifyMediaMixin,
    _append_clarify_note,
    _format_clarify_history_tag,
    _is_unrelated_lookup,
    _normalize_inbound_image_paths,
)
from ecom_ops.bot.mission_handlers import handle_mission_command
from ecom_ops.bot.openclaw_commands import dispatch_openclaw_command  # noqa: F401
from ecom_ops.bot.progress_events import (  # noqa: F401
    ProgressCallback,
    ProgressEvent,
    emit_progress,
)
from ecom_ops.bot.quick_replies import (  # noqa: F401
    QuickReplyOption,
    QuickReplySet,
    build_fallback_quick_replies,
)
from ecom_ops.bot.recovery import (  # noqa: F401
    FOOTER_UNKNOWN_CALLBACK,
    deny_actor_reply,
    deny_allowlist_reply,
    with_recovery,
)
from ecom_ops.bot.reply import (  # noqa: F401
    ActionButton,
    ActionMarkup,
    BotReply,
    approve_case_actions,
    as_reply,
    bot_reply,
    clarification_actions,
    order_status_confirm_actions,
    product_desc_confirm_actions,
    proposal_confirm_actions,
    quick_reply_actions,
    safe_workspace_attachments,
    telegram_markup_to_actions,
    triage_cases_actions,
    wp_direct_deploy_actions,
    wp_staging_blocked_actions,
    yes_no_actions,
)
from ecom_ops.bot.seo_handlers import SEO_INTENT_RE, handle_seo_command  # noqa: F401
from ecom_ops.bot.shop_intel_handlers import (  # noqa: F401
    SHOP_INTEL_INTENT_RE,
    handle_shop_intel_command,
)
from ecom_ops.bot.site_content import (  # noqa: F401
    execute_plugin_status,
    execute_post_update,
    execute_site_update,
)
from ecom_ops.bot.store import ConversationStore, clamp_messages
from ecom_ops.bot.telegram_oauth import (  # noqa: F401
    handle_ephemeral_oauth_callback,
    handle_oauth_callback_query,
    handle_oauth_command,
    is_ephemeral_oauth_message,
    match_natural_oauth_intent,
)
from ecom_ops.bot.wp_handlers import (  # noqa: F401
    bind_staging_callback_proposals,
    handle_wp_context_command,
    handle_wp_plan_command,
    handle_wp_plans_command,
    handle_wp_staging_command,
    handle_wpfile_callback,
    handle_wpreview_callback,
    paired_staging_site_id_for,
    staging_push_blocked_notice,
    staging_push_preflight,
)
from ecom_ops.bot.wp_handlers import (  # noqa: F401
    format_changed_files as _format_changed_files,
)
from ecom_ops.bot.wp_handlers import (  # noqa: F401
    format_check_rows as _format_check_rows,
)
from ecom_ops.bot.wp_handlers import (  # noqa: F401
    review_plan_ready as _review_plan_ready,
)
from ecom_ops.bot.wp_handlers import (
    wpreview_stage_actions as _wpreview_stage_actions,
)
from ecom_ops.bot.wp_session import (  # noqa: F401
    drop_review_hash as _drop_review_hash,
)
from ecom_ops.bot.wp_session import (
    merge_active_wp_review as _merge_active_wp_review,
)
from ecom_ops.bot.wp_session import (
    prune_mismatched_wp_session,
)
from ecom_ops.bot.wp_session import (  # noqa: F401
    prune_review_hashes as _prune_review_hashes,
)
from ecom_ops.bot.wp_session import (
    valid_dialog_mode as _valid_dialog_mode,
)
from ecom_ops.bot.wp_session import (
    valid_task_scratchpad as _valid_task_scratchpad,
)
from ecom_ops.bot.wp_session import (  # noqa: F401
    with_review_hashes as _with_review_hashes,
)
from ecom_ops.escalation import EscalationService, default_escalation
from ecom_ops.integrations.search.errors import SearchConfigError, SearchRouteError  # noqa: F401
from ecom_ops.llm import chat_completion, get_last_result, openrouter_cap_usd  # noqa: F401
from ecom_ops.model_router import get_model_router  # noqa: F401
from ecom_ops.rbac import (  # noqa: F401
    AccessDenied,
    Actor,
    Permission,
    require_permission,
    resolve_actor,
)
from ecom_ops.research import get_research_service, recommend_profile  # noqa: F401
from ecom_ops.research.clarifier import (  # noqa: F401
    build_research_spec,
    is_research_clarify_category,
    should_trigger_research_clarify,
)
from ecom_ops.research.config import is_mock_mode as _research_is_mock_mode  # noqa: F401
from ecom_ops.research.config import research_enabled as _research_enabled  # noqa: F401
from ecom_ops.research.firewall import QueryTaintContext  # noqa: F401
from ecom_ops.research.models import RESEARCH_ID_RE, SearchPolicyError  # noqa: F401
from ecom_ops.research.sanitizer import (  # noqa: F401
    frame_untrusted_web_data,
    sanitize_untrusted_text,
)
from ecom_ops.research.tools import _format_search_hits_text  # noqa: F401
from ecom_ops.security import validate_order_id
from ecom_ops.telemetry import default_telemetry  # noqa: F401
from ecom_ops.wp_ops.config import is_mock_mode

log = logging.getLogger(__name__)

_HTTPS_WR_REVIEW_URL_RE = re.compile(
    r"https://[^\s)>\]]+/wp/([a-z][a-z0-9-]{0,62})/reviews/(wr-[a-f0-9]{12})(?:/preview)?(?=[/?#\s)>\]]|$)",
    re.I,
)
_REL_WP_MD_LINK_RE = re.compile(r"\[([^\]\r\n]+)\]\((/wp/[^)\s]+)\)")


def _extract_https_wr_review_url(text: str) -> str | None:
    """Return a validated HTTPS ``wr-*`` review URL from reply text, or None."""
    raw = text or ""
    if not raw or "https://" not in raw.lower():
        return None
    configured_origin = _https_dashboard_origin()
    for match in _HTTPS_WR_REVIEW_URL_RE.finditer(raw):
        site_id = match.group(1).lower()
        plan_id = match.group(2).lower()
        cand = match.group(0).rstrip(".,;:!?")
        try:
            parsed = urlsplit(cand)
            _ = parsed.port
        except ValueError:
            continue
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            continue
        if configured_origin:
            if not cand.startswith(configured_origin + "/"):
                continue
            return review_plan_url(site_id, plan_id) or cand
        return f"{parsed.scheme}://{parsed.netloc}/wp/{site_id}/reviews/{plan_id}"
    return None


def _stored_tool_digest(result: ChatResult, prior_digest: str) -> str:
    """Keep an explicit empty digest when a page review clears the order summary."""
    if result.clear_tool_digest:
        return ""
    return result.tool_digest or prior_digest


def telegram_chat_allowed(chat_id: str | int) -> bool:
    return channel_peer_allowed("telegram", chat_id)


class BotHandler(CallbacksMixin, CasesMailMixin, ClarifyMediaMixin):
    """OpenClaw-compatible commands + hybrid chat + site write confirms."""

    def __init__(
        self,
        store: ConversationStore | None = None,
        escalation: EscalationService | None = None,
        *,
        channel: str = "telegram",
        proposal_store: Any | None = None,
    ) -> None:
        self.store = store or ConversationStore()
        self.escalation = escalation or default_escalation
        self.channel = (channel or "telegram").strip().lower()
        self.proposal_store = proposal_store

    def _peer_allowed(self, peer_id: str | int) -> bool:
        return channel_peer_allowed(self.channel, peer_id)

    def _resolve_actor(self, peer_id: str | int) -> str:
        return resolve_channel_actor(self.channel, peer_id)

    def _deny_allowlist(self) -> BotReply:
        return deny_allowlist_reply(channel=self.channel)

    def _deny_actor(self) -> BotReply:
        return deny_actor_reply(channel=self.channel)

    def _mutations_blocked_reply(self) -> BotReply | None:
        """Block Messenger writes when page token missing outside mock."""
        if self.channel != "messenger":
            return None
        if messenger_mutations_allowed():
            return None
        return BotReply(
            text=(
                "Muterande Messenger-åtgärder är blockerade: "
                "MESSENGER_PAGE_ACCESS_TOKEN saknas (prod). "
                "Be Oscar sätta page token — läsning (/cases list|show, /order) fungerar."
            )
        )

    def _session_market(self, chat_id: str | int) -> str | None:
        state = self.store.get(chat_id) or {}
        session = dict(state.get("session") or {})
        raw = session.get("last_market")
        return str(raw).strip() if raw else None

    def _actor_obj(self, chat_id: str | int) -> Actor:
        return resolve_actor(self._resolve_actor(chat_id))

    def _merge_state(self, chat_id: str | int, **updates: Any) -> None:
        update_atomic = getattr(self.store, "update_atomic", None)
        if callable(update_atomic):
            def _mutator(existing: dict[str, Any] | None) -> dict[str, Any] | None:
                prev = existing or {}
                session = dict(updates.get("session", prev.get("session") or {}))
                messages = clamp_messages(
                    updates.get("messages") if "messages" in updates else prev.get("messages")
                )
                tool_digest = str(
                    updates.get("tool_digest")
                    if "tool_digest" in updates
                    else (prev.get("tool_digest") or "")
                )
                slots = updates.get("slots", prev.get("slots") or {})
                state = {
                    "flow": updates.get("flow", prev.get("flow")),
                    "step": updates.get("step", prev.get("step")),
                    "slots": slots,
                    "session": session,
                    "messages": messages,
                    "tool_digest": tool_digest,
                }
                if (
                    not state.get("flow")
                    and not state.get("session")
                    and not state.get("messages")
                    and not state.get("tool_digest")
                    and not state.get("slots")
                ):
                    return None
                return state

            update_atomic(chat_id, _mutator)
            return
        prev = self.store.get(chat_id) or {}
        session = dict(updates.get("session", prev.get("session") or {}))
        if "messages" in updates:
            messages = clamp_messages(updates.get("messages"))
        else:
            messages = clamp_messages(prev.get("messages"))
        if "tool_digest" in updates:
            tool_digest = str(updates.get("tool_digest") or "")
        else:
            tool_digest = str(prev.get("tool_digest") or "")
        slots = updates.get("slots", prev.get("slots") or {})
        state = {
            "flow": updates.get("flow", prev.get("flow")),
            "step": updates.get("step", prev.get("step")),
            "slots": slots,
            "session": session,
            "messages": messages,
            "tool_digest": tool_digest,
        }
        if (
            not state.get("flow")
            and not state.get("session")
            and not state.get("messages")
            and not state.get("tool_digest")
            and not state.get("slots")
        ):
            self.store.clear(chat_id)
            return
        self.store.set(chat_id, state)

    def _update_session_atomic(
        self,
        chat_id: str | int,
        *,
        session_updates: dict[str, Any] | None = None,
        pop_session_keys: Iterable[str] = (),
    ) -> None:
        if hasattr(self.store, "append_turn_atomic"):
            self.store.append_turn_atomic(
                chat_id,
                session_updates=session_updates or None,
                pop_session_keys=pop_session_keys,
            )
            return
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        for key in pop_session_keys:
            session.pop(key, None)
        if session_updates:
            session.update(session_updates)
        self._merge_state(
            chat_id,
            session=session,
            messages=prev.get("messages"),
            tool_digest=prev.get("tool_digest"),
        )

    def _clear_mismatched_wp_context(self, chat_id: str | int, actor: str) -> None:
        state = self.store.get(chat_id) or {}
        session = dict(state.get("session") or {})
        updates, pop_keys = prune_mismatched_wp_session(
            session,
            actor=actor,
            channel=self.channel,
            conversation_id=f"{self.channel}:{chat_id}",
        )
        if not updates and not pop_keys:
            return
        self._update_session_atomic(
            chat_id,
            session_updates=updates or None,
            pop_session_keys=pop_keys,
        )

    def handle_ephemeral_oauth_callback(
        self, chat_id: str | int, raw_text: str
    ) -> BotReply:
        """Exchange a pasted ChatGPT OAuth callback URL without storing conversation state."""
        if not self._peer_allowed(chat_id):
            return self._deny_allowlist()
        try:
            self._resolve_actor(chat_id)
        except (TelegramActorDenied, ChannelActorDenied):
            return self._deny_actor()
        return handle_ephemeral_oauth_callback(
            chat_id, raw_text, channel=self.channel
        )

    def handle(
        self,
        chat_id: str | int,
        text: str,
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
        image_paths: list[str] | tuple[str, ...] | None = None,
        quoted_reply_text: str | None = None,
    ) -> BotReply:
        if not self._peer_allowed(chat_id):
            return self._deny_allowlist()
        try:
            actor = self._resolve_actor(chat_id)
        except (TelegramActorDenied, ChannelActorDenied):
            return self._deny_actor()
        self._clear_mismatched_wp_context(chat_id, actor)
        incoming_images = _normalize_inbound_image_paths(image_paths)
        raw = (text or "").strip()
        if incoming_images and not raw:
            self._cancel_active_quick_replies(chat_id)
            photo_reply = self._stage_pending_inbound_images(chat_id, incoming_images)
            if photo_reply.actions is None:
                actor_can_wp = False
                try:
                    actor_can_wp = resolve_actor(actor).has(Permission.WP_OPS_OPERATE)
                except Exception:
                    actor_can_wp = False
                qr_set = build_fallback_quick_replies(
                    text=photo_reply.text,
                    actor_can_wp_operate=actor_can_wp,
                    photo_only_wait=True,
                )
                if qr_set is not None and qr_set.options:
                    qr_id = self._store_quick_replies(
                        chat_id, qr_set, actor=actor, task_id=task_id
                    )
                    return bot_reply(
                        photo_reply.text,
                        actions=quick_reply_actions(qr_id, qr_set),
                    )
            return photo_reply
        if not raw:
            return BotReply(text="Skriv /help eller /commands — eller bara fråga.")

        if is_ephemeral_oauth_message(raw):
            return handle_ephemeral_oauth_callback(
                chat_id, raw, channel=self.channel
            )

        # Invalidate any open quick-reply buttons on inbound free-text without touching state["flow"].
        self._cancel_active_quick_replies(chat_id)

        mission = handle_mission_command(self, chat_id, raw, actor=actor, task_id=task_id)
        if mission is not None:
            return mission

        wp_command = self._wp_context_command(chat_id, raw, on_progress=on_progress)
        if wp_command is not None:
            return wp_command

        seo_command = handle_seo_command(self, chat_id, raw, on_progress=on_progress)
        if seo_command is not None:
            return seo_command

        shop_intel_command = handle_shop_intel_command(self, chat_id, raw, on_progress=on_progress)
        if shop_intel_command is not None:
            return shop_intel_command

        # OpenClaw slash commands first
        oc = self._dispatch_oc_with_progress(
            chat_id, raw, on_progress=on_progress
        )
        if oc is not None:
            if oc == "__ORDER_PROMPT__":
                self._merge_state(
                    chat_id, flow="order_lookup", step="await_id", slots={}
                )
                return BotReply(text="Ange ordernummer (t.ex. 1001):")
            if isinstance(oc, str) and oc.startswith("__ORDER__:"):
                oid = oc.split(":", 1)[1]
                self._touch_session_order(chat_id, oid)
                return BotReply(
                    text=self._lookup_order_with_progress(
                        chat_id, oid, on_progress=on_progress
                    )
                )
            if isinstance(oc, str) and oc.startswith("__SEARCH__:"):
                query = oc.split(":", 1)[1].strip()
                return self._handle_search_command(
                    chat_id, query, on_progress=on_progress
                )
            if isinstance(oc, str) and oc.startswith("__RESEARCH__:"):
                research_args = oc.split(":", 1)[1].strip()
                return self._handle_research_command(
                    chat_id, research_args, on_progress=on_progress, task_id=task_id
                )
            if oc == "__JOBS__":
                return self._handle_jobs_command(chat_id)
            if isinstance(oc, str) and oc.startswith("__STEER__:"):
                steer_args = oc.split(":", 1)[1].strip()
                return self._handle_steer_command(chat_id, steer_args)
            if isinstance(oc, str) and oc.startswith("__CANCEL__:"):
                cancel_args = oc.split(":", 1)[1].strip()
                return self._handle_cancel_command(chat_id, cancel_args)
            return self._bind_actions_in_reply(chat_id, as_reply(oc))

        # Attach any pending screenshot(s) from the prior photo-only message;
        # cleared in _run_llm_chat only after run_chat completes without error.
        state = self.store.get(chat_id)
        session_dict = dict((state or {}).get("session") or {})
        effective_images = self._resolve_turn_images(session_dict, incoming_images)

        # Continue multi-turn flows (confirm writes, escalate, order id prompt)
        if state and state.get("flow"):
            return as_reply(
                self._continue_flow(
                    chat_id,
                    raw,
                    state,
                    on_progress=on_progress,
                    on_text_delta=on_text_delta,
                    on_text_reset=on_text_reset,
                    on_stream_clear=on_stream_clear,
                    on_phase_change=on_phase_change,
                    on_checkpoint=on_checkpoint,
                    task_id=task_id,
                    image_paths=effective_images or None,
                    quoted_reply_text=quoted_reply_text,
                )
            )

        nat_oauth = match_natural_oauth_intent(raw)
        if nat_oauth is not None:
            sub = "" if nat_oauth == "panel" else nat_oauth
            return handle_oauth_command(chat_id, sub, channel=self.channel)

        # Ultra-short order shortcut
        fast = ORDER_FAST_RE.match(raw)
        if fast and not effective_images:
            oid = fast.group(1)
            self._touch_session_order(chat_id, oid)
            return BotReply(
                text=self._lookup_order_with_progress(
                    chat_id, oid, on_progress=on_progress
                )
            )

        if wants_hard_escalate_confirm(raw):
            return self._start_escalate_confirm(chat_id, raw, task_id=task_id)

        return self._run_llm_chat(
            chat_id,
            raw,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
            image_paths=effective_images or None,
            quoted_reply_text=quoted_reply_text,
        )

    def _continue_flow(
        self,
        chat_id: str | int,
        text: str,
        state: dict[str, Any],
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
        image_paths: list[str] | tuple[str, ...] | None = None,
        quoted_reply_text: str | None = None,
    ) -> str | BotReply:
        flow = state.get("flow")
        step = state.get("step")
        session = dict(state.get("session") or {})
        slots = dict(state.get("slots") or {})

        if flow == "change_clarify":
            return self._continue_clarify_flow(
                chat_id,
                text,
                step,
                slots,
                on_progress=on_progress,
                on_text_delta=on_text_delta,
                on_text_reset=on_text_reset,
                on_stream_clear=on_stream_clear,
                on_phase_change=on_phase_change,
                on_checkpoint=on_checkpoint,
                task_id=task_id,
                image_paths=image_paths,
            )

        if flow == "order_lookup" and step == "await_id":
            try:
                oid = validate_order_id(text.strip())
            except Exception:
                return BotReply(
                    text="Ogiltigt ordernummer. Försök igen eller /stop."
                )
            self._merge_state(chat_id, flow=None, step=None, slots={}, session=session)
            self._touch_session_order(chat_id, oid)
            return self._lookup_order_with_progress(
                chat_id, oid, on_progress=on_progress
            )

        if flow == "escalate_confirm" and step == "confirm":
            answer = text.strip().lower()
            proposal_id = str(slots.get("proposal_id") or "").strip()
            if answer in {"ja", "yes", "y", "j"}:
                if self.channel == "telegram" and self.proposal_store is not None:
                    return bot_reply(
                        "Tryck på Ja-knappen på det aktuella förslaget för att bekräfta eskaleringen.",
                        actions=proposal_confirm_actions(proposal_id) if proposal_id else None,
                    )
                return self._confirm_escalate(
                    chat_id, yes=True, on_progress=on_progress
                )
            if answer in {"nej", "no", "n"}:
                if self.proposal_store is not None and proposal_id:
                    self.proposal_store.cancel_proposal(proposal_id, chat_id=chat_id)
                return self._confirm_escalate(chat_id, yes=False)
            if not wants_escalate(text) and len(text) > 12:
                self._merge_state(
                    chat_id, flow=None, step=None, slots={}, session=session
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
                    quoted_reply_text=quoted_reply_text,
                )
            if self.proposal_store is not None and proposal_id:
                return bot_reply(
                    "Tryck på Ja- eller Nej-knappen på det aktuella förslaget, eller /stop.",
                    actions=proposal_confirm_actions(proposal_id),
                )
            return bot_reply(
                "Svara ja eller nej (eller tryck knappen), eller /stop.",
                actions=yes_no_actions(
                    yes_data="escalate:yes", no_data="escalate:no"
                ),
            )

        if flow == "pending_action" and step == "confirm":
            answer = text.strip().lower()
            proposal_id = str(slots.get("proposal_id") or "").strip()
            if answer in {"ja", "yes", "y", "j", "ok", "kör", "bekrafta", "bekräfta"}:
                if self.channel == "telegram" and self.proposal_store is not None:
                    return bot_reply(
                        "Tryck på Ja-knappen på det aktuella förslaget för att bekräfta ändringen.",
                        actions=proposal_confirm_actions(proposal_id) if proposal_id else None,
                    )
                return self._confirm_pending_text(
                    chat_id, yes=True, on_progress=on_progress
                )
            if answer in {"nej", "no", "n", "avbryt", "cancel"}:
                if self.proposal_store is not None and proposal_id:
                    self.proposal_store.cancel_proposal(proposal_id, chat_id=chat_id)
                return self._confirm_pending_text(chat_id, yes=False)
            # Free text mid-confirm → drop pending and chat
            if len(text) > 8:
                self._merge_state(
                    chat_id, flow=None, step=None, slots={}, session=session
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
                    quoted_reply_text=quoted_reply_text,
                )
            if self.proposal_store is not None and proposal_id:
                return bot_reply(
                    "Tryck på Ja- eller Nej-knappen på det aktuella förslaget för att bekräfta ändringen.",
                    actions=proposal_confirm_actions(proposal_id),
                )
            pending = PendingAction.from_dict(slots.get("pending"))
            try:
                actor_obj = self._actor_obj(chat_id)
            except (TelegramActorDenied, ChannelActorDenied):
                return self._deny_actor()
            return bot_reply(
                "Svara ja/nej eller tryck knappen för att bekräfta ändringen.",
                actions=self._actions_for_pending(pending, actor=actor_obj),
            )

        self._merge_state(chat_id, flow=None, step=None, slots={}, session=session)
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
            quoted_reply_text=quoted_reply_text,
        )

    def _run_llm_chat(
        self,
        chat_id: str | int,
        message: str,
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
        clarification_confirmed: bool = False,
        clarification_round: int = 1,
        clarification_context: str = "",
        clarification_history_label: str = "",
        original_request: str | None = None,
        prior_picks: list[dict[str, Any]] | None = None,
        image_paths: list[str] | tuple[str, ...] | None = None,
        force_wp_continuation: bool = False,
        quoted_reply_text: str | None = None,
    ) -> BotReply:
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        raw_prev_wp_ctx = session.get("wp_ops_context")
        actor = self._resolve_actor(chat_id)
        conversation_id = f"{self.channel}:{chat_id}"
        session_updates, pop_session_keys = prune_mismatched_wp_session(
            session,
            actor=actor,
            channel=self.channel,
            conversation_id=conversation_id,
        )
        had_pending_images = "pending_image_paths" in session
        chat_session = dict(session)
        chat_session.pop("pending_image_paths", None)
        history = list(prev.get("messages") or [])
        prior_digest = str(prev.get("tool_digest") or "")
        chat_kwargs: dict[str, Any] = {
            "history": history,
            "session": chat_session,
            "prior_digest": prior_digest,
            "sticky_order_id": session.get("last_order_id"),
            "sticky_case_id8": session.get("last_case_id8"),
            "actor": actor,
            "channel": self.channel,
            "conversation_id": conversation_id,
            "on_progress": on_progress,
            "on_text_delta": on_text_delta,
            "on_text_reset": on_text_reset,
            "on_checkpoint": on_checkpoint,
        }
        if on_stream_clear is not None and _accepts_kwarg(run_chat, "on_stream_clear"):
            chat_kwargs["on_stream_clear"] = on_stream_clear
        if on_phase_change is not None and _accepts_kwarg(run_chat, "on_phase_change"):
            chat_kwargs["on_phase_change"] = on_phase_change
        if _accepts_kwarg(run_chat, "clarification_confirmed"):
            chat_kwargs["clarification_confirmed"] = bool(clarification_confirmed)
        if _accepts_kwarg(run_chat, "clarification_round"):
            chat_kwargs["clarification_round"] = clarification_round
        if _accepts_kwarg(run_chat, "clarification_context"):
            chat_kwargs["clarification_context"] = clarification_context
        if clarification_history_label and _accepts_kwarg(
            run_chat, "clarification_history_label"
        ):
            chat_kwargs["clarification_history_label"] = clarification_history_label
        if image_paths and _accepts_kwarg(run_chat, "image_paths"):
            chat_kwargs["image_paths"] = list(image_paths)
        if force_wp_continuation and _accepts_kwarg(run_chat, "force_wp_continuation"):
            chat_kwargs["force_wp_continuation"] = True
        if quoted_reply_text and _accepts_kwarg(run_chat, "quoted_reply_text"):
            chat_kwargs["quoted_reply_text"] = quoted_reply_text
        prev_llm_res = get_last_result()
        result = run_chat(message, **chat_kwargs)
        curr_llm_res = get_last_result()
        is_fallback_error = (getattr(result, "text", None) or "") == FALLBACK_ERROR
        llm_fallback_used = not is_fallback_error and bool(
            getattr(result, "fallback_used", False)
            or (
                curr_llm_res is not prev_llm_res
                and curr_llm_res is not None
                and getattr(curr_llm_res, "fallback_used", False)
            )
        )
        if had_pending_images and not is_fallback_error:
            session.pop("pending_image_paths", None)
            if "pending_image_paths" not in pop_session_keys:
                pop_session_keys.append("pending_image_paths")

        prev_market = str(session.get("last_market") or "").strip().lower()
        prev_wp_ctx = raw_prev_wp_ctx if isinstance(raw_prev_wp_ctx, dict) else session.get("wp_ops_context")
        prev_ctx_sid = (
            str(prev_wp_ctx.get("site_id") or "").strip().lower()
            if isinstance(prev_wp_ctx, dict)
            else ""
        )
        next_wp_ctx = getattr(result, "wp_ops_context", None)
        next_ctx_sid = (
            str(next_wp_ctx.get("site_id") or "").strip().lower()
            if isinstance(next_wp_ctx, dict)
            else ""
        )
        _WP_SITE_SCOPED_PENDING_KINDS = frozenset(
            {
                "product_update",
                "product_desc",
                "page_update",
                "post_update",
                "site_update",
                "plugin_status",
            }
        )
        next_res_mkt = str(getattr(result, "sticky_market", None) or "").strip().lower()
        ctx_site_changed = bool(prev_ctx_sid and next_ctx_sid and next_ctx_sid != prev_ctx_sid)
        next_site_changed = bool(next_ctx_sid and next_ctx_sid != prev_ctx_sid)
        explicit_mkt_changed = bool(next_res_mkt and next_res_mkt != prev_market)
        ctx_market_lookup = ""
        if next_ctx_sid and (not next_res_mkt or (next_site_changed and not explicit_mkt_changed)):
            try:
                from ecom_ops.wp_ops.registry import load_sites, site_by_id

                ctx_site_obj = site_by_id(load_sites(apply_overlay=False), next_ctx_sid)
                ctx_market_lookup = ctx_site_obj.resolved_market() if ctx_site_obj is not None else ""
            except Exception as exc:
                log.debug("wp_ops_context market sync skipped (%s)", type(exc).__name__)
        effective_next_mkt = (
            ctx_market_lookup
            if (next_site_changed and not explicit_mkt_changed and ctx_market_lookup)
            else (next_res_mkt or ctx_market_lookup)
        )
        mkt_changed = bool(prev_market and effective_next_mkt and effective_next_mkt != prev_market)
        if ctx_site_changed or mkt_changed:
            pending_kind = ""
            cur_slots = (self.store.get(chat_id) or {}).get("slots") if getattr(self, "store", None) else None
            if isinstance(cur_slots, dict) and isinstance(cur_slots.get("pending"), dict):
                pending_kind = str(cur_slots["pending"].get("kind") or "").strip().lower()
            if hasattr(self, "_clear_pending") and pending_kind in _WP_SITE_SCOPED_PENDING_KINDS:
                self._clear_pending(chat_id)
            if self.proposal_store is not None and hasattr(self.proposal_store, "invalidate_chat_approvals"):
                if _accepts_kwarg(self.proposal_store.invalidate_chat_approvals, "kinds"):
                    self.proposal_store.invalidate_chat_approvals(
                        chat_id, kinds=_WP_SITE_SCOPED_PENDING_KINDS
                    )
                else:
                    self.proposal_store.invalidate_chat_approvals(chat_id)
            for stale_key in (
                "wp_review_hashes",
                "wp_staging_review_hashes",
                "wp_prod_global_confirm_hashes",
                "active_wp_review",
                "task_scratchpad",
                "last_order_id",
                "last_product_id",
                "last_page_id",
                "last_post_id",
                "order_list_shown",
            ):
                session.pop(stale_key, None)
                if stale_key not in pop_session_keys:
                    pop_session_keys.append(stale_key)

        review_plan_id = getattr(result, "review_stage_plan_id", None)
        review_plan_row: dict[str, Any] | None = None
        if review_plan_id and _REVIEW_PLAN_ID.fullmatch(review_plan_id):
            try:
                from ecom_ops.wp_ops.review_plan import ReviewPlans

                review_plan_row = ReviewPlans().get(review_plan_id)
                if isinstance(review_plan_row, dict):
                    self._pin_review_hashes(chat_id, session, actor=actor, plan=review_plan_row)
                    if isinstance(session.get("wp_review_hashes"), dict):
                        session_updates["wp_review_hashes"] = dict(
                            session["wp_review_hashes"]
                        )
                        if "wp_review_hashes" in pop_session_keys:
                            pop_session_keys.remove("wp_review_hashes")
            except Exception:
                review_plan_row = None

        if result.sticky_order_id:
            session_updates["last_order_id"] = str(result.sticky_order_id)
        if result.sticky_case_id8:
            session_updates["last_case_id8"] = str(result.sticky_case_id8)
        if result.sticky_market:
            session_updates["last_market"] = str(result.sticky_market)
        if result.order_list_shown is not None:
            session_updates["order_list_shown"] = int(result.order_list_shown)
        if result.sticky_product_id:
            session_updates["last_product_id"] = str(result.sticky_product_id)
        if result.sticky_page_id:
            session_updates["last_page_id"] = str(result.sticky_page_id)
        if result.sticky_post_id:
            session_updates["last_post_id"] = str(result.sticky_post_id)
        res_id_from_chat = str(getattr(result, "last_research_id", None) or "").strip().lower()
        if res_id_from_chat and RESEARCH_ID_RE.fullmatch(res_id_from_chat):
            recent_rids = [
                str(item).strip().lower()
                for item in (session.get("recent_research_ids") or [])
                if str(item).strip() and str(item).strip().lower() != res_id_from_chat
            ]
            recent_rids.insert(0, res_id_from_chat)
            session_updates["last_research_id"] = res_id_from_chat
            session_updates["recent_research_ids"] = recent_rids[:5]
        if result.wp_ops_context is not None:
            session_updates["wp_ops_context"] = result.wp_ops_context
            if "wp_ops_context" in pop_session_keys:
                pop_session_keys.remove("wp_ops_context")
            if isinstance(result.wp_ops_context, dict):
                ctx_sid = str(result.wp_ops_context.get("site_id") or "").strip().lower()
                site_changed = bool(ctx_sid and ctx_sid != prev_ctx_sid)
                res_mkt = str(result.sticky_market or "").strip().lower()
                explicit_market_changed = bool(res_mkt and res_mkt != prev_market)
                if ctx_sid and (not res_mkt or (site_changed and not explicit_market_changed)):
                    if ctx_market_lookup:
                        session_updates["last_market"] = ctx_market_lookup
        merged_active_review = getattr(result, "active_wp_review", None)
        if review_plan_id and isinstance(review_plan_row, dict):
            merged_active_review = _merge_active_wp_review(
                merged_active_review,
                actor=actor,
                channel=self.channel,
                conversation_id=conversation_id,
                site_id=str(review_plan_row.get("site_id") or "") or None,
                meta={
                    "site_id": review_plan_row.get("site_id"),
                    "latest_plan_id": review_plan_id,
                    "variant_group": review_plan_row.get("variant_group"),
                    "theme_slug": review_plan_row.get("slug"),
                    "changed_files": review_plan_row.get("changed_files"),
                    "preview_images": getattr(result, "attachments", ()) or (),
                },
                review_plan_id=review_plan_id,
                inbound_images=image_paths or (),
                preview_attachments=getattr(result, "attachments", ()) or (),
            )
        if merged_active_review is not None:
            session_updates["active_wp_review"] = merged_active_review
            if "active_wp_review" in pop_session_keys:
                pop_session_keys.remove("active_wp_review")
        elif getattr(result, "clear_active_wp_review", False):
            session.pop("active_wp_review", None)
            if "active_wp_review" not in pop_session_keys:
                pop_session_keys.append("active_wp_review")
        result_dialog_mode = getattr(result, "dialog_mode", None)
        if isinstance(result_dialog_mode, str) and result_dialog_mode.strip():
            session_updates["dialog_mode"] = _valid_dialog_mode(result_dialog_mode)
            if "dialog_mode" in pop_session_keys:
                pop_session_keys.remove("dialog_mode")
        pad_site = (
            str((merged_active_review or {}).get("site_id") or "")
            or str((result.wp_ops_context or {}).get("site_id") or "")
            or None
        )
        raw_scratchpad = getattr(result, "task_scratchpad", None)
        clean_scratchpad = (
            _valid_task_scratchpad(raw_scratchpad, site_id=pad_site)
            if isinstance(raw_scratchpad, dict)
            else None
        )
        if clean_scratchpad is not None:
            session_updates["task_scratchpad"] = clean_scratchpad
            if "task_scratchpad" in pop_session_keys:
                pop_session_keys.remove("task_scratchpad")
        elif getattr(result, "clear_active_wp_review", False):
            session.pop("task_scratchpad", None)
            if "task_scratchpad" not in pop_session_keys:
                pop_session_keys.append("task_scratchpad")
        for updated_key in session_updates:
            if updated_key in pop_session_keys:
                pop_session_keys.remove(updated_key)
        session.update(session_updates)

        if hasattr(self.store, "append_turn_atomic"):
            result_new_messages = list(getattr(result, "new_messages", ()) or ())
            if result_new_messages:
                delta_messages = result_new_messages
            elif len(result.messages) > len(history):
                delta_messages = list(result.messages[len(history) :])
            elif result.messages == history:
                delta_messages = []
            elif history and result.messages:
                delta_messages = []
                for shift in range(1, len(history) + 1):
                    prefix_len = len(history) - shift
                    if history[shift:] == result.messages[:prefix_len]:
                        delta_messages = list(result.messages[prefix_len:])
                        break
                if not delta_messages:
                    delta_messages = list(result.messages[-2:])
            else:
                delta_messages = list(result.messages)
            self.store.append_turn_atomic(
                chat_id,
                new_messages=delta_messages,
                session_updates=session_updates or None,
                pop_session_keys=pop_session_keys,
                tool_digest=result.tool_digest or None,
                clear_tool_digest=bool(result.clear_tool_digest),
            )
        else:
            self._merge_state(
                chat_id,
                flow=None,
                step=None,
                slots={},
                session=session,
                messages=result.messages,
                tool_digest=_stored_tool_digest(result, prior_digest),
            )

        text = _REL_WP_MD_LINK_RE.sub(r"\1", result.text or "")
        actions = None
        safe_attachments = (
            safe_workspace_attachments(result.attachments)
            if result.attachments
            else ()
        )
        attachment_kwargs = (
            {"attachments": safe_attachments} if safe_attachments else {}
        )

        def _finish_reply(rep: BotReply) -> BotReply:
            if llm_fallback_used:
                rep.fallback_used = True  # type: ignore[attr-defined]
            return rep

        if result.offer_escalate:
            if "eskalera" not in text.lower():
                text = f"{text}\n\nVill du eskalera till Oscar?"
            return _finish_reply(
                self._start_escalate_confirm(
                    chat_id,
                    message,
                    task_id=task_id,
                    prompt_text=text,
                    **attachment_kwargs,
                )
            )

        if result.file_stage_plan_id and _FILE_PLAN_ID.fullmatch(result.file_stage_plan_id):
            plan_id = result.file_stage_plan_id
            return _finish_reply(
                bot_reply(
                    text,
                    actions=yes_no_actions(
                        yes_data=f"wpfile:stage:{plan_id}",
                        no_data=f"wpfile:no:{plan_id}",
                    ),
                    needs_typing=True,
                    **attachment_kwargs,
                )
            )

        if review_plan_id and _REVIEW_PLAN_ID.fullmatch(review_plan_id):
            site_id = (
                str(review_plan_row.get("site_id") or "")
                if isinstance(review_plan_row, dict)
                else ""
            )
            url = (
                review_plan_url(site_id, review_plan_id) if site_id else None
            ) or _extract_https_wr_review_url(text)
            has_page_draft = (
                isinstance(merged_active_review, dict)
                and isinstance(merged_active_review.get("page_draft"), dict)
            ) or (
                isinstance(review_plan_row, dict)
                and isinstance(review_plan_row.get("page_draft"), dict)
            )
            can_push_draft = False
            try:
                actor_obj = resolve_actor(actor)
                can_push_draft = actor_obj.has(Permission.WP_OPS_ADMIN) and actor_obj.has(
                    Permission.CODE_EDIT
                )
            except Exception:
                can_push_draft = False
            plan_env = (
                str(review_plan_row.get("environment") or "").lower()
                if isinstance(review_plan_row, dict)
                else ""
            )
            is_prod_site = plan_env == "production"
            is_staging_site = plan_env == "staging"
            paired_staging_id = (
                paired_staging_site_id_for(site_id) if (is_prod_site and site_id) else ""
            )
            from ecom_ops.runtime_env import staging_first_required

            plan_status_val = (
                str(review_plan_row.get("status") or "").strip().lower()
                if isinstance(review_plan_row, dict)
                else ""
            )
            use_staging_mirror_push = bool(
                staging_first_required()
                and (
                    (is_prod_site and paired_staging_id)
                    or (is_staging_site and site_id and not is_mock_mode())
                )
            )
            use_direct_backup_deploy = bool(
                (not staging_first_required())
                and (is_prod_site or (is_staging_site and site_id and not is_mock_mode()))
            )
            if use_direct_backup_deploy:
                plan_deployable = (
                    isinstance(review_plan_row, dict)
                    and (
                        not plan_status_val
                        or plan_status_val in {"tests_passed", "staged", "production_review"}
                    )
                    and not review_plan_row.get("superseded_by")
                )
                is_high_risk_plan = (
                    isinstance(review_plan_row, dict)
                    and str(review_plan_row.get("risk") or "").lower() == "high"
                )
                if can_push_draft and plan_deployable:
                    bind_staging_callback_proposals(
                        self,
                        chat_id,
                        plan=review_plan_row,
                        actor=actor,
                        callbacks=(f"wpreview:deploy_live:{review_plan_id}",),
                        allow_human_reviewers=False,
                    )
                    push_text = (
                        f"{text}\n\n"
                        "💾 Automatisk backup av nuvarande kod sparas innan utskick."
                    )
                    if is_high_risk_plan:
                        push_text += (
                            "\n⚠️ Varning (hög risk): en extra förhandsbackup sparas automatiskt "
                            "i Ändringsloggen innan ändringen skickas."
                        )
                    return _finish_reply(
                        bot_reply(
                            push_text,
                            actions=wp_direct_deploy_actions(
                                review_plan_id,
                                target_env=plan_env,
                                review_url=url,
                            ),
                            needs_typing=True,
                            **attachment_kwargs,
                        )
                    )
                final_text = text + (
                    f"\n\nGranskning: {url}" if url and url not in text else ""
                )
                dash_actions = wp_staging_blocked_actions(url)
                return _finish_reply(
                    bot_reply(
                        final_text,
                        actions=dash_actions,
                        needs_typing=True,
                        **attachment_kwargs,
                    )
                )
            if use_staging_mirror_push:
                plan_status_val = (
                    str(review_plan_row.get("status") or "").strip().lower()
                    if isinstance(review_plan_row, dict)
                    else ""
                )
                plan_stageable = (
                    isinstance(review_plan_row, dict)
                    and (not plan_status_val or plan_status_val in {"tests_passed", "staged"})
                    and not review_plan_row.get("superseded_by")
                )
                is_high_risk_plan = (
                    isinstance(review_plan_row, dict)
                    and str(review_plan_row.get("risk") or "").lower() == "high"
                )
                if can_push_draft and plan_stageable:
                    preflight = staging_push_preflight(site_id)
                    if preflight.get("can_push") is True:
                        bind_staging_callback_proposals(
                            self,
                            chat_id,
                            plan=review_plan_row,
                            actor=actor,
                            callbacks=(f"wpreview:stg_push:{review_plan_id}",),
                            allow_human_reviewers=False,
                        )
                        review_actions = _wpreview_stage_actions(
                            review_plan_id,
                            review_url=url,
                            include_stage=False,
                            include_push_draft=False,
                            include_staging_push=True,
                        )
                        push_text = text
                        if is_high_risk_plan:
                            push_text = (
                                f"{text}\n\n"
                                "⚠️ Varning (hög risk): en extra förhandsbackup sparas automatiskt "
                                "i Ändringsloggen innan ändringen skickas."
                            )
                        return _finish_reply(
                            bot_reply(
                                push_text,
                                actions=review_actions,
                                needs_typing=True,
                                **attachment_kwargs,
                            )
                        )
                    notice_text, dash_actions = staging_push_blocked_notice(
                        preflight, plan_id=review_plan_id, review_url=url
                    )
                    final_text = f"{text}\n\n{notice_text}"
                    return _finish_reply(
                        bot_reply(
                            final_text,
                            actions=dash_actions,
                            needs_typing=True,
                            **attachment_kwargs,
                        )
                    )
                final_text = text + (
                    f"\n\nGranskning: {url}" if url and url not in text else ""
                )
                dash_actions = wp_staging_blocked_actions(url)
                return _finish_reply(
                    bot_reply(
                        final_text,
                        actions=dash_actions,
                        needs_typing=True,
                        **attachment_kwargs,
                    )
                )
            include_stage = not is_prod_site
            include_push = has_page_draft and can_push_draft and not is_prod_site
            if include_stage or include_push:
                review_actions = _wpreview_stage_actions(
                    review_plan_id,
                    review_url=url,
                    include_stage=include_stage,
                    include_push_draft=include_push,
                )
                return _finish_reply(
                    bot_reply(
                        text,
                        actions=review_actions,
                        needs_typing=True,
                        **attachment_kwargs,
                    )
                )
            final_text = text + (f"\n\nGranskning: {url}" if url and url not in text else "")
            dash_actions = (
                ActionMarkup(
                    rows=[[ActionButton(label="🔗 Öppna i Dashboard", url=url)]]
                )
                if url
                else None
            )
            return _finish_reply(
                bot_reply(
                    final_text,
                    actions=dash_actions,
                    needs_typing=True,
                    **attachment_kwargs,
                )
            )

        if result.pending_action is not None:
            try:
                actor_obj = self._actor_obj(chat_id)
            except (TelegramActorDenied, ChannelActorDenied):
                return self._deny_actor()
            return _finish_reply(
                self._start_pending(
                    chat_id,
                    result.pending_action,
                    text,
                    actor=actor_obj,
                    task_id=task_id,
                    **attachment_kwargs,
                )
            )

        clarification = getattr(result, "clarification", None)
        if clarification is not None:
            return _finish_reply(
                self._start_clarification(
                    chat_id,
                    clarification,
                    text,
                    original_request=original_request or clarification.original_request or message,
                    picks=prior_picks,
                    round_num=clarification_round,
                    task_id=task_id,
                    attachments=safe_attachments,
                    image_paths=image_paths,
                )
            )

        if result.soft_escalate_nudge and SOFT_ESCALATE_NUDGE not in text:
            text = f"{text}\n\n{SOFT_ESCALATE_NUDGE}"

        if result.case_id8:
            sticky = str(session.get("last_case_id8") or "")
            case_key = (
                sticky
                if sticky.startswith(str(result.case_id8)[:8])
                else str(result.case_id8)
            )
            full_visible = False
            try:
                from ecom_ops.bot.openclaw_commands import MAX_CHAT_APPROVAL_DRAFT_CHARS
                from ecom_ops.cases.store import CaseStore

                cobj = CaseStore().resolve_id_prefix(case_key)
                cdraft = str(getattr(cobj, "draft_reply", "") or "").strip()
                if (
                    cobj is not None
                    and cdraft
                    and len(cdraft) <= MAX_CHAT_APPROVAL_DRAFT_CHARS
                    and cdraft in text
                ):
                    full_visible = True
            except Exception as exc:
                log.debug("case_draft_visibility_check_failed (%s)", type(exc).__name__)
                full_visible = False
            if full_visible:
                actions = approve_case_actions(case_key)
            else:
                actions = ActionMarkup(
                    rows=[
                        [
                            ActionButton(
                                label=f"Visa {case_key[:8]}",
                                payload=f"cases:show:{case_key[:8]}",
                            )
                        ]
                    ]
                )
        elif result.suggest_case_ids:
            actions = triage_cases_actions(result.suggest_case_ids)
        else:
            wr_url = _extract_https_wr_review_url(text)
            url_button = (
                ActionButton(label="🔗 Öppna i Dashboard", url=wr_url)
                if wr_url
                else None
            )
            qr_raw = getattr(result, "quick_replies", None)
            qr_set = (
                QuickReplySet.from_dict(qr_raw)
                if isinstance(qr_raw, dict)
                else (qr_raw if isinstance(qr_raw, QuickReplySet) else None)
            )
            if qr_set is not None and qr_set.options and not is_fallback_error:
                qr_id = self._store_quick_replies(
                    chat_id,
                    qr_set,
                    actor=actor,
                    task_id=task_id,
                )
                actions = quick_reply_actions(
                    qr_id,
                    qr_set,
                    extra_url_button=url_button,
                )
            elif url_button is not None:
                actions = ActionMarkup(rows=[[url_button]])

        return _finish_reply(
            self._bind_actions_in_reply(
                chat_id,
                bot_reply(
                    text, actions=actions, needs_typing=True, attachments=safe_attachments
                ),
                actor=actor,
            )
        )
