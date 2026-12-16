"""HITL approve-and-send — isolated from poll/ingest. Never called by poll."""

from __future__ import annotations

import logging
from email.utils import parseaddr
from typing import Any

from ecom_ops.actions.mail import NULL_SEND_REFUSED_MSG
from ecom_ops.cases.results import ACTIVE_CASE_STATUSES, CaseActionResult
from ecom_ops.profile import load_profile
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.runtime_profile import null_send_active
from ecom_ops.security import SecurityError, validate_site

_log = logging.getLogger("ecom_ops.cases")

STALE_DRAFT_APPROVAL_MSG = (
    "Utkastet har ändrats sedan du granskade det. Jag har stoppat "
    "utskicket. Här är den senaste versionen för nytt godkännande."
)


def approve_and_send(
    svc: Any,
    case_id: str,
    *,
    actor: Actor | str | None = None,
    body_override: str | None = None,
    expected_draft_sha256: str | None = None,
    expected_inbound_id: str | None = None,
    expected_recipient: str | None = None,
    expected_mailbox_id: str | None = None,
    approval_nonce: str | None = None,
    require_snapshot: bool = False,
) -> CaseActionResult:
    """Human approve path. Callers: CLI reply, dashboard, Messenger/Telegram button."""
    from ecom_ops.cases.service import (
        CaseMailboxError,
        _edit_distance_ratio,
        _elapsed_between_iso,
        _outbound_thread_headers,
        _seconds_since,
    )

    actor_obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
    try:
        require_permission(actor_obj, Permission.CASE_REPLY)
        case = svc.store.get(case_id)
        if not case:
            return CaseActionResult(ok=False, message="Case not found")
        if case.status not in ACTIVE_CASE_STATUSES:
            return CaseActionResult(
                ok=False,
                message=f"Case status is {case.status}, expected open/escalated",
                case=case.to_dict(),
            )
        body = (body_override or case.draft_reply or "").strip()
        if not body:
            return CaseActionResult(ok=False, message="No draft to send", case=case.to_dict())

        if null_send_active():
            _log.info(
                "case_reply_blocked_null_send",
                extra={"actor": actor_obj.name, "case_id": case_id, "action": "approve"},
            )
            svc.telemetry.record(
                action="case_reply_blocked_null_send",
                site=case.site or load_profile().customer,
                case_id=case_id,
                meta={
                    "case_id": case_id,
                    "actor": actor_obj.name,
                    "reason": "null_send",
                },
            )
            return CaseActionResult(
                ok=False,
                message=NULL_SEND_REFUSED_MSG,
                case=case.to_dict(),
            )

        validated_site = validate_site(case.site)
        has_pin = bool(
            require_snapshot
            or approval_nonce is not None
            or expected_draft_sha256
            or expected_inbound_id is not None
            or expected_recipient
            or expected_mailbox_id
        )
        effective_expected = expected_draft_sha256
        effective_inbound = expected_inbound_id
        effective_recipient = expected_recipient
        effective_mailbox = expected_mailbox_id
        effective_nonce = approval_nonce
        effective_require = bool(require_snapshot or has_pin)
        check_hash = True

        # Approval binding: validate before claiming whenever sending the stored
        # draft OR whenever the caller pinned a reviewed snapshot (Dashboard /
        # Telegram / Messenger / CLI).
        if body_override is None or has_pin:
            reason = svc.store.validate_approval_snapshot(
                case_id,
                expected_draft_sha256=effective_expected,
                expected_inbound_id=effective_inbound,
                expected_recipient=effective_recipient,
                expected_mailbox_id=effective_mailbox,
                approval_nonce=effective_nonce,
                actor=actor_obj.name,
                require_snapshot=effective_require,
                check_draft_hash=check_hash,
            )
            if reason:
                if reason == "actor_mismatch":
                    err_msg = (
                        "Godkännandet tillhör en annan granskare. "
                        "Granska utkastet själv innan utskick."
                    )
                else:
                    err_msg = STALE_DRAFT_APPROVAL_MSG
                return CaseActionResult(
                    ok=False,
                    message=err_msg,
                    case=case.to_dict(),
                )
            snap = svc.store.approval_snapshot(case_id)
            if snap is not None:
                if not effective_expected:
                    effective_expected = str(snap.get("draft_sha256") or "") or None
                if effective_inbound is None:
                    effective_inbound = str(snap.get("inbound_id") or "")
                if not effective_recipient:
                    effective_recipient = str(snap.get("recipient") or "") or None
                if not effective_mailbox:
                    effective_mailbox = str(snap.get("mailbox_id") or "") or None
                if effective_nonce is None:
                    effective_nonce = str(snap.get("nonce") or "") or None
                effective_require = True
        prior_status = case.status
        claimed = svc.store.claim_for_send(
            case_id,
            expected_draft_sha256=effective_expected,
            expected_inbound_id=effective_inbound,
            expected_recipient=effective_recipient,
            expected_mailbox_id=effective_mailbox,
            approval_nonce=effective_nonce,
            actor=actor_obj.name if effective_require else None,
            require_snapshot=effective_require,
            check_draft_hash=check_hash,
        )
        if not claimed:
            fresh = svc.store.get(case_id)
            if (
                fresh
                and fresh.status in ACTIVE_CASE_STATUSES
                and (body_override is None or effective_require)
            ):
                return CaseActionResult(
                    ok=False,
                    message=STALE_DRAFT_APPROVAL_MSG,
                    case=fresh.to_dict(),
                )
            return CaseActionResult(
                ok=False,
                message=(
                    f"Case status is {fresh.status if fresh else 'unknown'}, "
                    "expected open/escalated (already claimed or replied)"
                ),
                case=fresh.to_dict() if fresh else case.to_dict(),
            )

        subject = case.subject
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        in_reply_to, references_header = _outbound_thread_headers(case, svc.store)

        if not svc.store.mark_send_started(case_id):
            svc.store.release_send_claim(case_id, status=prior_status)
            restored = svc.store.get(case_id) or case
            return CaseActionResult(
                ok=False,
                message="Kunde inte markera att utskicket startade",
                case=restored.to_dict(),
            )

        raw_from = (case.from_addr or "").strip()
        _, parsed_to = parseaddr(raw_from)
        to_addr = parsed_to.strip() if "@" in parsed_to else raw_from

        try:
            mail_svc, sender_addr = svc.resolve_mail_service_for_mailbox(
                case.mailbox_id
            )
            send = mail_svc.send(
                to=to_addr,
                subject=subject,
                body=body,
                from_addr=sender_addr or None,
                site=validated_site,
                actor=actor_obj,
                required_permission=Permission.CASE_REPLY,
                in_reply_to=in_reply_to,
                references_header=references_header,
            )
        except CaseMailboxError as exc:
            svc.store.release_send_claim(case_id, status=prior_status)
            restored = svc.store.get(case_id) or case
            return CaseActionResult(
                ok=False,
                message=str(exc),
                case=restored.to_dict(),
            )
        except (AccessDenied, SecurityError):
            svc.store.release_send_claim(case_id, status=prior_status)
            raise
        if not send.ok:
            if send.uncertain:
                fresh = svc.store.get(case_id) or claimed
                return CaseActionResult(
                    ok=False,
                    message=send.message,
                    case=fresh.to_dict(),
                    escalated=send.escalated,
                    ticket_id=send.ticket_id,
                )
            svc.store.release_send_claim(case_id, status=prior_status)
            restored = svc.store.get(case_id) or case
            return CaseActionResult(
                ok=False,
                message=send.message,
                case=restored.to_dict(),
                escalated=send.escalated,
                ticket_id=send.ticket_id,
            )

        updated = svc.store.mark_replied(
            case_id,
            outbound_body=body,
            to_addr=to_addr,
            from_addr=sender_addr,
            subject=subject,
            message_id=(
                (send.provider_status or {}).get("message_id")
                if isinstance(send.provider_status, dict)
                else None
            ),
        )
        if not updated:
            # Mail already left — do not release claim (would allow a second send).
            # Retry mark_replied once; leave sending for the stale-claim sweeper
            # only if still not persisted.
            updated = svc.store.mark_replied(
                case_id,
                outbound_body=body,
                to_addr=to_addr,
                from_addr=sender_addr,
                subject=subject,
                message_id=(
                    (send.provider_status or {}).get("message_id")
                    if isinstance(send.provider_status, dict)
                    else None
                ),
            )
        if not updated:
            return CaseActionResult(
                ok=False,
                message="Mail sent but case could not be marked replied",
                case=(svc.store.get(case_id) or claimed).to_dict(),
            )
        baseline_draft = (
            case.initial_draft
            if getattr(case, "initial_draft", None) is not None
            else (case.draft_reply or "")
        )
        edit_dist = round(_edit_distance_ratio(baseline_draft, body), 4)
        inbound_ref = getattr(case, "latest_inbound_at", None) or case.created_at
        first_viewed = getattr(case, "first_viewed_at", None)
        response_sec = _seconds_since(inbound_ref)
        active_sec = _seconds_since(first_viewed) if first_viewed else None
        queue_wait_sec = (
            _elapsed_between_iso(inbound_ref, first_viewed) if first_viewed else None
        )
        svc.telemetry.record(
            action="case_replied",
            site=case.site,
            case_id=case_id,
            meta={
                "case_id": case_id,
                "mailbox_id": case.mailbox_id,
                "approved_by": actor_obj.name,
                "category": case.category,
                "suggest_approve": bool(getattr(case, "suggest_approve", False)),
                "time_to_approve_sec": _seconds_since(case.created_at),
                "response_time_since_inbound_sec": response_sec,
                "active_handling_sec": active_sec,
                "queue_wait_sec": queue_wait_sec,
                "draft_edit_distance": edit_dist,
                "was_edited": edit_dist > 0.0,
            },
        )
        from ecom_ops.audit import log_action
        from ecom_ops.security import mask_email

        log_action(
            actor=actor_obj.name,
            action="case_reply_send",
            target="case",
            target_id=case_id,
            details={
                "to": mask_email(case.from_addr),
                "category": case.category,
                "suggest_approve": bool(getattr(case, "suggest_approve", False)),
            },
        )
        return CaseActionResult(
            ok=True,
            message="Reply sent and case marked replied",
            case=updated.to_dict() if updated else case.to_dict(),
        )
    except AccessDenied as exc:
        ticket = svc.escalation.escalate_critical(
            f"Case reply denied for {actor_obj.name}",
            details={"error": str(exc), "case_id": case_id},
        )
        return CaseActionResult(
            ok=False,
            message=str(exc),
            escalated=True,
            ticket_id=ticket.id,
        )
    except SecurityError as exc:
        return CaseActionResult(ok=False, message=str(exc))
