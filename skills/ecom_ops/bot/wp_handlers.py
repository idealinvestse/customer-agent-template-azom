"""WordPress ``/wp`` slash commands and ``wpfile:*`` / ``wpreview:*`` callback handlers.

Uses ``ReviewPlans.staging_readiness`` (public read-model API) and ``bot.wp_session``
for hash-pinning and actor/channel-scoped session tracking.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from ecom_ops.bot.actors import ChannelActorDenied, TelegramActorDenied
from ecom_ops.bot.chat_agent import _provenance
from ecom_ops.bot.dashboard_links import changes_url, review_plan_url
from ecom_ops.bot.progress_events import ProgressCallback, ProgressEvent, emit_progress
from ecom_ops.bot.recovery import FOOTER_UNKNOWN_CALLBACK, with_recovery
from ecom_ops.bot.reply import (
    ActionButton,
    ActionMarkup,
    BotReply,
    bot_reply,
    wp_criterion_reviews_actions,
    wp_direct_deploy_actions,
    wp_partial_deploy_actions,
    wp_post_deploy_rollback_actions,
    wp_post_deploy_verify_actions,
    wp_prod_promote_confirm_actions,
    wp_prod_promote_global_confirm_actions,
    wp_review_actions,
    wp_staging_blocked_actions,
    wp_staging_global_confirm_actions,
    wp_staging_promote_actions,
    wp_staging_push_actions,
    wp_staging_review_actions,
)
from ecom_ops.bot.wp_session import (
    FILE_PLAN_ID_RE,
    REVIEW_PLAN_ID_RE,
    resolve_pinned_hashes,
)
from ecom_ops.rbac import Permission, require_permission, resolve_actor
from ecom_ops.wp_ops.agent_tools import WpAgentTools, context_for_storage
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.verification_policy import (
    criterion_short_code,
    resolve_criterion_from_token,
)

log = logging.getLogger(__name__)

_STAGING_REVIEW_TTL_SECONDS = 7 * 24 * 3600
_STAGING_PUSH_TTL_SECONDS = 12 * 3600
_PROD_PROMOTE_TTL_SECONDS = 900
_PREFLIGHT_REBINDABLE_ERRORS = frozenset(
    {
        "StagingDeployDisabled",
        "StagingUnprovisioned",
        "StagingUnsafe",
        "DeployKillSwitchActive",
        "StagingMirrorNotConfigured",
        "BridgeHostMismatch",
        "LiveDeployDisabled",
        "BridgeUnavailable",
    }
)


def staging_push_preflight(site_id: str) -> dict[str, Any]:
    """Return zero-HTTP local staging readiness preflight for bot/UI button gating."""
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    return StagingPromotionService().staging_preflight(site_id)


def staging_push_blocked_notice(
    preflight: dict[str, Any],
    *,
    plan_id: str,
    review_url: str | None = None,
) -> tuple[str, ActionMarkup | None]:
    """Build non-mutating Swedish blocker text + safe Dashboard URL button when staging push is blocked."""
    code = str(preflight.get("blocker_code") or "StagingUnavailable").strip()
    mirror_state = str(preflight.get("staging_mirror_state") or "unknown").strip()
    summary = redact_secret_text(str(preflight.get("summary_sv") or "").strip())
    missing_flags = [
        redact_secret_text(str(x))
        for x in (preflight.get("missing_flags") or [])
        if str(x).strip()
    ]
    missing_env = [
        redact_secret_text(str(x))
        for x in (preflight.get("missing_env") or [])
        if str(x).strip()
    ]
    stg_id = str(preflight.get("staging_site_id") or "").strip()

    header = f"Skicka till staging är inte tillgängligt ({code}, läge={mirror_state}"
    if stg_id:
        header += f", mål={stg_id}"
    header += ")."
    parts = [header]
    if summary:
        parts.append(summary)
    reqs: list[str] = []
    if missing_flags:
        reqs.append("flaggor: " + ", ".join(f"{f}=1" for f in missing_flags))
    if missing_env:
        reqs.append("miljövariabler: " + ", ".join(missing_env))
    if reqs:
        parts.append("Saknas i servermiljön: " + " · ".join(reqs) + ".")
    if review_url:
        parts.append(f"Granskning: {review_url} (kräver inloggning)")
    elif preflight.get("site_id") and plan_id:
        parts.append(
            f"Granskning: /wp/{preflight['site_id']}/reviews/{plan_id} (kräver inloggning)"
        )
    return "\n".join(parts), wp_staging_blocked_actions(review_url)


def paired_staging_site_id_for(site_id: str) -> str:
    """Return paired ``staging_site_id`` when ``site_id`` is a production site with a mirror."""
    clean_site = str(site_id or "").strip()
    if not clean_site:
        return ""
    try:
        from ecom_ops.wp_ops.registry import load_sites, paired_staging_site, site_by_id

        sites = load_sites()
        site = site_by_id(sites, clean_site)
        if site is None or site.environment != "production":
            return ""
        paired = paired_staging_site(sites, site.id)
        return paired.id if paired is not None else ""
    except Exception:
        return ""


def bind_staging_callback_proposals(
    handler: Any,
    chat_id: str | int,
    *,
    plan: dict[str, Any],
    actor: str,
    callbacks: tuple[str, ...],
    allow_human_reviewers: bool = False,
    ttl_seconds: int = _STAGING_PUSH_TTL_SECONDS,
    global_scope_confirm_pending: bool = False,
) -> None:
    """Bind durable hash-pinned staging callbacks in ``bot_proposals`` (+ session fallback)."""
    plan_id = str(plan.get("plan_id") or "").strip().lower()
    site_id = str(plan.get("site_id") or "").strip()
    base_sha = str(plan.get("base_sha256") or "").strip()
    work_sha = str(plan.get("work_sha256") or "").strip()
    if not (REVIEW_PLAN_ID_RE.fullmatch(plan_id) and site_id and work_sha):
        return
    proposal_store = getattr(handler, "proposal_store", None)
    if proposal_store is not None and hasattr(proposal_store, "bind_callback_proposal"):
        bound_actor = "" if allow_human_reviewers else str(actor)
        payload: dict[str, Any] = {
            "plan_id": plan_id,
            "site_id": site_id,
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "pinned_by": str(actor),
        }
        if allow_human_reviewers:
            payload["allowed_actors"] = ["jonatan", "oscar"]
        else:
            payload["actor"] = str(actor)
        for cb_key in callbacks:
            proposal_store.bind_callback_proposal(
                chat_id,
                cb_key,
                actor=bound_actor,
                target_id=plan_id,
                payload=dict(payload),
                ttl_seconds=ttl_seconds,
            )
    store = getattr(handler, "store", None)
    if store is None or not hasattr(handler, "_update_session_atomic"):
        return
    prev = store.get(chat_id) or {}
    session = dict(prev.get("session") or {})
    if allow_human_reviewers:
        review_pins = dict(session.get("wp_staging_review_hashes") or {})
        review_pins[plan_id] = {
            "site_id": site_id,
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "pinned_by": str(actor),
            "allow_human_reviewers": True,
            "global_scope_confirm_pending": bool(global_scope_confirm_pending),
            "expires_at": time.time() + float(ttl_seconds),
        }
        handler._update_session_atomic(
            chat_id,
            session_updates={"wp_staging_review_hashes": review_pins},
        )
    elif global_scope_confirm_pending:
        prod_pins = dict(session.get("wp_prod_global_confirm_hashes") or {})
        prod_pins[plan_id] = {
            "site_id": site_id,
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "actor": str(actor),
            "expires_at": time.time() + float(ttl_seconds),
        }
        handler._update_session_atomic(
            chat_id,
            session_updates={"wp_prod_global_confirm_hashes": prod_pins},
        )
    else:
        prod_pins = dict(session.get("wp_prod_confirm_hashes") or {})
        prod_pins[plan_id] = {
            "site_id": site_id,
            "base_sha256": base_sha,
            "work_sha256": work_sha,
            "actor": str(actor),
            "expires_at": time.time() + float(ttl_seconds),
        }
        handler._update_session_atomic(
            chat_id,
            session_updates={"wp_prod_confirm_hashes": prod_pins},
        )


def bind_criterion_callback_proposals(
    handler: Any,
    chat_id: str | int,
    *,
    plan: dict[str, Any],
    actor: str,
    criterion: str,
    ttl_seconds: int = _STAGING_REVIEW_TTL_SECONDS,
) -> tuple[str, str]:
    """Bind durable hash-pinned ``wpreview:cok/cno`` callbacks for one manual criterion."""
    plan_id = str(plan.get("plan_id") or "").strip().lower()
    code = criterion_short_code(criterion)
    if not (REVIEW_PLAN_ID_RE.fullmatch(plan_id) and code):
        return "", ""
    cb_ok = f"wpreview:cok:{plan_id}:{code}"
    cb_no = f"wpreview:cno:{plan_id}:{code}"
    bind_staging_callback_proposals(
        handler,
        chat_id,
        plan=plan,
        actor=actor,
        callbacks=(cb_ok, cb_no),
        allow_human_reviewers=True,
        ttl_seconds=ttl_seconds,
    )
    return cb_ok, cb_no


def _bind_actionable_criteria_silently(
    handler: Any,
    chat_id: str | int,
    *,
    plan: dict[str, Any],
    actor: str,
) -> list[dict[str, Any]]:
    """Bind durable ``wpreview:cok/cno`` callbacks for pending actionable criteria (best-effort)."""
    from ecom_ops.wp_ops.service import WpOpsService

    plan_id = str(plan.get("plan_id") or "").strip().lower()
    site_id = str(plan.get("site_id") or "").strip()
    if not (REVIEW_PLAN_ID_RE.fullmatch(plan_id) and site_id):
        return []
    try:
        res = WpOpsService().get_pending_reviews(site_id, plan_id, actor=actor)
    except Exception as exc:
        log.debug("Failed reading pending reviews for %s (%s)", plan_id, type(exc).__name__)
        return []
    if not res.ok or not isinstance(res.data, dict):
        return []
    rows = [r for r in (res.data.get("pending_reviews") or []) if isinstance(r, dict)]
    for row in rows:
        crit = str(row.get("criterion") or "")
        st = str(row.get("status") or "")
        if crit and row.get("actionable_now") and st in {"requires_human_review", "rejected"}:
            bind_criterion_callback_proposals(
                handler,
                chat_id,
                plan=plan,
                actor=actor,
                criterion=crit,
            )
    return rows


def _clear_staging_review_hash(handler: Any, chat_id: str | int, plan_id: str) -> None:
    store = getattr(handler, "store", None)
    if store is None or not hasattr(handler, "_update_session_atomic"):
        return
    prev = store.get(chat_id) or {}
    session = dict(prev.get("session") or {})
    updates: dict[str, Any] = {}
    pops: list[str] = []
    for key in ("wp_staging_review_hashes", "wp_prod_global_confirm_hashes", "wp_prod_confirm_hashes"):
        pins = session.get(key)
        if not isinstance(pins, dict) or plan_id not in pins:
            continue
        updated = {k: v for k, v in pins.items() if k != plan_id}
        if updated:
            updates[key] = updated
        else:
            pops.append(key)
    if updates or pops:
        handler._update_session_atomic(
            chat_id,
            session_updates=updates or None,
            pop_session_keys=tuple(pops),
        )


def _cancel_sibling_staging_proposal(
    handler: Any,
    chat_id: str | int,
    sibling_key: str,
    *,
    actor: str,
    all_chats: bool = False,
) -> None:
    """Invalidate an open sibling ``stg_ok``/``stg_no`` callback proposal after decision."""
    proposal_store = getattr(handler, "proposal_store", None)
    if proposal_store is None:
        return
    cancel_cb = getattr(proposal_store, "cancel_callback_proposal", None)
    if callable(cancel_cb):
        try:
            if all_chats:
                try:
                    cancel_cb(chat_id, sibling_key, all_chats=True)
                    return
                except TypeError:
                    pass
            cancel_cb(chat_id, sibling_key)
            return
        except Exception as exc:
            log.warning(
                "Failed cancelling sibling callback %s (%s)",
                sibling_key,
                type(exc).__name__,
            )
    consume_cb = getattr(proposal_store, "consume_callback_proposal", None)
    if callable(consume_cb):
        try:
            consume_cb(chat_id, sibling_key, actor=actor)
        except Exception as exc:
            log.warning(
                "Failed consuming sibling callback %s (%s)",
                sibling_key,
                type(exc).__name__,
            )


def _resolve_staging_callback_hashes(
    handler: Any,
    chat_id: str | int,
    session: dict[str, Any],
    raw: str,
    *,
    actor: str,
    site_id: str,
    plan_id: str,
    allow_human_reviewers: bool,
    require_global_confirm_pending: bool = False,
) -> tuple[tuple[str, str] | None, BotReply | None]:
    """Consume a bound staging callback proposal (fail-closed when ``proposal_store`` exists)."""
    proposal_store = getattr(handler, "proposal_store", None)
    if proposal_store is not None and hasattr(proposal_store, "consume_callback_proposal"):
        status, bound = proposal_store.consume_callback_proposal(chat_id, raw, actor=actor)
        if status == "ok" and isinstance(bound, dict):
            payload = dict(bound.get("payload") or {})
            p_site = str(payload.get("site_id") or "")
            p_plan = str(payload.get("plan_id") or "")
            p_base = str(payload.get("base_sha256") or "")
            p_work = str(payload.get("work_sha256") or "")
            if (
                p_site == site_id
                and p_plan in {"", plan_id}
                and p_work
                and (allow_human_reviewers or bool(p_base))
            ):
                return (p_base, p_work), None
            return None, BotReply(
                text=f"Åtgärden avbröts (MissingApprovalHash). Låst hash för {plan_id} matchar inte planen."
            )
        if status == "already_used":
            return None, BotReply(
                text=f"Knappen är redan använd eller förbrukad. Kör /wp plan {plan_id} för aktuell status."
            )
        if status == "expired":
            return None, BotReply(
                text=f"Bekräftelsen har gått ut. Kör /wp plan {plan_id} för att skapa en ny bekräftelse."
            )
        if status == "wrong_actor":
            return None, BotReply(
                text="Knappen tillhör en annan användare. Ingen ändring utfördes."
            )
        return None, BotReply(
            text=(
                f"Åtgärden avbröts (MissingApprovalHash). Låst bekräftelse för {plan_id} "
                f"saknas eller har löpt ut — kör /wp plan {plan_id} eller godkänn via dashboarden."
            )
        )

    if allow_human_reviewers:
        rev_pins = session.get("wp_staging_review_hashes")
        cached = rev_pins.get(plan_id) if isinstance(rev_pins, dict) else None
        if (
            isinstance(cached, dict)
            and cached.get("site_id") == site_id
            and str(cached.get("work_sha256") or "").strip()
            and (not require_global_confirm_pending or bool(cached.get("global_scope_confirm_pending")))
        ):
            raw_exp = cached.get("expires_at")
            if raw_exp is not None:
                try:
                    expired = float(raw_exp) <= time.time()
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    _clear_staging_review_hash(handler, chat_id, plan_id)
                    return None, BotReply(
                        text=f"Bekräftelsen har gått ut. Kör /wp plan {plan_id} för att skapa en ny bekräftelse."
                    )
            resolved_pair = (
                str(cached.get("base_sha256") or ""),
                str(cached.get("work_sha256") or ""),
            )
            _clear_staging_review_hash(handler, chat_id, plan_id)
            return resolved_pair, None
        if require_global_confirm_pending:
            return None, BotReply(
                text=(
                    f"Åtgärden avbröts (MissingApprovalHash). Låst global bekräftelse för {plan_id} "
                    f"saknas eller har gått ut — klicka 'Godkänn staging' först eller godkänn via dashboarden."
                )
            )

    if not allow_human_reviewers:
        pin_key = "wp_prod_global_confirm_hashes" if require_global_confirm_pending else "wp_prod_confirm_hashes"
        prod_pins = session.get(pin_key)
        cached_prod = prod_pins.get(plan_id) if isinstance(prod_pins, dict) else None
        if (
            isinstance(cached_prod, dict)
            and cached_prod.get("site_id") == site_id
            and str(cached_prod.get("base_sha256") or "").strip()
            and str(cached_prod.get("work_sha256") or "").strip()
            and str(cached_prod.get("actor") or "").strip().lower() == str(actor or "").strip().lower()
        ):
            raw_exp = cached_prod.get("expires_at")
            if raw_exp is not None:
                try:
                    expired = float(raw_exp) <= time.time()
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    _clear_staging_review_hash(handler, chat_id, plan_id)
                    return None, BotReply(
                        text=f"Bekräftelsen har gått ut. Kör /wp plan {plan_id} för att skapa en ny bekräftelse."
                    )
            resolved_pair = (
                str(cached_prod.get("base_sha256") or ""),
                str(cached_prod.get("work_sha256") or ""),
            )
            _clear_staging_review_hash(handler, chat_id, plan_id)
            return resolved_pair, None
        if require_global_confirm_pending:
            return None, BotReply(
                text=(
                    f"Åtgärden avbröts (MissingApprovalHash). Låst global bekräftelse för {plan_id} "
                    f"saknas eller har gått ut — kör /wp plan {plan_id} eller promovera via dashboarden."
                )
            )

    pinned = resolve_pinned_hashes(
        session,
        proposal_store,
        chat_id,
        actor=actor,
        site_id=site_id,
        plan_id=plan_id,
    )
    if pinned is not None:
        return pinned, None
    return None, BotReply(
        text=(
            f"Åtgärden avbröts (MissingApprovalHash). Låst godkännandehash för {plan_id} "
            f"saknas eller har gått ut — kör /wp plan {plan_id} eller godkänn via dashboarden."
        )
    )


def wpreview_stage_actions(
    plan_id: str,
    *,
    review_url: str | None = None,
    include_stage: bool = True,
    include_push_draft: bool = False,
    include_staging_push: bool = False,
) -> ActionMarkup:
    """Build channel-neutral WP review actions via ``reply.wp_review_actions``."""
    return wp_review_actions(
        plan_id,
        review_url=review_url,
        include_stage=include_stage,
        include_push_draft=include_push_draft,
        include_staging_push=include_staging_push,
    )


def review_plan_ready(
    plans: Any,
    plan: dict[str, Any],
    *,
    changed_count: int | None = None,
) -> tuple[bool, str]:
    """Delegate staging readiness to ``ReviewPlans.staging_readiness``."""
    if hasattr(plans, "staging_readiness") and callable(plans.staging_readiness):
        return plans.staging_readiness(plan, changed_count=changed_count)
    status = str(plan.get("status") or "")
    if status != "tests_passed":
        return False, f"kontroller ej godkända ({status})"
    return True, "redo för staging"


def format_changed_files(
    changed_files: list[dict[str, Any]], *, limit: int = 15
) -> list[str]:
    lines: list[str] = []
    for item in changed_files[:limit]:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        op = str(item.get("status") or item.get("op") or "changed").strip()
        lines.append(f"- [{op}] {path}")
    extra = len(changed_files) - limit
    if extra > 0:
        lines.append(f"- ... och {extra} fler")
    return lines


def format_check_rows(checks: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for row in checks[:12]:
        if not isinstance(row, dict):
            continue
        job = str(row.get("job") or "").strip()
        status = str(row.get("status") or "unknown").strip()
        if not job:
            continue
        reason = str(row.get("reason") or "").strip()
        suffix = f" ({reason})" if reason and status != "passed" else ""
        lines.append(f"- {job}: {status}{suffix}")
    return lines


class _ProgressTracker:
    """Emit matched started/completed/failed ``ProgressEvent`` pairs with elapsed timing."""

    def __init__(
        self,
        on_progress: ProgressCallback | None,
        *,
        step_id: str,
        tool: str,
        label: str,
        detail: str,
        legacy_start: str,
    ) -> None:
        self.on_progress = on_progress
        self.step_id = step_id
        self.tool = tool
        self.label = label
        self.prov = _provenance()
        self._t0 = time.monotonic()
        emit_progress(
            on_progress,
            ProgressEvent(
                step_id=step_id,
                tool=tool,
                phase="started",
                label=label,
                detail=detail,
                provenance=self.prov,
                legacy_text=legacy_start,
            ),
        )

    def _elapsed_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def complete(self, outcome: str, legacy_text: str) -> None:
        emit_progress(
            self.on_progress,
            ProgressEvent(
                step_id=self.step_id,
                tool=self.tool,
                phase="completed",
                label=self.label,
                outcome=outcome,
                elapsed_ms=self._elapsed_ms(),
                provenance=self.prov,
                legacy_text=legacy_text,
            ),
        )

    def fail(self, outcome: str, legacy_text: str) -> None:
        emit_progress(
            self.on_progress,
            ProgressEvent(
                step_id=self.step_id,
                tool=self.tool,
                phase="failed",
                label=self.label,
                outcome=outcome,
                elapsed_ms=self._elapsed_ms(),
                provenance=self.prov,
                legacy_text=legacy_text,
            ),
        )


def handle_wpfile_callback(
    actor: str,
    raw: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    """Handle ``wpfile:no:*`` and ``wpfile:stage:*`` approval callbacks."""
    if raw == "wpfile:no" or raw.startswith("wpfile:no:"):
        plan_id = raw.split(":", 2)[2] if raw.startswith("wpfile:no:") else ""
        if plan_id:
            if not FILE_PLAN_ID_RE.fullmatch(plan_id):
                return BotReply(text=with_recovery("Okänd knapp.", footer=FOOTER_UNKNOWN_CALLBACK))
            from ecom_ops.wp_ops import WpOpsService

            WpOpsService().deny_file_plan(plan_id, actor=actor)
        return BotReply(text="Avbrutet. Ingen fil ändrades.")

    plan_id = raw.split(":", 2)[2]
    if not FILE_PLAN_ID_RE.fullmatch(plan_id):
        return BotReply(text=with_recovery("Okänd knapp.", footer=FOOTER_UNKNOWN_CALLBACK))
    from ecom_ops.wp_ops import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpfile:{plan_id}",
        tool="wpfile_stage",
        label="Staging-filändring",
        detail="Skriver godkänd filändring i staging",
        legacy_start="Skriver godkänd filändring i staging...",
    )
    staged = WpOpsService().stage_file_plan(plan_id, actor=actor)
    if staged.ok and (staged.data or {}).get("executed") is True:
        tracker.complete("fil skriven i staging", "Staging-filändring: klar.")
        return BotReply(text="Filen är skriven i staging. Produktionen är oförändrad.")
    error = str((staged.data or {}).get("error_class") or "OperationUnavailable")
    tracker.fail(f"skrevs inte ({error})", f"Staging-filändring: misslyckades ({error}).")
    return BotReply(text=f"Staging skrevs inte ({error}). Ingen fil ändrades.")


def _handle_wpreview_push_draft(
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    base_sha: str,
    work_sha: str,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_draft:{plan_id}",
        tool="wpreview_push_draft",
        label="WP-sidutkast",
        detail="Skapar WordPress-utkast (draft) från verifierad sandlåda",
        legacy_start="Skapar WordPress-utkast (draft)...",
    )
    try:
        pushed = WpOpsService().push_page_draft(
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha,
            work_sha256=work_sha,
        )
    except Exception:
        tracker.fail("misslyckades", "WP-sidutkast: misslyckades.")
        raise

    if isinstance(pushed, dict):
        push_ok = bool(pushed.get("ok"))
        push_data = dict(pushed)
        push_msg = str(pushed.get("message") or "")
    else:
        push_ok = bool(getattr(pushed, "ok", False))
        push_data = dict(getattr(pushed, "data", None) or {})
        push_msg = str(getattr(pushed, "message", "") or "")

    if push_ok:
        draft_page = dict(push_data.get("draft_page") or {})
        status_val = str(draft_page.get("status") or "draft")
        if status_val != "draft":
            status_val = "draft"
        tracker.complete(f"utkast skapat (status={status_val})", "WP-sidutkast: klart.")
        lines = [
            f"WordPress-utkast skapat för {plan_id} ({site_id}) [status={status_val}] — aldrig autopublicerat."
        ]
        if draft_page.get("id"):
            lines.append(f"Sid-ID: {draft_page['id']} · slug: {draft_page.get('slug') or '-'}")
        if draft_page.get("edit_url"):
            lines.append(f"Redigera i WP Admin: {draft_page['edit_url']}")
        if draft_page.get("link"):
            lines.append(f"Förhandsvisningslänk (draft): {draft_page['link']}")
        return BotReply(text="\n".join(lines))

    error = str(push_data.get("error_class") or "OperationUnavailable")
    tracker.fail(f"skapades inte ({error})", f"WP-sidutkast: misslyckades ({error}).")
    safe_push_msg = redact_secret_text(push_msg)
    if error == "StagingApprovalRequired":
        msg = (
            f"WP-utkast skapades inte ({error}). Produktionsändringar måste först skickas "
            f"till staging-kopian och godkännas där innan promovering till produktion. "
            f"Kör /wp plan {plan_id} för att skicka till staging."
        )
        if safe_push_msg and safe_push_msg != error:
            msg = f"{msg}\n{safe_push_msg}"
        return BotReply(text=msg)
    msg = f"WP-utkast skapades inte ({error}). Ingen sida skapades i WordPress."
    if safe_push_msg and safe_push_msg != error:
        msg = f"{msg}\n{safe_push_msg}"
    return BotReply(text=msg)


def _format_deploy_verification(ver_data: dict[str, Any]) -> list[str]:
    """Render concise Swedish post-deploy validation lines from ``verify_deployment`` data."""
    verdict = str(ver_data.get("verdict") or "warn").lower()
    badge = {"passed": "✅ Godkänd", "warn": "⚠️ Varning", "failed": "❌ Fel"}.get(verdict, "⚠️")
    target = str(ver_data.get("target") or "staging")
    target_site = str(ver_data.get("target_site_id") or ver_data.get("site_id") or "-")
    plan_id = str(ver_data.get("plan_id") or "")
    lines = [f"Validering ({target} · {target_site}): {badge}"]

    bridge_ok = ver_data.get("bridge_ok")
    if bridge_ok is True:
        wp_v = str(ver_data.get("wp_version") or "-")
        woo_v = str(ver_data.get("woo_version") or "-")
        php_v = str(ver_data.get("php_version") or "-")
        host = str(ver_data.get("home_host") or "-")
        lines.append(f"Bridge: OK ({host} · WP {wp_v} · Woo {woo_v} · PHP {php_v})")
    elif bridge_ok is False:
        lines.append("Bridge: EJ TILLGÄNGLIG")

    c_tot = int(ver_data.get("canary_total") or 0)
    c_pass = int(ver_data.get("canary_passed") or 0)
    if c_tot > 0:
        lat = int(ver_data.get("max_latency_ms") or 0)
        lat_txt = f" · max {lat} ms" if lat > 0 else ""
        c_fail = [str(x) for x in (ver_data.get("canary_failures") or []) if x]
        fail_txt = f" (avvikelse: {', '.join(c_fail[:3])})" if c_fail else ""
        c_paths = [
            (str(p).rstrip("/") or "/")
            for p in (ver_data.get("canary_paths") or [])
            if str(p).strip()
        ]
        paths_label = ", ".join(c_paths[:6]) if c_paths else "/, /shop, /cart, /checkout"
        lines.append(f"Kanarie ({paths_label}): {c_pass}/{c_tot} OK{lat_txt}{fail_txt}")

    if ver_data.get("cache_flushed_and_retried"):
        lines.append("Självhelning: cache rensad + kanarie omprovad.")
    elif ver_data.get("cache_flush_recommended"):
        lines.append("💡 Tips: cachetömning rekommenderas vid kanarieavvikelse (separat WP_OPS_ADMIN-åtgärd).")

    p_url = str(ver_data.get("page_url") or "")
    p_st = str(ver_data.get("page_status") or "")
    p_http = ver_data.get("page_http_status")
    d_state = str(ver_data.get("delivery_state") or "")
    if d_state in {"deployed_unverified", "verification_failed", "rollback_required"}:
        state_sv = {
            "deployed_unverified": "⚠️ Ej helt verifierad (deployed_unverified)",
            "verification_failed": "❌ Verifiering misslyckades (verification_failed)",
            "rollback_required": "❌ Återställning rekommenderas (rollback_required)",
        }.get(d_state, d_state)
        lines.append(f"Leveransstatus: {state_sv}")
    if p_url:
        http_txt = f" · HTTP {p_http}" if p_http is not None else (" · utkast (kräver inloggning)" if p_st == "draft" else "")
        lines.append(f"Sida ({p_st or '-'}): {p_url}{http_txt}")
    p_ver = ver_data.get("page_verification")
    if isinstance(p_ver, dict) and p_ver.get("ok") is False:
        mismatches_txt = ", ".join(str(m) for m in (p_ver.get("mismatches") or []) if m)
        if mismatches_txt:
            lines.append(f"❌ Sidåterläsning avviker: {mismatches_txt}")

    batch_id = str(ver_data.get("batch_id") or "")
    change_ids = [str(c) for c in (ver_data.get("change_ids") or []) if str(c).strip()]
    cid = str(ver_data.get("change_id") or "")
    if cid:
        snap = "verifierad" if ver_data.get("snapshot_recorded") else "okänd"
        lines.append(f"Rollback-snapshot: {cid} ({snap}) · /wp rollback {cid}")
    if batch_id and len(change_ids) > 1:
        lines.append(
            f"Leveranspaket: {batch_id} ({len(change_ids)} ändringar: {', '.join(change_ids)}) · /wp rollback {batch_id}"
        )

    if ver_data.get("is_standalone_page_draft"):
        lines.append("Typ: fristående sidutkast (page_draft.json) — ändrar inte WooCommerces aktiva kassa-/tacksidemall.")

    for w in list(ver_data.get("warnings") or [])[:4]:
        lines.append(f"⚠️ {redact_secret_text(str(w))}")
    for err_line in list(ver_data.get("issues") or [])[:4]:
        lines.append(f"❌ {redact_secret_text(str(err_line))}")
    if verdict == "failed" and cid and ver_data.get("snapshot_recorded"):
        lines.append(f"Återställ snabbt: /wp rollback {cid} (eller knappen 'Återställ (Web)').")
    if plan_id:
        lines.append(f"Kör /wp verify {plan_id} när som helst för ny kontroll.")
    return lines


def _compact_verify_summary_line(ver_data: dict[str, Any]) -> str:
    verdict = str(ver_data.get("verdict") or "warn").lower()
    badge = {"passed": "✅ Godkänd", "warn": "⚠️ Varning", "failed": "❌ Fel"}.get(verdict, "⚠️")
    parts = [f"Automatisk validering: {badge}"]
    c_tot = int(ver_data.get("canary_total") or 0)
    c_pass = int(ver_data.get("canary_passed") or 0)
    if c_tot > 0:
        parts.append(f"kanarie {c_pass}/{c_tot}")
    p_http = ver_data.get("page_http_status")
    p_st = str(ver_data.get("page_status") or "")
    if p_http is not None:
        parts.append(f"HTTP {p_http}")
    elif p_st == "draft":
        parts.append("sida status=draft")
    out = " · ".join(parts)
    if ver_data.get("cache_flushed_and_retried"):
        out += " (cache rensad)"
    return out


def _persist_partial_wp_task(
    handler: Any,
    chat_id: str | int,
    *,
    site_id: str,
    plan_id: str,
    partial_batch_id: str,
    actor: str = "oscar",
) -> None:
    """Persist ``partial_batch_id`` in ``wp_ops_context['pending_wp_task']`` across restarts."""
    if not partial_batch_id:
        return
    store = getattr(handler, "store", None)
    if store is None or not hasattr(handler, "_update_session_atomic"):
        return
    try:
        from ecom_ops.bot.wp_session import build_pending_wp_task
        from ecom_ops.wp_ops.agent_tools import context_for_storage

        prev = store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        raw_ctx = session.get("wp_ops_context")
        ctx = dict(raw_ctx) if isinstance(raw_ctx, dict) else {}
        chan = str(getattr(handler, "channel", "telegram") or "telegram").strip() or "telegram"
        if not ctx:
            seeded = context_for_storage(
                actor=str(actor or "oscar").strip() or "oscar",
                channel=chan,
                conversation_id=f"{chan}:{chat_id}",
                site_id=site_id,
                operation_ids=(),
            )
            if isinstance(seeded, dict):
                ctx = seeded
        old_pending = ctx.get("pending_wp_task") if isinstance(ctx.get("pending_wp_task"), dict) else {}
        new_pending = build_pending_wp_task(
            site_id=str(old_pending.get("site_id") or site_id),
            prompt_mode="chat_wp_file",
            needs_sandbox=bool(old_pending.get("needs_sandbox")),
            last_tool=str(old_pending.get("last_tool") or ""),
            completed_tools=list(old_pending.get("completed_tools") or ()),
            plan_id=plan_id,
            product_id=old_pending.get("product_id"),
            preview_path=old_pending.get("preview_path"),
            focus_selector=old_pending.get("focus_selector"),
            stop_reason="incomplete",
            theme_slug=old_pending.get("theme_slug"),
            read_files=list(old_pending.get("read_files") or ()),
            discovery_notes=list(old_pending.get("discovery_notes") or ()),
            unlocked_capabilities=list(
                ctx.get("unlocked_capabilities") or old_pending.get("unlocked_capabilities") or ()
            ),
            partial_batch_id=partial_batch_id,
        )
        if new_pending is not None:
            ctx["pending_wp_task"] = new_pending
            handler._update_session_atomic(chat_id, session_updates={"wp_ops_context": ctx})
    except Exception as exc:
        log.debug("Could not persist partial_batch_id (%s)", type(exc).__name__)


def _format_partial_deploy_failure_sv(
    res: Any,
    *,
    stage_label: str,
    site_id: str,
    plan_id: str,
) -> str:
    """Format a structured Swedish partial-deployment report without false all-rolled-back claims."""
    data = getattr(res, "data", None) if not isinstance(res, dict) else res
    data = dict(data or {})
    error = redact_secret_text(str(data.get("error_class") or "OperationUnavailable"))
    batch_id = str(data.get("batch_id") or "").strip()
    target_site = str(data.get("target_site_id") or site_id or "").strip()
    item_outcomes = list(data.get("item_outcomes") or [])
    applied_count = int(data.get("applied_count") or 0)
    total_count = int(data.get("total_planned_count") or len(item_outcomes) or 0)
    partial_cids = [
        str(c).strip() for c in list(data.get("partial_applied_change_ids") or []) if str(c).strip()
    ]
    lines = [
        f"{stage_label} delvis utförd på {target_site} — avbröts vid fel ({error}).",
    ]
    if total_count > 0:
        lines.append(f"Utfall: {applied_count} av {total_count} objekt genomförda ({plan_id}).")
    if batch_id:
        lines.append(f"Batch-ID: {batch_id}")
    if partial_cids:
        shown = ", ".join(partial_cids[:6])
        if len(partial_cids) > 6:
            shown += f" (+{len(partial_cids) - 6})"
        lines.append(f"Change Vault-ID: {shown}")
    icon_map = {
        "applied": "✓",
        "write_outcome_unknown": "?",
        "prepared": "?",
        "rollback_outcome_unknown": "?",
        "failed": "✗",
        "write_failed": "✗",
        "rollback_verification_failed": "✗",
        "not_attempted": "○",
    }
    for row in item_outcomes[:12]:
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "not_attempted")
        icon = icon_map.get(st, "○")
        lbl = redact_secret_text(str(row.get("label") or row.get("target_ref") or "objekt"))
        cid = str(row.get("change_id") or "").strip()
        err_c = redact_secret_text(str(row.get("error_class") or "").strip())
        line = f"{icon} {lbl}: {st}"
        if cid:
            line += f" [{cid}]"
        if err_c:
            line += f" ({err_c})"
        lines.append(line)
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    if detail and detail != error:
        lines.append(detail[:260])
    lines.append("Kör INTE om i blindo — granska eller förhandsvisa återställning först.")
    return "\n".join(lines)


def _resolve_plan_batch_and_changes(
    handler: Any,
    chat_id: str | int,
    plan_id: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Resolve ``(resolved_site_id, batch_id, changes)`` for a ``wr-*`` plan."""
    from ecom_ops.wp_ops.change_ledger import ChangeLedger, valid_batch_id
    from ecom_ops.wp_ops.review_plan import ReviewPlans
    from ecom_ops.wp_ops.service import WpOpsService

    svc = WpOpsService()
    ledger = ChangeLedger(data_dir=svc.data_dir)
    plan = ReviewPlans(data_dir=svc.data_dir).get(plan_id) or {}

    prev = handler.store.get(chat_id) or {} if getattr(handler, "store", None) is not None else {}
    session = dict(prev.get("session") or {})
    wp_ctx = session.get("wp_ops_context") if isinstance(session.get("wp_ops_context"), dict) else {}
    ptask = wp_ctx.get("pending_wp_task") if isinstance(wp_ctx.get("pending_wp_task"), dict) else {}
    last_out = session.get("last_action_outcome") if isinstance(session.get("last_action_outcome"), dict) else {}

    promo = plan.get("production_promotion") if isinstance(plan.get("production_promotion"), dict) else {}
    promo_part = plan.get("promotion_partial") if isinstance(plan.get("promotion_partial"), dict) else {}
    stg_dep = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}

    batch_id = (
        str(promo.get("batch_id") or "")
        or str(promo_part.get("batch_id") or "")
        or str(stg_dep.get("batch_id") or "")
        or str(ptask.get("partial_batch_id") or "")
        or (str(last_out.get("batch_id") or "") if last_out.get("plan_id") == plan_id else "")
    ).strip()

    target_site = (
        str(promo_part.get("target_site_id") or "")
        or str(promo.get("production_site_id") or "")
        or str(stg_dep.get("staging_site_id") or "")
        or (str(ptask.get("site_id") or "") if ptask.get("plan_id") in {None, "", plan_id} else "")
        or str(plan.get("site_id") or "")
    ).strip()

    rows: list[dict[str, Any]] = []
    if batch_id and valid_batch_id(batch_id):
        rows = ledger.list_batch_changes(batch_id, site_id=target_site or None)
        if not rows and target_site:
            rows = ledger.list_batch_changes(batch_id, site_id=None)
    if not rows:
        candidates = ledger.list_changes(target_site or None, limit=50)
        rows = [
            r
            for r in candidates
            if str((r.get("metadata") or {}).get("plan_id") or "") == plan_id
        ]
        if rows and not batch_id:
            batch_id = str(rows[0].get("batch_id") or "").strip()
    if rows:
        target_site = str(rows[0].get("site_id") or target_site)
    return target_site, batch_id, rows


def _format_change_status_tag_sv(row: dict[str, Any] | None) -> str:
    """Format a compact status tag including uncertain write and rollback verification states."""
    data = row if isinstance(row, dict) else {}
    status = str(data.get("status") or "-").strip() or "-"
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    rb_status = str(meta.get("rollback_status") or "").strip()
    rec_pending = bool(meta.get("reconciliation_pending"))
    parts: list[str] = [status]
    if rb_status and rb_status != status:
        parts.append(rb_status)
    labels = {
        "prepared": "påbörjad, ej bekräftad",
        "write_outcome_unknown": "okänt skrivutfall",
        "write_failed": "ej skriven",
        "verification_failed": "verifiering misslyckades",
        "verification_pending": "väntar på verifiering",
        "rollback_verification_failed": "återställning ej verifierad",
        "rollback_outcome_unknown": "okänt återställningsutfall",
        "rollback_unverified": "återställning ej verifierbar",
    }
    note = labels.get(rb_status) or labels.get(status) or ""
    if rec_pending and status not in {"write_outcome_unknown", "rollback_outcome_unknown", "prepared"}:
        note = f"{note}; avstämning krävs" if note else "avstämning krävs"
    if len(parts) > 1 or note:
        prefix = " / ".join(parts)
        return f"{prefix} ({note})" if note else prefix
    return status


def _handle_wpreview_changes(
    handler: Any,
    chat_id: str | int,
    plan_id: str,
    *,
    actor: str,
) -> BotReply:
    target_site, batch_id, rows = _resolve_plan_batch_and_changes(handler, chat_id, plan_id)
    if not rows:
        return BotReply(text=f"Inga registrerade Change Vault-poster hittades för {plan_id}.")
    lines = [
        f"Change Vault för {plan_id} (sajt {target_site}"
        + (f", batch {batch_id}" if batch_id else "")
        + f", {len(rows)} post(er)):"
    ]
    for r in rows[:12]:
        lines.append(
            f"- {r.get('change_id')} | {_format_change_status_tag_sv(r)} | {r.get('target_ref')} | {r.get('summary')}"
        )
    url = changes_url(target_site)
    if url:
        lines.append(f"Webbpanel: {url}")
    if batch_id:
        lines.append(f"Förhandsvisa återställning: /wp rollback {batch_id}")
    lines.append("Skrivskyddad avstämning vid osäkert utfall: /wp reconcile <change-id>")
    _ = actor
    return BotReply(text="\n".join(lines))


def _handle_wpreview_rb_prev(
    handler: Any,
    chat_id: str | int,
    plan_id: str,
    *,
    actor: str,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    target_site, batch_id, rows = _resolve_plan_batch_and_changes(handler, chat_id, plan_id)
    if batch_id and target_site:
        batch_prev = WpOpsService().preview_batch_rollback(target_site, batch_id, actor=actor)
        if not batch_prev.get("ok"):
            err = str(batch_prev.get("error_class") or "PreviewFailed")
            return BotReply(text=f"Kunde inte förhandsvisa batch {batch_id} ({err}).")
        lines = [
            f"Samlad återställningsförhandsvisning {batch_id} (skrivskyddad)",
            (
                f"Sajt: {target_site} · Ändringar: {batch_prev.get('total', 0)} · "
                f"Återställningsbara: {batch_prev.get('rollbackable_count', 0)}"
                + (
                    f" · Överhoppade (ej skrivna): {batch_prev.get('skipped_failed_count', 0)}"
                    if batch_prev.get("skipped_failed_count")
                    else ""
                )
                + (
                    f" · Osäkert utfall: {batch_prev.get('unverified_count', 0)}"
                    if batch_prev.get("unverified_count")
                    else ""
                )
            ),
        ]
        for item in list(batch_prev.get("items") or [])[:12]:
            chg = item.get("change") if isinstance(item.get("change"), dict) else {}
            reason = str(item.get("block_reason") or "").strip()
            lines.append(
                f"- {chg.get('change_id') or '-'} | {_format_change_status_tag_sv(chg)} | "
                f"{chg.get('target_ref') or '-'}"
                + (f" [{reason}]" if reason else "")
            )
        reason_all = str(batch_prev.get("block_reason") or "blockerad")
        if batch_prev.get("drift_unknown_count"):
            lines.append(
                f"Obs: driftkontroll okänd (drift_unknown) för {batch_prev.get('drift_unknown_count')} post(er)."
            )
        if batch_prev.get("can_rollback"):
            lines.append("Hela paketet är redo för återställning i webbpanelen för Oscar.")
        else:
            lines.append(f"Ej återställningsbar som helhet nu: {reason_all}.")
            if reason_all in {"PostChangeDriftDetected", "DriftCheckUnknown"}:
                lines.append(
                    f"Obs: driftkontroll ({reason_all}) — kräver aktiv läsning eller uttryckligt drift-override av Oscar i webbpanelen eller CLI (--allow-drift-override)."
                )
        url = changes_url(target_site)
        lines.append(
            f"Öppna återställning i webbpanelen: {url}"
            if url
            else f"Webbpanel: /wp/{target_site}/changes (kräver inloggning)"
        )
        lines.append("Återställning körs aldrig direkt från textchatt.")
        return BotReply(text="\n".join(lines))
    if rows:
        cid = str(rows[0].get("change_id") or "")
        return handle_wp_rollback_command(handler, chat_id, actor, ["rollback", cid])
    return BotReply(text=f"Ingen batch eller ändring hittades för {plan_id}.")


def _handle_wpreview_stg_push(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    base_sha: str,
    work_sha: str,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_stg_push:{plan_id}",
        tool="wpreview_stg_push",
        label="Staging-kopia deploy",
        detail="Deployar verifierad sandlåda till kopplad staging-kopia",
        legacy_start="Skickar ändringar till staging-kopian...",
    )
    try:
        res = WpOpsService().deploy_to_staging(
            site_id,
            plan_id,
            base_sha256=base_sha,
            work_sha256=work_sha,
            actor=actor,
        )
    except Exception:
        tracker.fail("misslyckades", "Staging-kopia deploy: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok and data.get("executed") is True:
        staging_site_id = str(data.get("staging_site_id") or "")
        staging_change_id = str(data.get("change_id") or "")
        staging_batch_id = str(data.get("batch_id") or "")
        staging_change_ids = [str(c) for c in (data.get("change_ids") or []) if str(c).strip()]
        staging_products = [r for r in (data.get("product_results") or []) if isinstance(r, dict)]
        staging_page_url = str(data.get("staging_page_url") or "")
        preview_url = staging_page_url or str(data.get("preview_url") or "")
        staging_deploy = dict(data.get("staging_deploy") or {})
        artifact_kinds = list(staging_deploy.get("artifact_kinds") or [])
        tracker.complete("deployad till staging", "Staging-kopia deploy: klar.")

        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan={
                "plan_id": plan_id,
                "site_id": site_id,
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor=actor,
            callbacks=(f"wpreview:stg_ok:{plan_id}", f"wpreview:stg_no:{plan_id}"),
            allow_human_reviewers=True,
            ttl_seconds=_STAGING_REVIEW_TTL_SECONDS,
        )
        _bind_actionable_criteria_silently(
            handler,
            chat_id,
            plan={
                "plan_id": plan_id,
                "site_id": site_id,
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor=actor,
        )

        lines = [
            f"Deployad till staging-kopian ({staging_site_id or site_id}) för {plan_id}. Produktionen är oförändrad."
        ]
        if preview_url:
            lines.append(f"Förhandsvisning på staging: {preview_url}")
        if data.get("high_risk_warning") and data.get("high_risk_backup_change_id"):
            lines.append(
                f"⚠️ Hög risk — extra förhandsbackup sparad: {data['high_risk_backup_change_id']}"
            )
        if staging_change_id:
            lines.append(f"Change Vault-ID (staging): {staging_change_id}")
        if staging_batch_id and len(staging_change_ids) > 1:
            lines.append(
                f"Leveranspaket (staging): {staging_batch_id} ({len(staging_change_ids)} ändringar: {', '.join(staging_change_ids)})"
            )
        if staging_products:
            prod_desc = ", ".join(
                f"#{r.get('product_id')} ({', '.join(r.get('fields') or [])})"
                for r in staging_products
            )
            lines.append(f"Uppdaterade produkter ({len(staging_products)}): {prod_desc}")
        if artifact_kinds:
            lines.append(f"Artifakter: {', '.join(str(k) for k in artifact_kinds)}")
        ops_svc = WpOpsService()
        ops_data_dir = getattr(ops_svc, "data_dir", None)
        lines.extend(
            _workspace_product_callout_lines(
                site_id,
                plan_id,
                data_dir=ops_data_dir,
            )
        )
        lines.extend(
            _workspace_verification_summary_lines(
                site_id,
                plan_id,
                work_sha256=work_sha,
                data_dir=ops_data_dir,
            )
        )
        try:
            ver_res = ops_svc.verify_deployment(
                site_id, plan_id, target="staging", actor=actor
            )
            if isinstance(ver_res.data, dict):
                lines.append(_compact_verify_summary_line(ver_res.data))
        except Exception as ver_exc:
            log.debug("Post-staging verify skipped (%s)", type(ver_exc).__name__)
        lines.append(
            "Granska på staging och klicka 'Godkänn staging' (Jonatan eller Oscar) eller 'Begär ändring'."
        )
        review_url = review_plan_url(site_id, plan_id)
        return bot_reply(
            "\n".join(lines),
            actions=wp_staging_review_actions(
                plan_id,
                review_url=review_url,
                staging_url=preview_url,
            ),
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    is_partial = bool(
        data.get("executed") is True or data.get("partial_applied_change_ids")
    )
    if is_partial:
        tracker.fail(
            f"delvis utförd ({error})",
            f"Staging-kopia deploy: delvis utförd ({error}).",
        )
        partial_batch_id = str(data.get("batch_id") or "").strip()
        target_stg = str(data.get("target_site_id") or site_id).strip()
        _persist_partial_wp_task(
            handler,
            chat_id,
            site_id=target_stg,
            plan_id=plan_id,
            partial_batch_id=partial_batch_id,
            actor=actor,
        )
        msg = _format_partial_deploy_failure_sv(
            res, stage_label="Staging-deploy", site_id=target_stg, plan_id=plan_id
        )
        review_url = review_plan_url(site_id, plan_id)
        if review_url:
            msg = f"{msg}\nGranskning: {review_url} (kräver inloggning)"
        rep = bot_reply(
            msg,
            actions=wp_partial_deploy_actions(plan_id, has_batch=bool(partial_batch_id)),
        )
        rep.partial_batch_id = partial_batch_id
        return rep
    tracker.fail(f"skickades inte ({error})", f"Staging-kopia deploy: misslyckades ({error}).")
    rebound = False
    if error in _PREFLIGHT_REBINDABLE_ERRORS and data.get("executed") is not True:
        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan={
                "plan_id": plan_id,
                "site_id": site_id,
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor=actor,
            callbacks=(f"wpreview:stg_push:{plan_id}",),
            allow_human_reviewers=False,
            ttl_seconds=_STAGING_PUSH_TTL_SECONDS,
        )
        rebound = True
    reasons = [redact_secret_text(str(r)) for r in list(data.get("blocking_reasons") or []) if str(r).strip()]
    missing_flags = [redact_secret_text(str(f)) for f in list(data.get("missing_flags") or []) if str(f).strip()]
    missing_env = [redact_secret_text(str(e)) for e in list(data.get("missing_env") or []) if str(e).strip()]
    mirror_state = redact_secret_text(str(data.get("staging_mirror_state") or "").strip())
    msg = f"Staging-deploy misslyckades ({error}). Ingen ändring deployades."
    if mirror_state:
        msg = f"{msg}\nStaging-läge: {mirror_state}"
    if missing_flags:
        msg = f"{msg}\nSaknade flaggor: {', '.join(f'{f}=1' for f in missing_flags)}"
    if missing_env:
        msg = f"{msg}\nSaknade miljövariabler: {', '.join(missing_env)}"
    if reasons:
        msg = f"{msg}\nBlockerande orsaker: {', '.join(reasons)}"
    if error == "AcceptanceCriteriaUnmet":
        ver_lines = _workspace_verification_summary_lines(
            site_id,
            plan_id,
            work_sha256=work_sha,
            data_dir=getattr(WpOpsService(), "data_dir", None),
        )
        if ver_lines:
            msg = f"{msg}\n" + "\n".join(ver_lines)
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    review_url = review_plan_url(site_id, plan_id)
    if rebound:
        msg = f"{msg}\nBekräftelsen har inte förbrukats — försök igen när spärren är åtgärdad."
    if review_url:
        msg = f"{msg}\nGranskning: {review_url} (kräver inloggning)"
    return bot_reply(msg, actions=wp_staging_blocked_actions(review_url))


def _handle_wpreview_stg_ok(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    work_sha: str,
    base_sha: str = "",
    confirm_global_scope: bool = False,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_stg_ok:{plan_id}",
        tool="wpreview_stg_ok",
        label="Globalt staging-godkännande" if confirm_global_scope else "Staging-godkännande",
        detail="Registrerar mänskligt godkännande av staging-bygge",
        legacy_start="Registrerar staging-godkännande...",
    )
    try:
        res = WpOpsService().approve_staging_review(
            site_id,
            plan_id,
            work_sha256=work_sha,
            actor=actor,
            confirm_global_scope=confirm_global_scope,
        )
    except Exception:
        tracker.fail("misslyckades", "Staging-godkännande: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok:
        tracker.complete("staging godkänd", "Staging-godkännande: registrerat.")
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:stg_no:{plan_id}", actor=actor, all_chats=True
        )
        _cancel_sibling_staging_proposal(
            handler,
            chat_id,
            f"wpreview:stg_ok:{plan_id}" if confirm_global_scope else f"wpreview:stg_ok_g:{plan_id}",
            actor=actor,
            all_chats=True,
        )
        _clear_staging_review_hash(handler, chat_id, plan_id)
        if hasattr(handler, "_clear_review_tracking"):
            store = getattr(handler, "store", None)
            prev = (store.get(chat_id) or {}) if store is not None else {}
            session = dict(prev.get("session") or {})
            handler._clear_review_tracking(chat_id, session, plan_id)
        review_url = review_plan_url(site_id, plan_id)
        try:
            app_actor = resolve_actor(actor)
            can_promote_prod = app_actor.has(Permission.WP_OPS_ADMIN) and app_actor.has(
                Permission.CODE_EDIT
            )
        except Exception:
            can_promote_prod = False
        scope_note = " (inkl. global butiksändring)" if confirm_global_scope else ""
        lines = [
            f"Staging-granskning godkänd{scope_note} av {actor} för {plan_id} (revision {work_sha[:12]}).",
        ]
        if can_promote_prod:
            lines.append(
                f"Redo för produktion: klicka 'Förbered prod' (eller /wp promote {plan_id}) för 2-stegs bekräftelse, "
                f"eller validera först med 'Validera staging' (/wp verify {plan_id})."
            )
            return bot_reply(
                "\n".join(lines),
                actions=wp_staging_promote_actions(
                    review_url,
                    plan_id=plan_id,
                    allow_chat_promote_prep=True,
                ),
            )
        lines.append(
            "Planen är nu redo för Oscars promovering till produktion via Dashboard eller CLI (wp promote)."
        )
        if review_url:
            lines.append(f"Promovera i Dashboard: {review_url} (kräver inloggning)")
        else:
            lines.append(f"Dashboard: /wp/{site_id}/reviews/{plan_id} (kräver inloggning)")
        lines.append("Produktion deployas aldrig direkt med ett klick i chatten.")
        return bot_reply(
            "\n".join(lines),
            actions=wp_staging_promote_actions(review_url),
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    tracker.fail(f"misslyckades ({error})", f"Staging-godkännande: misslyckades ({error}).")
    if error == "GlobalScopeApprovalRequired" and not confirm_global_scope:
        from ecom_ops.wp_ops.review_plan import ReviewPlans

        plan_row = ReviewPlans().get(plan_id, site_id=site_id) or {
            "plan_id": plan_id,
            "site_id": site_id,
            "base_sha256": base_sha,
            "work_sha256": work_sha,
        }
        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan=plan_row,
            actor=actor,
            callbacks=(f"wpreview:stg_ok_g:{plan_id}", f"wpreview:stg_no:{plan_id}"),
            allow_human_reviewers=True,
            ttl_seconds=_STAGING_REVIEW_TTL_SECONDS,
            global_scope_confirm_pending=True,
        )
        global_comps = [c for c in (data.get("global_scope_components") or []) if isinstance(c, dict)]
        paths = ", ".join(str(c.get("path") or "") for c in global_comps[:5] if c.get("path"))
        scope_label = f" ({paths})" if paths else ""
        review_url = review_plan_url(site_id, plan_id)
        lines = [
            "Staging-godkännande registrerades inte (GlobalScopeApprovalRequired).",
            f"🌍 GLOBAL BUTIKSÄNDRING{scope_label}: påverkar alla produkter i butiken.",
            "Bekräfta medvetet att ändringen får gälla ALLA produkter genom att klicka 'Godkänn globalt' nedan, eller välj 'Begär ändring'.",
        ]
        if review_url:
            lines.append(f"Granskning: {review_url} (kräver inloggning)")
        return bot_reply(
            "\n".join(lines),
            actions=wp_staging_global_confirm_actions(plan_id, review_url=review_url),
        )
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Staging-godkännande registrerades inte ({error})."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    return BotReply(text=msg)


def _handle_wpreview_stg_no(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    work_sha: str,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_stg_no:{plan_id}",
        tool="wpreview_stg_no",
        label="Begär ändring på staging",
        detail="Återför staging-bygge till sandlådeiteration",
        legacy_start="Avvisar staging-bygge och återför till sandlådan...",
    )
    try:
        res = WpOpsService().reject_staging_review(
            site_id,
            plan_id,
            work_sha256=work_sha,
            actor=actor,
        )
    except Exception:
        tracker.fail("misslyckades", "Begär ändring på staging: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok:
        tracker.complete("återförd till sandlåda", "Begär ändring på staging: klart.")
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:stg_ok:{plan_id}", actor=actor, all_chats=True
        )
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:stg_ok_g:{plan_id}", actor=actor, all_chats=True
        )
        _clear_staging_review_hash(handler, chat_id, plan_id)
        return BotReply(
            text=(
                f"Staging-bygge för {plan_id} avvisades av {actor} och återfördes till sandlådan "
                "(tests_passed). Beskriv önskade justeringar i chatten så tar vi fram en ny version."
            )
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    tracker.fail(f"misslyckades ({error})", f"Begär ändring på staging: misslyckades ({error}).")
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Kunde inte avvisa staging-bygge ({error})."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    return BotReply(text=msg)


def _handle_wpreview_criterion(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    work_sha: str,
    crit_token: str,
    decision: str,
    callback_token: str,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    criterion = resolve_criterion_from_token(crit_token)
    if not criterion:
        return BotReply(text=f"Okänt acceptanskriterium ({crit_token}) för {plan_id}.")

    dec_sv = "godkänd" if decision == "approved" else "avvisad"
    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_crit:{plan_id}:{crit_token}",
        tool="wpreview_crit_ok" if decision == "approved" else "wpreview_crit_no",
        label=f"Kriteriegranskning ({dec_sv})",
        detail=f"Registrerar {dec_sv} granskning för {criterion}",
        legacy_start="Registrerar kriteriegranskning...",
    )
    try:
        res = WpOpsService().record_criterion_review(
            site_id,
            plan_id,
            criterion=criterion,
            decision=decision,
            work_sha256=work_sha,
            actor=actor,
            callback_token=callback_token,
        )
    except Exception:
        tracker.fail("misslyckades", "Kriteriegranskning: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok:
        tracker.complete(dec_sv, f"Kriteriegranskning: {dec_sv}.")
        code = criterion_short_code(criterion)
        sib = (
            f"wpreview:cno:{plan_id}:{code}"
            if decision == "approved"
            else f"wpreview:cok:{plan_id}:{code}"
        )
        _cancel_sibling_staging_proposal(handler, chat_id, sib, actor=actor, all_chats=True)
        return BotReply(
            text=f"Kriteriegranskning registrerades: {dec_sv} ({criterion}) för {plan_id} av {actor}."
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    tracker.fail(f"misslyckades ({error})", f"Kriteriegranskning: misslyckades ({error}).")
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Kunde inte registrera kriteriegranskning ({error})."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    return BotReply(text=msg)


def _workspace_product_callout_lines(
    site_id: str,
    plan_id: str,
    *,
    data_dir: Path | None = None,
    staging_deploy: dict[str, Any] | None = None,
) -> list[str]:
    """Build explicit commercial-price, diff/preserved-fields, global-scope, and coverage warning lines for Telegram."""
    try:
        from ecom_ops.wp_ops.commercial_validation import build_product_diff_preview_lines
        from ecom_ops.wp_ops.review.plans import ReviewPlans
        from ecom_ops.wp_ops.review.preview_coordinator import _load_product_edits
        from ecom_ops.wp_ops.review.workspace_io import workspace_root
        from ecom_ops.wp_ops.staging_promotion import _collect_workspace_code_files
        from ecom_ops.wp_ops.woo_dev_engine import (
            analyze_product_edits_coverage,
            detect_global_scope_components,
        )

        resolved_data_dir = (
            Path(data_dir)
            if data_dir is not None
            else Path(os.environ.get("AZOM_DATA_DIR") or ".azom-data")
        )
        root = workspace_root(resolved_data_dir, site_id, plan_id)
        work_dir = root / "work"
        code_files = _collect_workspace_code_files(work_dir)
        global_comps = detect_global_scope_components(code_files)
        product_edits = _load_product_edits(work_dir)
        cov = (
            analyze_product_edits_coverage(product_edits, workspace_files=code_files)
            if isinstance(product_edits, dict)
            else {}
        )
        stg_dep_meta = staging_deploy
        if stg_dep_meta is None:
            raw_p = ReviewPlans(data_dir=resolved_data_dir).get(plan_id, site_id=site_id)
            if isinstance(raw_p, dict) and isinstance(raw_p.get("staging_deploy"), dict):
                stg_dep_meta = raw_p.get("staging_deploy")
    except Exception:
        return []

    out: list[str] = []
    if global_comps:
        paths = ", ".join(str(c.get("path") or "") for c in global_comps[:4])
        out.append(
            f"🌍 GLOBAL BUTIKSÄNDRING ({paths}): påverkar alla produkter i butiken och kräver uttryckligt globalt godkännande!"
        )
    comm_entries = [e for e in (cov.get("commercial_price_entries") or []) if isinstance(e, dict)]
    if comm_entries:
        parts = []
        for entry in comm_entries[:5]:
            p_bits = []
            if entry.get("regular_price") is not None:
                p_bits.append(f"ordinarie={entry['regular_price']}")
            if entry.get("sale_price") is not None:
                p_bits.append(f"kampanj={entry['sale_price'] or '<rensad>'}")
            if p_bits:
                parts.append(f"{entry.get('target') or 'produkt'} ({', '.join(p_bits)})")
        if parts:
            out.append(
                f"💰 KOMMERSIELL PRISÄNDRING: {', '.join(parts)} — ändrar verkligt WooCommerce-pris!"
            )
    prod_rows = [
        r
        for r in ((stg_dep_meta or {}).get("product_results") or [])
        if isinstance(r, dict)
    ]
    for prow in prod_rows[:5]:
        before_snap = dict(prow.get("preserved_snapshot") or {}) if isinstance(prow.get("preserved_snapshot"), dict) else {}
        if isinstance(prow.get("before_subset"), dict):
            before_snap.update(prow["before_subset"])
        p_id = str(prow.get("product_id") or "?")
        p_name = str(
            prow.get("name")
            or (prow.get("after_subset") or {}).get("name")
            or (prow.get("before_subset") or {}).get("name")
            or f"Produkt #{p_id}"
        )
        out.extend(
            build_product_diff_preview_lines(
                product_id=p_id,
                product_name=p_name,
                before_product=before_snap,
                price_diff=prow.get("price_diff") if isinstance(prow.get("price_diff"), dict) else None,
                fields=[str(f) for f in (prow.get("fields") or []) if f],
            )
        )
    unmapped = [str(f) for f in (cov.get("unmapped_preview_fields") or []) if f]
    ambiguous = [str(f) for f in (cov.get("ambiguous_price_fields") or []) if f]
    missing_cov = [*ambiguous, *unmapped]
    if missing_cov:
        out.append(
            f"⚠️ Ej deployerbara förhandsgranskningsfält: {', '.join(missing_cov)} "
            "(kräver bunden kod/hook i arbetsytan före deploy)."
        )
    return out


def _workspace_verification_summary_lines(
    site_id: str,
    plan_id: str,
    *,
    work_sha256: str = "",
    data_dir: Path | None = None,
    actor: str = "agent",
    plan_row: dict[str, Any] | None = None,
) -> list[str]:
    """Render concise Swedish verification profile, scenario/viewport & acceptance summary lines."""
    try:
        from ecom_ops.wp_ops.review.workspace_io import read_manifest, workspace_root
        from ecom_ops.wp_ops.status_report_sv import build_mission_status_report_sv
        from ecom_ops.wp_ops.verification_policy import VerificationPolicyService

        resolved_data_dir = (
            Path(data_dir)
            if data_dir is not None
            else Path(os.environ.get("AZOM_DATA_DIR") or ".azom-data")
        )
        root = workspace_root(resolved_data_dir, site_id, plan_id)
        if not root.is_dir():
            return []
        snap = VerificationPolicyService.inspect_workspace_summary(root, work_sha256=work_sha256)
        resolved_plan = plan_row
        if resolved_plan is None:
            try:
                from ecom_ops.wp_ops.review.plans import ReviewPlans

                resolved_plan = ReviewPlans(data_dir=resolved_data_dir).get(plan_id, site_id=site_id) or read_manifest(root)
            except Exception:
                resolved_plan = {"site_id": site_id, "plan_id": plan_id, "work_sha256": work_sha256}
        _pending_data: dict[str, Any] | None = None
        try:
            from ecom_ops.wp_ops.service import WpOpsService

            _pr = WpOpsService().get_pending_reviews(site_id, plan_id, actor=actor)
            if _pr.ok and isinstance(_pr.data, dict):
                _pending_data = dict(_pr.data)
        except Exception:
            _pending_data = None
        sv_report = build_mission_status_report_sv(
            site_id=site_id,
            plan_id=plan_id,
            plan_row=resolved_plan,
            ws_root=root,
            actor=actor,
            pending_reviews_data=_pending_data,
        )
    except Exception:
        return []

    out: list[str] = []
    if sv_report:
        out.append(
            f"📋 {sv_report.get('headline_sv')} · Status: {sv_report.get('state_label_sv')} · Nästa steg: {sv_report.get('next_action_sv')}"
        )
    acc_status = (
        "klar"
        if snap["acceptance_ready"]
        else ("ej körd" if not snap["acceptance_present"] else "blockerad")
    )
    out.append(
        f"🧪 Verifieringsprofil: {snap['profile_id']} · Acceptans {snap['criteria_passed']}/{snap['criteria_total']} ({acc_status})"
    )
    if snap["acceptance_invalidated"]:
        trig = snap["acceptance_invalidated_by"] or "uppdaterat test"
        out.append(
            f"⚠️ Tidigare acceptansrapport ogiltigförklarad efter uppdaterat testresultat ({trig}) — kör om verifieringen."
        )
    elif snap["acceptance_evidence_changed"]:
        out.append(
            "⚠️ Underliggande testartefakter har ändrats efter acceptansrapporten — kör om acceptansverifiering."
        )
    elif snap["acceptance_stale"]:
        out.append("⚠️ Acceptansrapporten gäller en äldre arbetsyterevision — kör om acceptansverifiering.")

    pf = snap["purchase_flow"]
    if pf["present"]:
        if pf["is_diagnostic_subset"]:
            out.append(
                f"🛒 Köpflöde (diagnostiskt deltest): {pf['passed_count']}/{pf['total_count']} scenarier (kräver 10/10 för godkännande)"
            )
        else:
            pf_badge = "✅" if (pf["passed"] and pf["runtime_verified"]) else ("⏸️" if not pf["runtime_verified"] else "❌")
            mode_lbl = "PHP-körd" if pf["runtime_verified"] else "statisk förkontroll"
            out.append(f"🛒 Köpflöde: {pf_badge} {pf['passed_count']}/{pf['total_count']} scenarier ({mode_lbl})")

    ba = snap["browser_audit"]
    if ba["present"]:
        covered_txt = ", ".join(ba["covered_classes"]) or "inga"
        if ba["missing_classes"]:
            out.append(
                f"📱 Skärmtäckning (ofullständig): {covered_txt} · saknas: {', '.join(ba['missing_classes'])}"
            )
        else:
            out.append(f"📱 Skärmtäckning: {'✅' if ba['ok'] else '❌'} {covered_txt}")

    vr = snap["visual_regression"]
    if vr["present"]:
        ratio_pct = round(float(vr.get("worst_diff_ratio") or 0.0) * 100.0, 2)
        out.append(
            f"🖼️ Visuell regression: {'✅' if vr['ok'] else '❌'} {vr['status']} (max diff {ratio_pct}%)"
        )

    if snap["pending_human_review"]:
        out.append(
            f"👁️ Manuell granskning krävs: {', '.join(snap['pending_human_review'])}"
        )
    return out


def _plan_global_scope_components(
    raw_plan: dict[str, Any],
    *,
    data_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return detected global-scope components from ``staging_deploy`` or workspace code files."""
    stg_dep = raw_plan.get("staging_deploy")
    if isinstance(stg_dep, dict):
        recorded = stg_dep.get("global_scope_components")
        if isinstance(recorded, list) and recorded:
            return [dict(c) for c in recorded if isinstance(c, dict)]
    site_id = str(raw_plan.get("site_id") or "").strip()
    plan_id = str(raw_plan.get("plan_id") or "").strip().lower()
    if not (site_id and plan_id):
        return []
    try:
        from ecom_ops.wp_ops.review.workspace_io import workspace_root
        from ecom_ops.wp_ops.staging_promotion import _collect_workspace_code_files
        from ecom_ops.wp_ops.woo_dev_engine import detect_global_scope_components

        resolved_data_dir = (
            Path(data_dir)
            if data_dir is not None
            else Path(os.environ.get("AZOM_DATA_DIR") or ".azom-data")
        )
        root = workspace_root(resolved_data_dir, site_id, plan_id)
        code_files = _collect_workspace_code_files(root / "work")
        return detect_global_scope_components(code_files)
    except Exception as exc:
        log.debug("Global scope lookup skipped for %s (%s)", plan_id, type(exc).__name__)
        return []


def _handle_wpreview_prod_prep(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
) -> BotReply:
    from ecom_ops.runtime_env import allow_prod_page_publish, env_flag
    from ecom_ops.wp_ops.deploy_orchestrator import live_deploy_enabled
    from ecom_ops.wp_ops.review.store import check_staging_approval
    from ecom_ops.wp_ops.review_plan import ReviewPlans
    from ecom_ops.wp_ops.staging_promotion import _promotion_partial_block

    if env_flag("AZOM_WP_DEPLOY_KILL"):
        return BotReply(
            text="Produktionsdeploy blockerad (DeployKillSwitchActive): Nödstopp AZOM_WP_DEPLOY_KILL är aktivt."
        )
    if not is_mock_mode() and not live_deploy_enabled():
        return BotReply(
            text=(
                "Produktionsdeploy blockerad (LiveDeployDisabled): "
                "Live-deploy kräver AZOM_WP_LIVE_DEPLOY_ENABLED=1 i serverns miljö."
            )
        )

    plans = ReviewPlans()
    raw_plan = plans.get(plan_id, site_id=site_id) or plans.get(plan_id)
    if raw_plan is None:
        return BotReply(text=f"Produktion förbereddes inte (UnknownPlan): {plan_id} hittades inte.")
    p_status = str(raw_plan.get("status") or "")
    if p_status != "staging_approved":
        return BotReply(
            text=(
                f"Produktion kan bara förberedas från 'staging_approved' (aktuell status: {p_status}). "
                f"Kör /wp plan {plan_id} för detaljer."
            )
        )
    owner_site = str(raw_plan.get("site_id") or site_id)
    base_hash = str(raw_plan.get("base_sha256") or "")
    work_hash = str(raw_plan.get("work_sha256") or "")
    blocked = plans.store.gate_guard(raw_plan, base_hash, work_hash)
    if blocked is not None:
        error_class = (blocked.data or {}).get("error_class", "ReviewBlocked")
        return BotReply(text=f"Produktionsunderlaget är ogiltigt ({error_class}). Kör /wp plan {plan_id}.")
    partial_block = _promotion_partial_block(raw_plan, plan_id=plan_id, site_id=owner_site)
    if partial_block is not None:
        return BotReply(
            text=f"Produktion förbereddes inte (PromotionPartialBlocked). {partial_block.message}"
        )
    approval_error = check_staging_approval(
        raw_plan, expected_staging_site_id=paired_staging_site_id_for(owner_site), work_sha256=work_hash
    )
    if approval_error:
        error_class, message = approval_error
        return BotReply(text=f"Produktion förbereddes inte ({error_class}). {message}")
    stg_app = raw_plan.get("staging_approval") if isinstance(raw_plan.get("staging_approval"), dict) else {}
    stg_dep = raw_plan.get("staging_deploy") if isinstance(raw_plan.get("staging_deploy"), dict) else {}
    app_by = str(stg_app.get("approved_by") or "-")
    work_sha = str(raw_plan.get("work_sha256") or "")[:12]
    artifacts = [str(a) for a in (stg_dep.get("artifact_kinds") or []) if a]
    is_high_risk = str(raw_plan.get("risk") or "").lower() == "high"
    resolved_data_dir = (
        getattr(plans, "data_dir", None)
        or getattr(getattr(plans, "store", None), "data_dir", None)
    )
    global_comps = _plan_global_scope_components(raw_plan, data_dir=resolved_data_dir)
    review_url = review_plan_url(owner_site, plan_id)
    lines = [
        f"Produktionspromovering förberedd för {plan_id} ({owner_site})",
        f"Revision: {work_sha or '-'} · Godkänd på staging av: {app_by}",
    ]
    if artifacts:
        lines.append(f"Artifakter: {', '.join(artifacts)}")
    lines.extend(
        _workspace_product_callout_lines(
            owner_site,
            plan_id,
            data_dir=resolved_data_dir,
            staging_deploy=stg_dep,
        )
    )
    has_page_draft = "page_draft" in artifacts
    if not has_page_draft:
        try:
            from ecom_ops.wp_ops.review.workspace_io import workspace_root

            if resolved_data_dir is not None:
                has_page_draft = (
                    workspace_root(Path(resolved_data_dir), owner_site, plan_id) / "work" / "page_draft.json"
                ).is_file()
        except Exception as exc:
            log.debug("page_draft check skipped in prod_prep: %s", type(exc).__name__)
    is_existing_page = bool(
        stg_dep.get("prod_page_before_sha256")
        or (isinstance(raw_plan.get("draft_page"), dict) and raw_plan["draft_page"].get("id"))
    )
    can_publish_page = bool(has_page_draft and allow_prod_page_publish())
    lines.extend(
        _workspace_verification_summary_lines(
            owner_site,
            plan_id,
            work_sha256=work_hash,
            data_dir=resolved_data_dir,
        )
    )
    if global_comps:
        if not any("GLOBAL BUTIKSÄNDRING" in ln for ln in lines):
            paths = ", ".join(str(c.get("path") or "") for c in global_comps[:4] if c.get("path"))
            lines.append(
                f"🌍 GLOBAL BUTIKSÄNDRING ({paths}): påverkar alla produkter i butiken och kräver uttryckligt globalt godkännande!"
            )
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:prod_promote:{plan_id}", actor=actor
        )
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:prod_prom_p:{plan_id}", actor=actor
        )
        bind_cbs_g: tuple[str, ...] = (
            (f"wpreview:prod_prom_g:{plan_id}", f"wpreview:prod_prom_gp:{plan_id}")
            if can_publish_page
            else (f"wpreview:prod_prom_g:{plan_id}",)
        )
        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan=raw_plan,
            actor=actor,
            callbacks=bind_cbs_g,
            allow_human_reviewers=False,
            ttl_seconds=_PROD_PROMOTE_TTL_SECONDS,
            global_scope_confirm_pending=True,
        )
        if is_high_risk:
            lines.append("⚠️ Hög risk: extra förhandsbackup tas automatiskt i Ändringsloggen före deploy.")
        if can_publish_page:
            lines.append(
                "🌍 Global butiksändring kräver uttryckligt godkännande: välj 'Global prod-utkast' "
                "(sidutkast som draft) eller 'Global + publicera' (publicerar sidan live)."
            )
        else:
            if has_page_draft:
                lines.append("📝 Sidutkast deployas som status='draft' (publik publicering kräver AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1).")
            lines.append(
                "🌍 Global butiksändring kräver uttryckligt godkännande: klicka 'Bekräfta global prod' "
                "för att godkänna ändringen för ALLA produkter och deploya till produktion."
            )
        return bot_reply(
            "\n".join(lines),
            actions=wp_prod_promote_global_confirm_actions(
                plan_id,
                review_url=review_url,
                has_page_draft=has_page_draft,
                allow_page_publish=can_publish_page,
            ),
        )
    bind_cbs: tuple[str, ...] = (
        (f"wpreview:prod_promote:{plan_id}", f"wpreview:prod_prom_p:{plan_id}")
        if can_publish_page
        else (f"wpreview:prod_promote:{plan_id}",)
    )
    bind_staging_callback_proposals(
        handler,
        chat_id,
        plan=raw_plan,
        actor=actor,
        callbacks=bind_cbs,
        allow_human_reviewers=False,
        ttl_seconds=_PROD_PROMOTE_TTL_SECONDS,
    )
    if is_high_risk:
        lines.append("⚠️ Hög risk: extra förhandsbackup tas automatiskt i Ändringsloggen före deploy.")
    if can_publish_page:
        pub_btn_word = "Uppdatera sida" if is_existing_page else "Publicera sida"
        lines.append(
            f"Välj 'Prod-utkast' (skriver sidan som status='draft') eller '{pub_btn_word}' "
            "(publicerar sidan direkt till produktion) — därefter körs automatisk efterkontroll."
        )
    else:
        if has_page_draft:
            lines.append("📝 Sidutkast deployas som status='draft' (publik publicering kräver AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1).")
        lines.append("Klicka 'Bekräfta prod' för att deploya till produktion och automatiskt validera resultatet.")
    return bot_reply(
        "\n".join(lines),
        actions=wp_prod_promote_confirm_actions(
            plan_id,
            review_url=review_url,
            has_page_draft=has_page_draft,
            allow_page_publish=can_publish_page,
            is_existing_page=is_existing_page,
        ),
    )


def _handle_wpreview_prod_promote(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    base_sha: str,
    work_sha: str,
    confirm_global_scope: bool = False,
    publish_page: bool = False,
    on_progress: ProgressCallback | None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_prod_promote:{plan_id}",
        tool="wpreview_prod_promote",
        label="Global produktionsdeploy" if confirm_global_scope else "Produktionsdeploy",
        detail="Promoverar godkänt staging-bygge till produktion och validerar",
        legacy_start="Promoverar till produktion...",
    )
    try:
        res = WpOpsService().promote_to_production(
            site_id,
            plan_id,
            base_sha256=base_sha,
            work_sha256=work_sha,
            actor=actor,
            publish_page=publish_page,
            confirm_global_scope=confirm_global_scope,
        )
    except Exception:
        tracker.fail("misslyckades", "Produktionsdeploy: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok and data.get("executed") is True:
        prod_site_id = str(data.get("site_id") or site_id)
        change_id = str(data.get("change_id") or "")
        batch_id = str(data.get("batch_id") or "")
        change_ids = [str(c) for c in (data.get("change_ids") or []) if str(c).strip()]
        product_results = [r for r in (data.get("product_results") or []) if isinstance(r, dict)]
        prod_url = str(data.get("prod_page_url") or "")
        prod_status = str(data.get("prod_page_status") or "")

        executed_cb = (
            f"wpreview:prod_prom_gp:{plan_id}"
            if (confirm_global_scope and publish_page)
            else (
                f"wpreview:prod_prom_g:{plan_id}"
                if confirm_global_scope
                else (
                    f"wpreview:prod_prom_p:{plan_id}"
                    if publish_page
                    else f"wpreview:prod_promote:{plan_id}"
                )
            )
        )
        for cand_cb in (
            f"wpreview:prod_promote:{plan_id}",
            f"wpreview:prod_prom_g:{plan_id}",
            f"wpreview:prod_prom_p:{plan_id}",
            f"wpreview:prod_prom_gp:{plan_id}",
        ):
            if cand_cb != executed_cb:
                _cancel_sibling_staging_proposal(
                    handler, chat_id, cand_cb, actor=actor, all_chats=True
                )
        _clear_staging_review_hash(handler, chat_id, plan_id)
        if hasattr(handler, "_clear_review_tracking"):
            store = getattr(handler, "store", None)
            prev = (store.get(chat_id) or {}) if store is not None else {}
            session = dict(prev.get("session") or {})
            handler._clear_review_tracking(chat_id, session, plan_id)

        ver_data: dict[str, Any] = {}
        ver_exc_name = ""
        try:
            ver_res = WpOpsService().verify_deployment(
                prod_site_id, plan_id, target="production", actor=actor
            )
            if isinstance(ver_res.data, dict):
                ver_data = dict(ver_res.data)
        except Exception as ver_exc:
            ver_exc_name = type(ver_exc).__name__
            log.warning("Post-prod verify failed for %s (%s): %s", plan_id, prod_site_id, ver_exc_name)

        if ver_exc_name:
            ver_data = {
                "verdict": "warn",
                "delivery_state": "deployed_unverified",
                "target": "production",
                "target_site_id": prod_site_id,
                "plan_id": plan_id,
                "change_id": change_id,
                "batch_id": batch_id,
                "change_ids": change_ids,
                "snapshot_recorded": False,
                "issues": [],
                "warnings": [f"Efterkontroll misslyckades ({ver_exc_name}) — leverans ej fullt verifierad."],
            }

        delivery_state = str(ver_data.get("delivery_state") or "")
        ver_verdict = str(ver_data.get("verdict") or ("passed" if ver_data else "unverified")).lower()
        if not delivery_state:
            delivery_state = (
                "rollback_required"
                if ver_verdict == "failed" and ver_data.get("snapshot_recorded")
                else ("verification_failed" if ver_verdict == "failed" else "deployed_verified")
            )

        if delivery_state in {"rollback_required", "verification_failed"} or ver_verdict == "failed":
            tracker.fail("verifiering misslyckades", "Produktionsdeploy: efterkontroll misslyckades.")
            headline = f"❌ Promoverad till produktion ({prod_site_id}) för {plan_id}, men efterkontrollen MISSLYCKADES."
        elif delivery_state == "deployed_unverified":
            tracker.complete("promoverad (ej verifierad)", "Produktionsdeploy: ej helt verifierad.")
            headline = f"⚠️ Promoverad till produktion ({prod_site_id}) för {plan_id} — ej fullt verifierad."
        else:
            tracker.complete("promoverad till prod", "Produktionsdeploy: klar.")
            headline = f"✅ Promoverad till produktion ({prod_site_id}) för {plan_id}."

        lines = [headline]
        if change_id:
            lines.append(f"Change Vault-ID: {change_id} · Återställ med /wp rollback {change_id}")
        if batch_id and len(change_ids) > 1:
            lines.append(
                f"Leveranspaket: {batch_id} ({len(change_ids)} ändringar: {', '.join(change_ids)})"
            )
            lines.append(f"Återställ hela paketet: /wp rollback {batch_id}")
        if product_results:
            prod_desc = ", ".join(
                f"#{r.get('product_id')} ({', '.join(r.get('fields') or [])})"
                for r in product_results
            )
            lines.append(f"Uppdaterade produkter ({len(product_results)}): {prod_desc}")
        if prod_url:
            lines.append(f"Produktionssida ({prod_status or '-'}): {prod_url}")
        if data.get("high_risk_warning") and data.get("high_risk_backup_change_id"):
            lines.append(f"⚠️ Hög risk — extra förhandsbackup sparad: {data['high_risk_backup_change_id']}")
        if data.get("shared_backup_domain_warning"):
            lines.append(
                "⚠️ Produktion och staging delar backupdomän — sidan skrevs som status='draft' på samma instans."
            )
        if ver_data:
            lines.append("")
            lines.extend(_format_deploy_verification(ver_data))
        review_url = review_plan_url(site_id, plan_id)
        rb_cid = str(ver_data.get("change_id") or change_id or "")
        rb_url = (
            changes_url(prod_site_id, rb_cid)
            if (ver_data.get("verdict") == "failed" or delivery_state == "rollback_required")
            and rb_cid
            and ver_data.get("snapshot_recorded")
            else None
        )
        return bot_reply(
            "\n".join(lines),
            actions=wp_post_deploy_verify_actions(
                plan_id,
                target="production",
                review_url=review_url,
                rollback_url=rb_url,
            ),
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    is_partial = bool(
        data.get("executed") is True
        or data.get("partial_applied_change_ids")
        or data.get("promotion_partial")
    )
    if is_partial:
        tracker.fail(
            f"delvis utförd ({error})",
            f"Produktionsdeploy: delvis utförd ({error}).",
        )
        partial_batch_id = str(data.get("batch_id") or "").strip()
        target_prod = str(data.get("target_site_id") or site_id).strip()
        _persist_partial_wp_task(
            handler,
            chat_id,
            site_id=target_prod,
            plan_id=plan_id,
            partial_batch_id=partial_batch_id,
            actor=actor,
        )
        msg = _format_partial_deploy_failure_sv(
            res, stage_label="Produktionsdeploy", site_id=target_prod, plan_id=plan_id
        )
        review_url = review_plan_url(site_id, plan_id)
        if review_url:
            msg = f"{msg}\nGranskning: {review_url} (kräver inloggning)"
        rep = bot_reply(
            msg,
            actions=wp_partial_deploy_actions(plan_id, has_batch=bool(partial_batch_id)),
        )
        rep.partial_batch_id = partial_batch_id
        return rep
    tracker.fail(f"misslyckades ({error})", f"Produktionsdeploy: misslyckades ({error}).")
    if error == "GlobalScopeApprovalRequired" and not confirm_global_scope:
        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan={
                "plan_id": plan_id,
                "site_id": site_id,
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor=actor,
            callbacks=(f"wpreview:prod_prom_g:{plan_id}",),
            allow_human_reviewers=False,
            ttl_seconds=_PROD_PROMOTE_TTL_SECONDS,
            global_scope_confirm_pending=True,
        )
        global_comps = [c for c in (data.get("global_scope_components") or []) if isinstance(c, dict)]
        paths = ", ".join(str(c.get("path") or "") for c in global_comps[:5] if c.get("path"))
        scope_label = f" ({paths})" if paths else ""
        review_url = review_plan_url(site_id, plan_id)
        lines = [
            "Produktionsdeploy misslyckades (GlobalScopeApprovalRequired).",
            f"🌍 GLOBAL BUTIKSÄNDRING{scope_label}: påverkar alla produkter i butiken.",
            "Bekräfta medvetet att ändringen får gälla ALLA produkter genom att klicka 'Bekräfta global prod' nedan, eller välj 'Avbryt'.",
        ]
        if review_url:
            lines.append(f"Granskning: {review_url} (kräver inloggning)")
        return bot_reply(
            "\n".join(lines),
            actions=wp_prod_promote_global_confirm_actions(plan_id, review_url=review_url),
        )
    rebound = False
    if error in _PREFLIGHT_REBINDABLE_ERRORS and data.get("executed") is not True:
        bind_staging_callback_proposals(
            handler,
            chat_id,
            plan={
                "plan_id": plan_id,
                "site_id": site_id,
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor=actor,
            callbacks=(
                (f"wpreview:prod_prom_gp:{plan_id}" if publish_page else f"wpreview:prod_prom_g:{plan_id}")
                if confirm_global_scope
                else (f"wpreview:prod_prom_p:{plan_id}" if publish_page else f"wpreview:prod_promote:{plan_id}"),
            ),
            allow_human_reviewers=False,
            ttl_seconds=_PROD_PROMOTE_TTL_SECONDS,
            global_scope_confirm_pending=confirm_global_scope,
        )
        rebound = True
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Produktionsdeploy misslyckades ({error})."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    review_url = review_plan_url(site_id, plan_id)
    if rebound:
        msg = f"{msg}\nBekräftelsen har inte förbrukats — försök igen när spärren är åtgärdad."
        confirm_actions = (
            wp_prod_promote_global_confirm_actions(plan_id, review_url=review_url)
            if confirm_global_scope
            else wp_prod_promote_confirm_actions(plan_id, review_url=review_url)
        )
        return bot_reply(
            msg + (f"\nGranskning: {review_url}" if review_url else ""),
            actions=confirm_actions,
        )
    return BotReply(text=msg + (f"\nGranskning: {review_url}" if review_url else ""))


def _handle_wpreview_verify(
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    target: str = "auto",
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    from ecom_ops.wp_ops.service import WpOpsService

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_verify:{plan_id}",
        tool="wpreview_verify",
        label="Deploy-validering",
        detail="Kontrollerar Bridge-hälsa, kanarie-flöde och sidstatus",
        legacy_start="Validerar deployad sida och sajt...",
    )
    try:
        res = WpOpsService().verify_deployment(
            site_id, plan_id, target=target, actor=actor, allow_cache_flush=False
        )
    except Exception:
        tracker.fail("misslyckades", "Deploy-validering: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if not isinstance(data, dict) or data.get("error_class"):
        err = str(data.get("error_class") or "VerifyFailed")
        tracker.fail(f"ej klar ({err})", f"Deploy-validering: {err}.")
        return BotReply(text=f"Kunde inte validera {plan_id} ({err}): {redact_secret_text(res.message)}")

    verdict = str(data.get("verdict") or "warn")
    tracker.complete(verdict, f"Deploy-validering: {verdict}.")
    resolved_target = str(data.get("target") or "staging")
    owner_site = str(data.get("site_id") or site_id)
    plan_status = str(data.get("plan_status") or "")
    review_url = review_plan_url(owner_site, plan_id)
    rb_cid = str(data.get("change_id") or "")
    rb_site = str(data.get("target_site_id") or owner_site)
    rb_url = (
        changes_url(rb_site, rb_cid)
        if verdict == "failed" and rb_cid and data.get("snapshot_recorded")
        else None
    )
    try:
        actor_obj = resolve_actor(actor)
        can_prep = (
            plan_status == "staging_approved"
            and actor_obj.has(Permission.WP_OPS_ADMIN)
            and actor_obj.has(Permission.CODE_EDIT)
        )
    except Exception:
        can_prep = False
    verify_lines = list(_format_deploy_verification(data))
    verify_lines.extend(
        _workspace_verification_summary_lines(
            owner_site,
            plan_id,
            data_dir=getattr(WpOpsService(), "data_dir", None),
        )
    )
    return bot_reply(
        "\n".join(verify_lines),
        actions=wp_post_deploy_verify_actions(
            plan_id,
            target=resolved_target,
            review_url=review_url,
            allow_chat_promote_prep=can_prep,
            rollback_url=rb_url,
        ),
    )


def _handle_wpreview_deploy_live(
    handler: Any,
    chat_id: str | int,
    site_id: str,
    plan_id: str,
    *,
    actor: str,
    base_sha: str,
    work_sha: str,
    on_progress: ProgressCallback | None,
) -> BotReply:
    """Execute 1-click backup-protected deploy of ``wr-*`` and bind 1-click rollback."""
    from ecom_ops.wp_ops.change_ledger import ChangeLedger
    from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator
    from ecom_ops.wp_ops.review.plans import ReviewPlans
    from ecom_ops.wp_ops.review.store import _SANDBOX_ONLY_FILES, _diff_ops
    from ecom_ops.wp_ops.review.workspace_io import workspace_root

    plans = ReviewPlans()
    plan_row = plans.get(plan_id, site_id=site_id)
    if plan_row is None:
        return BotReply(text=f"Deploy kördes inte (UnknownPlan). Granskningsplanen {plan_id} hittades inte.")
    target_env = str(plan_row.get("environment") or "production").lower()
    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview_deploy_live:{plan_id}",
        tool="wpreview_deploy_live",
        label="Deploy med backup",
        detail=f"Sparar backup av befintlig kod och skickar {plan_id} till {site_id}",
        legacy_start=f"Sparar backup och deployar {plan_id}...",
    )
    try:
        root = workspace_root(plans.data_dir, site_id, plan_id)
        code_ops = [
            entry
            for entry in _diff_ops(root)
            if entry[1] not in _SANDBOX_ONLY_FILES
            and entry[1] not in {"page_draft.json", "product_edits.json"}
        ]
        has_page_draft = (root / "work" / "page_draft.json").is_file()
        if not code_ops and has_page_draft:
            draft_res = plans.push_page_draft(
                site_id,
                plan_id,
                actor=actor,
                base_sha256=base_sha,
                work_sha256=work_sha,
            )
            ddata = dict(draft_res or {})
            if ddata.get("ok") is True and ddata.get("executed") is True:
                tracker.complete("sidutkast publicerat som draft", "Deploy med backup: sidutkast sparat.")
                if hasattr(handler, "_clear_review_tracking"):
                    prev = (handler.store.get(chat_id) or {}) if getattr(handler, "store", None) else {}
                    handler._clear_review_tracking(chat_id, dict(prev.get("session") or {}), plan_id)
                page_url = str(ddata.get("link") or ddata.get("url") or "")
                return bot_reply(
                    f"✅ Sidutkast sparat på {site_id} ({plan_id})!\n"
                    + (f"Länk: {page_url}" if page_url else ""),
                    actions=wp_post_deploy_rollback_actions(
                        plan_id,
                        review_url=review_plan_url(site_id, plan_id),
                    ),
                )
            err_cls = str(ddata.get("error_class") or "DeployFailed")
            tracker.fail(f"misslyckades ({err_cls})", f"Deploy: {err_cls}.")
            return BotReply(
                text=f"Deploy kördes inte ({err_cls}). {redact_secret_text(str(ddata.get('message') or ''))}".strip()
            )

        orch = DeployOrchestrator(data_dir=plans.data_dir, registry_path=plans.registry_path)
        res = orch.deploy_workspace(
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha,
            work_sha256=work_sha,
            confirm_global_scope=True,
        )
    except Exception:
        tracker.fail("misslyckades", "Deploy med backup: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    if res.ok and data.get("executed") is True:
        change_id = str(data.get("change_id") or "").strip()
        expected_before_sha = str(data.get("expected_before_sha256") or "").strip()
        if change_id and not expected_before_sha:
            try:
                chg_row = ChangeLedger(data_dir=plans.data_dir).get_change(site_id, change_id)
                if isinstance(chg_row, dict):
                    expected_before_sha = str(chg_row.get("before_sha256") or "").strip()
            except Exception:
                expected_before_sha = ""

        if hasattr(handler, "_clear_review_tracking"):
            store = getattr(handler, "store", None)
            prev = (store.get(chat_id) or {}) if store is not None else {}
            handler._clear_review_tracking(chat_id, dict(prev.get("session") or {}), plan_id)
        _clear_staging_review_hash(handler, chat_id, plan_id)

        proposal_store = getattr(handler, "proposal_store", None)
        if (
            proposal_store is not None
            and hasattr(proposal_store, "bind_callback_proposal")
            and re.fullmatch(r"chg-[0-9a-f]{12}", change_id)
            and expected_before_sha
        ):
            proposal_store.bind_callback_proposal(
                chat_id,
                f"wprollback:exec:{change_id}",
                actor=str(actor),
                target_id=change_id,
                payload={
                    "site_id": site_id,
                    "plan_id": plan_id,
                    "change_id": change_id,
                    "expected_before_sha256": expected_before_sha,
                    "actor": str(actor),
                },
                ttl_seconds=24 * 3600,
            )

        tracker.complete("deployad med backup", "Deploy med backup: klar.")
        env_label = "staging" if target_env == "staging" else "prod"
        lines = [f"✅ Live på {site_id} ({env_label}) för {plan_id}!"]
        if change_id:
            lines.append(f"💾 Backup sparad: {change_id}")
        if data.get("high_risk_warning") and data.get("high_risk_backup_change_id"):
            lines.append(f"⚠️ Extra förhandsbackup: {data['high_risk_backup_change_id']}")
        lines.append("Något som inte stämmer? Klicka «Återställ backup» nedan för att rulla tillbaka direkt.")
        chg_url = changes_url(site_id, change_id) if change_id else None
        return bot_reply(
            "\n".join(lines),
            actions=wp_post_deploy_rollback_actions(
                plan_id,
                change_id=change_id,
                review_url=review_plan_url(site_id, plan_id),
                change_url=chg_url,
            ),
        )

    error = str(data.get("error_class") or "OperationUnavailable")
    tracker.fail(f"misslyckades ({error})", f"Deploy med backup: {error}.")
    if data.get("auto_reverted") is True:
        cid = str(data.get("change_id") or "")
        return BotReply(
            text=(
                f"❌ Deploy till {site_id} ({plan_id}) avbröts eftersom canary-kontrollen upptäckte fel. "
                f"Tidigare kod återställdes automatiskt från backup ({cid or 'snapshot'})."
            )
        )
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Deploy till {site_id} kördes inte ({error}). Ingen ändring ligger live."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    return BotReply(text=msg)


def handle_wprollback_callback(
    handler: Any,
    chat_id: str | int,
    actor: str,
    raw: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    """Execute Oscar-only 1-click Change Vault backup rollback (``wprollback:exec:chg-*``)."""
    from ecom_ops.bot.callback_registry import parse_callback
    from ecom_ops.wp_ops.service import WpOpsService

    parsed = parse_callback(raw)
    if parsed is None or parsed.spec.name != "wprollback_exec":
        return BotReply(text=with_recovery("Okänd återställningsknapp.", footer=FOOTER_UNKNOWN_CALLBACK))
    change_id = parsed.target_id
    blocked = handler._mutations_blocked_reply()
    if blocked:
        return blocked
    try:
        actor_obj = resolve_actor(actor)
        for perm_name in parsed.spec.required_permissions:
            require_permission(actor_obj, getattr(Permission, perm_name))
        actor = actor_obj.name
    except Exception:
        return BotReply(
            text="Återställning av backup kräver Oscar (WP_OPS_RESTORE, WP_OPS_ADMIN och CODE_EDIT)."
        )

    proposal_store = getattr(handler, "proposal_store", None)
    if proposal_store is None or not hasattr(proposal_store, "consume_callback_proposal"):
        return BotReply(text=f"Återställning av {change_id} blockerad (MissingApprovalHash).")
    status_p, bound_p = proposal_store.consume_callback_proposal(chat_id, raw, actor=actor)
    if status_p != "ok" or not isinstance(bound_p, dict):
        return BotReply(
            text=(
                f"Återställningsknappen för {change_id} är ogiltig, redan använd eller har gått ut ({status_p}). "
                "Öppna Ändringsloggen i dashboarden för manuell återställning."
            )
        )
    payload_p = dict(bound_p.get("payload") or {}) if isinstance(bound_p.get("payload"), dict) else dict(bound_p)
    site_id = str(payload_p.get("site_id") or "").strip()
    expected_before_sha = str(payload_p.get("expected_before_sha256") or "").strip()
    if not site_id or not expected_before_sha:
        return BotReply(text=f"Återställning av {change_id} blockerad (saknar sajt-ID eller backup-hash).")

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wprollback:{change_id}",
        tool="wprollback_exec",
        label="Återställ backup",
        detail=f"Återställer {change_id} på {site_id}",
        legacy_start=f"Återställer backup {change_id}...",
    )
    try:
        res = WpOpsService().execute_change_rollback(
            site_id,
            change_id,
            actor=actor,
            expected_before_sha256=expected_before_sha,
            dry_run=False,
            allow_drift_override=False,
        )
    except Exception:
        tracker.fail("misslyckades", "Återställ backup: misslyckades.")
        raise

    data = dict(getattr(res, "data", None) or {})
    chg_url = changes_url(site_id, change_id)
    if res.ok and data.get("executed") is True:
        tracker.complete("backup återställd", "Återställ backup: klar.")
        return bot_reply(
            f"⏪ Backup {change_id} återställd på {site_id}! Tidigare kod är tillbaka.",
            actions=(
                ActionMarkup(rows=[[ActionButton(label="Öppna ändring", url=chg_url)]])
                if chg_url
                else None
            ),
        )
    err_cls = str(data.get("error_class") or "RollbackFailed")
    tracker.fail(f"misslyckades ({err_cls})", f"Återställ backup: {err_cls}.")
    detail = redact_secret_text(str(getattr(res, "message", "") or "").strip())
    msg = f"Återställning av {change_id} kördes inte ({err_cls})."
    if detail and detail != err_cls:
        msg = f"{msg}\n{detail}"
    return bot_reply(
        msg,
        actions=(
            ActionMarkup(rows=[[ActionButton(label="Öppna i Dashboard", url=chg_url)]])
            if chg_url
            else None
        ),
    )


def handle_wpreview_callback(
    handler: Any,
    chat_id: str | int,
    actor: str,
    raw: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    """Handle ``wpreview:*`` callbacks through the centralized callback registry."""
    from ecom_ops.bot.callback_registry import (
        parse_callback,
        wpreview_cancel_sibling_prefixes,
    )

    parsed = parse_callback(raw)
    if parsed is None or not parsed.spec.name.startswith("wpreview_"):
        return BotReply(text=with_recovery("Okänd knapp.", footer=FOOTER_UNKNOWN_CALLBACK))

    action = parsed.action
    plan_id = parsed.target_id
    spec = parsed.spec

    if action == "no":
        if plan_id:
            prev = handler.store.get(chat_id) or {}
            session = dict(prev.get("session") or {})
            handler._clear_review_tracking(chat_id, session, plan_id)
            _clear_staging_review_hash(handler, chat_id, plan_id)
            for cb_prefix in wpreview_cancel_sibling_prefixes():
                _cancel_sibling_staging_proposal(
                    handler, chat_id, f"{cb_prefix}{plan_id}", actor=actor
                )
            _cancel_sibling_staging_proposal(
                handler, chat_id, f"wpreview:deploy_live:{plan_id}", actor=actor
            )
            return BotReply(
                text=f"Avbrutet ({plan_id}). Ingen ändring skrevs till staging eller produktion."
            )
        prev = handler.store.get(chat_id) or {}
        if isinstance(prev.get("session"), dict) and "active_wp_review" in prev["session"]:
            handler._update_session_atomic(chat_id, pop_session_keys=("active_wp_review",))
        return BotReply(text="Avbrutet. Ingen ändring skrevs till staging eller produktion.")

    if spec.operation_type == "read":
        try:
            actor_obj = resolve_actor(actor)
            for perm_name in spec.required_permissions:
                require_permission(actor_obj, getattr(Permission, perm_name))
            actor = actor_obj.name
        except Exception:
            if action == "verify":
                return BotReply(text="Deploy-validering kräver WP_OPS_READ.")
            if action != "prod_prep":
                return BotReply(text="Granskning av ändringar kräver WP_OPS_READ.")
            return BotReply(
                text="Produktionspromovering kräver Oscar (WP_OPS_ADMIN och CODE_EDIT). Ingen ändring utfördes."
            )
        if action == "verify":
            from ecom_ops.wp_ops.review_plan import ReviewPlans

            plan = ReviewPlans().get(plan_id)
            if plan is None:
                return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
            return _handle_wpreview_verify(
                str(plan.get("site_id") or ""),
                plan_id,
                actor=actor,
                target="auto",
                on_progress=on_progress,
            )
        if action == "changes":
            return _handle_wpreview_changes(handler, chat_id, plan_id, actor=actor)
        if action == "rb_prev":
            return _handle_wpreview_rb_prev(handler, chat_id, plan_id, actor=actor)

    blocked = handler._mutations_blocked_reply()
    if blocked:
        return blocked

    if action in {"stg_ok", "stg_ok_g", "stg_no", "crit_ok", "crit_no"}:
        clean_actor = str(actor or "").strip().lower()
        if not clean_actor or clean_actor == "agent":
            return BotReply(
                text=(
                    "Agenten eller tom användare kan inte godkänna eller avvisa staging-granskning "
                    "(AgentCannotSelfApproveStaging) — Jonatan eller Oscar måste granska manuellt."
                )
            )
        try:
            actor_obj = resolve_actor(clean_actor)
            if (
                str(getattr(actor_obj, "name", "") or "").strip().lower() == "agent"
                or str(getattr(actor_obj, "role", "") or "").strip().lower() == "operator"
            ):
                return BotReply(
                    text=(
                        "Agenten kan inte godkänna eller avvisa sin egen staging-granskning "
                        "(AgentCannotSelfApproveStaging) — Jonatan eller Oscar måste granska manuellt."
                    )
                )
            for perm_name in spec.required_permissions:
                require_permission(actor_obj, getattr(Permission, perm_name))
            actor = actor_obj.name
        except Exception:
            return BotReply(
                text="Staging-granskning kräver mänsklig behörighet (WP_OPS_READ, Jonatan eller Oscar)."
            )
    else:
        try:
            actor_obj = resolve_actor(actor)
            for perm_name in spec.required_permissions:
                require_permission(actor_obj, getattr(Permission, perm_name))
        except Exception:
            action_name = spec.action_label or "Staging av granskningsplan"
            return BotReply(
                text=f"{action_name} kräver Oscar (WP_OPS_ADMIN och CODE_EDIT). Ingen ändring utfördes."
            )

    from ecom_ops.wp_ops.review_plan import ReviewPlans

    plans = ReviewPlans()
    plan = plans.get(plan_id)
    if plan is None:
        return BotReply(
            text=f"Staging skrevs inte (UnknownPlan). Granskningsplanen {plan_id} hittades inte."
        )
    site_id = str(plan.get("site_id") or "")
    prev = handler.store.get(chat_id) or {}
    session = dict(prev.get("session") or {})

    if action == "prod_prep":
        return _handle_wpreview_prod_prep(
            handler, chat_id, site_id, plan_id, actor=actor
        )

    if action in {
        "deploy_live",
        "stg_push",
        "stg_ok",
        "stg_ok_g",
        "stg_no",
        "crit_ok",
        "crit_no",
        "prod_promote",
        "prod_prom_g",
        "prod_prom_p",
        "prod_prom_gp",
    }:
        is_human_staging_action = action in {"stg_ok", "stg_ok_g", "stg_no", "crit_ok", "crit_no"}
        is_global_confirm_action = action in {"stg_ok_g", "prod_prom_g", "prod_prom_gp"}
        resolved, err_reply = _resolve_staging_callback_hashes(
            handler,
            chat_id,
            session,
            raw,
            actor=actor,
            site_id=site_id,
            plan_id=plan_id,
            allow_human_reviewers=is_human_staging_action,
            require_global_confirm_pending=is_global_confirm_action,
        )
        if err_reply is not None or resolved is None:
            return err_reply or BotReply(
                text=f"Åtgärden avbröts (MissingApprovalHash) för {plan_id}."
            )
        base_sha, work_sha = resolved
        if action == "deploy_live":
            return _handle_wpreview_deploy_live(
                handler,
                chat_id,
                site_id,
                plan_id,
                actor=actor,
                base_sha=base_sha,
                work_sha=work_sha,
                on_progress=on_progress,
            )
        if action in {"crit_ok", "crit_no"}:
            crit_token = parsed.groups[1] if len(parsed.groups) >= 2 else ""
            return _handle_wpreview_criterion(
                handler,
                chat_id,
                site_id,
                plan_id,
                actor=actor,
                work_sha=work_sha,
                crit_token=crit_token,
                decision="approved" if action == "crit_ok" else "rejected",
                callback_token=raw,
                on_progress=on_progress,
            )
        if action in {"prod_promote", "prod_prom_g", "prod_prom_p", "prod_prom_gp"}:
            return _handle_wpreview_prod_promote(
                handler,
                chat_id,
                site_id,
                plan_id,
                actor=actor,
                base_sha=base_sha,
                work_sha=work_sha,
                confirm_global_scope=(action in {"prod_prom_g", "prod_prom_gp"}),
                publish_page=(action in {"prod_prom_p", "prod_prom_gp"}),
                on_progress=on_progress,
            )
        if action == "stg_push":
            return _handle_wpreview_stg_push(
                handler,
                chat_id,
                site_id,
                plan_id,
                actor=actor,
                base_sha=base_sha,
                work_sha=work_sha,
                on_progress=on_progress,
            )
        if action in {"stg_ok", "stg_ok_g"}:
            return _handle_wpreview_stg_ok(
                handler,
                chat_id,
                site_id,
                plan_id,
                actor=actor,
                work_sha=work_sha,
                base_sha=base_sha,
                confirm_global_scope=(action == "stg_ok_g"),
                on_progress=on_progress,
            )
        return _handle_wpreview_stg_no(
            handler,
            chat_id,
            site_id,
            plan_id,
            actor=actor,
            work_sha=work_sha,
            on_progress=on_progress,
        )

    pinned = resolve_pinned_hashes(
        session,
        handler.proposal_store,
        chat_id,
        actor=actor,
        site_id=site_id,
        plan_id=plan_id,
    )
    if pinned is None:
        return BotReply(
            text=(
                f"Staging skrevs inte (MissingApprovalHash). Låst godkännandehash för {plan_id} "
                "saknas eller har gått ut — kör en ny förhandsvisning i chatten eller godkänn via dashboarden."
            )
        )
    base_sha, work_sha = pinned

    if action == "push_draft":
        reply = _handle_wpreview_push_draft(
            site_id,
            plan_id,
            actor=actor,
            base_sha=base_sha,
            work_sha=work_sha,
            on_progress=on_progress,
        )
        if reply.text.startswith("WordPress-utkast skapat"):
            if hasattr(handler, "_clear_review_tracking"):
                handler._clear_review_tracking(chat_id, session, plan_id)
            else:
                hashes = session.get("wp_review_hashes")
                if isinstance(hashes, dict):
                    hashes.pop(plan_id, None)
                    handler._persist_review_hashes(chat_id, session)
        return reply

    tracker = _ProgressTracker(
        on_progress,
        step_id=f"wpreview:{plan_id}",
        tool="wpreview_stage",
        label="Staging-granskningsplan",
        detail="Skriver godkänd granskningsplan i staging",
        legacy_start="Skriver godkänd granskningsplan i staging...",
    )
    try:
        ws_status = plans.workspace_status(site_id, plan_id, actor=actor)
        changed_files = (
            list((ws_status.data or {}).get("changed_files") or []) if ws_status.ok else []
        )
        staged = plans.approve_staging(
            site_id,
            plan_id,
            actor=actor,
            base_sha256=base_sha,
            work_sha256=work_sha,
        )
    except Exception:
        tracker.fail("misslyckades", "Staging-granskningsplan: misslyckades.")
        raise

    if staged.ok and (staged.data or {}).get("executed") is True:
        tracker.complete("ändringar skrivna i staging", "Staging-granskningsplan: klar.")
        handler._clear_review_tracking(chat_id, session, plan_id)
        lines = [
            f"Ändringarna för {plan_id} är skrivna i staging ({site_id}, mock). Produktionen är oförändrad."
        ]
        file_lines = format_changed_files(changed_files)
        if file_lines:
            lines.append("Ändrade filer:")
            lines.extend(file_lines)
        url = review_plan_url(site_id, plan_id)
        if url:
            lines.append(f"Granskning: {url} (kräver inloggning)")
        else:
            lines.append(f"Granskningssida: /wp/{site_id}/reviews/{plan_id} (kräver inloggning)")
        return BotReply(text="\n".join(lines))

    error = str((staged.data or {}).get("error_class") or "OperationUnavailable")
    tracker.fail(f"skrevs inte ({error})", f"Staging-granskningsplan: misslyckades ({error}).")
    detail = redact_secret_text(str(staged.message or "").strip())
    msg = f"Staging skrevs inte ({error}). Ingen ändring utfördes."
    if detail and detail != error:
        msg = f"{msg}\n{detail}"
    return BotReply(text=msg)


def handle_wp_plans_command(actor: str, parts: list[str]) -> BotReply:
    from ecom_ops.wp_ops.review_plan import ReviewPlans

    site_id = parts[1] if len(parts) == 2 else None
    plans = ReviewPlans()
    res = plans.list_plans(site_id, actor=actor)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa granskningsplaner.")
        if err == "UnknownSite":
            return BotReply(text=f"Okänd WordPress-sajt: {site_id}.")
        return BotReply(text=f"Kunde inte lista granskningsplaner ({err or 'okänt fel'}).")

    rows = list((res.data or {}).get("plans") or [])
    if not rows:
        scope = f" för {site_id}" if site_id else ""
        return BotReply(text=f"Inga öppna granskningsarbetsytor (wr-*){scope}.")

    can_see_summary = False
    try:
        actor_obj = resolve_actor(actor)
        can_see_summary = actor_obj.has(Permission.WP_OPS_ADMIN) and actor_obj.has(
            Permission.CODE_EDIT
        )
    except Exception:
        can_see_summary = False

    header = f"Granskningsarbetsytor ({site_id}):" if site_id else "Granskningsarbetsytor (senaste):"
    lines = [header]
    for item in rows[:10]:
        pid = str(item.get("plan_id") or "")
        psite = str(item.get("site_id") or "")
        target = f"{item.get('kind')}:{item.get('slug')}"
        status = str(item.get("status") or "unknown")
        _ready, ready_label = review_plan_ready(plans, item)
        title = ""
        if can_see_summary:
            raw_row = plans.get(pid, site_id=psite)
            raw_summary = str((raw_row or {}).get("summary") or "").strip()
            if raw_summary:
                title = f" · {raw_summary[:40]}"
        lines.append(f"- {pid} | {psite} | {target} | {status} | {ready_label}{title}")
    if len(rows) > 10:
        lines.append(f"... och {len(rows) - 10} fler.")
    lines.append("Detaljer: /wp plan <plan-id>")
    return BotReply(text="\n".join(lines))


def handle_wp_plan_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    plan_id = parts[1].strip()
    if not REVIEW_PLAN_ID_RE.fullmatch(plan_id):
        return BotReply(text="Ange ett giltigt plan-id (wr-xxxxxxxxxxxx).")
    try:
        actor_obj = resolve_actor(actor)
        require_permission(actor_obj, Permission.WP_OPS_READ)
    except Exception:
        return BotReply(text="Du saknar rättighet att läsa granskningsplaner.")

    from ecom_ops.wp_ops.review_plan import ReviewPlans

    plans = ReviewPlans()
    raw_plan = plans.get(plan_id)
    if raw_plan is None:
        return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
    site_id = str(raw_plan.get("site_id") or "")
    shown = plans.show(site_id, plan_id, actor=actor, include_diff=True)
    if not shown.ok:
        err = str((shown.data or {}).get("error_class") or "")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa granskningsplanen.")
        if err == "Expired":
            return BotReply(text=f"Granskningsplan {plan_id} har gått ut.")
        return BotReply(text=f"Kunde inte visa plan {plan_id} ({err or 'okänt fel'}).")

    view = dict((shown.data or {}).get("plan") or {})
    ws_status = plans.workspace_status(site_id, plan_id, actor=actor)
    changed_files = (
        list((ws_status.data or {}).get("changed_files") or []) if ws_status.ok else []
    )
    ready, ready_label = review_plan_ready(plans, raw_plan, changed_count=len(changed_files))
    can_stage = actor_obj.has(Permission.WP_OPS_ADMIN) and actor_obj.has(Permission.CODE_EDIT)
    artifacts = plans.list_artifacts(site_id, plan_id, actor=actor) if can_stage else []
    url = review_plan_url(site_id, plan_id)

    plan_status = str(view.get("status") or raw_plan.get("status") or "")
    stage_labels = {
        "tests_passed": "Steg 1/4: Sandbox klar",
        "staged": "Steg 1/4: Lokal staging klar",
        "staging_deployed": "Steg 2/4: Deployad på staging (väntar på mänsklig granskning)",
        "staging_approved": "Steg 3/4: Godkänd på staging (redo för Dashboard/CLI-promovering)",
        "deployed": "Steg 4/4: Promoverad till produktion",
    }
    pipeline_label = stage_labels.get(plan_status, f"Status: {plan_status}")

    lines = [
        f"Granskningsplan {plan_id}",
        f"Sajt: {site_id} ({view.get('environment')}) · {view.get('kind')}: {view.get('slug')}",
        f"Status: {plan_status} · Risk: {view.get('risk')} · Staging: {ready_label}",
        f"Flöde: {pipeline_label}",
    ]
    summary = str(view.get("summary") or "").strip()
    if summary:
        lines.append(f"Sammanfattning: {summary[:200]}")

    staging_deploy = view.get("staging_deploy") or raw_plan.get("staging_deploy")
    stg_preview_url = ""
    if isinstance(staging_deploy, dict):
        stg_site = str(staging_deploy.get("staging_site_id") or "")
        stg_preview_url = str(
            staging_deploy.get("staging_page_url")
            or staging_deploy.get("preview_url")
            or ""
        )
        stg_cid = str(staging_deploy.get("change_id") or "")
        stg_by = str(staging_deploy.get("deployed_by") or "")
        stg_canary = "OK" if staging_deploy.get("canary_ok") is True else "FEL"
        lines.append(
            f"Staging-bygge: {stg_site or '-'} · kanarie: {stg_canary}"
            + (f" · change: {stg_cid}" if stg_cid else "")
            + (f" · av {stg_by}" if stg_by else "")
        )
        if stg_preview_url:
            lines.append(f"Förhandsvisning på staging: {stg_preview_url}")

    staging_approval = view.get("staging_approval") or raw_plan.get("staging_approval")
    if isinstance(staging_approval, dict):
        app_by = str(staging_approval.get("approved_by") or "")
        app_at = str(staging_approval.get("approved_at") or "")
        app_sha = str(staging_approval.get("work_sha256") or "")[:12]
        app_note = str(staging_approval.get("note") or "").strip()
        approval_line = f"Staging godkänd av: {app_by or '-'}"
        if app_sha:
            approval_line += f" (rev {app_sha})"
        if app_at:
            approval_line += f" · {app_at}"
        lines.append(approval_line)
        if app_note:
            lines.append(f"Granskningsnotering: {app_note[:200]}")

    prod_promo = view.get("production_promotion") or raw_plan.get("production_promotion")
    if isinstance(prod_promo, dict):
        p_by = str(prod_promo.get("promoted_by") or "")
        p_cid = str(prod_promo.get("change_id") or "")
        p_url = str(prod_promo.get("prod_page_url") or "")
        promo_line = f"Produktion: promoverad av {p_by or '-'}"
        if p_cid:
            promo_line += f" · change: {p_cid}"
        lines.append(promo_line)
        if p_url:
            lines.append(f"Produktionssida: {p_url}")

    last_ver = raw_plan.get("last_post_deploy_verification")
    if isinstance(last_ver, dict) and last_ver.get("verdict"):
        v_badge = {"passed": "✅", "warn": "⚠️", "failed": "❌"}.get(
            str(last_ver.get("verdict") or "").lower(), "⚠️"
        )
        lines.append(
            f"Senaste validering ({last_ver.get('target') or '-'}): {v_badge} {last_ver.get('verdict')} "
            f"· kanarie {last_ver.get('canary_passed') or 0}/{last_ver.get('canary_total') or 0}"
        )

    if changed_files:
        lines.append(f"Ändrade filer ({len(changed_files)}):")
        lines.extend(format_changed_files(changed_files))
    else:
        lines.append("Ändrade filer: inga ännu.")
    resolved_plan_data_dir = getattr(plans, "data_dir", None) or getattr(getattr(plans, "store", None), "data_dir", None)
    lines.extend(
        _workspace_product_callout_lines(
            site_id,
            plan_id,
            data_dir=resolved_plan_data_dir,
        )
    )
    lines.extend(
        _workspace_verification_summary_lines(
            site_id,
            plan_id,
            work_sha256=str(raw_plan.get("work_sha256") or ""),
            data_dir=resolved_plan_data_dir,
            actor=actor,
            plan_row=raw_plan,
        )
    )

    check_lines = format_check_rows(list(view.get("checks") or []))
    if check_lines:
        lines.append("Kontroller:")
        lines.extend(check_lines)
    check_run = view.get("check_run")
    if isinstance(check_run, dict) and check_run.get("run_id"):
        pub = "ja" if check_run.get("published") is True else "nej"
        lines.append(f"Check-run: {check_run.get('run_id')} (publicerad: {pub})")

    sandbox = view.get("sandbox") if isinstance(view.get("sandbox"), dict) else {}
    if sandbox:
        lines.append(
            f"Sandbox: {sandbox.get('state', 'stopped')} ({sandbox.get('engine', 'unavailable')})"
        )
    if artifacts:
        lines.append(f"Artifakter: {', '.join(artifacts[:6])}")
    if url:
        lines.append(f"Granskningslänk: {url} (kräver inloggning)")
    else:
        lines.append(f"Granskningssida: /wp/{site_id}/reviews/{plan_id} (kräver inloggning)")
    lines.append(
        "Produktion kräver staging-godkännande och 2-stegs bekräftelse av Oscar (aldrig 1-klick i chatten)."
    )

    # Stage 2 -> Stage 3: Waiting for human staging sign-off (Jonatan or Oscar)
    if plan_status == "staging_deployed":
        clean_actor = str(actor or "").strip().lower()
        is_human = (
            bool(clean_actor)
            and clean_actor != "agent"
            and str(getattr(actor_obj, "name", "") or "").strip().lower() != "agent"
            and str(getattr(actor_obj, "role", "") or "").strip().lower() != "operator"
        )
        if is_human and actor_obj.has(Permission.WP_OPS_READ):
            bind_staging_callback_proposals(
                handler,
                chat_id,
                plan=raw_plan,
                actor=actor,
                callbacks=(f"wpreview:stg_ok:{plan_id}", f"wpreview:stg_no:{plan_id}"),
                allow_human_reviewers=True,
                ttl_seconds=_STAGING_REVIEW_TTL_SECONDS,
            )
            _bind_actionable_criteria_silently(
                handler,
                chat_id,
                plan=raw_plan,
                actor=actor,
            )
            return bot_reply(
                "\n".join(lines),
                actions=wp_staging_review_actions(
                    plan_id,
                    review_url=url,
                    staging_url=stg_preview_url,
                ),
            )
        lines.append("Mänsklig staging-granskning kräver Jonatan eller Oscar.")
        return BotReply(text="\n".join(lines))

    # Stage 3 -> Stage 4: Approved on staging, offer Oscar 2-step chat prep + Dashboard/CLI handoff
    if plan_status == "staging_approved":
        if can_stage:
            lines.append(
                f"Redo för Oscars promovering till produktion (2-stegs i chatten via /wp promote {plan_id} eller Dashboard)."
            )
            return bot_reply(
                "\n".join(lines),
                actions=wp_staging_promote_actions(
                    url, plan_id=plan_id, allow_chat_promote_prep=True
                ),
            )
        lines.append("Redo för Oscars promovering till produktion via Dashboard eller CLI (wp promote).")
        return bot_reply(
            "\n".join(lines),
            actions=wp_staging_promote_actions(url, plan_id=plan_id, include_verify=True),
        )

    if plan_status == "deployed":
        lines.append(f"Validera live i chatten: /wp verify {plan_id}")
        return bot_reply(
            "\n".join(lines),
            actions=wp_post_deploy_verify_actions(
                plan_id, target="production", review_url=url
            ),
        )

    plan_env = str(view.get("environment") or "").lower()
    is_prod_site = plan_env == "production"
    is_staging_site = plan_env == "staging"
    paired_staging_id = paired_staging_site_id_for(site_id) if is_prod_site else ""
    has_page_draft = isinstance(raw_plan.get("page_draft"), dict)
    has_product_edits = isinstance(raw_plan.get("product_edits"), dict) or any(
        isinstance(item, dict) and str(item.get("path") or "") == "product_edits.json"
        for item in changed_files
    )
    has_deployable = bool(changed_files or has_page_draft or has_product_edits)
    evidence_ok = plans._require_current_evidence(raw_plan) is None

    from ecom_ops.runtime_env import staging_first_required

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
    is_high_risk_plan = str(raw_plan.get("risk") or "").lower() == "high"
    if use_direct_backup_deploy:
        direct_ready = bool(
            plan_status in {"tests_passed", "staged", "production_review"}
            and has_deployable
            and not raw_plan.get("superseded_by")
            and evidence_ok
        )
        if can_stage and direct_ready:
            prev = handler.store.get(chat_id) or {}
            session = dict(prev.get("session") or {})
            handler._pin_review_hashes(chat_id, session, actor=actor, plan=raw_plan)
            handler._persist_review_hashes(chat_id, session)
            bind_staging_callback_proposals(
                handler,
                chat_id,
                plan=raw_plan,
                actor=actor,
                callbacks=(f"wpreview:deploy_live:{plan_id}",),
                allow_human_reviewers=False,
                ttl_seconds=_STAGING_PUSH_TTL_SECONDS,
            )
            lines.append("💾 Automatisk backup av nuvarande kod sparas innan utskick.")
            if is_high_risk_plan:
                lines.append(
                    "⚠️ Varning (hög risk): en extra förhandsbackup sparas automatiskt i Ändringsloggen före utförande."
                )
            return bot_reply(
                "\n".join(lines),
                actions=wp_direct_deploy_actions(
                    plan_id,
                    target_env=plan_env,
                    review_url=url,
                ),
            )
        if direct_ready and not can_stage:
            lines.append("Deploy kräver Oscar (WP_OPS_ADMIN + CODE_EDIT).")
        return BotReply(text="\n".join(lines))
    if use_staging_mirror_push:
        staging_push_ready = bool(
            plan_status in {"tests_passed", "staged"}
            and has_deployable
            and not raw_plan.get("superseded_by")
            and evidence_ok
        )
        if can_stage and staging_push_ready:
            preflight = staging_push_preflight(site_id)
            if preflight.get("can_push") is True:
                prev = handler.store.get(chat_id) or {}
                session = dict(prev.get("session") or {})
                handler._pin_review_hashes(chat_id, session, actor=actor, plan=raw_plan)
                handler._persist_review_hashes(chat_id, session)
                bind_staging_callback_proposals(
                    handler,
                    chat_id,
                    plan=raw_plan,
                    actor=actor,
                    callbacks=(f"wpreview:stg_push:{plan_id}",),
                    allow_human_reviewers=False,
                    ttl_seconds=_STAGING_PUSH_TTL_SECONDS,
                )
                if is_high_risk_plan:
                    lines.append(
                        "⚠️ Varning (hög risk): en extra förhandsbackup sparas automatiskt i Ändringsloggen före utförande."
                    )
                return bot_reply(
                    "\n".join(lines),
                    actions=wp_staging_push_actions(plan_id, review_url=url),
                )
            notice_text, safe_actions = staging_push_blocked_notice(
                preflight, plan_id=plan_id, review_url=url
            )
            lines.append(notice_text)
            return bot_reply("\n".join(lines), actions=safe_actions)
        if staging_push_ready and not can_stage:
            lines.append("Staging kräver Oscar (WP_OPS_ADMIN + CODE_EDIT).")
        return BotReply(text="\n".join(lines))

    already_pushed = isinstance(raw_plan.get("draft_page"), dict) and bool(
        raw_plan["draft_page"].get("id")
    )
    draft_ready = bool(
        has_page_draft
        and not already_pushed
        and not is_prod_site
        and plan_status == "tests_passed"
        and not raw_plan.get("superseded_by")
        and evidence_ok
    )
    stage_ready = bool(ready and not is_prod_site)
    if can_stage and (stage_ready or draft_ready):
        prev = handler.store.get(chat_id) or {}
        session = dict(prev.get("session") or {})
        handler._pin_review_hashes(chat_id, session, actor=actor, plan=raw_plan)
        handler._persist_review_hashes(chat_id, session)
        return bot_reply(
            "\n".join(lines),
            actions=wpreview_stage_actions(
                plan_id,
                review_url=url,
                include_stage=stage_ready,
                include_push_draft=draft_ready,
            ),
        )
    if (ready or draft_ready) and not can_stage:
        lines.append("Staging kräver Oscar (WP_OPS_ADMIN + CODE_EDIT).")
    return BotReply(text="\n".join(lines))


def _resolve_explicit_wp_site_arg(raw_arg: str) -> str:
    """Resolve an explicit ``/wp`` site argument or alias (e.g. ``azom.dk``) to a registered site id."""
    cand = str(raw_arg or "").strip().lower()
    if not cand:
        return ""
    try:
        from ecom_ops.wp_ops.registry import load_sites, resolve_site_id_from_text, site_by_id

        sites = load_sites(apply_overlay=False)
        if site_by_id(sites, cand) is not None:
            return cand
        resolved = resolve_site_id_from_text(cand)
        if resolved:
            return resolved
    except Exception as exc:
        log.debug("wp site alias lookup skipped (%s)", type(exc).__name__)
    return cand


def _active_wp_site_id(handler: Any, chat_id: str | int, explicit: str | None = None) -> str | None:
    if explicit and explicit.strip():
        return _resolve_explicit_wp_site_arg(explicit)
    try:
        prev = handler.store.get(chat_id) or {}
        ctx = (prev.get("session") or {}).get("wp_ops_context")
        if isinstance(ctx, dict) and isinstance(ctx.get("site_id"), str) and ctx["site_id"].strip():
            return ctx["site_id"].strip().lower()
    except Exception:
        return None
    return None


def handle_wp_changes_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService

    explicit_site = parts[1].strip().lower() if len(parts) == 2 and parts[1].strip() else None
    site_id = _active_wp_site_id(handler, chat_id, explicit_site)
    svc = WpOpsService()
    res = svc.list_changes(site_id, actor=actor, limit=10)
    if not res.ok:
        return BotReply(text="Du saknar rättighet att läsa ändringsloggen.")
    rows = list((res.data or {}).get("changes") or [])
    if not rows:
        if explicit_site:
            shown = svc.show_site(site_id or explicit_site, actor=actor)
            if not shown.ok and (shown.data or {}).get("error_class") == "UnknownSite":
                return BotReply(text=f"Okänd WordPress-sajt: {explicit_site}.")
        scope = f" för {site_id}" if site_id else ""
        return BotReply(text=f"Inga inspelade ändringar i Change Vault{scope}.")
    header = f"Senaste ändringar ({site_id}):" if site_id else "Senaste ändringar (alla sajter):"
    lines = [header]
    for row in rows[:10]:
        cid = str(row.get("change_id") or "")
        sid = str(row.get("site_id") or "")
        cat = str(row.get("category") or "")
        st = _format_change_status_tag_sv(row)
        sm = " ".join(str(row.get("summary") or "").split())[:60]
        lines.append(f"- {cid} | {sid} | {cat} | {st} | {sm}")
    link_site = site_id or str(rows[0].get("site_id") or "")
    url = changes_url(link_site) if link_site else None
    if url:
        lines.append(f"Webbpanelet: {url} (kräver inloggning)")
    elif link_site:
        lines.append(f"Webbpanel: /wp/{link_site}/changes (kräver inloggning)")
    lines.append("Förhandsvisa återställning: /wp rollback <change-id> · Avstämning: /wp reconcile <change-id>")
    return BotReply(text="\n".join(lines))


def handle_wp_rollback_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService
    from ecom_ops.wp_ops.change_ledger import ChangeLedger, valid_batch_id, valid_change_id

    raw_ref = parts[1].strip()
    ref_low = raw_ref.lower()
    svc = WpOpsService()
    ledger = ChangeLedger(data_dir=svc.data_dir)
    site_id = _active_wp_site_id(handler, chat_id)

    batch_id_to_preview = ""
    batch_site = ""
    if REVIEW_PLAN_ID_RE.fullmatch(ref_low):
        from ecom_ops.wp_ops.review_plan import ReviewPlans

        plan_row = ReviewPlans(data_dir=svc.data_dir).get(ref_low)
        if plan_row is None:
            return BotReply(text=f"Okänd granskningsplan: {ref_low}.")
        prod_prom = plan_row.get("production_promotion") if isinstance(plan_row.get("production_promotion"), dict) else {}
        promo_part = plan_row.get("promotion_partial") if isinstance(plan_row.get("promotion_partial"), dict) else {}
        stg_dep = plan_row.get("staging_deploy") if isinstance(plan_row.get("staging_deploy"), dict) else {}
        if prod_prom.get("batch_id"):
            batch_id_to_preview = str(prod_prom["batch_id"])
            batch_site = str(prod_prom.get("production_site_id") or plan_row.get("site_id") or "")
        elif promo_part.get("batch_id"):
            batch_id_to_preview = str(promo_part["batch_id"])
            batch_site = str(promo_part.get("target_site_id") or plan_row.get("site_id") or "")
        elif stg_dep.get("batch_id"):
            batch_id_to_preview = str(stg_dep["batch_id"])
            batch_site = str(stg_dep.get("staging_site_id") or plan_row.get("site_id") or "")
        elif prod_prom.get("change_id") or stg_dep.get("change_id"):
            ref_low = str(prod_prom.get("change_id") or stg_dep.get("change_id"))
        else:
            return BotReply(text=f"Planen {ref_low} har inga deployade ändringar att återställa.")

    if valid_change_id(ref_low) and not batch_id_to_preview:
        change_id = ref_low
        row = ledger.get_change(site_id, change_id)
        if row is None and site_id is not None:
            row = ledger.get_change(None, change_id)
        if row is None:
            return BotReply(text=f"Okänd ändring: {change_id}.")
        resolved_site = str(row.get("site_id") or "")
        preview = svc.preview_change_rollback(resolved_site, change_id, actor=actor)
        if not preview.get("ok"):
            err = str(preview.get("error_class") or "PreviewFailed")
            if err == "AccessDenied":
                return BotReply(text="Du saknar rättighet att läsa ändringsdetaljer.")
            return BotReply(text=f"Kunde inte förhandsvisa {change_id} ({err}).")
        change_row = preview.get("change") if isinstance(preview.get("change"), dict) else row
        before_sha = str((change_row or {}).get("before_sha256") or "")
        lines = [
            f"Återställningsförhandsvisning {change_id} (skrivskyddad)",
            f"Sajt: {resolved_site} ({row.get('environment')}) · Kategori: {row.get('category')} · Status: {_format_change_status_tag_sv(change_row or row)}",
            f"Mål: {row.get('target_ref')} · Transport: {row.get('transport')}",
            f"Sammanfattning: {row.get('summary')}",
            f"Snapshot före (SHA-256): {before_sha[:16]}…" if before_sha else "Snapshot före (SHA-256): saknas",
        ]
        row_batch = str(row.get("batch_id") or "").strip()
        if row_batch:
            batch_rows = ledger.list_batch_changes(row_batch, site_id=resolved_site)
            if len(batch_rows) > 1:
                lines.append(
                    f"Leveranspaket: {row_batch} ({len(batch_rows)} ändringar: {', '.join(str(r['change_id']) for r in batch_rows)})"
                )
                lines.append(f"Förhandsvisa hela paketet: /wp rollback {row_batch}")
        can_exec = bool(preview.get("can_rollback"))
        reason = str(preview.get("block_reason") or "blockerad")
        drift_status = str(preview.get("drift_status") or "").strip()
        if drift_status == "drift_unknown":
            drift_note = str(preview.get("drift_note") or "").strip()
            lines.append(
                "Driftkontroll: okänd (drift_unknown)"
                + (f" — {drift_note}" if drift_note else " — kunde inte läsa nuvarande läge på sajten.")
            )
        lines.append(
            "Redo i webbpanelen för Oscar." if can_exec else f"Ej återställningsbar nu: {reason}."
        )
        if not can_exec and reason in {"PostChangeDriftDetected", "DriftCheckUnknown"}:
            lines.append(
                f"Obs: driftkontroll ({reason}) — kräver aktiv läsning eller uttryckligt drift-override i webbpanelen eller CLI (--allow-drift-override)."
            )
        if not can_exec and reason in {
            "WriteOutcomeUnknown",
            "PreparedStateUnverified",
            "RollbackVerificationFailed",
            "RollbackOutcomeUnknown",
            "RollbackUnverified",
        }:
            lines.append(f"Kontrollera osäkert utfall (skrivskyddat): /wp reconcile {change_id}")
        url = changes_url(resolved_site, change_id)
        if url:
            lines.append(f"Öppna återställning i webbpanelen: {url}")
        else:
            lines.append(f"Webbpanel: /wp/{resolved_site}/changes/{change_id} (kräver inloggning)")
        lines.append("Återställning körs aldrig direkt från textchatt.")
        return BotReply(text="\n".join(lines))

    target_batch = batch_id_to_preview or raw_ref
    if not valid_batch_id(target_batch):
        return BotReply(
            text="Ange ett giltigt change-id (chg-xxxxxxxxxxxx), batch-id eller plan-id (wr-xxxxxxxxxxxx)."
        )
    batch_rows = ledger.list_batch_changes(target_batch, site_id=batch_site or site_id)
    if not batch_rows and (batch_site or site_id):
        batch_rows = ledger.list_batch_changes(target_batch, site_id=None)
    if not batch_rows:
        return BotReply(text=f"Okänd ändring eller batch: {target_batch}.")
    resolved_site = str(batch_rows[0].get("site_id") or batch_site or site_id or "")
    batch_preview = svc.preview_batch_rollback(resolved_site, target_batch, actor=actor)
    if not batch_preview.get("ok"):
        err = str(batch_preview.get("error_class") or "PreviewFailed")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa ändringsdetaljer.")
        return BotReply(text=f"Kunde inte förhandsvisa batch {target_batch} ({err}).")
    lines = [
        f"Samlad återställningsförhandsvisning {target_batch} (skrivskyddad)",
        (
            f"Sajt: {resolved_site} · Ändringar: {batch_preview.get('total', 0)} · "
            f"Återställningsbara: {batch_preview.get('rollbackable_count', 0)}"
            + (
                f" · Överhoppade (ej skrivna): {batch_preview.get('skipped_failed_count', 0)}"
                if batch_preview.get("skipped_failed_count")
                else ""
            )
            + (
                f" · Osäkert utfall: {batch_preview.get('unverified_count', 0)}"
                if batch_preview.get("unverified_count")
                else ""
            )
        ),
    ]
    for item in list(batch_preview.get("items") or [])[:12]:
        chg = item.get("change") if isinstance(item.get("change"), dict) else {}
        cid = str(chg.get("change_id") or "-")
        cat = str(chg.get("category") or "-")
        tref = str(chg.get("target_ref") or "-")
        summ = " ".join(str(chg.get("summary") or "").split())[:70]
        item_reason = str(item.get("block_reason") or "").strip()
        lines.append(
            f"- {cid} | {_format_change_status_tag_sv(chg)} | {cat} | {tref} | {summ}"
            + (f" [{item_reason}]" if item_reason else "")
        )
    can_exec = bool(batch_preview.get("can_rollback"))
    reason = str(batch_preview.get("block_reason") or "blockerad")
    if batch_preview.get("drift_unknown_count"):
        lines.append(
            f"Obs: driftkontroll okänd (drift_unknown) för {batch_preview.get('drift_unknown_count')} post(er)."
        )
    lines.append(
        "Hela paketet är redo för återställning i webbpanelen för Oscar."
        if can_exec
        else f"Ej återställningsbar som helhet nu: {reason}."
    )
    if not can_exec and reason in {"PostChangeDriftDetected", "DriftCheckUnknown"}:
        lines.append(
            f"Obs: driftkontroll ({reason}) — kräver aktiv läsning eller uttryckligt drift-override i webbpanelen eller CLI (--allow-drift-override)."
        )
    url = changes_url(resolved_site)
    if url:
        lines.append(f"Öppna återställning i webbpanelen: {url}")
    else:
        lines.append(f"Webbpanel: /wp/{resolved_site}/changes (kräver inloggning)")
    lines.append("Återställning körs aldrig direkt från textchatt.")
    return BotReply(text="\n".join(lines))


def handle_wp_reconcile_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    """Strictly read-only inspection of a prepared / write_outcome_unknown Change Vault entry."""
    from ecom_ops.wp_ops import WpOpsService
    from ecom_ops.wp_ops.change_ledger import ChangeLedger, valid_change_id

    if len(parts) == 2:
        explicit_site = None
        raw_change = parts[1].strip().lower()
    elif len(parts) == 3:
        explicit_site = _resolve_explicit_wp_site_arg(parts[1])
        raw_change = parts[2].strip().lower()
    else:
        return BotReply(text="Använd /wp reconcile <change-id> eller /wp reconcile <site-id> <change-id>.")

    if not valid_change_id(raw_change):
        return BotReply(text="Ange ett giltigt change-id (chg-xxxxxxxxxxxx).")

    svc = WpOpsService()
    ledger = ChangeLedger(data_dir=svc.data_dir)
    site_id = explicit_site or _active_wp_site_id(handler, chat_id)
    row = ledger.get_change(site_id, raw_change)
    if row is None and site_id is not None and explicit_site is None:
        row = ledger.get_change(None, raw_change)
    if row is None:
        return BotReply(text=f"Okänd ändring: {raw_change}.")

    resolved_site = str(row.get("site_id") or site_id or "")
    res = svc.inspect_write_outcome(resolved_site, raw_change, actor=actor)
    if not res.get("ok"):
        err = str(res.get("error_class") or "InspectFailed")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att inspektera ändringsutfall.")
        detail = redact_secret_text(str(res.get("message") or "").strip())
        msg = f"Kunde inte inspektera {raw_change} ({err})."
        return BotReply(text=f"{msg}\n{detail}" if detail and detail != err else msg)

    classification = str(res.get("classification") or "-")
    would_be = str(res.get("would_be_status") or "-")
    current_status = _format_change_status_tag_sv(row)
    detail = redact_secret_text(str(res.get("message") or "").strip())
    lines = [
        f"Avstämning (skrivskyddad) för {raw_change}",
        f"Sajt: {resolved_site} · Nuvarande status: {current_status}",
        f"Observerat utfall: {classification} → föreslagen status: {would_be}",
    ]
    if detail:
        lines.append(detail)
    if classification == "rollback_unverified":
        lines.append(
            "Obs: återställning saknar oberoende verifiering — efter manuell kontroll i WP/Bridge kan Oscar bekräfta via webbpanelen eller CLI (--execute --manual-resolution rolled_back|not_applied)."
        )
    url = changes_url(resolved_site, raw_change)
    if url:
        lines.append(f"Webbpanel för eventuell permanent avstämning: {url}")
    else:
        lines.append(f"Webbpanel: /wp/{resolved_site}/changes/{raw_change} (kräver inloggning)")
    lines.append(
        "Kommandot i chatt är strikt skrivskyddat — permanent ändring i Change Vault körs av Oscar i webbpanelen eller CLI (--execute)."
    )
    return BotReply(text="\n".join(lines))


def handle_wp_bridge_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService

    site_id = _active_wp_site_id(handler, chat_id, parts[1] if len(parts) == 2 else None)
    if not site_id:
        return BotReply(text="Ange sajt med /wp bridge <site-id> eller välj aktiv sajt med /wp use <site-id>.")
    svc = WpOpsService()
    res = svc.bridge_health(site_id, actor=actor)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "BridgeError")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa bridge-hälsa.")
        return BotReply(text=f"Bridge-hälsa för {site_id} misslyckades ({err}): {res.message}")
    health = dict((res.data or {}).get("health") or {})
    mode = "LIVE" if (res.data or {}).get("live_calls") else "MOCK"
    wp_ver = health.get("wordpress_version") or health.get("wp_version") or "—"
    woo_ver = health.get("woocommerce_version") or health.get("woo_version") or "—"
    theme_obj = health.get("theme") if isinstance(health.get("theme"), dict) else {}
    active_theme = (
        theme_obj.get("name")
        or theme_obj.get("stylesheet")
        or health.get("active_theme")
        or "—"
    )
    lines = [
        f"Azom Ops Bridge — {site_id} ({mode})",
        f"WP: {wp_ver} · Woo: {woo_ver} · PHP: {health.get('php_version') or '—'}",
        f"Tema: {active_theme} · Språkplugin: {health.get('multilingual', 'none')}",
        f"Underhållsläge: {'PÅ' if health.get('maintenance_active') else 'AV'} · OPcache: {'PÅ' if health.get('opcache_enabled') else 'AV'}",
    ]
    return BotReply(text="\n".join(lines))


def _plugins_dashboard_url(site_id: str) -> str | None:
    base_changes = changes_url(site_id)
    if base_changes and base_changes.endswith("/changes"):
        return f"{base_changes[:-len('/changes')]}/plugins"
    return None


def handle_wp_plugins_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService

    site_id = _active_wp_site_id(handler, chat_id, parts[1] if len(parts) == 2 else None)
    if not site_id:
        return BotReply(
            text="Ange sajt med /wp plugins <site-id> eller välj aktiv sajt med /wp use <site-id>."
        )
    svc = WpOpsService()
    res = svc.plugin_inventory(site_id, actor=actor, include_updates=True, include_wporg=False)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "PluginInventoryError")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa plugininventering.")
        if err == "UnknownSite":
            return BotReply(text=f"Okänd WordPress-sajt: {site_id}.")
        return BotReply(text=f"Kunde inte läsa plugins för {site_id} ({err}): {res.message}")

    data = dict(res.data or {})
    inv = data.get("inventory") if isinstance(data.get("inventory"), dict) else data
    plugins = [p for p in (inv.get("plugins") or []) if isinstance(p, dict)]
    mu_plugins = [m for m in (inv.get("mu_plugins") or []) if isinstance(m, dict)]
    dropins = [d for d in (inv.get("dropins") or []) if isinstance(d, dict)]
    mode = "LIVE" if data.get("live_calls") else "MOCK"

    active_count = sum(1 for p in plugins if p.get("active"))
    pending = [p for p in plugins if p.get("update_available")]
    auto_count = sum(1 for p in plugins if p.get("auto_update"))
    critical_count = sum(1 for p in plugins if p.get("is_critical"))

    lines = [
        f"Plugins — {site_id} ({mode}, skrivskyddad)",
        (
            f"Totalt: {len(plugins)} ({active_count} aktiva) · "
            f"Väntande uppdateringar: {len(pending)} · Auto-uppdatering: {auto_count} · "
            f"Kritiska: {critical_count}"
        ),
    ]
    if pending:
        lines.append("Väntande uppdateringar:")
        for p in pending[:10]:
            slug = str(p.get("slug") or p.get("plugin_file") or "?")
            ver = str(p.get("version") or "?")
            new_ver = str(p.get("new_version") or "?")
            tags: list[str] = []
            if p.get("is_critical"):
                tags.append("kritisk")
            if p.get("auto_update"):
                tags.append("auto")
            tag_str = f" [{', '.join(tags)}]" if tags else ""
            lines.append(f"- {slug}: {ver} → {new_ver}{tag_str}")
        if len(pending) > 10:
            lines.append(f"- ... och {len(pending) - 10} fler uppdateringar")
    elif plugins:
        lines.append("Inga väntande pluginuppdateringar.")
        for p in plugins[:8]:
            slug = str(p.get("slug") or p.get("plugin_file") or "?")
            ver = str(p.get("version") or "?")
            st = "aktiv" if p.get("active") else "inaktiv"
            extra: list[str] = [st]
            if p.get("auto_update"):
                extra.append("auto")
            if p.get("is_critical"):
                extra.append("kritisk")
            if p.get("is_paused"):
                extra.append("pausad")
            lines.append(f"- {slug} ({ver}) [{', '.join(extra)}]")

    if mu_plugins or dropins:
        lines.append(
            f"MU-plugins: {len(mu_plugins)} · Drop-ins (skrivskyddade): {len(dropins)} "
            "(detaljer: /wp mu-plugins)"
        )
    url = _plugins_dashboard_url(site_id)
    if url:
        lines.append(f"Webbpanel: {url} (kräver inloggning)")
    else:
        lines.append(f"Webbpanel: /wp/{site_id}/plugins (kräver inloggning)")
    lines.append("Pluginuppdateringar och återställning körs via webbpanelen (Oscar HITL) — aldrig direkt från textchatt.")
    return BotReply(text="\n".join(lines))


def handle_wp_mu_plugins_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService

    site_id = _active_wp_site_id(handler, chat_id, parts[1] if len(parts) == 2 else None)
    if not site_id:
        return BotReply(
            text="Ange sajt med /wp mu-plugins <site-id> eller välj aktiv sajt med /wp use <site-id>."
        )
    svc = WpOpsService()
    res = svc.mu_plugins_and_dropins(site_id, actor=actor)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "MuPluginsError")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa MU-plugins och drop-ins.")
        if err == "UnknownSite":
            return BotReply(text=f"Okänd WordPress-sajt: {site_id}.")
        return BotReply(text=f"Kunde inte läsa MU-plugins för {site_id} ({err}): {res.message}")

    data = dict(res.data or {})
    mu_plugins = [m for m in (data.get("mu_plugins") or []) if isinstance(m, dict)]
    dropins = [d for d in (data.get("dropins") or []) if isinstance(d, dict)]
    mode = "LIVE" if data.get("live_calls") else "MOCK"

    lines = [f"MU-plugins & Drop-ins — {site_id} ({mode}, skrivskyddad)"]
    if mu_plugins:
        lines.append(f"MU-plugins ({len(mu_plugins)}, laddningsordning):")
        ordered = sorted(mu_plugins, key=lambda m: (int(m.get("load_order") or 0), str(m.get("file") or "")))
        for m in ordered[:15]:
            order = m.get("load_order")
            order_prefix = f"#{order} " if order is not None else ""
            fname = str(m.get("file") or m.get("slug") or "?")
            name = str(m.get("name") or "").strip()
            ver = str(m.get("version") or "").strip()
            loader_tag = " [loader]" if m.get("is_loader") else ""
            label = f"{fname}"
            if name and name != fname:
                label = f"{fname} ({name}{f' {ver}' if ver else ''})"
            elif ver:
                label = f"{fname} ({ver})"
            lines.append(f"- {order_prefix}{label}{loader_tag}")
    else:
        lines.append("MU-plugins: inga hittades.")

    if dropins:
        lines.append(f"Drop-ins ({len(dropins)}, endast läsning):")
        for d in dropins[:10]:
            fname = str(d.get("file") or "?")
            name = str(d.get("name") or "").strip()
            desc = f" — {name}" if name and name != fname else ""
            lines.append(f"- {fname}{desc} [skrivskyddad]")
    else:
        lines.append("Drop-ins: inga hittades.")

    url = _plugins_dashboard_url(site_id)
    if url:
        lines.append(f"Webbpanel: {url} (kräver inloggning)")
    else:
        lines.append(f"Webbpanel: /wp/{site_id}/plugins (kräver inloggning)")
    return BotReply(text="\n".join(lines))


def handle_wp_staging_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    from ecom_ops.wp_ops import WpOpsService

    site_id = _active_wp_site_id(handler, chat_id, parts[1] if len(parts) == 2 else None)
    if not site_id:
        return BotReply(
            text="Ange sajt med /wp staging <site-id> eller välj aktiv sajt med /wp use <site-id>."
        )
    svc = WpOpsService()
    res = svc.staging_status(site_id, actor=actor)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "StagingStatusError")
        if err == "AccessDenied":
            return BotReply(text="Du saknar rättighet att läsa staging-status.")
        if err == "UnknownSite":
            return BotReply(text=f"Okänd WordPress-sajt: {site_id}.")
        return BotReply(text=f"Kunde inte läsa staging-status för {site_id} ({err}): {res.message}")

    data = dict(res.data or {})
    gates = data.get("gates") if isinstance(data.get("gates"), dict) else {}
    mirror_state = str(data.get("staging_mirror_state") or "").strip().lower()
    unprov_reason = str(data.get("unprovisioned_reason") or "").strip()
    if gates.get("mock_mode") is True or mirror_state == "mock":
        mode = "MOCK"
    elif mirror_state == "unprovisioned":
        mode = "LIVE · staging ej provisionerad"
    elif data.get("live_calls") or gates.get("mock_mode") is False:
        mode = "LIVE"
    else:
        mode = "MOCK"
    paired = bool(data.get("paired"))
    prod_id = str(data.get("production_site_id") or "")
    prod_url = str(data.get("production_url") or "")
    stg_id = str(data.get("staging_site_id") or "")
    stg_url = str(data.get("staging_url") or "")
    safety = data.get("staging_safety") if isinstance(data.get("staging_safety"), dict) else {}
    safety_err = str(data.get("safety_error") or "")
    pending_review = [
        p for p in (data.get("pending_staging_review") or []) if isinstance(p, dict)
    ]
    ready_promote = [
        p for p in (data.get("ready_for_promotion") or []) if isinstance(p, dict)
    ]

    lines = [f"Staging-kopia — {site_id} ({mode})"]
    if paired:
        lines.append(f"Produktion: {prod_id} ({prod_url or '-'})")
        lines.append(f"Staging-kopia: {stg_id} ({stg_url or '-'})")
    else:
        lines.append(
            f"Ingen kopplad staging-kopia konfigurerad för {site_id} (saknar staging_site_id)."
        )
        if stg_id:
            lines.append(f"Staging-sajt: {stg_id} ({stg_url or '-'})")

    if safety:
        safe_flag = safety.get("safe_for_staging_deploy") is True
        reasons = [str(r) for r in (safety.get("blocking_reasons") or []) if r]
        if safe_flag:
            lines.append("Säkerhet: OK (redo för staging-deploy)")
        else:
            reason_str = ", ".join(reasons) if reasons else (safety_err or "ej verifierad")
            lines.append(f"Säkerhet: BLOCKERAD ({reason_str})")
        sync_meta = (
            safety.get("sync_metadata") if isinstance(safety.get("sync_metadata"), dict) else {}
        )
        synced_at = str(sync_meta.get("synced_at") or safety.get("synced_at") or "").strip()
        lines.append(f"Synkad: {synced_at or 'okänd'}")
    elif paired:
        if mirror_state == "unprovisioned":
            if unprov_reason.startswith("missing_staging_bridge_secret:"):
                env_name = unprov_reason.split(":", 1)[1].strip()
                lines.append(
                    f"Säkerhet: ej provisionerad (saknar Bridge-hemlighet {env_name} i serverns .env)."
                )
            elif unprov_reason == "bridge_disabled":
                lines.append("Säkerhet: ej provisionerad (Companion Bridge är avstängd).")
            else:
                lines.append("Säkerhet: staging-kopian är registrerad men ännu inte provisionerad.")
            lines.append(
                "Nästa steg: provisionera staging-kopian och lägg in Bridge-hemligheten + azom-staging-guard före staging-deploy."
            )
            try:
                from ecom_ops.wp_ops.tools.bridge import (
                    format_provisioned_staging_alternatives_sv,
                    list_provisioned_staging_sites,
                )

                alts = list_provisioned_staging_sites(
                    exclude_site_ids={site_id, stg_id},
                    registry_path=getattr(svc, "registry_path", None),
                    data_dir=getattr(svc, "data_dir", None),
                )
                hint = format_provisioned_staging_alternatives_sv(alts)
                if hint:
                    lines.append(hint)
            except Exception as exc:
                log.debug("provisioned staging hint skipped (%s)", type(exc).__name__)
        else:
            lines.append(f"Säkerhet: ej kontrollerad ({safety_err or 'Bridge ej tillgänglig'})")

    if pending_review:
        lines.append(f"Väntar på mänsklig granskning på staging ({len(pending_review)}):")
        for item in pending_review[:8]:
            pid = str(item.get("plan_id") or "")
            target = f"{item.get('kind')}:{item.get('slug')}"
            sd = item.get("staging_deploy") if isinstance(item.get("staging_deploy"), dict) else {}
            purl = str(sd.get("staging_page_url") or sd.get("preview_url") or "")
            suffix = f" · {purl}" if purl else ""
            lines.append(f"- {pid} | {target}{suffix}")
        if len(pending_review) > 8:
            lines.append(f"- ... och {len(pending_review) - 8} fler")
    else:
        lines.append("Väntar på mänsklig granskning på staging: inga.")

    if ready_promote:
        lines.append(
            f"Godkända på staging — redo för /wp promote, Dashboard eller CLI ({len(ready_promote)}):"
        )
        for item in ready_promote[:8]:
            pid = str(item.get("plan_id") or "")
            target = f"{item.get('kind')}:{item.get('slug')}"
            sa = (
                item.get("staging_approval")
                if isinstance(item.get("staging_approval"), dict)
                else {}
            )
            approved_by = str(sa.get("approved_by") or "-")
            lines.append(f"- {pid} | {target} | godkänd av {approved_by}")
        if len(ready_promote) > 8:
            lines.append(f"- ... och {len(ready_promote) - 8} fler")
    else:
        lines.append("Godkända för promovering till produktion: inga.")

    lines.append("Detaljer och granskning: /wp plan <plan-id>")
    return BotReply(text="\n".join(lines))


def _resolve_plan_id_for_command(
    handler: Any,
    chat_id: str | int,
    parts: list[str],
    *,
    actor: str,
    preferred_statuses: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Resolve explicit ``wr-*`` argument or infer latest matching plan from chat/site."""
    if len(parts) >= 2:
        cand = parts[1].strip().lower()
        if not REVIEW_PLAN_ID_RE.fullmatch(cand):
            return None, "Ange ett giltigt plan-id (wr-xxxxxxxxxxxx) eller utelämna för aktiv plan."
        return cand, None

    from ecom_ops.wp_ops.registry import load_sites, site_by_id
    from ecom_ops.wp_ops.review_plan import ReviewPlans

    plans = ReviewPlans()
    try:
        prev = handler.store.get(chat_id) or {}
        sess = prev.get("session") or {}
        active_rev = sess.get("active_wp_review") if isinstance(sess.get("active_wp_review"), dict) else {}
        sticky_pid = str(active_rev.get("latest_plan_id") or "").strip().lower()
        if REVIEW_PLAN_ID_RE.fullmatch(sticky_pid):
            row = plans.get(sticky_pid)
            if isinstance(row, dict) and str(row.get("status") or "") in preferred_statuses:
                return sticky_pid, None
    except Exception as exc:
        log.debug("active_wp_review lookup skipped (%s)", type(exc).__name__)

    def _plan_sort_ts(row: dict[str, Any]) -> str:
        pp = row.get("production_promotion") if isinstance(row.get("production_promotion"), dict) else {}
        sa = row.get("staging_approval") if isinstance(row.get("staging_approval"), dict) else {}
        sd = row.get("staging_deploy") if isinstance(row.get("staging_deploy"), dict) else {}
        return max(
            str(pp.get("promoted_at") or ""),
            str(sa.get("approved_at") or ""),
            str(sd.get("deployed_at") or ""),
            str(row.get("created_at") or ""),
        )

    def _pick_match(rows: list[dict[str, Any]]) -> str | None:
        for st in preferred_statuses:
            matches = [r for r in rows if str(r.get("status") or "") == st]
            if matches:
                matches.sort(key=_plan_sort_ts, reverse=True)
                pid = str(matches[0].get("plan_id") or "")
                if pid:
                    return pid
        return None

    def _list_rows(site_filter: str | None = None) -> list[dict[str, Any]]:
        res = plans.list_plans(site_id=site_filter, actor=actor)
        data = getattr(res, "data", None)
        if not getattr(res, "ok", False) or not isinstance(data, dict):
            return []
        return [r for r in (data.get("plans") or []) if isinstance(r, dict)]

    active_site = _active_wp_site_id(handler, chat_id, None)
    scoped_rows: list[dict[str, Any]] = []
    if active_site:
        scoped_sites = [active_site]
        try:
            s_obj = site_by_id(load_sites(), active_site)
            prod_pair = str(getattr(s_obj, "production_site_id", "") or "").strip() if s_obj else ""
            if prod_pair and prod_pair not in scoped_sites:
                scoped_sites.append(prod_pair)
        except Exception as exc:
            log.debug("paired prod site lookup skipped for %s (%s)", active_site, type(exc).__name__)
        for sid in scoped_sites:
            scoped_rows.extend(_list_rows(sid))
        found = _pick_match(scoped_rows)
        if found:
            return found, None

    return _pick_match(_list_rows(None)), None


def handle_wp_verify_command(
    handler: Any,
    chat_id: str | int,
    actor: str,
    parts: list[str],
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    try:
        actor_obj = resolve_actor(actor)
        require_permission(actor_obj, Permission.WP_OPS_READ)
    except Exception:
        return BotReply(text="Deploy-validering kräver WP_OPS_READ.")
    plan_id, err = _resolve_plan_id_for_command(
        handler,
        chat_id,
        parts,
        actor=actor_obj.name,
        preferred_statuses=("deployed", "staging_approved", "staging_deployed"),
    )
    if err:
        return BotReply(text=err)
    if not plan_id:
        return BotReply(
            text="Hittade ingen deployad eller staging-klar plan att validera. Ange /wp verify <plan-id>."
        )
    from ecom_ops.wp_ops.review_plan import ReviewPlans

    row = ReviewPlans().get(plan_id)
    if not isinstance(row, dict):
        return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
    return _handle_wpreview_verify(
        str(row.get("site_id") or ""),
        plan_id,
        actor=actor_obj.name,
        target="auto",
        on_progress=on_progress,
    )


def handle_wp_promote_command(
    handler: Any,
    chat_id: str | int,
    actor: str,
    parts: list[str],
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply:
    del on_progress
    try:
        actor_obj = resolve_actor(actor)
        require_permission(actor_obj, Permission.WP_OPS_ADMIN)
        require_permission(actor_obj, Permission.CODE_EDIT)
    except Exception:
        return BotReply(
            text="Produktionspromovering kräver Oscar (WP_OPS_ADMIN och CODE_EDIT). Ingen ändring utfördes."
        )
    blocked = handler._mutations_blocked_reply()
    if blocked:
        return blocked
    plan_id, err = _resolve_plan_id_for_command(
        handler,
        chat_id,
        parts,
        actor=actor_obj.name,
        preferred_statuses=("staging_approved",),
    )
    if err:
        return BotReply(text=err)
    if not plan_id:
        return BotReply(
            text="Ingen staging-godkänd plan redo för produktion. Godkänn först på staging eller ange /wp promote <plan-id>."
        )
    from ecom_ops.wp_ops.review_plan import ReviewPlans

    row = ReviewPlans().get(plan_id)
    if not isinstance(row, dict):
        return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
    return _handle_wpreview_prod_prep(
        handler,
        chat_id,
        str(row.get("site_id") or ""),
        plan_id,
        actor=actor_obj.name,
    )


def handle_wp_reviews_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    plan_id = parts[1].strip().lower()
    if not REVIEW_PLAN_ID_RE.fullmatch(plan_id):
        return BotReply(text="Ange ett giltigt plan-id (wr-xxxxxxxxxxxx).")
    try:
        actor_obj = resolve_actor(actor)
        require_permission(actor_obj, Permission.WP_OPS_READ)
    except Exception:
        return BotReply(text="Du saknar rättighet att läsa kriteriegranskning.")

    from ecom_ops.wp_ops.review_plan import ReviewPlans
    from ecom_ops.wp_ops.service import WpOpsService

    plans = ReviewPlans()
    raw_plan = plans.get(plan_id)
    if raw_plan is None:
        return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
    site_id = str(raw_plan.get("site_id") or "")
    res = WpOpsService().get_pending_reviews(site_id, plan_id, actor=actor_obj.name)
    if not res.ok:
        err = str((res.data or {}).get("error_class") or "OperationUnavailable")
        return BotReply(text=f"Kunde inte hämta granskningskö ({err}).")

    data = dict(res.data or {})
    rows = [r for r in (data.get("pending_reviews") or []) if isinstance(r, dict)]
    phase = str(data.get("evaluation_phase") or "pre_staging")
    obs = data.get("staging_observation") if isinstance(data.get("staging_observation"), dict) else None
    lines = [f"Granskningskö för {plan_id} ({site_id} · fas: {phase}):"]
    if obs is not None:
        lines.append(
            f"Staging-rendering: {obs.get('verdict', '-')} · tema {obs.get('active_theme') or '-'}"
            + (
                f" · spärr: {', '.join(obs.get('blocking_reasons') or ())}"
                if obs.get("blocking_reasons")
                else ""
            )
        )
    if not rows:
        lines.append("Inga manuella acceptanskriterier väntar.")
        return BotReply(text="\n".join(lines))

    actionable_criteria: list[str] = []
    is_human = str(actor_obj.name or "").strip().lower() not in {"", "agent"} and (
        str(getattr(actor_obj, "role", "") or "").strip().lower() != "operator"
    )
    for row in rows:
        crit = str(row.get("criterion") or "")
        st = str(row.get("status") or "")
        cphase = str(row.get("earliest_phase") or "sandbox")
        by = str(row.get("reviewed_by") or "")
        suffix = f" (av {by})" if by else ""
        lines.append(f"- {crit} [{cphase}]: {st}{suffix}")
        if is_human and row.get("actionable_now") and st in {"requires_human_review", "rejected"}:
            bind_criterion_callback_proposals(
                handler,
                chat_id,
                plan=raw_plan,
                actor=actor_obj.name,
                criterion=crit,
            )
            if crit and crit not in actionable_criteria:
                actionable_criteria.append(crit)

    if actionable_criteria:
        codes = [criterion_short_code(c) for c in actionable_criteria]
        review_url = review_plan_url(site_id, plan_id)
        lines.append(
            f"Granska {len(actionable_criteria)} kriterium/kriterier via knapparna nedan "
            f"(i listordningen) eller /wp criterion ok|no {plan_id} <kriterium>"
        )
        if len(actionable_criteria) > 4:
            lines.append("Obs: knappar visas för de första 4 — resten via /wp criterion.")
        return bot_reply(
            "\n".join(lines),
            actions=wp_criterion_reviews_actions(plan_id, codes, review_url=review_url),
        )
    lines.append(f"Granska manuellt: /wp criterion ok|no {plan_id} <kriterium> [notering]")
    return BotReply(text="\n".join(lines))


def handle_wp_criterion_command(
    handler: Any, chat_id: str | int, actor: str, parts: list[str]
) -> BotReply:
    clean_actor = str(actor or "").strip().lower()
    if not clean_actor or clean_actor == "agent":
        return BotReply(
            text=(
                "Agenten kan inte godkänna eller avvisa acceptanskriterier "
                "(AgentCannotSelfApproveStaging) — Jonatan eller Oscar måste granska manuellt."
            )
        )
    try:
        actor_obj = resolve_actor(clean_actor)
        if (
            str(getattr(actor_obj, "name", "") or "").strip().lower() == "agent"
            or str(getattr(actor_obj, "role", "") or "").strip().lower() == "operator"
        ):
            return BotReply(
                text=(
                    "Agenten kan inte godkänna eller avvisa acceptanskriterier "
                    "(AgentCannotSelfApproveStaging) — Jonatan eller Oscar måste granska manuellt."
                )
            )
        require_permission(actor_obj, Permission.WP_OPS_READ)
    except Exception:
        return BotReply(text="Kriteriegranskning kräver Jonatan eller Oscar (WP_OPS_READ).")

    dec_raw = parts[1].strip().lower()
    if dec_raw not in {"ok", "approve", "approved", "no", "reject", "rejected"}:
        return BotReply(text="Använd: /wp criterion <ok|no> <plan-id> <kriterium> [notering]")
    decision = "approved" if dec_raw in {"ok", "approve", "approved"} else "rejected"
    plan_id = parts[2].strip().lower()
    if not REVIEW_PLAN_ID_RE.fullmatch(plan_id):
        return BotReply(text="Ange ett giltigt plan-id (wr-xxxxxxxxxxxx).")
    crit_token = parts[3].strip()
    criterion = resolve_criterion_from_token(crit_token) or crit_token
    note = " ".join(parts[4:]).strip()

    from ecom_ops.wp_ops.review_plan import ReviewPlans
    from ecom_ops.wp_ops.service import WpOpsService

    raw_plan = ReviewPlans().get(plan_id)
    if raw_plan is None:
        return BotReply(text=f"Okänd granskningsplan: {plan_id}.")
    _binding = str(raw_plan.get("chat_binding") or "").strip()
    if _binding and _binding.rsplit(":", 1)[-1] != str(chat_id):
        return BotReply(
            text="Planen är bunden till en annan chatt — kriteriegranskning nekas från den här chatten."
        )
    site_id = str(raw_plan.get("site_id") or "")
    work_sha = str(raw_plan.get("work_sha256") or "")
    res = WpOpsService().record_criterion_review(
        site_id,
        plan_id,
        criterion=criterion,
        decision=decision,
        work_sha256=work_sha,
        actor=actor_obj.name,
        note=note,
    )
    if res.ok:
        code = criterion_short_code(criterion)
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:cok:{plan_id}:{code}", actor=actor_obj.name, all_chats=True
        )
        _cancel_sibling_staging_proposal(
            handler, chat_id, f"wpreview:cno:{plan_id}:{code}", actor=actor_obj.name, all_chats=True
        )
        dec_sv = "godkänd" if decision == "approved" else "avvisad"
        return BotReply(
            text=f"Kriteriegranskning registrerades: {dec_sv} ({criterion}) för {plan_id} av {actor_obj.name}."
        )
    err = str((res.data or {}).get("error_class") or "OperationUnavailable")
    return BotReply(text=f"Kunde inte registrera kriteriegranskning ({err}): {res.message}")


def handle_wp_context_command(
    handler: Any,
    chat_id: str | int,
    text: str,
    *,
    on_progress: ProgressCallback | None = None,
) -> BotReply | None:
    """Minimal user controls for the sticky, actor-scoped WordPress site."""
    match = re.fullmatch(r"/wp(?:@\w+)?(?:\s+(.*))?", text.strip(), re.I | re.S)
    if not match:
        return None
    parts = (match.group(1) or "").strip().split()
    action = parts[0].lower() if parts else "help"
    if action == "clear" and len(parts) == 1:
        if hasattr(handler, "_clear_pending"):
            handler._clear_pending(chat_id)
        pstore = getattr(handler, "proposal_store", None)
        if pstore is not None and hasattr(pstore, "invalidate_chat_approvals"):
            pstore.invalidate_chat_approvals(chat_id)
        handler._update_session_atomic(
            chat_id,
            pop_session_keys=(
                "wp_ops_context",
                "wp_review_hashes",
                "wp_staging_review_hashes",
                "wp_prod_global_confirm_hashes",
                "active_wp_review",
                "last_market",
                "task_scratchpad",
                "last_order_id",
                "last_product_id",
                "last_page_id",
                "last_post_id",
                "order_list_shown",
            ),
        )
        return BotReply(text="WordPress-sajtkontexten är rensad.")
    if action == "help" and len(parts) == 1:
        return BotReply(
            text=(
                "/wp sites · /wp use <site-id> · /wp staging [site-id] · "
                "/wp plugins [site-id] · /wp mu-plugins [site-id] · /wp plans [site-id] · "
                "/wp plan <plan-id> · /wp reviews <plan-id> · /wp criterion <ok|no> <plan-id> <kriterium> · "
                "/wp promote [plan-id] · /wp verify [plan-id] · "
                "/wp changes [site-id] · /wp rollback <change-id> · /wp reconcile <change-id> · /wp bridge [site-id] · /wp clear"
            )
        )
    try:
        actor = handler._resolve_actor(chat_id)
    except (TelegramActorDenied, ChannelActorDenied):
        return handler._deny_actor()
    if action == "staging" and len(parts) in {1, 2}:
        return handle_wp_staging_command(handler, chat_id, actor, parts)
    if action in {"verify", "validate"} and len(parts) in {1, 2}:
        return handle_wp_verify_command(
            handler, chat_id, actor, parts, on_progress=on_progress
        )
    if action == "promote" and len(parts) in {1, 2}:
        return handle_wp_promote_command(
            handler, chat_id, actor, parts, on_progress=on_progress
        )
    if action == "plugins" and len(parts) in {1, 2}:
        return handle_wp_plugins_command(handler, chat_id, actor, parts)
    if action == "mu-plugins" and len(parts) in {1, 2}:
        return handle_wp_mu_plugins_command(handler, chat_id, actor, parts)
    if action == "plans" and len(parts) in {1, 2}:
        resolved_parts = list(parts)
        if len(resolved_parts) == 2:
            resolved_parts[1] = _resolve_explicit_wp_site_arg(resolved_parts[1])
        return handle_wp_plans_command(actor, resolved_parts)
    if action == "plan" and len(parts) == 2:
        return handle_wp_plan_command(handler, chat_id, actor, parts)
    if action == "reviews" and len(parts) == 2:
        return handle_wp_reviews_command(handler, chat_id, actor, parts)
    if action == "criterion" and len(parts) >= 4:
        return handle_wp_criterion_command(handler, chat_id, actor, parts)
    if action == "changes" and len(parts) in {1, 2}:
        return handle_wp_changes_command(handler, chat_id, actor, parts)
    if action == "rollback" and len(parts) == 2:
        return handle_wp_rollback_command(handler, chat_id, actor, parts)
    if action == "reconcile" and len(parts) in {2, 3}:
        return handle_wp_reconcile_command(handler, chat_id, actor, parts)
    if action == "bridge" and len(parts) in {1, 2}:
        return handle_wp_bridge_command(handler, chat_id, actor, parts)

    tools = WpAgentTools()
    if action == "sites" and len(parts) == 1:
        tracker = _ProgressTracker(
            on_progress,
            step_id="cmd:wp:sites",
            tool="wp_list_sites",
            label="WordPress-sajter",
            detail="Hämtar registrerade sajter",
            legacy_start="Hämtar WordPress-sajter...",
        )
        output = tools.execute(
            "wp_list_sites",
            {},
            actor=actor,
            channel=handler.channel,
            conversation_id=f"{handler.channel}:{chat_id}",
        )
        if output.data.get("ok") is not True:
            tracker.fail("saknar behörighet", "WordPress-sajter: saknar behörighet.")
            return BotReply(text="Du saknar rättighet att läsa WordPress-sajter.")
        sites = output.data.get("sites", [])
        tracker.complete(f"{len(sites)} sajter", f"WordPress-sajter: {len(sites)} sajter.")
        if not sites:
            return BotReply(text="Inga registrerade WordPress-sajter.")
        lines = ["Registrerade WordPress-sajter:"]
        for row in sites[:20]:
            lines.append(
                f"- {row.get('site_id')} · {row.get('name')} · "
                f"{row.get('environment')} · status {row.get('status')}"
            )
        return BotReply(text="\n".join(lines))

    if action == "use" and len(parts) == 2:
        site_id = _resolve_explicit_wp_site_arg(parts[1])
        tracker = _ProgressTracker(
            on_progress,
            step_id=f"cmd:wp:use:{site_id}",
            tool="wp_site_status",
            label="WordPress-sajt",
            detail=f"Kontrollerar {site_id}",
            legacy_start=f"Kontrollerar WordPress-sajt {site_id}...",
        )
        output = tools.execute(
            "wp_site_status",
            {"site_id": site_id},
            actor=actor,
            channel=handler.channel,
            conversation_id=f"{handler.channel}:{chat_id}",
        )
        if output.data.get("ok") is not True:
            tracker.fail(
                "okänd sajt eller saknar behörighet",
                "WordPress-sajt: okänd eller saknar behörighet.",
            )
            return BotReply(text="Sajten är okänd eller du saknar rättighet att läsa den.")
        context = context_for_storage(
            actor=actor,
            channel=handler.channel,
            conversation_id=f"{handler.channel}:{chat_id}",
            site_id=output.site_id,
            operation_ids=output.operation_ids,
        )
        if context is None:
            tracker.fail("kunde inte väljas", "WordPress-sajt: kunde inte väljas.")
            return BotReply(text="WordPress-sajten kunde inte väljas.")
        prev = handler.store.get(chat_id) or {}
        prev_session = dict(prev.get("session") or {})
        prev_ctx = prev_session.get("wp_ops_context")
        prev_site = str(prev_ctx.get("site_id") or "").strip() if isinstance(prev_ctx, dict) else ""
        prev_rev = prev_session.get("active_wp_review")
        prev_rev_site = str(prev_rev.get("site_id") or "").strip() if isinstance(prev_rev, dict) else ""
        prev_market = str(prev_session.get("last_market") or "").strip().lower()
        site_market = ""
        try:
            from ecom_ops.wp_ops.registry import load_sites, site_by_id

            site_obj = site_by_id(load_sites(apply_overlay=False), output.site_id)
            if site_obj is not None:
                site_market = site_obj.resolved_market()
        except Exception as exc:
            log.debug("wp use market lookup skipped (%s)", type(exc).__name__)
            site_market = ""
        pop_keys: tuple[str, ...] = ()
        if (
            (prev_site and prev_site != output.site_id)
            or (prev_rev_site and prev_rev_site != output.site_id)
            or (prev_market and site_market and prev_market != site_market)
        ):
            pop_keys = (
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
                "pending_action",
            )
        session_updates: dict[str, Any] = {"wp_ops_context": context}
        if site_market:
            session_updates["last_market"] = site_market
        if pop_keys:
            if hasattr(handler, "_clear_pending"):
                handler._clear_pending(chat_id)
            pstore = getattr(handler, "proposal_store", None)
            if pstore is not None and hasattr(pstore, "invalidate_chat_approvals"):
                pstore.invalidate_chat_approvals(chat_id)
        handler._update_session_atomic(
            chat_id,
            session_updates=session_updates,
            pop_session_keys=pop_keys,
        )
        resolved_sid = str(output.site_id or site_id).strip().lower()
        tracker.complete(f"aktiv sajt: {resolved_sid}", f"Aktiv WordPress-sajt: {resolved_sid}.")
        mkt_note = f" (marknad: {site_market.upper()})" if site_market else ""
        return BotReply(
            text=f"Aktiv WordPress-sajt: {resolved_sid}{mkt_note}. Fråga om status, backup eller uppdateringar."
        )

    return BotReply(
        text=(
            "Använd /wp sites, /wp use <site-id>, /wp staging [site-id], "
            "/wp plugins [site-id], /wp mu-plugins [site-id], "
            "/wp plans [site-id], /wp plan <plan-id>, /wp reviews <plan-id>, /wp criterion <ok|no> <plan-id> <kriterium>, "
            "/wp promote [plan-id], /wp verify [plan-id], "
            "/wp changes [site-id], /wp rollback <change-id>, /wp reconcile <change-id>, /wp bridge [site-id] eller /wp clear."
        )
    )


__all__ = [
    "bind_criterion_callback_proposals",
    "bind_staging_callback_proposals",
    "format_changed_files",
    "format_check_rows",
    "handle_wp_bridge_command",
    "handle_wp_changes_command",
    "handle_wp_context_command",
    "handle_wp_criterion_command",
    "handle_wp_mu_plugins_command",
    "handle_wp_plan_command",
    "handle_wp_plans_command",
    "handle_wp_plugins_command",
    "handle_wp_promote_command",
    "handle_wp_reconcile_command",
    "handle_wp_reviews_command",
    "handle_wp_rollback_command",
    "handle_wp_staging_command",
    "handle_wp_verify_command",
    "handle_wpfile_callback",
    "handle_wpreview_callback",
    "handle_wprollback_callback",
    "paired_staging_site_id_for",
    "review_plan_ready",
    "staging_push_blocked_notice",
    "staging_push_preflight",
    "wpreview_stage_actions",
]
