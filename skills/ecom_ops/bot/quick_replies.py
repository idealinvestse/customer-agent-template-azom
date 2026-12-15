"""Contextual 1–2 Quick-Reply Buttons for Telegram and Messenger parity.

Provides:
- Dataclasses ``QuickReplyOption`` and ``QuickReplySet``.
- Prompt guidance ``QUICK_REPLIES_GUIDE`` (Swedish ops voice, act-first, non-mutating).
- End-anchored ``extract_quick_replies()`` parser & sanitizer with strict RBAC,
  prompt-injection, zero-PII, secret, slash-command, and mutating-approval guards.
- Deterministic server-side ``build_fallback_quick_replies()`` restricted strictly
  to concrete actionable states (no generic tier-3 spam).

Quick-reply buttons ONLY inject conversational user turns. They NEVER bypass
HITL write/staging/push-draft/mail-approve buttons or server-side RBAC.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from ecom_ops.bot.change_clarifier import (
    _AUTH_SECRET_RE,
    _CTRL_CHARS_RE,
    _KEY_SECRET_RE,
    _SECRET_KV_RE,
    _repair_mojibake,
)
from ecom_ops.bot.dialog_state import is_review_plan_staging_locked
from ecom_ops.wp_ops.pii import contains_real_pii

MAX_QUICK_REPLIES = 2
MAX_BLOCKER_QUICK_REPLIES = 3
MAX_LABEL_CHARS = 20
MAX_REPLY_TEXT_CHARS = 240
QUICK_REPLIES_TTL_SECONDS = 3600

QUICK_REPLIES_GUIDE = (
    "Snabbval (<quick_replies>): Agera alltid först på säkra läs- och sandlådesteg "
    "i stället för att stanna och berätta vad nästa steg är. "
    "Endast när du verkligen pausar för användarens val, förtydligande eller fortsättning "
    "(och INTE skickar <clarify> eller ett skriv-/stagingförslag), lägg till sist i svaret "
    'exakt ett block: <quick_replies>[{"label":"Kort val","reply":"Fullständigt svarsmeddelande"}]</quick_replies> '
    f"med 1–{MAX_QUICK_REPLIES} konkreta svenska alternativ (label högst {MAX_LABEL_CHARS} tecken). "
    "Lägg ALDRIG muterande godkännanden som Godkänn, Stagea, Publicera, Deploya eller Skicka mejl "
    "och inga slash-kommandon i <quick_replies>. "
    "Skicka inga generiska fyllnadsknappar ('Ja, fortsätt' / 'Nej, det räcker') på rena faktasvar."
)

_QR_BLOCK_RE = re.compile(
    r"<\s*quick_replies\b[^>]*>(.*?)<\s*/\s*quick_replies\s*>",
    re.I | re.S,
)
_QR_TAG_ANY_RE = re.compile(r"<\s*/?\s*quick_replies\b[^>]*>", re.I)
_TRAILING_FENCE_AFTER_RE = re.compile(r"^[ \t]*(?:\r?\n[ \t]*```[ \t]*)?[ \t\r\n]*$")
_OPENING_FENCE_BEFORE_RE = re.compile(r"(?:^|\r?\n)[ \t]*```(?:[a-z0-9_-]*)?[ \t]*\r?\n?[ \t]*$", re.I)
_INNER_FENCE_START_RE = re.compile(r"^\s*```(?:json)?\s*", re.I)
_INNER_FENCE_END_RE = re.compile(r"\s*```\s*$")

_CONTROL_TAG_IN_VALUE_RE = re.compile(
    r"<\s*/?\s*(?:tool_calls?|clarify|quick_replies)\b",
    re.I,
)
_MUTATING_APPROVAL_RE = re.compile(
    r"(?i)(?:"
    r"godk[äa]nn\w*|"
    r"skicka\s+(?:kundmejl|mejl|mail|e-?post)|"
    r"\bstagea\w*|"
    r"\bpublicera\w*|"
    r"\bdeploya?\w*|"
    r"\bapprove\w*|"
    r"bekr[äa]fta\s+k[öo]p|"
    r"[äa]ndra\s+orderstatus"
    r")"
)
_VALID_PLAN_ID_RE = re.compile(r"^(?:wr|fe|pv)-[a-z0-9][a-z0-9_-]{0,31}$", re.I)

_GENERIC_FILLER_LABELS = frozenset(
    {
        "ja",
        "ja, fortsätt",
        "ja fortsätt",
        "ja tack",
        "fortsätt",
        "nej",
        "nej, det räcker",
        "nej det räcker",
        "det räcker",
        "nej tack",
        "ok",
        "okej",
        "avbryt",
        "kör vidare",
        "stäng",
    }
)
_QUESTION_OR_OFFER_RE = re.compile(
    r"(?i)(?:"
    r"\?|"
    r"vill\s+du|"
    r"ska\s+jag|"
    r"skulle\s+du\s+vilja|"
    r"n[äa]sta\s+steg|"
    r"forts[äa]tt\w*|"
    r"s[äa]g\s+till\s+om|"
    r"v[äa]lj\s+|"
    r"vilken\b|vilket\b|vilka\b|"
    r"f[öo]rhandsvisning|"
    r"sandbox|sandl[åa]d\w*|"
    r"bekr[äa]fta\s+om|"
    r"hur\s+vill\s+du"
    r")"
)
_NEXT_STEP_NARRATION_RE = re.compile(
    r"(?i)(?:"
    r"n[äa]sta\s+steg|"
    r"forts[äa]tt(?:a|er)?\s+i\s+(?:sandbox|sandl[åa]d)|"
    r"vill\s+du\s+att\s+jag\s+forts[äa]tter|"
    r"ska\s+jag\s+forts[äa]tta|"
    r"ingen\s+ny\s+verifierad\s+f[öo]rhandsvisning|"
    r"f[öo]rhandsvisningen\s+inte\s+k[öo]r\s+php|"
    r"skriv\s+forts[äa]tt"
    r")"
)
_ERROR_OR_DENY_RE = re.compile(
    r"(?i)(?:"
    r"\baccessdenied\b|"
    r"saknar\s+(?:beh[öo]righet|r[äa]ttighet)|"
    r"inte\s+beh[öo]rig|"
    r"[åa]tkomst\s+nekad|"
    r"ej\s+till[åa]ten|"
    r"din\s+chat\s+saknar|"
    r"kr[äa]ver\s+(?:oscar|operator)|"
    r"muterande\s+messenger-[åa]tg[äa]rder\s+[äa]r\s+blockerade|"
    r"tillf[äa]lligt\s+fel|"
    r"kunde\s+inte\s+n[åa]|"
    r"api-nyckel\s+saknas|"
    r"m[åa]nadsbudget\w*\s+.*n[åa]dd|"
    r"avbr[öo]ts\s+vid\s+en\s+s[äa]ker\s+kontrollpunkt"
    r")"
)


@dataclass(frozen=True)
class QuickReplyOption:
    """Single non-mutating quick-reply choice."""

    id: str
    label: str
    reply_text: str
    kind: Literal["reply", "wp_continue"] = "reply"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "reply_text": self.reply_text,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, raw: Any, *, default_id: str = "1") -> QuickReplyOption | None:
        if not isinstance(raw, dict):
            return None
        oid = str(raw.get("id") or default_id).strip()
        if oid not in {"1", "2", "3"}:
            oid = default_id if default_id in {"1", "2", "3"} else "1"
        label = sanitize_label(raw.get("label"))
        reply_text = sanitize_reply_text(
            raw.get("reply_text") if "reply_text" in raw else raw.get("reply")
        )
        if not label or not reply_text:
            return None
        raw_kind = str(raw.get("kind") or "reply").strip().lower()
        kind: Literal["reply", "wp_continue"] = (
            "wp_continue" if raw_kind == "wp_continue" else "reply"
        )
        return cls(id=oid, label=label, reply_text=reply_text, kind=kind)


@dataclass(frozen=True)
class QuickReplySet:
    """Validated set of 1–2 contextual quick-reply options."""

    options: tuple[QuickReplyOption, ...]
    source: str
    plan_id: str | None = None
    site_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "options": [opt.to_dict() for opt in self.options],
            "source": self.source,
            "plan_id": self.plan_id,
            "site_id": self.site_id,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> QuickReplySet | None:
        if not isinstance(raw, dict):
            return None
        raw_opts = raw.get("options")
        if not isinstance(raw_opts, (list, tuple)):
            return None
        source = str(raw.get("source") or "unknown").strip()[:64] or "unknown"
        max_opts = MAX_BLOCKER_QUICK_REPLIES if source == "blocker_recovery" else MAX_QUICK_REPLIES
        parsed: list[QuickReplyOption] = []
        for idx, item in enumerate(raw_opts[:max_opts], start=1):
            opt = QuickReplyOption.from_dict(item, default_id=str(idx))
            if opt is not None:
                parsed.append(
                    QuickReplyOption(
                        id=str(len(parsed) + 1),
                        label=opt.label,
                        reply_text=opt.reply_text,
                        kind=opt.kind,
                    )
                )
        if not parsed:
            return None
        plan_id = str(raw.get("plan_id") or "").strip() or None
        site_id = str(raw.get("site_id") or "").strip() or None
        return cls(
            options=tuple(parsed),
            source=source,
            plan_id=plan_id,
            site_id=site_id,
        )


def _has_secret_pattern(text: str) -> bool:
    return bool(
        _AUTH_SECRET_RE.search(text)
        or _KEY_SECRET_RE.search(text)
        or _SECRET_KV_RE.search(text)
    )


def _normalize_single_line(raw: Any) -> str:
    text = _repair_mojibake(str(raw or ""))
    text = _CTRL_CHARS_RE.sub(" ", text)
    return " ".join(text.replace("\r", " ").replace("\n", " ").split()).strip()


def sanitize_label(raw: Any) -> str | None:
    """Sanitize a quick-reply button label to single-line <= 20 chars, rejecting unsafe values."""
    if not isinstance(raw, str):
        return None
    text = _normalize_single_line(raw)
    if not text:
        return None
    if text.lstrip().startswith("/"):
        return None
    if _CONTROL_TAG_IN_VALUE_RE.search(text):
        return None
    if contains_real_pii(text) or _has_secret_pattern(text):
        return None
    if _MUTATING_APPROVAL_RE.search(text):
        return None
    if len(text) > MAX_LABEL_CHARS:
        cut = text[:MAX_LABEL_CHARS]
        if " " in cut:
            head = cut.rsplit(" ", 1)[0].rstrip(" .,;:-")
            if len(head) >= 6:
                cut = head
        text = cut.rstrip(" .,;:-") or text[:MAX_LABEL_CHARS].rstrip()
    return text or None


def sanitize_reply_text(raw: Any) -> str | None:
    """Sanitize a quick-reply synthetic user turn, hard-rejecting injections/PII/secrets/mutations."""
    if not isinstance(raw, str):
        return None
    text = _normalize_single_line(raw)
    if not text:
        return None
    if text.lstrip().startswith("/"):
        return None
    if _CONTROL_TAG_IN_VALUE_RE.search(text):
        return None
    if contains_real_pii(text) or _has_secret_pattern(text):
        return None
    if _MUTATING_APPROVAL_RE.search(text):
        return None
    if len(text) > MAX_REPLY_TEXT_CHARS:
        text = text[:MAX_REPLY_TEXT_CHARS].rstrip()
    return text or None


def _find_balanced_qr_spans(text: str) -> list[tuple[int, int, str]]:
    """Find top-level balanced ``<quick_replies>...</quick_replies>`` spans safely."""
    spans: list[tuple[int, int, str]] = []
    depth = 0
    outer_start = -1
    inner_start = -1
    for m in _QR_TAG_ANY_RE.finditer(text):
        tok = m.group(0)
        is_close = tok.lstrip("<").lstrip().startswith("/")
        if not is_close:
            if depth == 0:
                outer_start = m.start()
                inner_start = m.end()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0:
                spans.append((outer_start, m.end(), text[inner_start : m.start()]))
                outer_start = -1
                inner_start = -1
    return spans


def strip_quick_replies_tags(text: str) -> str:
    """Remove all ``<quick_replies>...</quick_replies>`` blocks and stray tags cleanly."""
    raw = str(text or "")
    if not raw:
        return ""
    spans = _find_balanced_qr_spans(raw)
    if spans:
        parts: list[str] = []
        cursor = 0
        for s_start, s_end, _inner in spans:
            parts.append(raw[cursor:s_start])
            cursor = s_end
        parts.append(raw[cursor:])
        cleaned = "".join(parts)
    else:
        cleaned = raw
    cleaned = _QR_BLOCK_RE.sub("", cleaned)
    cleaned = _QR_TAG_ANY_RE.sub("", cleaned)
    # Remove any trailing empty code fence left over from a fenced trailing tag.
    cleaned = re.sub(
        r"(?:^|\r?\n)[ \t]*```(?:[a-z0-9_-]*)?[ \t]*\r?\n[ \t]*```[ \t\r\n]*$",
        "",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_generic_filler_option(opt: QuickReplyOption) -> bool:
    norm_label = re.sub(r"^[^\wÅÄÖåäöÆØæø]+", "", opt.label.strip().lower()).strip()
    norm_reply = re.sub(r"^[^\wÅÄÖåäöÆØæø]+", "", opt.reply_text.strip().lower()).strip()
    if norm_label in _GENERIC_FILLER_LABELS:
        return True
    if norm_reply in _GENERIC_FILLER_LABELS:
        return True
    return False


def _body_has_question_or_offer(body: str) -> bool:
    if not body:
        return False
    return bool(_QUESTION_OR_OFFER_RE.search(body))


def extract_quick_replies(text: str) -> tuple[str, QuickReplySet | None]:
    """Extract an end-anchored ``<quick_replies>`` block and always strip raw tags.

    Mid-body ``<quick_replies>`` blocks (e.g. echoed untrusted HTML/docs) are
    stripped from ``text`` and NEVER parsed into buttons.
    Raw LLM JSON ALWAYS produces ``kind="reply"`` (never ``"wp_continue"``).
    """
    raw = str(text or "")
    if not raw:
        return "", None

    spans = _find_balanced_qr_spans(raw)
    candidate_inner: str | None = None
    cleaned = raw

    if spans:
        last_start, last_end, last_inner = spans[-1]
        after = raw[last_end:]
        if _TRAILING_FENCE_AFTER_RE.fullmatch(after) is not None:
            candidate_inner = last_inner
            prefix = raw[:last_start]
            # If the trailing block was wrapped in a code fence, drop the matching opener.
            if "```" in after:
                prefix = _OPENING_FENCE_BEFORE_RE.sub("", prefix)
            cleaned = prefix

    cleaned = strip_quick_replies_tags(cleaned)

    if candidate_inner is None:
        return cleaned, None

    block = candidate_inner.strip()
    block = _INNER_FENCE_START_RE.sub("", block)
    block = _INNER_FENCE_END_RE.sub("", block).strip()
    if not block or block[0] not in "[{":
        return cleaned, None

    try:
        parsed_json = json.loads(block)
    except (json.JSONDecodeError, ValueError):
        return cleaned, None

    raw_items: Any
    if isinstance(parsed_json, list):
        raw_items = parsed_json
    elif isinstance(parsed_json, dict) and isinstance(parsed_json.get("options"), list):
        raw_items = parsed_json["options"]
    else:
        return cleaned, None

    options: list[QuickReplyOption] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_items:
        if len(options) >= MAX_QUICK_REPLIES:
            break
        if not isinstance(item, dict):
            continue
        label = sanitize_label(item.get("label"))
        raw_reply = item.get("reply") if "reply" in item else item.get("reply_text")
        reply_text = sanitize_reply_text(raw_reply)
        if not label or not reply_text:
            continue
        dedup_key = (label.lower(), reply_text.lower())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        # RBAC / injection guard: raw LLM JSON ALWAYS receives kind="reply".
        options.append(
            QuickReplyOption(
                id=str(len(options) + 1),
                label=label,
                reply_text=reply_text,
                kind="reply",
            )
        )

    if not options:
        return cleaned, None

    # Reject generic filler pairs on pure factual/closed replies without a question/offer.
    if all(_is_generic_filler_option(opt) for opt in options) and not _body_has_question_or_offer(
        cleaned
    ):
        return cleaned, None

    return cleaned, QuickReplySet(options=tuple(options), source="llm")


def _is_error_or_denied_text(text: str) -> bool:
    clean = (text or "").strip()
    if not clean:
        return True
    return bool(_ERROR_OR_DENY_RE.search(clean))


def _safe_plan_id(value: Any) -> str | None:
    cand = str(value or "").strip().lower()
    if _VALID_PLAN_ID_RE.fullmatch(cand):
        return cand
    return None


def build_fallback_quick_replies(
    *,
    text: str,
    actor_can_wp_operate: bool,
    pending_wp_task: dict[str, Any] | None = None,
    active_wp_review: dict[str, Any] | None = None,
    preview_rendered_changes: bool | None = None,
    visual_health_ok: bool | None = None,
    photo_only_wait: bool = False,
    malformed_clarify: bool = False,
    blocker_decision: dict[str, Any] | None = None,
) -> QuickReplySet | None:
    """Build deterministic server-side fallback buttons ONLY for concrete actionable states.

    Never emits generic tier-3 spam and never emits buttons on empty, error,
    or AccessDenied responses.
    """
    if _is_error_or_denied_text(text):
        return None

    eff_blocker: dict[str, Any] | None = (
        dict(blocker_decision)
        if isinstance(blocker_decision, dict) and blocker_decision.get("blocked")
        else None
    )
    if (
        eff_blocker is None
        and isinstance(pending_wp_task, dict)
        and isinstance(pending_wp_task.get("blocker_decision"), dict)
        and pending_wp_task["blocker_decision"].get("blocked")
    ):
        eff_blocker = dict(pending_wp_task["blocker_decision"])

    if eff_blocker is not None and actor_can_wp_operate:
        b_plan_id = (
            _safe_plan_id((pending_wp_task or {}).get("plan_id"))
            or _safe_plan_id(eff_blocker.get("plan_id"))
            or (
                _safe_plan_id(active_wp_review.get("latest_plan_id"))
                if isinstance(active_wp_review, dict)
                else None
            )
        )
        b_site_id = (
            str(
                (pending_wp_task or {}).get("site_id")
                or eff_blocker.get("site_id")
                or (active_wp_review.get("site_id") if isinstance(active_wp_review, dict) else "")
                or ""
            ).strip()
            or None
        )
        if not is_review_plan_staging_locked(
            pending_wp_task, plan_id=b_plan_id, site_id=b_site_id
        ) and not is_review_plan_staging_locked(
            active_wp_review if isinstance(active_wp_review, dict) else None,
            plan_id=b_plan_id,
            site_id=b_site_id,
        ):
            design_reply = (
                f"Visa aktuell design och förhandsvisning för {b_plan_id}"
                if b_plan_id
                else "Visa aktuell design och förhandsvisning"
            )
            diag_reply = (
                f"Visa teknisk diagnos och saknade kontroller för {b_plan_id}"
                if b_plan_id
                else "Visa teknisk diagnos och saknade kontroller"
            )
            recheck_reply = (
                f"Kolla servermiljön och kör om saknade kontroller för {b_plan_id}"
                if b_plan_id
                else "Kolla servermiljön och kör om saknade kontroller"
            )
            return QuickReplySet(
                options=(
                    QuickReplyOption(
                        id="1",
                        label="🎨 Visa design",
                        reply_text=design_reply,
                        kind="reply",
                    ),
                    QuickReplyOption(
                        id="2",
                        label="🔧 Teknisk diagnos",
                        reply_text=diag_reply,
                        kind="reply",
                    ),
                    QuickReplyOption(
                        id="3",
                        label="🔄 Kolla miljön igen",
                        reply_text=recheck_reply,
                        kind="reply",
                    ),
                ),
                source="blocker_recovery",
                plan_id=b_plan_id,
                site_id=b_site_id,
            )

    # 1. Resumable pending_wp_task (requires WP_OPS_OPERATE)
    if isinstance(pending_wp_task, dict) and pending_wp_task and actor_can_wp_operate:
        plan_id = _safe_plan_id(pending_wp_task.get("plan_id")) or (
            _safe_plan_id(active_wp_review.get("latest_plan_id"))
            if isinstance(active_wp_review, dict)
            else None
        )
        site_id = (
            str(
                pending_wp_task.get("site_id")
                or (active_wp_review.get("site_id") if isinstance(active_wp_review, dict) else "")
                or ""
            ).strip()
            or None
        )
        stop_reason = str(pending_wp_task.get("stop_reason") or "").strip().lower()
        non_retryable_blocker = str(pending_wp_task.get("non_retryable_blocker") or "").strip()
        if non_retryable_blocker or stop_reason == "host_check_unavailable":
            status_reply = (
                f"Visa status och saknade kontroller för {plan_id}"
                if plan_id
                else "Sammanfatta vad som är klart och vilka serverkontroller som saknas"
            )
            return QuickReplySet(
                options=(
                    QuickReplyOption(
                        id="1",
                        label="📊 Visa status",
                        reply_text=status_reply,
                        kind="reply",
                    ),
                ),
                source="fallback_pending_wp_task_blocked",
                plan_id=plan_id,
                site_id=site_id,
            )
        if not is_review_plan_staging_locked(
            pending_wp_task, plan_id=plan_id, site_id=site_id
        ) and not is_review_plan_staging_locked(
            active_wp_review if isinstance(active_wp_review, dict) else None,
            plan_id=plan_id,
            site_id=site_id,
        ):
            cont_reply = (
                f"Fortsätt i sandboxen {plan_id} från utförda steg"
                if plan_id
                else "Fortsätt från utförda steg"
            )
            return QuickReplySet(
                options=(
                    QuickReplyOption(
                        id="1",
                        label="▶ Fortsätt",
                        reply_text=cont_reply,
                        kind="wp_continue",
                    ),
                    QuickReplyOption(
                        id="2",
                        label="📊 Visa status",
                        reply_text="Sammanfatta vad som är klart och vad som återstår",
                        kind="reply",
                    ),
                ),
                source="fallback_pending_wp_task",
                plan_id=plan_id,
                site_id=site_id,
            )

    # 2. Active wr-* review with broken/no-op preview, visual_health warning, or next-step narration
    if isinstance(active_wp_review, dict) and actor_can_wp_operate:
        plan_id = _safe_plan_id(active_wp_review.get("latest_plan_id"))
        site_id = str(active_wp_review.get("site_id") or "").strip() or None
        if (
            plan_id
            and not is_review_plan_staging_locked(
                active_wp_review, plan_id=plan_id, site_id=site_id
            )
            and (
                preview_rendered_changes is False
                or visual_health_ok is False
                or _NEXT_STEP_NARRATION_RE.search(text) is not None
            )
        ):
            needs_template_integration = bool(
                preview_rendered_changes is not False
                and visual_health_ok is not False
                and re.search(
                    r"orderbekräftelse|thankyou|tacksida|koppla|spårning|ga4|meta|testköp|\bmall",
                    text,
                    re.I,
                )
            )
            if needs_template_integration:
                return QuickReplySet(
                    options=(
                        QuickReplyOption(
                            id="1",
                            label="🔗 Koppla till Woo-mall",
                            reply_text=(
                                f"Fortsätt i {plan_id}: kontrollera aktiv WooCommerce-mall via "
                                "wc_template_overrides_audit och koppla in designen i koden utan "
                                "att bryta spårningshooks"
                            ),
                            kind="wp_continue",
                        ),
                        QuickReplyOption(
                            id="2",
                            label="📊 Visa planstatus",
                            reply_text=f"Visa planstatus för {plan_id}",
                            kind="reply",
                        ),
                    ),
                    source="fallback_active_wp_review",
                    plan_id=plan_id,
                    site_id=site_id,
                )
            return QuickReplySet(
                options=(
                    QuickReplyOption(
                        id="1",
                        label="▶ Fortsätt sandbox",
                        reply_text=(
                            f"Fortsätt i sandboxen {plan_id} med nästa steg och "
                            "verifiera förhandsvisningen"
                        ),
                        kind="wp_continue",
                    ),
                    QuickReplyOption(
                        id="2",
                        label="🔍 Inspektera live",
                        reply_text=f"Inspektera nuvarande DOM och CSS för {plan_id} först",
                        kind="reply",
                    ),
                ),
                source="fallback_active_wp_review",
                plan_id=plan_id,
                site_id=site_id,
            )

    # 3. Photo-only inbound upload waiting for user direction
    if photo_only_wait:
        return QuickReplySet(
            options=(
                QuickReplyOption(
                    id="1",
                    label="🔍 Granska bild",
                    reply_text="Granska bilden och föreslå konkreta förbättringar",
                    kind="reply",
                ),
                QuickReplyOption(
                    id="2",
                    label="🎨 Ändra design",
                    reply_text="Jag vill ändra designen på det som syns i bilden",
                    kind="reply",
                ),
            ),
            source="fallback_photo_only_wait",
        )

    # 4. Malformed <clarify> fallback
    if malformed_clarify:
        return QuickReplySet(
            options=(
                QuickReplyOption(
                    id="1",
                    label="▶ Kör på förslaget",
                    reply_text="Ja, kör vidare enligt ditt förslag i sandboxen",
                    kind="reply",
                ),
                QuickReplyOption(
                    id="2",
                    label="✏️ Förtydliga",
                    reply_text="Vänta, jag vill förtydliga innan du börjar",
                    kind="reply",
                ),
            ),
            source="fallback_malformed_clarify",
        )

    return None


__all__ = [
    "MAX_BLOCKER_QUICK_REPLIES",
    "MAX_LABEL_CHARS",
    "MAX_QUICK_REPLIES",
    "MAX_REPLY_TEXT_CHARS",
    "QUICK_REPLIES_GUIDE",
    "QUICK_REPLIES_TTL_SECONDS",
    "QuickReplyOption",
    "QuickReplySet",
    "build_fallback_quick_replies",
    "extract_quick_replies",
    "sanitize_label",
    "sanitize_reply_text",
    "strip_quick_replies_tags",
]
