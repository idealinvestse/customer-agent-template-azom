"""Callback-routing, inline-confirmation, pending-action, and escalation mixin."""

from __future__ import annotations

import inspect
import logging
import re
import secrets
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ecom_ops.bot.actors import ChannelActorDenied, TelegramActorDenied
from ecom_ops.bot.callback_registry import (
    ACTION_CALLBACK_PREFIXES as _ACTION_CALLBACK_PREFIXES,
)
from ecom_ops.bot.callback_registry import (
    WPREVIEW_HANDLER_PREFIXES as _WPREVIEW_HANDLER_PREFIXES,
)
from ecom_ops.bot.callback_registry import (
    is_cancel_callback as _is_cancel_callback,
)
from ecom_ops.bot.catalog import execute_page_update, execute_product_update
from ecom_ops.bot.chat_agent import _accepts_kwarg, _provenance
from ecom_ops.bot.dialog_actions import (
    PendingAction,
    execute_case_regenerate,
    execute_order_status,
    execute_product_desc,
)
from ecom_ops.bot.dialog_state import build_task_scratchpad
from ecom_ops.bot.progress_events import ProgressCallback, ProgressEvent, emit_progress
from ecom_ops.bot.quick_replies import (
    QUICK_REPLIES_TTL_SECONDS,
    QuickReplyOption,
    QuickReplySet,
    sanitize_reply_text,
)
from ecom_ops.bot.recovery import FOOTER_UNKNOWN_CALLBACK, with_recovery
from ecom_ops.bot.reply import (
    ActionButton,
    ActionMarkup,
    BotReply,
    _clip_utf8_bytes,
    actions_to_telegram_markup,
    as_reply,
    bot_reply,
    order_status_confirm_actions,
    product_desc_confirm_actions,
    proposal_confirm_actions,
    telegram_markup_to_actions,
    yes_no_actions,
)
from ecom_ops.bot.site_content import (
    execute_plugin_status,
    execute_post_update,
    execute_site_update,
)
from ecom_ops.bot.telegram_oauth import handle_oauth_callback_query
from ecom_ops.bot.wp_handlers import (
    handle_wpfile_callback,
    handle_wpreview_callback,
    handle_wprollback_callback,
)
from ecom_ops.bot.wp_session import drop_review_hash as _drop_review_hash
from ecom_ops.bot.wp_session import with_review_hashes as _with_review_hashes
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.research import get_research_service
from ecom_ops.research.models import RESEARCH_ID_RE
from ecom_ops.research.sanitizer import sanitize_untrusted_text
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.direct_write_policy import COMMERCIAL_PRODUCT_FIELDS
from ecom_ops.wp_ops.pii import contains_real_pii

log = logging.getLogger(__name__)

_FILE_PLAN_ID = re.compile(r"fe-[a-f0-9]{12}")
_REVIEW_PLAN_ID = re.compile(r"wr-[a-f0-9]{12}")
_BOUND_LEGACY_CALLBACK_RE = re.compile(
    r"^(?:order:set:([^:]+):[^:]+(?::[0-9a-f]{12})?|cases:approve:([^:]+)(?::[0-9a-f]{12})?|product:desc:([^:]+):[01](?::[0-9a-f]{12})?)$",
    re.I,
)
_PROPOSAL_YES_RE = re.compile(r"^proposal:yes:(pr-[0-9a-f]{12})$", re.I)
_PROPOSAL_NO_RE = re.compile(r"^proposal:no:(pr-[0-9a-f]{12})$", re.I)
_QUICK_REPLY_ID_RE = re.compile(r"^qr-[0-9a-f]{12}$", re.I)
_QUICK_REPLY_CB_RE = re.compile(r"^qr:(qr-[0-9a-f]{12}):([123])$", re.I)
_MAX_QUICK_REPLY_SESSION_CACHE = 4

_ACTION_PLAN_RE = re.compile(r"\b((?:wr|fe)-[a-f0-9]{12})\b", re.I)
_ACTION_ERR_CLASS_RE = re.compile(r"\(([A-Z][A-Za-z0-9_]{2,48})\)")
_ACTION_FAIL_MARKERS = (
    "misslyckades",
    "skrevs inte",
    "skapades inte",
    "registrerades inte",
    "kunde inte",
    "ingen ändring utfördes",
    "saknar behörighet",
    "kräver oscar",
    "kräver mänsklig",
    "spärrad",
    "redan hanterat",
    "hittades inte",
    "ogiltig",
    "inaktuell",
    "okänd knapp",
    "utgånget",
    "avbröts (",
    "stoppades",
    "❌ fel",
)

_PENDING_PROGRESS_LABELS: dict[str, tuple[str, str, str]] = {
    "order_status": ("Orderstatus", "Uppdaterar orderstatus i Woo", "Orderstatus uppdaterad"),
    "product_desc": ("Produktbeskrivning", "Genererar produktbeskrivning", "Produktbeskrivning klar"),
    "product_update": ("Produktuppdatering", "Uppdaterar produkt i Woo", "Produkt uppdaterad"),
    "page_update": ("Siduppdatering", "Uppdaterar sida i WordPress", "Sida uppdaterad"),
    "post_update": ("Inläggsuppdatering", "Uppdaterar inlägg i WordPress", "Inlägg uppdaterat"),
    "site_update": ("Sajtinställningar", "Uppdaterar sajtinställningar", "Sajtinställningar uppdaterade"),
    "plugin_status": ("WordPress-plugin", "Ändrar plugin-status", "Plugin-status uppdaterad"),
    "case_regenerate": ("Ärendeutkast", "Skapar nytt svarsutkast", "Nytt utkast sparat"),
}

_UNSET = object()
_ORIG_TIME = time
_ORIG_PROVENANCE = _provenance
_ORIG_EMIT_PROGRESS = emit_progress
_ORIG_WITH_RECOVERY = with_recovery
_ORIG_AS_REPLY = as_reply
_ORIG_BOT_REPLY = bot_reply
_ORIG_ORDER_STATUS_CONFIRM_ACTIONS = order_status_confirm_actions
_ORIG_PRODUCT_DESC_CONFIRM_ACTIONS = product_desc_confirm_actions
_ORIG_PROPOSAL_CONFIRM_ACTIONS = proposal_confirm_actions
_ORIG_TELEGRAM_MARKUP_TO_ACTIONS = telegram_markup_to_actions
_ORIG_YES_NO_ACTIONS = yes_no_actions
_ORIG_EXECUTE_ORDER_STATUS = execute_order_status
_ORIG_EXECUTE_PRODUCT_DESC = execute_product_desc
_ORIG_EXECUTE_PRODUCT_UPDATE = execute_product_update
_ORIG_EXECUTE_PAGE_UPDATE = execute_page_update
_ORIG_EXECUTE_POST_UPDATE = execute_post_update
_ORIG_EXECUTE_SITE_UPDATE = execute_site_update
_ORIG_EXECUTE_PLUGIN_STATUS = execute_plugin_status
_ORIG_EXECUTE_CASE_REGENERATE = execute_case_regenerate
_ORIG_HANDLE_WPFILE_CALLBACK = handle_wpfile_callback
_ORIG_HANDLE_WPREVIEW_CALLBACK = handle_wpreview_callback
_ORIG_HANDLE_OAUTH_CALLBACK_QUERY = handle_oauth_callback_query
_ORIG_DROP_REVIEW_HASH = _drop_review_hash
_ORIG_WITH_REVIEW_HASHES = _with_review_hashes
_ORIG_RESOLVE_ACTOR = resolve_actor
_ORIG_REQUIRE_PERMISSION = require_permission
_ORIG_GET_RESEARCH_SERVICE = get_research_service
_ORIG_PENDING_ACTION = PendingAction
_ORIG_BOT_REPLY_CLS = BotReply
_ORIG_FILE_PLAN_ID = _FILE_PLAN_ID
_ORIG_REVIEW_PLAN_ID = _REVIEW_PLAN_ID
_ORIG_BOUND_LEGACY_CALLBACK_RE = _BOUND_LEGACY_CALLBACK_RE
_ORIG_PROPOSAL_YES_RE = _PROPOSAL_YES_RE
_ORIG_PROPOSAL_NO_RE = _PROPOSAL_NO_RE
_ORIG_PENDING_PROGRESS_LABELS = _PENDING_PROGRESS_LABELS
_ORIG_FOOTER_UNKNOWN_CALLBACK = FOOTER_UNKNOWN_CALLBACK
_ORIG_RESEARCH_ID_RE = RESEARCH_ID_RE


def _resolve_handler_attr(name: str, local_val: Any, orig_val: Any = _UNSET) -> Any:
    """Prefer a monkeypatched attribute on ``ecom_ops.bot.handlers`` when patched."""
    mod = sys.modules.get("ecom_ops.bot.handlers")
    if mod is not None and hasattr(mod, name):
        mod_val = getattr(mod, name)
        if orig_val is _UNSET or mod_val is not orig_val:
            return mod_val
    return local_val


class CallbacksMixin:
    """Callback routing, inline button confirms, pending actions, and escalations."""

    def _pending_allowed(self, actor: Actor, pending: PendingAction) -> bool:
        if pending.kind == "order_status":
            return actor.has(Permission.ORDER_STATUS_UPDATE)
        if pending.kind == "product_desc":
            return actor.has(Permission.PRODUCT_DESC_WRITE)
        if pending.kind == "product_update":
            if not actor.has(Permission.PRODUCT_DESC_WRITE):
                return False
            fields = pending.payload.get("fields")
            if isinstance(fields, dict) and (set(fields.keys()) & COMMERCIAL_PRODUCT_FIELDS):
                return actor.has(Permission.ORDER_STATUS_UPDATE)
            return True
        if pending.kind == "page_update":
            return actor.has(Permission.WP_OPS_OPERATE)
        if pending.kind in {"post_update", "site_update"}:
            return actor.has(Permission.WP_OPS_OPERATE)
        if pending.kind == "plugin_status":
            return actor.has(Permission.WP_OPS_ADMIN)
        if pending.kind == "case_regenerate":
            return actor.has(Permission.CASE_REPLY)
        return True

    def _deny_pending_reply(self, pending: PendingAction) -> str:
        if pending.kind == "order_status":
            return (
                "Orderstatus-ändring kräver operator eller Oscar "
                "(Jonatan har CASE_REPLY men inte order write)."
            )
        if pending.kind in {"product_desc", "product_update"}:
            return (
                "Produktändring kräver operator eller Oscar "
                "(Jonatan har inte PRODUCT_DESC_WRITE)."
            )
        if pending.kind == "page_update":
            return (
                "Sidändring kräver operator eller Oscar "
                "(Jonatan har inte WP_OPS_OPERATE)."
            )
        if pending.kind == "post_update":
            return (
                "Inläggsändring kräver operator eller Oscar "
                "(Jonatan har inte WP_OPS_OPERATE)."
            )
        if pending.kind == "site_update":
            return (
                "Sajttitel och tagline kräver operator eller Oscar "
                "(Jonatan har inte WP_OPS_OPERATE)."
            )
        if pending.kind == "plugin_status":
            return "Plugin på eller av kräver Oscar (WP_OPS_ADMIN)."
        return "Du saknar behörighet för den här åtgärden."

    def _persist_review_hashes(
        self, chat_id: str | int, session: dict[str, Any]
    ) -> None:
        remaining = session.get("wp_review_hashes")
        if isinstance(remaining, dict) and remaining:
            self._update_session_atomic(
                chat_id,
                session_updates={"wp_review_hashes": dict(remaining)},
            )
        else:
            self._update_session_atomic(
                chat_id,
                pop_session_keys=("wp_review_hashes",),
            )

    def _bind_actions_in_reply(
        self,
        chat_id: str | int,
        reply: BotReply,
        *,
        actor: str | None = None,
        domain: str | None = None,
    ) -> BotReply:
        """Bind action callbacks with per-render tokens to actor, channel, domain, target, and hash."""
        if self.proposal_store is None or not hasattr(
            self.proposal_store, "bind_callback_proposal"
        ):
            return reply
        to_actions = _resolve_handler_attr(
            "telegram_markup_to_actions",
            telegram_markup_to_actions,
            _ORIG_TELEGRAM_MARKUP_TO_ACTIONS,
        )
        bound_re = _resolve_handler_attr(
            "_BOUND_LEGACY_CALLBACK_RE",
            _BOUND_LEGACY_CALLBACK_RE,
            _ORIG_BOUND_LEGACY_CALLBACK_RE,
        )
        actions = reply.actions
        if actions is None and reply.reply_markup:
            actions = to_actions(reply.reply_markup)
        if actions is None:
            return reply
        resolved_actor = actor
        if not resolved_actor:
            try:
                resolved_actor = self._resolve_actor(chat_id)
            except (TelegramActorDenied, ChannelActorDenied):
                return reply
        pinned_domain = (
            domain if domain is not None else self._session_market(chat_id)
        )
        reply_meta = getattr(reply, "meta", None)
        allow_case_approve = not (
            isinstance(reply_meta, dict) and reply_meta.get("allow_case_approve") is False
        )
        new_rows: list[list[ActionButton]] = []
        changed = False
        for row in actions.rows:
            new_row: list[ActionButton] = []
            for btn in row:
                cb_data = str(btn.payload or "").strip()
                if not cb_data:
                    new_row.append(btn)
                    continue
                match = bound_re.fullmatch(cb_data)
                if not match:
                    new_row.append(btn)
                    continue
                parts = cb_data.split(":")
                cb_lower = cb_data.lower()
                if cb_lower.startswith("cases:approve:") and not allow_case_approve:
                    changed = True
                    continue
                tok = secrets.token_hex(6)
                target_id = next((g for g in match.groups() if g), "")
                tokenized_cb = cb_data
                sup_prefix: str | None = None
                bound_payload: dict[str, Any] = {
                    "domain": pinned_domain,
                    "target_id": target_id,
                    "channel": str(getattr(self, "channel", "telegram") or "telegram"),
                    "chat_id": str(chat_id),
                }
                if cb_lower.startswith("cases:approve:") and len(parts) >= 3:
                    id8 = parts[2].strip()
                    base_cb = f"cases:approve:{id8}"
                    tokenized_cb = f"cases:approve:{id8}:{tok}"
                    sup_prefix = f"cases:approve:{id8}:"
                    bound_payload["base_callback"] = base_cb
                    bound_payload["callback"] = tokenized_cb
                    bound_payload["target_id"] = id8
                    if target_id:
                        try:
                            from ecom_ops.bot.openclaw_commands import (
                                MAX_CHAT_APPROVAL_DRAFT_CHARS,
                            )
                            from ecom_ops.cases.store import CaseStore

                            cstore = CaseStore()
                            case_obj = (
                                cstore.resolve_id_prefix(target_id)
                                or cstore.get(target_id)
                            )
                            draft_str = str(
                                getattr(case_obj, "draft_reply", "") or ""
                            )
                            if (
                                case_obj is not None
                                and len(draft_str) > MAX_CHAT_APPROVAL_DRAFT_CHARS
                            ):
                                changed = True
                                continue
                            if case_obj is not None and draft_str.strip():
                                target_id = case_obj.id
                                bound_payload["target_id"] = case_obj.id
                                bound_payload["case_id"] = case_obj.id
                                snap = cstore.approval_snapshot(case_obj.id)
                                if (
                                    snap is None
                                    or cstore.validate_approval_snapshot(
                                        case_obj.id, actor=resolved_actor
                                    )
                                    != ""
                                ):
                                    snap = cstore.record_approval_snapshot(
                                        case_obj.id,
                                        actor=resolved_actor,
                                        ttl_seconds=1800,
                                    )
                                if snap:
                                    bound_payload["draft_sha256"] = snap["draft_sha256"]
                                    bound_payload["inbound_id"] = snap["inbound_id"]
                                    bound_payload["recipient"] = snap["recipient"]
                                    bound_payload["mailbox_id"] = snap["mailbox_id"]
                                    bound_payload["approval_nonce"] = snap["nonce"]
                        except Exception as exc:
                            log.debug(
                                "Case snapshot binding skipped for %s (%s)",
                                cb_data,
                                type(exc).__name__,
                            )
                elif cb_lower.startswith("order:set:") and len(parts) >= 4:
                    oid = parts[2].strip()
                    st = parts[3].strip()
                    max_st_bytes = max(
                        1, 64 - len(f"order:set:{oid}::{tok}".encode())
                    )
                    clipped_st = _clip_utf8_bytes(st, max_st_bytes)
                    tokenized_cb = f"order:set:{oid}:{clipped_st}:{tok}"
                    bound_payload["base_callback"] = f"order:set:{oid}:{st}"
                    bound_payload["callback"] = tokenized_cb
                    bound_payload["order_id"] = oid
                    bound_payload["status"] = st
                    bound_payload["target_id"] = oid
                elif cb_lower.startswith("product:desc:") and len(parts) >= 4:
                    pid = parts[2].strip()
                    flag = parts[3].strip()
                    tokenized_cb = f"product:desc:{pid}:{flag}:{tok}"
                    bound_payload["base_callback"] = f"product:desc:{pid}:{flag}"
                    bound_payload["callback"] = tokenized_cb
                    bound_payload["product_id"] = pid
                    bound_payload["publish"] = flag == "1"
                    bound_payload["target_id"] = pid
                else:
                    bound_payload["callback"] = tokenized_cb

                self.proposal_store.bind_callback_proposal(
                    chat_id,
                    tokenized_cb,
                    actor=resolved_actor,
                    domain=pinned_domain,
                    target_id=target_id,
                    payload=bound_payload,
                    ttl_seconds=1800,
                    supersede_prefix=sup_prefix,
                )
                if tokenized_cb != cb_data:
                    changed = True
                new_row.append(ActionButton(label=btn.label, payload=tokenized_cb))
            if new_row:
                new_rows.append(new_row)
        if not changed:
            return reply
        new_actions = ActionMarkup(rows=new_rows) if new_rows else None
        new_markup = actions_to_telegram_markup(new_actions) if new_actions else None
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        return reply_cls(
            text=reply.text,
            actions=new_actions,
            reply_markup=new_markup,
            needs_typing=getattr(reply, "needs_typing", False),
            attachments=getattr(reply, "attachments", ()),
            degraded_reason=getattr(reply, "degraded_reason", ""),
            meta=dict(reply_meta or {}),
        )

    def _consume_bound_legacy_callback(
        self,
        chat_id: str | int,
        raw: str,
        *,
        actor: str,
    ) -> tuple[BotReply | None, dict[str, Any] | None]:
        """Verify and atomically consume a bound legacy callback if stored."""
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        if self.proposal_store is None or not hasattr(
            self.proposal_store, "consume_callback_proposal"
        ):
            return None, None
        status, bound = self.proposal_store.consume_callback_proposal(
            chat_id,
            raw,
            actor=actor,
            channel=str(getattr(self, "channel", "telegram") or "telegram"),
        )
        if status == "unbound":
            return (
                reply_cls(
                    text="Bekräftelsen saknas eller har löpt ut. Skapa ett nytt förslag vid behov."
                ),
                None,
            )
        if status == "already_used":
            return (
                reply_cls(
                    text="Knappen är redan använd eller förbrukad. Skapa ett nytt förslag vid behov."
                ),
                None,
            )
        if status == "expired":
            return (
                reply_cls(
                    text="Bekräftelsen har gått ut. Skapa ett nytt förslag vid behov."
                ),
                None,
            )
        if status == "wrong_actor":
            return (
                reply_cls(
                    text="Knappen tillhör en annan användare. Ingen ändring utfördes."
                ),
                None,
            )
        if status == "wrong_channel":
            return (
                reply_cls(
                    text="Knappen tillhör en annan kanal. Ingen ändring utfördes."
                ),
                None,
            )
        return None, bound

    def _pin_review_hashes(
        self,
        chat_id: str | int,
        session: dict[str, Any],
        *,
        actor: str,
        plan: dict[str, Any],
    ) -> None:
        with_hashes = _resolve_handler_attr(
            "_with_review_hashes", _with_review_hashes, _ORIG_WITH_REVIEW_HASHES
        )
        review_plan_re = _resolve_handler_attr(
            "_REVIEW_PLAN_ID", _REVIEW_PLAN_ID, _ORIG_REVIEW_PLAN_ID
        )
        with_hashes(session, actor=actor, plan=plan)
        plan_id = str(plan.get("plan_id") or "")
        site_id = str(plan.get("site_id") or "")
        base_sha = str(plan.get("base_sha256") or "")
        work_sha = str(plan.get("work_sha256") or "")
        if (
            self.proposal_store is not None
            and hasattr(self.proposal_store, "pin_review_hashes")
            and review_plan_re.fullmatch(plan_id)
            and site_id
            and base_sha
            and work_sha
        ):
            self.proposal_store.pin_review_hashes(
                chat_id,
                actor=actor,
                site_id=site_id,
                plan_id=plan_id,
                base_sha256=base_sha,
                work_sha256=work_sha,
            )

    def _clear_review_tracking(
        self,
        chat_id: str | int,
        session: dict[str, Any],
        plan_id: str,
    ) -> None:
        review_plan_re = _resolve_handler_attr(
            "_REVIEW_PLAN_ID", _REVIEW_PLAN_ID, _ORIG_REVIEW_PLAN_ID
        )
        drop_hash = _resolve_handler_attr(
            "_drop_review_hash", _drop_review_hash, _ORIG_DROP_REVIEW_HASH
        )
        if (
            self.proposal_store is not None
            and hasattr(self.proposal_store, "drop_pinned_review_hashes")
            and review_plan_re.fullmatch(plan_id)
        ):
            self.proposal_store.drop_pinned_review_hashes(chat_id, plan_id)
        pop_keys = ["active_wp_review"] if "active_wp_review" in session else []
        updates: dict[str, Any] = {}
        if drop_hash(session, plan_id):
            remaining = session.get("wp_review_hashes")
            if isinstance(remaining, dict) and remaining:
                updates["wp_review_hashes"] = dict(remaining)
            else:
                pop_keys.append("wp_review_hashes")
        if updates or pop_keys:
            self._update_session_atomic(
                chat_id,
                session_updates=updates or None,
                pop_session_keys=pop_keys,
            )

    def handle_callback(
        self,
        chat_id: str | int,
        data: str,
        *,
        on_progress: ProgressCallback | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
        on_stream_clear: Callable[[], None] | None = None,
        on_phase_change: Callable[[dict[str, Any]], None] | None = None,
        on_checkpoint: Callable[[], list[str]] | None = None,
        task_id: str | None = None,
    ) -> BotReply:
        if not self._peer_allowed(chat_id):
            return self._deny_allowlist()
        try:
            actor = self._resolve_actor(chat_id)
        except (TelegramActorDenied, ChannelActorDenied):
            return self._deny_actor()
        self._clear_mismatched_wp_context(chat_id, actor)
        raw = (data or "").strip()

        clarify_reply = self._handle_clarify_callback(
            chat_id,
            raw,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
        )
        if clarify_reply is not None:
            return clarify_reply

        qr_reply = self._handle_quick_reply_callback(
            chat_id,
            actor,
            raw,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
        )
        if qr_reply is not None:
            return qr_reply

        reply = self._dispatch_non_clarify_callback(
            chat_id,
            actor,
            raw,
            on_progress=on_progress,
        )
        self._record_action_callback_outcome(chat_id, raw, reply)
        return reply

    def _record_action_callback_outcome(
        self,
        chat_id: str | int,
        raw: str,
        reply: BotReply,
    ) -> None:
        """Persist bounded, zero-PII callback outcomes to session, scratchpad, and history."""
        if self.store is None:
            return
        low_raw = (raw or "").strip().lower()
        if not low_raw.startswith(_ACTION_CALLBACK_PREFIXES):
            return
        try:
            prev = self.store.get(chat_id) or {}
        except Exception:
            return
        session = dict(prev.get("session") or {})
        parts = low_raw.split(":")
        if parts[0] in {"wpreview", "wprollback", "wpfile", "proposal", "cases", "order", "product"} and len(parts) >= 2:
            action_name = f"{parts[0]}:{parts[1]}"
        else:
            action_name = low_raw[:48]

        plan_m = _ACTION_PLAN_RE.search(low_raw) or _ACTION_PLAN_RE.search(reply.text or "")
        plan_id = plan_m.group(1).lower() if plan_m else ""
        active_rev = session.get("active_wp_review") if isinstance(session.get("active_wp_review"), dict) else {}
        if not plan_id and parts[0] == "wpreview":
            cand_pid = str(active_rev.get("latest_plan_id") or "").strip().lower()
            if _REVIEW_PLAN_ID.fullmatch(cand_pid):
                plan_id = cand_pid

        wp_ctx = session.get("wp_ops_context") if isinstance(session.get("wp_ops_context"), dict) else {}
        site_id = str(active_rev.get("site_id") or wp_ctx.get("site_id") or "").strip().lower()[:32]
        if plan_id and not site_id and plan_id.startswith("wr-"):
            try:
                from ecom_ops.wp_ops.review.plans import ReviewPlans

                plan_row = ReviewPlans().get(plan_id)
                if isinstance(plan_row, dict):
                    site_id = str(plan_row.get("site_id") or "").strip().lower()[:32]
            except Exception as exc:
                log.debug("callback site lookup skipped for %s (%s)", plan_id, type(exc).__name__)

        raw_text = str(reply.text or "")
        safe_text = redact_secret_text(raw_text)
        safe_text = sanitize_untrusted_text(safe_text, max_chars=240)
        safe_text = " ".join(safe_text.split())
        if contains_real_pii(safe_text):
            safe_text = ""

        explicit_err = str(getattr(reply, "error_class", "") or "").strip()
        err_m = _ACTION_ERR_CLASS_RE.search(raw_text)
        error_class = explicit_err or (err_m.group(1) if err_m else "")

        explicit_ok = getattr(reply, "action_ok", None)
        low_text = raw_text.lower()
        is_cancel_btn = _is_cancel_callback(raw)
        if isinstance(explicit_ok, bool):
            is_ok = explicit_ok
        elif error_class or any(marker in low_text for marker in _ACTION_FAIL_MARKERS):
            # "Avvisades ... och återfördes till sandlådan" for stg_no is a normal workflow outcome, not an error.
            if action_name == "wpreview:stg_no" and "återfördes till sandlådan" in low_text:
                is_ok = True
                error_class = ""
            elif action_name == "wpreview:cno" and "registrerades: avvisad" in low_text:
                is_ok = True
                error_class = ""
            else:
                is_ok = False
        elif is_cancel_btn and "avbrutet" in low_text:
            is_ok = True
        else:
            is_ok = True

        if not safe_text:
            safe_text = f"{action_name} ({error_class or ('ok' if is_ok else 'failed')})"

        batch_id = str(getattr(reply, "partial_batch_id", "") or "").strip()[:64]
        outcome = {
            "action": action_name[:48],
            "plan_id": plan_id,
            "site_id": site_id,
            "batch_id": batch_id,
            "ok": bool(is_ok),
            "error_class": error_class[:64],
            "message": safe_text[:240],
            "timestamp": datetime.now(UTC).isoformat(),
        }
        prior_recent = session.get("recent_action_outcomes")
        recent_list = (
            [dict(item) for item in prior_recent if isinstance(item, dict)]
            if isinstance(prior_recent, list)
            else []
        )
        recent_list.append(outcome)

        session_updates: dict[str, Any] = {
            "last_action_outcome": outcome,
            "recent_action_outcomes": recent_list[-5:],
        }
        existing_pad = session.get("task_scratchpad")
        if isinstance(existing_pad, dict) or plan_id:
            pad_summary = (f"{error_class}: {safe_text}" if error_class else safe_text)[:120]
            updated_pad = build_task_scratchpad(
                plan_id=plan_id or None,
                site_id=site_id or None,
                attempts_log=[
                    {
                        "step": action_name[:48],
                        "summary": pad_summary,
                        "outcome": "ok" if is_ok else "failed",
                    }
                ],
                prior=existing_pad if isinstance(existing_pad, dict) else None,
            )
            session_updates["task_scratchpad"] = updated_pad

        hist_prefix = f"[Knappåtgärd {action_name}" + (f" ({plan_id})" if plan_id else "") + "]"
        hist_msg = {"role": "assistant", "content": f"{hist_prefix} {safe_text}"[:500]}

        try:
            if hasattr(self.store, "append_turn_atomic"):
                self.store.append_turn_atomic(
                    chat_id,
                    new_messages=[hist_msg],
                    session_updates=session_updates,
                )
            elif hasattr(self.store, "update_atomic"):
                def _mut(cur: dict[str, Any]) -> dict[str, Any]:
                    msgs = list(cur.get("messages") or [])
                    msgs.append(hist_msg)
                    sess = dict(cur.get("session") or {})
                    sess.update(session_updates)
                    cur["messages"] = msgs[-30:]
                    cur["session"] = sess
                    return cur

                self.store.update_atomic(chat_id, _mut)
            else:
                msgs = list(prev.get("messages") or [])
                msgs.append(hist_msg)
                sess = dict(session)
                sess.update(session_updates)
                updated = dict(prev)
                updated["messages"] = msgs[-30:]
                updated["session"] = sess
                self.store.set(chat_id, updated)
        except Exception as exc:
            log.debug("callback outcome persistence skipped (%s)", type(exc).__name__)

    def _dispatch_non_clarify_callback(
        self,
        chat_id: str | int,
        actor: str,
        raw: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        recover = _resolve_handler_attr("with_recovery", with_recovery, _ORIG_WITH_RECOVERY)
        to_reply = _resolve_handler_attr("as_reply", as_reply, _ORIG_AS_REPLY)
        footer_unknown = _resolve_handler_attr(
            "FOOTER_UNKNOWN_CALLBACK",
            FOOTER_UNKNOWN_CALLBACK,
            _ORIG_FOOTER_UNKNOWN_CALLBACK,
        )
        pending_cls = _resolve_handler_attr(
            "PendingAction", PendingAction, _ORIG_PENDING_ACTION
        )
        prop_yes_re = _resolve_handler_attr(
            "_PROPOSAL_YES_RE", _PROPOSAL_YES_RE, _ORIG_PROPOSAL_YES_RE
        )
        prop_no_re = _resolve_handler_attr(
            "_PROPOSAL_NO_RE", _PROPOSAL_NO_RE, _ORIG_PROPOSAL_NO_RE
        )

        prop_yes = prop_yes_re.fullmatch(raw)
        if prop_yes:
            proposal_id = prop_yes.group(1).lower()
            if self.proposal_store is None:
                return reply_cls(
                    text=recover(
                        "Förslagslagring är inte aktiverad.",
                        footer=footer_unknown,
                    )
                )
            prop = self.proposal_store.consume_proposal(proposal_id, chat_id=chat_id)
            if prop is None:
                return reply_cls(
                    text="Förslaget är redan hanterat eller utgånget. Ingen ändring utfördes."
                )
            if str(prop.get("kind") or "") == "escalate":
                payload = dict(prop.get("payload") or {})
                return to_reply(
                    self._execute_escalate(
                        chat_id,
                        message=str(payload.get("message") or ""),
                        draft=str(payload.get("reply") or ""),
                        proposal_id=proposal_id,
                        on_progress=on_progress,
                    )
                )
            pending = pending_cls.from_dict(prop.get("payload"))
            if pending is None:
                return reply_cls(text="Ogiltigt förslag. Ingen ändring utfördes.")
            if prop.get("domain") and not pending.payload.get("domain"):
                pending.payload["domain"] = str(prop["domain"])
            if prop.get("site_id") and not pending.payload.get("site_id"):
                pending.payload["site_id"] = str(prop["site_id"])
            return self._exec_pending(
                chat_id,
                pending,
                on_progress=on_progress,
                proposal_id=proposal_id,
            )

        prop_no = prop_no_re.fullmatch(raw)
        if prop_no:
            proposal_id = prop_no.group(1).lower()
            if self.proposal_store is not None:
                self.proposal_store.cancel_proposal(proposal_id, chat_id=chat_id)
            self._clear_pending(chat_id, proposal_id=proposal_id)
            return reply_cls(text="Avbrutet — ingen ändring utförd.")

        if raw == "escalate:yes":
            return to_reply(
                self._confirm_escalate(chat_id, yes=True, on_progress=on_progress)
            )
        if raw == "escalate:no":
            return to_reply(self._confirm_escalate(chat_id, yes=False))
        if raw == "cases:list":
            return to_reply(
                self._dispatch_oc_with_progress(
                    chat_id, "/cases list", on_progress=on_progress
                )
                or recover("Kunde inte lista ärenden.")
            )
        if raw.startswith("cases:show:"):
            id8 = raw.split(":", 2)[2].strip()
            self._touch_session_case(chat_id, id8)
            show_reply = to_reply(
                self._dispatch_oc_with_progress(
                    chat_id, f"/cases show {id8}", on_progress=on_progress
                )
                or recover(f"Hittade inte {id8}.")
            )
            return self._bind_actions_in_reply(chat_id, show_reply, actor=actor)
        if raw.startswith("cases:approve:"):
            blocked = self._mutations_blocked_reply()
            if blocked:
                return blocked
            parts = raw.split(":")
            if len(parts) < 3 or (self.proposal_store is not None and len(parts) < 4):
                return reply_cls(
                    text="Bekräftelsen saknar giltig versionsreferens. Öppna ärendet igen med /cases show."
                )
            err_reply, bound = self._consume_bound_legacy_callback(
                chat_id, raw, actor=actor
            )
            if err_reply is not None:
                return err_reply
            bound_payload = (
                dict(bound.get("payload") or {}) if isinstance(bound, dict) else {}
            )
            pinned_target = str(bound_payload.get("target_id") or "").strip()
            id8 = pinned_target or parts[2].strip()
            from ecom_ops.bot.openclaw_commands import (
                reset_pinned_case_approval,
                set_pinned_case_approval,
            )

            pin_arg: dict[str, Any] | None = None
            if bound is not None:
                pin_arg = (
                    bound_payload
                    if bound_payload.get("draft_sha256")
                    else {
                        "case_id": bound_payload.get("case_id") or id8,
                        "target_id": id8,
                        "draft_sha256": "__unbound_draft__",
                    }
                )
            pin_token = set_pinned_case_approval(pin_arg)
            try:
                approve_reply = to_reply(
                    self._dispatch_oc_with_progress(
                        chat_id,
                        f"/cases approve {id8}",
                        on_progress=on_progress,
                    )
                    or recover("Kunde inte godkänna.")
                )
            finally:
                reset_pinned_case_approval(pin_token)
            return self._bind_actions_in_reply(chat_id, approve_reply, actor=actor)
        if raw.startswith("cases:regen:"):
            id8 = raw.split(":", 2)[2].strip()
            return self._exec_pending(
                chat_id,
                pending_cls(kind="case_regenerate", payload={"case_id": id8}),
                on_progress=on_progress,
            )
        if raw.startswith("order:set:"):
            blocked = self._mutations_blocked_reply()
            if blocked:
                return blocked
            # order:set:{oid}:{status}[:{token}]
            parts = raw.split(":")
            if len(parts) >= 4:
                err_reply, bound = self._consume_bound_legacy_callback(
                    chat_id, raw, actor=actor
                )
                if err_reply is not None:
                    return err_reply
                if isinstance(bound, dict):
                    b_payload = dict(bound.get("payload") or {})
                    oid = str(b_payload.get("order_id") or bound.get("target_id") or parts[2])
                    status = str(b_payload.get("status") or parts[3])
                    domain = bound.get("domain") or b_payload.get("domain")
                else:
                    oid, status = parts[2], parts[3]
                    domain = self._session_market(chat_id)
                return self._exec_pending(
                    chat_id,
                    pending_cls(
                        kind="order_status",
                        payload={
                            "order_id": oid,
                            "status": status,
                            "domain": domain,
                        },
                    ),
                    on_progress=on_progress,
                )
        if raw == "order:cancel":
            self._clear_pending(chat_id)
            return reply_cls(text="Avbrutet — ingen orderstatus ändrad.")
        if raw.startswith("product:desc:"):
            blocked = self._mutations_blocked_reply()
            if blocked:
                return blocked
            parts = raw.split(":")
            # product:desc:{pid}:{publish_flag}[:{token}]
            if len(parts) >= 4:
                err_reply, bound = self._consume_bound_legacy_callback(
                    chat_id, raw, actor=actor
                )
                if err_reply is not None:
                    return err_reply
                pid, flag = parts[2], parts[3]
                if isinstance(bound, dict):
                    b_payload = dict(bound.get("payload") or {})
                    pinned_target = str(b_payload.get("target_id") or "").strip()
                    resolved_pid = pinned_target or (pid if pid != "0" else "")
                    pinned_domain = bound.get("domain") or b_payload.get("domain")
                    publish_flag = (
                        bool(b_payload["publish"])
                        if "publish" in b_payload
                        else (flag == "1")
                    )
                else:
                    resolved_pid = pid if pid != "0" else ""
                    pinned_domain = self._session_market(chat_id)
                    publish_flag = flag == "1"
                wp_ctx = ((self.store.get(chat_id) or {}).get("session") or {}).get(
                    "wp_ops_context"
                )
                ctx_site_id = (
                    str(wp_ctx.get("site_id") or "").strip()
                    if isinstance(wp_ctx, dict) and wp_ctx.get("site_id")
                    else None
                )
                return self._exec_pending(
                    chat_id,
                    pending_cls(
                        kind="product_desc",
                        payload={
                            "product_id": resolved_pid if resolved_pid != "0" else "",
                            "publish": publish_flag,
                            "language": "sv",
                            "domain": pinned_domain,
                            "site_id": ctx_site_id,
                        },
                    ),
                    on_progress=on_progress,
                )
        if raw == "product:cancel":
            self._clear_pending(chat_id)
            return reply_cls(text="Avbrutet — ingen produktbeskrivning genererad.")
        if raw == "wpfile:no" or raw.startswith(("wpfile:no:", "wpfile:stage:")):
            if raw.startswith("wpfile:stage:"):
                blocked = self._mutations_blocked_reply()
                if blocked:
                    return blocked
            wpfile_cb = _resolve_handler_attr(
                "handle_wpfile_callback",
                handle_wpfile_callback,
                _ORIG_HANDLE_WPFILE_CALLBACK,
            )
            return wpfile_cb(actor, raw, on_progress=on_progress)
        if raw == "wpreview:no" or raw.startswith(_WPREVIEW_HANDLER_PREFIXES):
            return self._handle_wpreview_callback(
                chat_id, actor, raw, on_progress=on_progress
            )
        if raw.startswith("wprollback:exec:"):
            return self._handle_wprollback_callback(
                chat_id, actor, raw, on_progress=on_progress
            )
        if raw == "action:yes":
            blocked = self._mutations_blocked_reply()
            if blocked:
                state = self.store.get(chat_id) or {}
                slots = dict(state.get("slots") or {})
                pending = pending_cls.from_dict(slots.get("pending"))
                if pending and pending.kind in {
                    "order_status",
                    "product_desc",
                    "product_update",
                    "page_update",
                    "post_update",
                    "site_update",
                    "plugin_status",
                }:
                    return blocked
            return self._confirm_pending_text(
                chat_id, yes=True, on_progress=on_progress
            )
        if raw == "action:no":
            return self._confirm_pending_text(chat_id, yes=False)
        if raw.startswith("oauth:"):
            oauth_cb = _resolve_handler_attr(
                "handle_oauth_callback_query",
                handle_oauth_callback_query,
                _ORIG_HANDLE_OAUTH_CALLBACK_QUERY,
            )
            oauth_reply = oauth_cb(chat_id, raw, channel=self.channel)
            if oauth_reply is not None:
                return oauth_reply
        if raw.startswith("mission:"):
            from ecom_ops.bot.callback_registry import parse_callback
            from ecom_ops.bot.mission_handlers import handle_mission_command

            parsed = parse_callback(raw)
            if parsed and parsed.spec.name == "mission_callback":
                return handle_mission_command(
                    self, chat_id, f"/uppdrag {parsed.action} {parsed.target_id}", actor=actor
                )
        if raw.startswith("research:"):
            return self._handle_research_callback(
                chat_id, actor, raw, on_progress=on_progress
            )
        return reply_cls(
            text=recover("Okänd knapp.", footer=footer_unknown)
        )

    def _clear_pending(
        self, chat_id: str | int, *, proposal_id: str | None = None
    ) -> None:
        prev = self.store.get(chat_id) or {}
        if proposal_id is not None:
            slots = dict(prev.get("slots") or {})
            stored_pid = str(slots.get("proposal_id") or "").strip().lower()
            if stored_pid and stored_pid != proposal_id.strip().lower():
                return
        session = dict(prev.get("session") or {})
        self._merge_state(
            chat_id,
            flow=None,
            step=None,
            slots={},
            session=session,
            messages=prev.get("messages"),
            tool_digest=prev.get("tool_digest"),
        )

    def _start_escalate_confirm(
        self,
        chat_id: str | int,
        message: str,
        *,
        task_id: str | None = None,
        prompt_text: str | None = None,
        attachments: tuple[str, ...] = (),
    ) -> BotReply:
        make_reply = _resolve_handler_attr("bot_reply", bot_reply, _ORIG_BOT_REPLY)
        prop_actions = _resolve_handler_attr(
            "proposal_confirm_actions",
            proposal_confirm_actions,
            _ORIG_PROPOSAL_CONFIRM_ACTIONS,
        )
        yn_actions = _resolve_handler_attr(
            "yes_no_actions", yes_no_actions, _ORIG_YES_NO_ACTIONS
        )
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        attachment_kwargs = {"attachments": attachments} if attachments else {}
        body = prompt_text or (
            "Eskalera till Oscar?\n\n"
            f"Meddelande: {message[:300]}\n\n"
            "Bekräfta med Ja/Nej."
        )
        if self.proposal_store is not None:
            domain = self._session_market(chat_id)
            wp_ctx = session.get("wp_ops_context")
            site_id = (
                str(wp_ctx.get("site_id")).strip()
                if isinstance(wp_ctx, dict) and wp_ctx.get("site_id")
                else None
            )
            prop = self.proposal_store.create_proposal(
                chat_id,
                kind="escalate",
                payload={"message": message[:500]},
                task_id=task_id,
                domain=domain,
                site_id=site_id,
            )
            proposal_id = str(prop.get("proposal_id") or "")
            self._merge_state(
                chat_id,
                flow="escalate_confirm",
                step="confirm",
                slots={"message": message[:500], "proposal_id": proposal_id},
                session=session,
                messages=prev.get("messages"),
                tool_digest=prev.get("tool_digest"),
            )
            return make_reply(
                body,
                actions=prop_actions(proposal_id),
                needs_typing=True,
                **attachment_kwargs,
            )
        self._merge_state(
            chat_id,
            flow="escalate_confirm",
            step="confirm",
            slots={"message": message[:500]},
            session=session,
            messages=prev.get("messages"),
            tool_digest=prev.get("tool_digest"),
        )
        return make_reply(
            body,
            actions=yn_actions(yes_data="escalate:yes", no_data="escalate:no"),
            needs_typing=True,
            **attachment_kwargs,
        )

    def _execute_escalate(
        self,
        chat_id: str | int,
        *,
        message: str,
        draft: str = "",
        proposal_id: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        try:
            actor = self._resolve_actor(chat_id)
        except (TelegramActorDenied, ChannelActorDenied):
            return (
                "Din chat saknar actor-mapping. "
                "Be Oscar uppdatera actor-map för kanalen."
            )
        prov_fn = _resolve_handler_attr("_provenance", _provenance, _ORIG_PROVENANCE)
        emit = _resolve_handler_attr("emit_progress", emit_progress, _ORIG_EMIT_PROGRESS)
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        prov = prov_fn()
        step_id = "action:escalate"
        emit(
            on_progress,
            ProgressEvent(
                step_id=step_id,
                tool="escalate",
                phase="started",
                label="Eskalering",
                detail="Skickar eskalering till Oscar",
                provenance=prov,
                legacy_text="Eskalerar till Oscar...",
            ),
        )
        t0 = time_mod.monotonic()
        try:
            ticket = self.escalation.escalate_critical(
                f"{self.channel} escalation by {actor}",
                details={
                    "channel": self.channel,
                    "chat_id": str(chat_id),
                    "actor": actor,
                    "message": message[:500],
                    "draft": draft[:500],
                },
            )
        except Exception:
            elapsed_ms = int((time_mod.monotonic() - t0) * 1000)
            emit(
                on_progress,
                ProgressEvent(
                    step_id=step_id,
                    tool="escalate",
                    phase="failed",
                    label="Eskalering",
                    outcome="eskalering misslyckades",
                    elapsed_ms=elapsed_ms,
                    provenance=prov,
                    legacy_text="Eskalering misslyckades.",
                ),
            )
            raise
        elapsed_ms = int((time_mod.monotonic() - t0) * 1000)
        emit(
            on_progress,
            ProgressEvent(
                step_id=step_id,
                tool="escalate",
                phase="completed",
                label="Eskalering",
                outcome="eskalerad till Oscar",
                elapsed_ms=elapsed_ms,
                provenance=prov,
                legacy_text="Eskalerat till Oscar.",
            ),
        )
        self._clear_pending(chat_id, proposal_id=proposal_id)
        return f"Eskalerat till Oscar. Ticket: {ticket.id}"

    def _confirm_escalate(
        self,
        chat_id: str | int,
        *,
        yes: bool,
        on_progress: ProgressCallback | None = None,
    ) -> str:
        state = self.store.get(chat_id) or {}
        slots = dict(state.get("slots") or {})
        session = dict(state.get("session") or {})
        if yes:
            return self._execute_escalate(
                chat_id,
                message=str(slots.get("message") or ""),
                draft=str(slots.get("reply") or ""),
                on_progress=on_progress,
            )
        self._merge_state(chat_id, flow=None, step=None, slots={}, session=session)
        return "Inte eskalerad. Fortsätt chatta — eller /cases · /help"

    def _actions_for_pending(
        self, pending: PendingAction | None, *, actor: Actor | None = None
    ) -> Any:
        yn_actions = _resolve_handler_attr(
            "yes_no_actions", yes_no_actions, _ORIG_YES_NO_ACTIONS
        )
        order_actions = _resolve_handler_attr(
            "order_status_confirm_actions",
            order_status_confirm_actions,
            _ORIG_ORDER_STATUS_CONFIRM_ACTIONS,
        )
        prod_actions = _resolve_handler_attr(
            "product_desc_confirm_actions",
            product_desc_confirm_actions,
            _ORIG_PRODUCT_DESC_CONFIRM_ACTIONS,
        )
        if not pending:
            return yn_actions(yes_data="action:yes", no_data="action:no")
        if actor is not None and not self._pending_allowed(actor, pending):
            return None
        if pending.kind == "order_status":
            return order_actions(
                str(pending.payload.get("order_id") or ""),
                str(pending.payload.get("status") or ""),
            )
        if pending.kind == "product_desc":
            return prod_actions(
                str(pending.payload.get("product_id") or "0"),
                publish=bool(pending.payload.get("publish")),
            )
        if pending.kind == "case_regenerate":
            id8 = str(pending.payload.get("case_id") or "")[:8]
            return yn_actions(yes_data=f"cases:regen:{id8}", no_data="action:no")
        return yn_actions(yes_data="action:yes", no_data="action:no")

    def _start_pending(
        self,
        chat_id: str | int,
        pending: PendingAction,
        text: str,
        *,
        actor: Actor,
        task_id: str | None = None,
        attachments: tuple[str, ...] = (),
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        make_reply = _resolve_handler_attr("bot_reply", bot_reply, _ORIG_BOT_REPLY)
        prop_actions = _resolve_handler_attr(
            "proposal_confirm_actions",
            proposal_confirm_actions,
            _ORIG_PROPOSAL_CONFIRM_ACTIONS,
        )
        pending_cls = _resolve_handler_attr(
            "PendingAction", PendingAction, _ORIG_PENDING_ACTION
        )
        if not self._pending_allowed(actor, pending):
            return reply_cls(text=f"{text}\n\n{self._deny_pending_reply(pending)}")
        attachment_kwargs = {"attachments": attachments} if attachments else {}
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        if pending.kind == "order_status" and pending.payload.get("order_id"):
            session["last_order_id"] = str(pending.payload["order_id"])
        if pending.kind == "case_regenerate" and pending.payload.get("case_id"):
            session["last_case_id8"] = str(pending.payload["case_id"])[:8]
        if pending.kind == "product_update" and pending.payload.get("product_id"):
            session["last_product_id"] = str(pending.payload["product_id"])
        if pending.kind == "page_update" and pending.payload.get("page_id"):
            session["last_page_id"] = str(pending.payload["page_id"])
        if pending.kind == "post_update" and pending.payload.get("post_id"):
            session["last_post_id"] = str(pending.payload["post_id"])

        prev_wp_ctx = session.get("wp_ops_context")
        origin_market = str(self._session_market(chat_id) or "").strip().lower()
        origin_site = (
            str(prev_wp_ctx.get("site_id") or "").strip().lower()
            if isinstance(prev_wp_ctx, dict) and prev_wp_ctx.get("site_id")
            else ""
        )
        raw_domain = pending.payload.get("domain") or self._session_market(chat_id)
        domain = str(raw_domain).strip() if raw_domain else None
        site_id = origin_site or None
        frozen_payload = dict(pending.payload)
        if domain and not frozen_payload.get("domain"):
            frozen_payload["domain"] = domain
        if site_id and not frozen_payload.get("site_id"):
            frozen_payload["site_id"] = site_id
        frozen_payload["_origin_market"] = origin_market
        frozen_payload["_origin_site_id"] = origin_site
        frozen_pending = pending_cls(kind=pending.kind, payload=frozen_payload)

        if self.proposal_store is not None:
            prop = self.proposal_store.create_proposal(
                chat_id,
                kind=pending.kind,
                payload=frozen_pending.to_dict(),
                task_id=task_id,
                domain=domain,
                site_id=site_id,
            )
            proposal_id = str(prop.get("proposal_id") or "")
            self._merge_state(
                chat_id,
                flow="pending_action",
                step="confirm",
                slots={
                    "pending": frozen_pending.to_dict(),
                    "proposal_id": proposal_id,
                    "prompt": text[:500],
                },
                session=session,
                messages=prev.get("messages"),
                tool_digest=prev.get("tool_digest"),
            )
            return make_reply(
                text,
                actions=prop_actions(proposal_id),
                needs_typing=True,
                **attachment_kwargs,
            )

        self._merge_state(
            chat_id,
            flow="pending_action",
            step="confirm",
            slots={"pending": frozen_pending.to_dict(), "prompt": text[:500]},
            session=session,
            messages=prev.get("messages"),
            tool_digest=prev.get("tool_digest"),
        )
        return self._bind_actions_in_reply(
            chat_id,
            make_reply(
                text,
                actions=self._actions_for_pending(frozen_pending, actor=actor),
                needs_typing=True,
                **attachment_kwargs,
            ),
            actor=actor.name,
            domain=domain,
        )

    def _confirm_pending_text(
        self,
        chat_id: str | int,
        *,
        yes: bool,
        on_progress: ProgressCallback | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        pending_cls = _resolve_handler_attr(
            "PendingAction", PendingAction, _ORIG_PENDING_ACTION
        )
        state = self.store.get(chat_id) or {}
        slots = dict(state.get("slots") or {})
        pending = pending_cls.from_dict(slots.get("pending"))
        stored_pid = str(slots.get("proposal_id") or "").strip()
        if not yes:
            if (
                stored_pid
                and self.proposal_store is not None
                and hasattr(self.proposal_store, "cancel_proposal")
            ):
                self.proposal_store.cancel_proposal(stored_pid, chat_id=chat_id)
            self._clear_pending(chat_id)
            return reply_cls(text="Avbrutet — ingen ändring utförd.")
        if not pending:
            self._clear_pending(chat_id)
            return reply_cls(
                text="Förslaget är redan hanterat eller saknas — ingen ändring utförd."
            )
        if (
            stored_pid
            and self.proposal_store is not None
            and hasattr(self.proposal_store, "consume_proposal")
        ):
            prop = self.proposal_store.consume_proposal(stored_pid, chat_id=chat_id)
            if prop is None:
                self._clear_pending(chat_id, proposal_id=stored_pid)
                return reply_cls(
                    text="Förslaget är redan hanterat eller utgånget. Ingen ändring utfördes."
                )
        self._clear_pending(chat_id)
        return self._exec_pending(
            chat_id,
            pending,
            on_progress=on_progress,
            proposal_id=stored_pid or None,
        )

    def _exec_pending(
        self,
        chat_id: str | int,
        pending: PendingAction,
        *,
        on_progress: ProgressCallback | None = None,
        proposal_id: str | None = None,
    ) -> BotReply:
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        resolve_actor_fn = _resolve_handler_attr(
            "resolve_actor", resolve_actor, _ORIG_RESOLVE_ACTOR
        )
        prov_fn = _resolve_handler_attr("_provenance", _provenance, _ORIG_PROVENANCE)
        emit = _resolve_handler_attr("emit_progress", emit_progress, _ORIG_EMIT_PROGRESS)
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        progress_labels = _resolve_handler_attr(
            "_PENDING_PROGRESS_LABELS",
            _PENDING_PROGRESS_LABELS,
            _ORIG_PENDING_PROGRESS_LABELS,
        )
        try:
            actor = self._resolve_actor(chat_id)
        except (TelegramActorDenied, ChannelActorDenied):
            self._clear_pending(chat_id, proposal_id=proposal_id)
            return self._deny_actor()
        try:
            actor_obj = resolve_actor_fn(actor)
        except Exception:
            self._clear_pending(chat_id, proposal_id=proposal_id)
            return self._deny_actor()
        if not self._pending_allowed(actor_obj, pending):
            self._clear_pending(chat_id, proposal_id=proposal_id)
            return reply_cls(text=self._deny_pending_reply(pending))
        active_domain = str(self._session_market(chat_id) or "").strip().lower()
        pending_domain = str(pending.payload.get("domain") or "").strip().lower()
        origin_market = str(pending.payload.get("_origin_market") or "").strip().lower()
        cur_state = self.store.get(chat_id) or {}
        cur_session = dict(cur_state.get("session") or {})
        cur_wp_ctx = cur_session.get("wp_ops_context")
        active_site_id = (
            str(cur_wp_ctx.get("site_id") or "").strip().lower()
            if isinstance(cur_wp_ctx, dict)
            else ""
        )
        pending_site_id = str(pending.payload.get("site_id") or "").strip().lower()
        origin_site_id = str(pending.payload.get("_origin_site_id") or "").strip().lower()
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
        market_switched = (
            bool(origin_market and active_domain != origin_market)
            if origin_market
            else bool(pending_domain and active_domain and pending_domain != active_domain)
        )
        site_switched = (
            bool(origin_site_id and active_site_id != origin_site_id)
            if origin_site_id
            else bool(pending_site_id and active_site_id and pending_site_id != active_site_id)
        )
        if pending.kind in _WP_SITE_SCOPED_PENDING_KINDS and (market_switched or site_switched):
            self._clear_pending(chat_id, proposal_id=proposal_id)
            return reply_cls(
                text=(
                    "Förslaget har ogiltigförklarats eftersom aktiv sajt eller marknad "
                    "har ändrats. Skapa ett nytt förslag."
                )
            )
        if pending.kind in {
            "order_status",
            "product_desc",
            "product_update",
            "page_update",
            "post_update",
            "site_update",
            "plugin_status",
        }:
            blocked = self._mutations_blocked_reply()
            if blocked:
                return blocked
        label, detail, ok_outcome = progress_labels.get(
            pending.kind, ("Åtgärd", "Utför godkänd åtgärd", "Åtgärd utförd")
        )
        prov = prov_fn()
        step_id = f"action:{pending.kind}"
        emit(
            on_progress,
            ProgressEvent(
                step_id=step_id,
                tool=pending.kind,
                phase="started",
                label=label,
                detail=detail,
                provenance=prov,
                legacy_text=f"{detail}...",
            ),
        )
        t0 = time_mod.monotonic()
        ok = False
        msg = "Okänd action"
        try:
            if pending.kind == "order_status":
                exec_order = _resolve_handler_attr(
                    "execute_order_status",
                    execute_order_status,
                    _ORIG_EXECUTE_ORDER_STATUS,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                ok, msg = exec_order(
                    order_id=str(pending.payload.get("order_id") or ""),
                    status=str(pending.payload.get("status") or ""),
                    actor=actor,
                    domain=str(domain) if domain else None,
                )
                if ok and pending.payload.get("order_id"):
                    self._touch_session_order(chat_id, str(pending.payload["order_id"]))
            elif pending.kind == "product_desc":
                exec_prod_desc = _resolve_handler_attr(
                    "execute_product_desc",
                    execute_product_desc,
                    _ORIG_EXECUTE_PRODUCT_DESC,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                pd_kwargs: dict[str, Any] = {
                    "product_id": str(pending.payload.get("product_id") or ""),
                    "language": str(pending.payload.get("language") or "sv"),
                    "publish": bool(pending.payload.get("publish")),
                    "actor": actor,
                }
                try:
                    sig = inspect.signature(exec_prod_desc)
                    accepts_domain = "domain" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_domain = False
                if domain and accepts_domain:
                    pd_kwargs["domain"] = str(domain)
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_prod_desc, "site_id"):
                    pd_kwargs["site_id"] = str(target_sid)
                ok, msg = exec_prod_desc(**pd_kwargs)
            elif pending.kind == "product_update":
                exec_prod_upd = _resolve_handler_attr(
                    "execute_product_update",
                    execute_product_update,
                    _ORIG_EXECUTE_PRODUCT_UPDATE,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                site_kw: dict[str, Any] = {}
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_prod_upd, "site_id"):
                    site_kw["site_id"] = str(target_sid)
                ok, msg = exec_prod_upd(
                    product_id=str(pending.payload.get("product_id") or ""),
                    fields=dict(pending.payload.get("fields") or {}),
                    actor=actor,
                    domain=str(domain) if domain else None,
                    **site_kw,
                )
            elif pending.kind == "page_update":
                exec_page_upd = _resolve_handler_attr(
                    "execute_page_update",
                    execute_page_update,
                    _ORIG_EXECUTE_PAGE_UPDATE,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                site_kw = {}
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_page_upd, "site_id"):
                    site_kw["site_id"] = str(target_sid)
                ok, msg = exec_page_upd(
                    page_id=str(pending.payload.get("page_id") or ""),
                    fields=dict(pending.payload.get("fields") or {}),
                    actor=actor,
                    domain=str(domain) if domain else None,
                    **site_kw,
                )
            elif pending.kind == "post_update":
                exec_post_upd = _resolve_handler_attr(
                    "execute_post_update",
                    execute_post_update,
                    _ORIG_EXECUTE_POST_UPDATE,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                site_kw = {}
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_post_upd, "site_id"):
                    site_kw["site_id"] = str(target_sid)
                ok, msg = exec_post_upd(
                    post_id=str(pending.payload.get("post_id") or ""),
                    fields=dict(pending.payload.get("fields") or {}),
                    actor=actor,
                    domain=str(domain) if domain else None,
                    **site_kw,
                )
            elif pending.kind == "site_update":
                exec_site_upd = _resolve_handler_attr(
                    "execute_site_update",
                    execute_site_update,
                    _ORIG_EXECUTE_SITE_UPDATE,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                site_kw = {}
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_site_upd, "site_id"):
                    site_kw["site_id"] = str(target_sid)
                ok, msg = exec_site_upd(
                    fields=dict(pending.payload.get("fields") or {}),
                    actor=actor,
                    domain=str(domain) if domain else None,
                    **site_kw,
                )
            elif pending.kind == "plugin_status":
                exec_plugin_st = _resolve_handler_attr(
                    "execute_plugin_status",
                    execute_plugin_status,
                    _ORIG_EXECUTE_PLUGIN_STATUS,
                )
                domain = pending.payload.get("domain") or self._session_market(chat_id)
                site_kw = {}
                target_sid = pending.payload.get("site_id") or (
                    ((self.store.get(chat_id) or {}).get("session") or {}).get("wp_ops_context") or {}
                ).get("site_id")
                if target_sid and _accepts_kwarg(exec_plugin_st, "site_id"):
                    site_kw["site_id"] = str(target_sid)
                ok, msg = exec_plugin_st(
                    plugin=str(pending.payload.get("plugin") or ""),
                    status=str(pending.payload.get("status") or ""),
                    actor=actor,
                    domain=str(domain) if domain else None,
                    **site_kw,
                )
            elif pending.kind == "case_regenerate":
                exec_case_regen = _resolve_handler_attr(
                    "execute_case_regenerate",
                    execute_case_regenerate,
                    _ORIG_EXECUTE_CASE_REGENERATE,
                )
                # Prefer full id via store if only id8
                case_key = str(pending.payload.get("case_id") or "")
                case = None
                try:
                    from ecom_ops.cases.service import CaseService

                    svc = CaseService()
                    case = svc.store.resolve_id_prefix(case_key) or svc.get(case_key)
                    if case:
                        case_key = case.id
                except Exception as exc:
                    log.debug("CaseService prefix resolution failed (%s)", type(exc).__name__)
                ok, msg = exec_case_regen(case_id=case_key, actor=actor)
                if ok:
                    self._touch_session_case(chat_id, case_key[:8])
                    try:
                        from ecom_ops.order_context import woo_domain_from_market

                        if case and getattr(case, "market", None):
                            market = woo_domain_from_market(case.market)
                            if market:
                                self._update_session_atomic(
                                    chat_id, session_updates={"last_market": market}
                                )
                    except Exception as exc:
                        log.debug("Failed updating last_market on case regen (%s)", type(exc).__name__)
        except Exception:
            elapsed_ms = int((time_mod.monotonic() - t0) * 1000)
            emit(
                on_progress,
                ProgressEvent(
                    step_id=step_id,
                    tool=pending.kind,
                    phase="failed",
                    label=label,
                    outcome="misslyckades",
                    elapsed_ms=elapsed_ms,
                    provenance=prov,
                    legacy_text=f"{label}: misslyckades.",
                ),
            )
            raise
        elapsed_ms = int((time_mod.monotonic() - t0) * 1000)
        emit(
            on_progress,
            ProgressEvent(
                step_id=step_id,
                tool=pending.kind,
                phase="completed" if ok else "failed",
                label=label,
                outcome=ok_outcome if ok else "misslyckades",
                elapsed_ms=elapsed_ms,
                provenance=prov,
                legacy_text=f"{label}: {ok_outcome if ok else 'misslyckades'}.",
            ),
        )
        self._clear_pending(chat_id, proposal_id=proposal_id)
        prefix = "Klart." if ok else "Misslyckades."
        # RBAC denies are common for jonatan on order update
        if not ok and ("lacks permission" in msg.lower() or "access" in msg.lower()):
            map_hint = (
                "MESSENGER_ACTOR_MAP"
                if self.channel == "messenger"
                else "TELEGRAM_ACTOR_MAP"
            )
            msg = (
                f"{msg}\n\n"
                f"Tips: mappa din chat till en operator/Oscar via {map_hint} "
                "(Jonatan har CASE_REPLY men inte order/product write)."
            )
        return reply_cls(text=f"{prefix}\n{msg}")

    def _handle_wpreview_callback(
        self,
        chat_id: str | int,
        actor: str,
        raw: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> BotReply:
        wpreview_cb = _resolve_handler_attr(
            "handle_wpreview_callback",
            handle_wpreview_callback,
            _ORIG_HANDLE_WPREVIEW_CALLBACK,
        )
        return wpreview_cb(
            self, chat_id, actor, raw, on_progress=on_progress
        )

    def _handle_wprollback_callback(
        self,
        chat_id: str | int,
        actor: str,
        raw: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> BotReply:
        return handle_wprollback_callback(
            self, chat_id, actor, raw, on_progress=on_progress
        )

    def _handle_research_callback(
        self,
        chat_id: str | int,
        actor: str,
        raw: str,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> BotReply:
        del on_progress
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        recover = _resolve_handler_attr("with_recovery", with_recovery, _ORIG_WITH_RECOVERY)
        footer_unknown = _resolve_handler_attr(
            "FOOTER_UNKNOWN_CALLBACK",
            FOOTER_UNKNOWN_CALLBACK,
            _ORIG_FOOTER_UNKNOWN_CALLBACK,
        )
        res_id_re = _resolve_handler_attr(
            "RESEARCH_ID_RE", RESEARCH_ID_RE, _ORIG_RESEARCH_ID_RE
        )
        resolve_actor_fn = _resolve_handler_attr(
            "resolve_actor", resolve_actor, _ORIG_RESOLVE_ACTOR
        )
        req_perm = _resolve_handler_attr(
            "require_permission", require_permission, _ORIG_REQUIRE_PERMISSION
        )
        get_res_svc = _resolve_handler_attr(
            "get_research_service", get_research_service, _ORIG_GET_RESEARCH_SERVICE
        )
        parts = raw.split(":", 2)
        if len(parts) != 3:
            return reply_cls(text=recover("Ogiltig research-knapp.", footer=footer_unknown))
        action = parts[1].strip().lower()
        rid = parts[2].strip().lower()
        if not res_id_re.fullmatch(rid):
            return reply_cls(text="Ogiltigt research-id.")
        try:
            actor_obj = resolve_actor_fn(actor)
            if action in {"status", "show", "list"}:
                req_perm(actor_obj, Permission.WEB_SEARCH)
            elif action == "cancel":
                req_perm(actor_obj, Permission.RESEARCH_RUN)
            else:
                return reply_cls(text=recover("Okänd knapp.", footer=footer_unknown))
        except AccessDenied:
            return reply_cls(text="Åtkomst nekad för research-åtgärden.")

        if action == "status":
            return self._format_research_status_reply(rid, actor=actor_obj.name)
        if action == "show":
            return self._format_research_brief_reply(chat_id, rid, actor=actor_obj.name)
        if action == "list":
            return self._handle_research_command(chat_id, "list")
        service = get_res_svc()
        try:
            res = service.cancel_research(rid, actor=actor_obj.name)
        except AccessDenied:
            return reply_cls(
                text=f"Hittade inget research-jobb med id {rid} (eller saknar behörighet)."
            )
        if not res.get("ok"):
            return reply_cls(
                text=f"Hittade inget research-jobb med id {rid} (eller saknar behörighet)."
            )
        return reply_cls(text=f"Avbrott begärt för {rid} ({res.get('result')}).")

    def _store_session_quick_replies(
        self,
        chat_id: str | int,
        qr_id: str,
        payload: dict[str, Any],
    ) -> None:
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        now = time_mod.time()
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        cache = dict(session.get("quick_reply_proposals") or {})
        cache.pop(qr_id, None)
        cache[qr_id] = {
            "kind": "quick_reply",
            "state": "open",
            "created_at": now,
            "expires_at": now + QUICK_REPLIES_TTL_SECONDS,
            "payload": payload,
        }
        while len(cache) > _MAX_QUICK_REPLY_SESSION_CACHE:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
        self._update_session_atomic(
            chat_id,
            session_updates={
                "quick_reply_proposals": cache,
                "active_quick_reply_id": qr_id,
            },
        )

    def _cancel_active_quick_replies(self, chat_id: str | int) -> None:
        """Cancel any open quick-reply proposal for ``chat_id`` without touching ``state['flow']``."""
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        active_id = str(session.get("active_quick_reply_id") or "").strip().lower()
        if self.proposal_store is not None:
            if hasattr(self.proposal_store, "cancel_open_proposals_by_kind"):
                try:
                    self.proposal_store.cancel_open_proposals_by_kind(chat_id, "quick_reply")
                except Exception as exc:
                    log.warning("Failed cancelling open quick_replies (%s)", type(exc).__name__)
            elif active_id and hasattr(self.proposal_store, "cancel_proposal"):
                try:
                    self.proposal_store.cancel_proposal(active_id, chat_id=chat_id)
                except Exception as exc:
                    log.warning("Failed cancelling quick_reply %s (%s)", active_id, type(exc).__name__)

        cache_raw = session.get("quick_reply_proposals")
        cache_changed = False
        new_cache: dict[str, Any] = {}
        if isinstance(cache_raw, dict):
            for key, entry in cache_raw.items():
                if isinstance(entry, dict) and entry.get("state") == "open":
                    new_cache[key] = {**entry, "state": "cancelled"}
                    cache_changed = True
                else:
                    new_cache[key] = entry

        if cache_changed or active_id:
            session_updates = {"quick_reply_proposals": new_cache} if cache_changed else None
            pop_keys = ("active_quick_reply_id",) if active_id else ()
            self._update_session_atomic(
                chat_id,
                session_updates=session_updates,
                pop_session_keys=pop_keys,
            )

    def _store_quick_replies(
        self,
        chat_id: str | int,
        qr_set: QuickReplySet,
        *,
        actor: str,
        task_id: str | None = None,
    ) -> str:
        """Persist a 1–2 quick-reply set durably (or in session cache fallback) and return ``qr-*`` id."""
        self._cancel_active_quick_replies(chat_id)
        payload: dict[str, Any] = {
            "actor": str(actor),
            "channel": self.channel,
            "source": qr_set.source,
            "plan_id": qr_set.plan_id,
            "site_id": qr_set.site_id,
            "options": [opt.to_dict() for opt in qr_set.options],
        }
        qid = ""
        if self.proposal_store is not None and hasattr(self.proposal_store, "create_proposal"):
            create_kwargs: dict[str, Any] = {
                "kind": "quick_reply",
                "payload": payload,
                "task_id": task_id,
                "site_id": qr_set.site_id,
            }
            if _accepts_kwarg(self.proposal_store.create_proposal, "id_prefix"):
                create_kwargs["id_prefix"] = "qr"
            if _accepts_kwarg(self.proposal_store.create_proposal, "ttl_seconds"):
                create_kwargs["ttl_seconds"] = QUICK_REPLIES_TTL_SECONDS
            prop = self.proposal_store.create_proposal(chat_id, **create_kwargs)
            qid = str((prop or {}).get("proposal_id") or "").strip().lower()
        if _QUICK_REPLY_ID_RE.fullmatch(qid) and self.proposal_store is not None:
            self._update_session_atomic(
                chat_id,
                session_updates={"active_quick_reply_id": qid},
            )
            return qid
        qid = f"qr-{uuid.uuid4().hex[:12]}"
        self._store_session_quick_replies(chat_id, qid, payload)
        return qid

    def _consume_quick_reply(
        self,
        chat_id: str | int,
        qr_id: str,
        *,
        actor: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically verify actor + TTL and consume a single-use ``qr-*`` quick-reply proposal."""
        time_mod = _resolve_handler_attr("time", time, _ORIG_TIME)
        qid = qr_id.strip().lower()
        norm_actor = str(actor or "").strip().lower()

        if self.proposal_store is not None:
            if hasattr(self.proposal_store, "get_proposal"):
                existing = self.proposal_store.get_proposal(qid, chat_id=chat_id)
                if existing is not None:
                    if str(existing.get("kind") or "") != "quick_reply":
                        return "not_found", None
                    existing_state = str(existing.get("state") or "")
                    if existing_state == "expired":
                        return "expired", None
                    if existing_state != "open":
                        return "already_used", None
                    bound_actor = str(
                        (existing.get("payload") or {}).get("actor") or ""
                    ).strip().lower()
                    if bound_actor and bound_actor != norm_actor:
                        return "wrong_actor", None
                    prop = self.proposal_store.consume_proposal(qid, chat_id=chat_id)
                    if prop is None or str(prop.get("kind") or "") != "quick_reply":
                        return "already_used", None
                    self._clear_active_quick_reply_id(chat_id, qid)
                    return "ok", prop
                else:
                    # get_proposal marks newly-expired open proposals as 'expired' and returns None
                    recheck = self.proposal_store.get_proposal(qid, chat_id=chat_id)
                    if (
                        isinstance(recheck, dict)
                        and str(recheck.get("kind") or "") == "quick_reply"
                        and str(recheck.get("state") or "") == "expired"
                    ):
                        return "expired", None
            else:
                prop = self.proposal_store.consume_proposal(qid, chat_id=chat_id)
                if prop is not None and str(prop.get("kind") or "") == "quick_reply":
                    bound_actor = str(
                        (prop.get("payload") or {}).get("actor") or ""
                    ).strip().lower()
                    if bound_actor and bound_actor != norm_actor:
                        return "wrong_actor", None
                    self._clear_active_quick_reply_id(chat_id, qid)
                    return "ok", prop

        # Session fallback cache (used when proposal_store is None or did not hold qid)
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        cache = dict(session.get("quick_reply_proposals") or {})
        entry = cache.get(qid)
        if not isinstance(entry, dict):
            return "not_found", None
        if entry.get("state") != "open":
            return "already_used", None
        now = time_mod.time()
        expires_at = entry.get("expires_at")
        created_at = float(entry.get("created_at") or 0)
        is_expired = (
            (expires_at is not None and float(expires_at) <= now)
            or (expires_at is None and created_at and (now - created_at) > QUICK_REPLIES_TTL_SECONDS)
        )
        if is_expired:
            cache[qid] = {**entry, "state": "expired"}
            pop_keys = (
                ("active_quick_reply_id",)
                if str(session.get("active_quick_reply_id") or "").strip().lower() == qid
                else ()
            )
            self._update_session_atomic(
                chat_id,
                session_updates={"quick_reply_proposals": cache},
                pop_session_keys=pop_keys,
            )
            return "expired", None
        bound_actor = str((entry.get("payload") or {}).get("actor") or "").strip().lower()
        if bound_actor and bound_actor != norm_actor:
            return "wrong_actor", None
        cache[qid] = {**entry, "state": "consumed"}
        pop_keys = (
            ("active_quick_reply_id",)
            if str(session.get("active_quick_reply_id") or "").strip().lower() == qid
            else ()
        )
        self._update_session_atomic(
            chat_id,
            session_updates={"quick_reply_proposals": cache},
            pop_session_keys=pop_keys,
        )
        return "ok", dict(entry)

    def _clear_active_quick_reply_id(self, chat_id: str | int, qid: str) -> None:
        prev = self.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        if str(session.get("active_quick_reply_id") or "").strip().lower() == qid:
            self._update_session_atomic(
                chat_id,
                pop_session_keys=("active_quick_reply_id",),
            )

    def _handle_quick_reply_callback(
        self,
        chat_id: str | int,
        actor: str,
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
        """Handle ``qr:<qr_id>:<1|2|3>`` callbacks strictly as conversational user turns."""
        match = _QUICK_REPLY_CB_RE.fullmatch(raw)
        if not match:
            return None
        reply_cls = _resolve_handler_attr("BotReply", BotReply, _ORIG_BOT_REPLY_CLS)
        emit = _resolve_handler_attr("emit_progress", emit_progress, _ORIG_EMIT_PROGRESS)
        resolve_actor_fn = _resolve_handler_attr(
            "resolve_actor", resolve_actor, _ORIG_RESOLVE_ACTOR
        )

        qr_id = match.group(1).lower()
        opt_id = match.group(2)
        status, prop = self._consume_quick_reply(chat_id, qr_id, actor=actor)
        if status == "wrong_actor":
            return reply_cls(
                text="Knappen tillhör en annan användare. Skriv gärna direkt i chatten."
            )
        if status == "expired":
            return reply_cls(
                text="Snabbvalet har gått ut — skriv gärna direkt i chatten."
            )
        if status != "ok" or not isinstance(prop, dict):
            return reply_cls(
                text="Snabbvalet är redan använt eller inte längre aktuellt — skriv gärna direkt i chatten."
            )

        payload = dict(prop.get("payload") or {})
        raw_options = payload.get("options") or ()
        opt: QuickReplyOption | None = None
        for idx, item in enumerate(raw_options, start=1):
            parsed = QuickReplyOption.from_dict(item, default_id=str(idx))
            if parsed is not None and parsed.id == opt_id:
                opt = parsed
                break
        if opt is None:
            return reply_cls(
                text="Ogiltigt snabbval — skriv gärna direkt i chatten."
            )

        # Defense-in-depth re-validation before injecting conversational turn.
        safe_reply_text = sanitize_reply_text(opt.reply_text)
        if not safe_reply_text:
            return reply_cls(
                text="Snabbvalet blockerades av säkerhetsfiltret — skriv gärna direkt i chatten."
            )

        force_wp_continuation = False
        if opt.kind == "wp_continue":
            try:
                actor_obj = resolve_actor_fn(actor)
                if not actor_obj.has(Permission.WP_OPS_OPERATE):
                    return reply_cls(
                        text=(
                            "Du saknar behörighet (WP_OPS_OPERATE) för att fortsätta "
                            "i WordPress-sandlådan."
                        )
                    )
                force_wp_continuation = True
            except Exception:
                return reply_cls(
                    text="Kunde inte verifiera behörighet för WordPress-sandlådan."
                )

        emit(
            on_progress,
            ProgressEvent(
                step_id=f"qr:{qr_id}:{opt_id}",
                tool="quick_reply",
                label=f"Snabbval: {opt.label}",
                phase="info",
                legacy_text=f"Snabbval: {opt.label}",
            ),
        )

        # Preserve any staged photo-only screenshot so "Granska bild" / "Ändra design" uses it.
        prev_state = self.store.get(chat_id) or {}
        session_dict = dict(prev_state.get("session") or {})
        effective_images = self._resolve_turn_images(session_dict, [])

        return self._run_llm_chat(
            chat_id,
            safe_reply_text,
            on_progress=on_progress,
            on_text_delta=on_text_delta,
            on_text_reset=on_text_reset,
            on_stream_clear=on_stream_clear,
            on_phase_change=on_phase_change,
            on_checkpoint=on_checkpoint,
            task_id=task_id,
            image_paths=effective_images or None,
            force_wp_continuation=force_wp_continuation,
        )
