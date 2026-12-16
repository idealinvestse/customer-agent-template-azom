"""Case ingest from mail + approve/send drafts (Cases 2.0)."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any

from ecom_ops.actions.mail import MailService
from ecom_ops.actions.support import (
    BARE_SUBJECT_ORDER_RE,
    ORDER_NEAR_STATUS_RE,
    ORDER_RE,
    SupportService,
)
from ecom_ops.cases.mailboxes import get_mailbox, load_mailboxes
from ecom_ops.cases.results import ACTIVE_CASE_STATUSES, CaseActionResult, IngestResult
from ecom_ops.cases.store import Case, CaseMessage, CaseStore
from ecom_ops.escalation import EscalationService, default_escalation
from ecom_ops.integrations.mail import MailClient, MailMessage, client_from_env
from ecom_ops.integrations.mail_threading import assemble_outbound_thread_headers
from ecom_ops.order_context import (
    draft_has_order_block,
    resolve_order_context,
)
from ecom_ops.profile import load_profile
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.research import get_research_service
from ecom_ops.research.config import is_mock_mode
from ecom_ops.research.firewall import OutboundQueryFirewall, QueryTaintContext
from ecom_ops.research.models import SearchPolicyError
from ecom_ops.runtime_env import env_flag
from ecom_ops.runtime_profile import null_send_active
from ecom_ops.telemetry import Telemetry, default_telemetry

_ACTIVE = ACTIVE_CASE_STATUSES
REGENERATE_COOLDOWN_SEC = 60
_log = logging.getLogger("ecom_ops.cases")

_EMAIL_SCAN_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_SCAN_RE = re.compile(
    r"(?<!\d)(?:\+|00)?[1-9]\d{1,3}[\s.\-]?\d(?:[\s.\-]?\d){5,11}(?!\d)"
)
_POSTAL_SCAN_RE = re.compile(
    r"(?:\b(?:SE|NO|DK)-?\d{4,5}\b|\b\d{3}\s+\d{2}\b|\b(?:postnr|postnummer|zip)[\s:#-]*(\d{4,5})\b)",
    re.I,
)
_TRACKING_SCAN_RE = re.compile(
    r"\b(?:JJFI[A-Z0-9]{6,}|BRING[A-Z0-9]{4,}|DHL[A-Z0-9]{6,}|00\d{14,20})\b"
    r"|(?:\b(?:tracking|kolli|spårning|sporing|paket)[\s:#-]*([A-Z0-9]{6,24})\b)",
    re.I,
)
_SIG_NAME_RE = re.compile(
    r"(?:^|\n)[ \t]*(?i:mvh|hälsningar|med[ \t]+vänlig[ \t]+hälsning|vennlig[ \t]+hilsen|"
    r"venlig[ \t]+hilsen|best[ \t]+regards|regards|mitt[ \t]+namn[ \t]+är|jag[ \t]+heter)"
    r"[ \t]*[,:-]?[ \t]*"
    r"([A-ZÅÄÖÆØ][a-zåäöæøA-ZÅÄÖÆØ-]{1,24}(?:[ \t]+[A-ZÅÄÖÆØ][a-zåäöæøA-ZÅÄÖÆØ-]{1,24}){0,2})"
)
_STREET_ADDR_RE = re.compile(
    r"\b([A-ZÅÄÖÆØ][a-zåäöæøA-ZÅÄÖÆØ-]{1,30}"
    r"(?:[ \t]+[A-ZÅÄÖÆØa-zåäöæø-]{2,30}){0,2}[ \t]*"
    r"(?:gatan|gata|gaden|gade|vägen|veien|vejen|vei|vej|allén|allen|gränd|gränden|"
    r"torget|torg|stigen|stig|backen|backe|stranden|strand|kajen|kaj|brinken|"
    r"plan|plads|stræde|gate|street|road|avenue|lane|drive|boulevard))"
    r"[ \t]+(\d{1,5}[A-Za-z]?)\b",
    re.I,
)
_CITY_AFTER_ADDR_RE = re.compile(
    r"\b\d{1,5}[A-Za-z]?[ \t]*,[ \t]*([A-ZÅÄÖÆØ][a-zåäöæøA-ZÅÄÖÆØ-]{2,30})\b"
)
_POSTAL_CITY_RE = re.compile(
    r"\b(?:(?:SE|NO|DK)-?)?\d{3}[ \t]?\d{2}\b[ \t,]*([A-ZÅÄÖÆØ][a-zåäöæø]{2,30})\b"
)
_LABELED_ADDR_RE = re.compile(
    r"(?:^|\n)[ \t]*(?i:adress|address|leveransadress|postadress|gatuadress)[ \t]*:[ \t]*([^\n]{4,80})"
)
_EXCLUDED_SIG_NAMES = frozenset(
    {"azom support", "azom", "support", "kundtjänst", "kundservice", "kundeservice"}
)
_COUNTRY_WORDS = frozenset({"sverige", "norge", "danmark", "sweden", "norway", "denmark"})
_BRAND_STAFF_LOCALS = frozenset(
    {
        "support",
        "info",
        "noreply",
        "no-reply",
        "order",
        "orders",
        "hej",
        "kundtjanst",
        "kundservice",
        "kundeservice",
        "admin",
        "oscar",
        "jonatan",
    }
)
_SAFE_PRODUCT_KEYWORDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bcarplay\b", re.I), "CarPlay"),
    (re.compile(r"\bandroid[ \t]+auto\b", re.I), "Android Auto"),
    (re.compile(r"\bdab\+?\b", re.I), "DAB+"),
    (re.compile(r"\b(?:backkamera|reversing[ \t]+camera|ryggekamera)\b", re.I), "backkamera"),
    (re.compile(r"\bdashcam\b", re.I), "dashcam"),
)
_FALLBACK_CASE_TOPICS: dict[str, str] = {
    "order_status": "PostNord Bring DHL leverans spårning status",
    "shipping": "PostNord Bring DHL leverans driftinformation status",
    "return": "konsumentköp ångerrätt 14 dagar reklamation regler",
    "billing": "e-handel faktura betalning ångerrätt regler",
    "product": "bilmultimedia CarPlay DAB+ kompatibilitet specifikation",
    "technical": "bilmultimedia CarPlay DAB+ felsökning specifikation",
}
_LAST_RESORT_CASE_QUERY = "nordisk e-handel kundservice regler specifikation"


def _edit_distance_ratio(a: str, b: str) -> float:
    """Normalized Levenshtein distance in [0, 1] (1 = totally different)."""
    s1, s2 = a or "", b or ""
    if s1 == s2:
        return 0.0
    n, m = len(s1), len(s2)
    if n == 0 or m == 0:
        return 1.0
    # Bound work for long drafts
    if n * m > 250_000:
        # Cheap proxy: char set / length delta
        return min(1.0, abs(n - m) / max(n, m) + (0.0 if s1[:80] == s2[:80] else 0.5))
    prev = list(range(m + 1))
    for i, c1 in enumerate(s1, 1):
        cur = [i]
        for j, c2 in enumerate(s2, 1):
            ins, delete, sub = cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + (c1 != c2)
            cur.append(min(ins, delete, sub))
        prev = cur
    return prev[m] / max(n, m)


def _seconds_since(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        raw = str(iso).replace("Z", "+00:00")
        created = datetime.fromisoformat(raw)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return max(0.0, (datetime.now(UTC) - created).total_seconds())
    except Exception:
        return None


def _elapsed_between_iso(start_iso: str | None, end_iso: str | None) -> float | None:
    """Return non-negative seconds elapsed between two ISO timestamps."""
    if not start_iso or not end_iso:
        return None
    try:
        t0 = datetime.fromisoformat(str(start_iso).replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(str(end_iso).replace("Z", "+00:00"))
        if t0.tzinfo is None:
            t0 = t0.replace(tzinfo=UTC)
        if t1.tzinfo is None:
            t1 = t1.replace(tzinfo=UTC)
        return max(0.0, (t1 - t0).total_seconds())
    except (ValueError, TypeError):
        return None


class CaseMailboxError(RuntimeError):
    """Fail-closed error when resolving outbound mail client for a case mailbox."""

    def __init__(self, error_class: str, message: str) -> None:
        self.error_class = str(error_class or "mailbox_error")
        super().__init__(message)


def _enrich_draft_with_order(
    draft: str | None,
    order_id: str | None,
    *,
    use_mock: bool | None = None,
    order_context: str | None = None,
    domain: str | None = None,
) -> str:
    base = (draft or "").strip()
    if not order_id:
        return base
    if draft_has_order_block(base, order_id):
        return base
    block = (order_context or "").strip()
    if not block:
        block = (
            resolve_order_context(order_id, use_mock=use_mock, domain=domain) or ""
        )
    if not block:
        return base
    if block in base:
        return base
    return f"{block}\n\n{base}"


def _outbound_thread_headers(
    case: Case, store: CaseStore
) -> tuple[str | None, str | None]:
    """Build In-Reply-To / References for an outbound case reply."""
    msgs = store.messages(case.id)
    inbound = [m for m in msgs if m.direction == "inbound"]
    parent: str | None = None
    refs_hdr: str | None = None
    in_reply: str | None = None
    if inbound:
        last = inbound[-1]
        parent = (last.message_id or case.message_id or "").strip() or None
        refs_hdr = last.references_header
        in_reply = last.in_reply_to
    else:
        parent = (case.message_id or "").strip() or None
    return assemble_outbound_thread_headers(
        parent=parent,
        references_header=refs_hdr,
        in_reply_to=in_reply,
    )


def _brand_email_filters(case: Case, messages: list[CaseMessage]) -> tuple[set[str], set[str]]:
    """Return known brand/staff email addresses and domains to exclude from taint."""
    exact: set[str] = set()
    domains: set[str] = {"azom.se", "azom.no", "azom.dk"}
    try:
        for mb in load_mailboxes():
            addr = (mb.address or "").strip().lower()
            if addr:
                exact.add(addr)
                if "@" in addr:
                    domains.add(addr.split("@", 1)[1])
    except Exception as exc:
        _log.debug("brand_email_filters_mailboxes_unavailable", extra={"error": str(exc)[:160]})
    try:
        for dom in load_profile().domains:
            d = str(dom or "").strip().lower()
            if d:
                domains.add(d)
    except Exception as exc:
        _log.debug("brand_email_filters_profile_unavailable", extra={"error": str(exc)[:160]})
    if getattr(case, "to_addr", None):
        _, parsed = parseaddr(str(case.to_addr))
        addr = (parsed or str(case.to_addr)).strip().lower()
        if "@" in addr:
            exact.add(addr)
    for msg in messages:
        if (msg.direction or "").strip().lower() == "outbound" and msg.from_addr:
            _, parsed = parseaddr(msg.from_addr)
            addr = (parsed or msg.from_addr).strip().lower()
            if "@" in addr:
                exact.add(addr)
        if (msg.direction or "").strip().lower() == "inbound" and msg.to_addr:
            _, parsed = parseaddr(msg.to_addr)
            addr = (parsed or msg.to_addr).strip().lower()
            if "@" in addr:
                exact.add(addr)
    return exact, domains


def _is_brand_or_staff_email(
    addr: str, exact: set[str], brand_domains: set[str]
) -> bool:
    low = addr.strip().lower()
    if not low or "@" not in low:
        return False
    if low in exact:
        return True
    local, dom = low.split("@", 1)
    if dom in brand_domains and local in _BRAND_STAFF_LOCALS:
        return True
    return False


def build_case_taint_context(
    case: Case,
    messages: list[CaseMessage] | None = None,
) -> QueryTaintContext:
    """Build outbound PII/ID taint context from a case and its inbound messages."""
    msgs = list(messages or [])
    brand_emails, brand_domains = _brand_email_filters(case, msgs)
    emails: list[str] = []
    names: list[str] = []
    phones: list[str] = []
    addresses: list[str] = []
    postal_codes: list[str] = []
    order_ids: list[str] = []
    tracking_numbers: list[str] = []

    def _add_addr(raw_addr: str | None) -> None:
        raw = (raw_addr or "").strip()
        if not raw:
            return
        disp, addr = parseaddr(raw)
        disp_clean = disp.strip()
        if disp_clean and disp_clean.lower() not in _EXCLUDED_SIG_NAMES:
            names.append(disp_clean)
        cand_email = addr.strip() if addr.strip() and "@" in addr else (raw if "@" in raw else "")
        if cand_email and not _is_brand_or_staff_email(cand_email, brand_emails, brand_domains):
            emails.append(cand_email)

    _add_addr(case.from_addr)
    if case.order_id:
        order_ids.append(str(case.order_id).strip())

    inbound_msgs = [m for m in msgs if (m.direction or "").strip().lower() == "inbound"]
    texts: list[str] = [case.subject or ""]
    for msg in inbound_msgs:
        _add_addr(msg.from_addr)
        if msg.subject:
            texts.append(msg.subject)
        if msg.body:
            texts.append(msg.body)

    combined = "\n".join(texts)
    for em in _EMAIL_SCAN_RE.findall(combined):
        if not _is_brand_or_staff_email(em, brand_emails, brand_domains):
            emails.append(em)
    phones.extend(m.group(0).strip() for m in _PHONE_SCAN_RE.finditer(combined))
    for pm in _POSTAL_SCAN_RE.finditer(combined):
        postal_codes.append((pm.group(1) or pm.group(0)).strip())
    for tm in _TRACKING_SCAN_RE.finditer(combined):
        tracking_numbers.append((tm.group(1) or tm.group(0)).strip())
    for sm in _SIG_NAME_RE.finditer(combined):
        cand_name = " ".join(sm.group(1).split())
        if cand_name and cand_name.lower() not in _EXCLUDED_SIG_NAMES:
            names.append(cand_name)

    for am in _STREET_ADDR_RE.finditer(combined):
        full_addr = " ".join(am.group(0).split())
        street_only = " ".join(am.group(1).split())
        if len(full_addr) >= 4:
            addresses.append(full_addr)
        if len(street_only) >= 4:
            addresses.append(street_only)
    for cm in _CITY_AFTER_ADDR_RE.finditer(combined):
        city = cm.group(1).strip()
        if len(city) >= 4 and city.lower() not in _COUNTRY_WORDS:
            addresses.append(city)
    for pcm in _POSTAL_CITY_RE.finditer(combined):
        city = pcm.group(1).strip()
        if len(city) >= 4 and city.lower() not in _COUNTRY_WORDS:
            addresses.append(city)
    for lm in _LABELED_ADDR_RE.finditer(combined):
        line_val = " ".join(lm.group(1).split())
        if len(line_val) >= 4:
            addresses.append(line_val)
            for seg in line_val.split(","):
                seg_clean = seg.strip()
                if len(seg_clean) >= 4 and seg_clean.lower() not in _COUNTRY_WORDS:
                    addresses.append(seg_clean)

    for om in ORDER_RE.finditer(combined):
        order_ids.append(om.group(1).strip())
    for om2 in ORDER_NEAR_STATUS_RE.finditer(combined):
        oid = (om2.group(1) or om2.group(2) or "").strip()
        if oid:
            order_ids.append(oid)
    for subj_cand in [case.subject or "", *(m.subject or "" for m in inbound_msgs)]:
        bm = BARE_SUBJECT_ORDER_RE.match(subj_cand)
        if bm:
            order_ids.append(bm.group(1).strip())

    case_ids = [case.id]
    if len(case.id) >= 8:
        case_ids.append(case.id[:8])

    return QueryTaintContext(
        customer_names=tuple(dict.fromkeys(names)),
        emails=tuple(dict.fromkeys(emails)),
        phones=tuple(dict.fromkeys(phones)),
        addresses=tuple(dict.fromkeys(addresses)),
        postal_codes=tuple(dict.fromkeys(postal_codes)),
        order_ids=tuple(dict.fromkeys(order_ids)),
        tracking_numbers=tuple(dict.fromkeys(tracking_numbers)),
        case_ids=tuple(dict.fromkeys(case_ids)),
    )


def _strip_taint_colliding_words(
    candidate: str, taint: QueryTaintContext, fw: OutboundQueryFirewall
) -> str:
    safe_words: list[str] = []
    seen_low: set[str] = set()
    for word in candidate.split():
        low = word.lower()
        if low in seen_low:
            continue
        try:
            fw.check_query(word, taint=taint)
        except SearchPolicyError:
            continue
        except Exception as exc:
            _log.error("Case research firewall fault: %s", type(exc).__name__)
            raise
        seen_low.add(low)
        safe_words.append(word)
    return " ".join(safe_words).strip()


class CaseService:
    def __init__(
        self,
        store: CaseStore | None = None,
        *,
        mail: MailService | None = None,
        support: SupportService | None = None,
        telemetry: Telemetry | None = None,
        escalation: EscalationService | None = None,
        mail_client: MailClient | None = None,
        actor: Actor | str | None = None,
    ) -> None:
        self.store = store or CaseStore()
        self._explicit_mail = (mail is not None) or (mail_client is not None)
        self.mail = mail or MailService(client=mail_client)
        self.support = support or SupportService()
        self.telemetry = telemetry or default_telemetry
        self.escalation = escalation or default_escalation
        self._injected_mail_client = mail_client
        self._default_actor = actor
        self._shutdown_requested = False  # P6.6: graceful shutdown flag

    def resolve_mail_service_for_mailbox(
        self,
        mailbox_id: str,
        *,
        use_mock: bool | None = None,
    ) -> tuple[MailService, str]:
        """Resolve an isolated outbound MailService and sender address for ``mailbox_id``."""
        if self._explicit_mail:
            cfg = getattr(getattr(self.mail, "client", None), "config", None)
            cfg_from = str(getattr(cfg, "from_addr", "") or "").strip()
            if not cfg_from:
                mb = get_mailbox(mailbox_id)
                cfg_from = str(getattr(mb, "address", "") or "").strip()
            return self.mail, cfg_from

        is_mock = (
            env_flag("AZOM_USE_MOCK", default=False)
            if use_mock is None
            else bool(use_mock)
        )
        mb = get_mailbox(mailbox_id)
        if mb is None:
            if not is_mock:
                raise CaseMailboxError(
                    "unknown_mailbox",
                    f"Okänd brevlåda '{mailbox_id or '(tom)'}'. Utskicket stoppades.",
                )
            cfg = getattr(getattr(self.mail, "client", None), "config", None)
            return self.mail, str(getattr(cfg, "from_addr", "") or "").strip()

        if not mb.enabled and not is_mock:
            raise CaseMailboxError(
                "mailbox_disabled",
                f"Brevlådan '{mb.id}' är avstängd. Utskicket stoppades.",
            )

        if not is_mock and mb.env_prefix:
            pref = mb.env_prefix.strip()
            has_prefixed = any(
                (os.environ.get(f"{pref}{suffix}") or "").strip()
                for suffix in (
                    "FROM",
                    "USERNAME",
                    "PASSWORD",
                    "SMTP_HOST",
                    "IMAP_HOST",
                    "GRAPH_CLIENT_ID",
                    "GRAPH_USER",
                )
            )
            if not has_prefixed:
                raise CaseMailboxError(
                    "mailbox_unconfigured",
                    f"Brevlådan '{mb.id}' saknar egna credentials ({pref}*). Utskicket stoppades.",
                )

        client = client_from_env(
            provider=mb.provider,
            env_prefix=mb.env_prefix,
            use_mock=is_mock,
            from_addr=None if (not is_mock and mb.env_prefix) else (mb.address or None),
            strict_prefix=bool(mb.env_prefix and not is_mock),
        )
        cfg_obj = getattr(client, "config", None)
        configured_from = str(getattr(cfg_obj, "from_addr", "") or "").strip()
        configured_user = str(getattr(cfg_obj, "username", "") or "").strip()
        if not is_mock and mb.env_prefix:
            has_auth = bool(
                (getattr(cfg_obj, "oauth_access_token", "") or "").strip()
                or (getattr(cfg_obj, "oauth_refresh_token", "") or "").strip()
                or (getattr(cfg_obj, "graph_client_id", "") or "").strip()
                or (configured_user and (getattr(cfg_obj, "password", "") or "").strip())
            )
            if not has_auth:
                raise CaseMailboxError(
                    "mailbox_unconfigured",
                    f"Brevlådan '{mb.id}' saknar giltiga egna credentials ({mb.env_prefix}*). Utskicket stoppades.",
                )
        if not is_mock and mb.address:
            if configured_from and configured_from.lower() != mb.address.strip().lower():
                raise CaseMailboxError(
                    "mailbox_sender_mismatch",
                    f"Avsändaren '{configured_from}' matchar inte brevlådan '{mb.id}' ({mb.address}).",
                )
            if (
                not configured_from
                and "@" in configured_user
                and configured_user.lower() != mb.address.strip().lower()
            ):
                raise CaseMailboxError(
                    "mailbox_sender_mismatch",
                    f"Inloggningsadressen '{configured_user}' matchar inte brevlådan '{mb.id}' ({mb.address}).",
                )
        sender_addr = (mb.address or configured_from).strip()
        if cfg_obj is not None and not configured_from and sender_addr:
            import dataclasses as _dc

            if _dc.is_dataclass(cfg_obj):
                client.config = _dc.replace(cfg_obj, from_addr=sender_addr)
        mail_svc = MailService(
            client=client,
            telemetry=self.telemetry,
            escalation=self.escalation,
        )
        return mail_svc, sender_addr

    def request_shutdown(self) -> None:
        """Signal the service to stop polling gracefully (P6.6)."""
        self._shutdown_requested = True

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested

    def evaluate_auto_send_eligibility(
        self,
        case: Case | dict[str, Any],
        *,
        auto_sends_today: int = 0,
    ) -> bool:
        """Rails-only checkpoint: eligibility for a future Oscar auto-send experiment.

        Never sends mail. ``poll`` / ingest must not call this to dispatch outbound
        mail — human ``approve_and_send`` remains the live path while
        ``auto_send_enabled`` defaults to false (and even when True until an
        experiment wires a sender).
        """
        from ecom_ops.cases.auto_send import should_auto_send

        if isinstance(case, Case):
            category = case.category
            confidence = float(case.classify_confidence or 0.0)
            order_id = case.order_id
            escalated = case.status == "escalated" or bool(case.escalation_id)
        else:
            category = str(case.get("category") or "")
            confidence = float(case.get("classify_confidence") or 0.0)
            order_id = case.get("order_id")
            escalated = (
                str(case.get("status") or "") == "escalated"
                or bool(case.get("escalation_id"))
            )
        return should_auto_send(
            category=category,
            confidence=confidence,
            order_id=order_id,
            escalated=escalated,
            auto_sends_today=auto_sends_today,
        )

    def _maybe_record_shadow(self, case: Case) -> Case:
        """Under null-send: persist FU9 would-have decision; never sends mail."""
        if not null_send_active():
            return case
        from ecom_ops.cases.auto_send import AutoSendDayCounter, explain_auto_send

        escalated = case.status == "escalated" or bool(case.escalation_id)
        eligible, reason = explain_auto_send(
            category=case.category,
            confidence=float(case.classify_confidence or 0.0),
            order_id=case.order_id,
            escalated=escalated,
            auto_sends_today=AutoSendDayCounter().count_today(),
        )
        deny = None if eligible else reason
        updated = self.store.set_shadow_decision(
            case.id, eligible=eligible, deny_reason=deny
        )
        self.telemetry.record(
            action="case_shadow_decision",
                site=case.site or load_profile().customer,
            case_id=case.id,
            meta={
                "case_id": case.id,
                "shadow_eligible": eligible,
                "shadow_deny_reason": deny or "eligible",
                "mailbox_id": case.mailbox_id,
            },
        )
        return updated or case

    def poll(
        self,
        *,
        limit_per_mailbox: int = 20,
        actor: Actor | str | None = None,
        use_mock: bool | None = None,
        skip_if_unconfigured: bool = False,
    ) -> IngestResult:
        from ecom_ops.cases.ingest import run_poll

        return run_poll(
            self,
            limit_per_mailbox=limit_per_mailbox,
            actor=actor,
            use_mock=use_mock,
            skip_if_unconfigured=skip_if_unconfigured,
        )

    def _maybe_escalate(self, case: Case, support: Any) -> Case:
        if not getattr(support, "escalated", False):
            return case
        if case.escalation_id:
            return case
        ticket_id = getattr(support, "ticket_id", None)
        if not ticket_id:
            ticket = self.escalation.escalate_critical(
                f"Case threaded escalate: {case.subject[:80]}",
                details={"case_id": case.id, "category": case.category},
            )
            ticket_id = ticket.id
        updated = self.store.set_escalation(case.id, ticket_id)
        return updated or case

    def _best_effort_mark_read(self, client: MailClient, msg: MailMessage) -> None:
        uid = (msg.uid or "").strip()
        if not uid:
            return
        try:
            client.mark_read(uid, folder="INBOX")
        except Exception as exc:
            self.telemetry.record(
                action="case_mark_read_error",
                site=load_profile().customer,
                meta={"uid": uid, "error": str(exc)[:200]},
            )

    def list_open(self, *, limit: int = 50) -> list[Case]:
        return self.store.list_cases(status="open,escalated", limit=limit)

    def get(self, case_id: str) -> Case | None:
        return self.store.get(case_id)

    def next_in_queue(
        self,
        after_id: str,
        *,
        status: str = "open,escalated",
        mailbox_id: str | None = None,
        category: str | None = None,
        suggest_only: bool = False,
        limit: int = 100,
    ) -> Case | None:
        """Return the next case after ``after_id`` using list-view sort order.

        Sort: escalated → high priority → suggest_approve → newest first.
        Used by dashboard "Godkänn & nästa" / "Nästa".
        """
        rows = self.store.list_cases(
            status=status if status != "all" else None,
            mailbox_id=mailbox_id or None,
            category=category or None,
            suggest_approve=True if suggest_only else None,
            limit=limit,
        )
        found = False
        for c in rows:
            if found:
                return c
            if c.id == after_id:
                found = True
        return None

    def save_draft(
        self,
        case_id: str,
        body: str,
        *,
        actor: Actor | str | None = None,
    ) -> CaseActionResult:
        from ecom_ops.cases.drafting import save_draft as _save

        return _save(self, case_id, body, actor=actor)

    def regenerate_draft(
        self,
        case_id: str,
        *,
        actor: Actor | str | None = None,
        use_mock: bool | None = None,
        research_brief_id: str | None = None,
    ) -> CaseActionResult:
        from ecom_ops.cases.drafting import regenerate_draft as _regen

        return _regen(
            self,
            case_id,
            actor=actor,
            use_mock=use_mock,
            research_brief_id=research_brief_id,
        )

    @staticmethod
    def _build_case_taint_context(
        case: Case, messages: list[CaseMessage] | None = None
    ) -> QueryTaintContext:
        return build_case_taint_context(case, messages)

    @staticmethod
    def _build_safe_case_query(
        case: Case,
        messages: list[CaseMessage],
        taint: QueryTaintContext,
        fw: OutboundQueryFirewall,
    ) -> str:
        cat = (case.category or "").strip().lower()
        hint = _FALLBACK_CASE_TOPICS.get(cat, "nordisk e-handel kundsupport fakta")
        market = (case.market or "").strip().upper()
        inbound_text = " ".join(
            [
                case.subject or "",
                *(
                    f"{m.subject or ''} {m.body or ''}"
                    for m in messages
                    if (m.direction or "").strip().lower() == "inbound"
                ),
            ]
        )
        extra_products: list[str] = []
        hint_low = hint.lower()
        for pat, label in _SAFE_PRODUCT_KEYWORDS:
            if pat.search(inbound_text) and label.lower() not in hint_low:
                extra_products.append(label)
        parts = [hint, *extra_products]
        if market in {"SE", "NO", "DK"}:
            parts.append(market)
        raw_template = " ".join(parts).strip()

        for candidate in (raw_template, _LAST_RESORT_CASE_QUERY, "general support info"):
            cleaned = _strip_taint_colliding_words(candidate, taint, fw)
            if cleaned and len(cleaned) >= 4:
                try:
                    return fw.check_query(cleaned[:220], taint=taint)
                except SearchPolicyError:
                    continue
                except Exception as exc:
                    _log.error("Case research firewall fault: %s", type(exc).__name__)
                    raise
        return fw.check_query("ecom info", taint=taint)

    def start_case_research(
        self,
        case_id: str,
        *,
        query: str | None = None,
        profile_id: str = "support_fact_check",
        depth: str = "quick",
        wait: bool = False,
        actor: Actor | str | None = None,
    ) -> dict[str, Any]:
        """Run or enqueue PII-firewalled research linked to ``case:<case_id>``."""
        actor_obj = (
            actor
            if isinstance(actor, Actor)
            else resolve_actor(actor if actor is not None else self._default_actor)
        )
        require_permission(actor_obj, Permission.CASE_REPLY)
        require_permission(actor_obj, Permission.RESEARCH_RUN)

        case = self.store.get(case_id)
        if not case:
            return {
                "ok": False,
                "error_class": "not_found",
                "message": f"Case not found: {case_id}",
            }

        messages = self.store.messages(case_id)
        taint = self._build_case_taint_context(case, messages)
        fw = OutboundQueryFirewall()
        if query is not None:
            clean_query = fw.check_query(query, taint=taint)
        else:
            clean_query = self._build_safe_case_query(case, messages, taint, fw)

        market_u = (case.market or "").strip().upper()
        country = market_u if market_u in {"SE", "NO", "DK"} else None
        locale = (case.language or "").strip().lower() or None

        res_svc = get_research_service()
        job = res_svc.start_research(
            clean_query,
            actor=actor_obj.name,
            profile_id=profile_id,
            depth=depth,
            locale=locale,
            country=country,
            target_ref=f"case:{case_id}",
            taint=taint,
            start_worker=(False if wait else not is_mock_mode()),
        )
        self.telemetry.record(
            action="case_research_started",
            site=case.site or load_profile().customer,
            case_id=case_id,
            meta={
                "case_id": case_id,
                "research_id": job.research_id,
                "profile_id": profile_id,
                "depth": depth,
                "wait": wait,
                "actor": actor_obj.name,
            },
        )
        if not wait:
            return {
                "ok": True,
                "research_id": job.research_id,
                "status": job.status,
                "target_ref": job.target_ref,
                "profile_id": profile_id,
                "depth": depth,
                "wait": False,
                "job": job.to_dict(),
            }

        import ecom_ops.bot  # noqa: F401 - initialize bot package before engine->progress_events
        from ecom_ops.research.engine import ResearchEngine

        engine = ResearchEngine(
            store=res_svc.store,
            search_router=res_svc.search_router,
            fetcher=res_svc.fetcher,
            telemetry=res_svc.telemetry,
        )
        finished = engine.run_job(job.research_id, taint=taint)
        brief_res = (
            res_svc.get_brief(finished.research_id, actor=actor_obj.name)
            if finished.status in {"completed", "partial"}
            else {}
        )
        return {
            "ok": finished.status in {"completed", "partial"},
            "research_id": finished.research_id,
            "status": finished.status,
            "target_ref": finished.target_ref,
            "profile_id": profile_id,
            "depth": depth,
            "wait": True,
            "job": finished.to_dict(),
            "brief": brief_res.get("brief") if brief_res.get("ok") else None,
            "sources": brief_res.get("sources") if brief_res.get("ok") else [],
        }

    def _inbound_text_for_regen(self, case: Case) -> tuple[str, str]:
        msgs = self.store.messages(case.id)
        inbound = [m for m in msgs if (m.direction or "") == "inbound"]
        if inbound:
            last = inbound[-1]
            body = (last.body or "").strip()
            subject = (last.subject or case.subject or "").strip()
            if body:
                return body, subject
        # Fallback: subject + empty (still classifiable)
        return (case.subject or "").strip(), case.subject or ""

    def _patch_case_after_regen(
        self,
        case_id: str,
        *,
        draft: str,
        draft_before_regen: str,
        category: str,
        order_id: str | None,
        classify_confidence: float | None,
        classify_method: str | None,
        suggest_approve: bool,
    ) -> Case | None:
        """Update draft + AI fields without inserting phantom messages."""
        return self.store.patch_after_regen(
            case_id,
            draft=draft,
            draft_before_regen=draft_before_regen,
            category=category,
            order_id=order_id,
            classify_confidence=classify_confidence,
            classify_method=classify_method,
            suggest_approve=suggest_approve,
        )

    def close(
        self,
        case_id: str,
        *,
        actor: Actor | str | None = None,
        reason: str | None = None,
    ) -> CaseActionResult:
        actor_obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
        try:
            require_permission(actor_obj, Permission.CASE_REPLY)
            case = self.store.get(case_id)
            if not case:
                return CaseActionResult(ok=False, message="Case not found")
            if case.status == "closed":
                return CaseActionResult(
                    ok=True, message="Already closed", case=case.to_dict()
                )
            if case.status == "sending":
                return CaseActionResult(
                    ok=False,
                    message="Cannot close a case that is sending",
                    case=case.to_dict(),
                )
            updated = self.store.close(case_id)
            if updated is None:
                fresh = self.store.get(case_id) or case
                return CaseActionResult(
                    ok=False,
                    message=(
                        f"Cannot close case in status {fresh.status} "
                        "(expected open/escalated)"
                    ),
                    case=fresh.to_dict(),
                )
            self.telemetry.record(
                action="case_closed",
                site=case.site,
                case_id=case_id,
                meta={
                    "case_id": case_id,
                    "actor": actor_obj.name,
                    "reason": (reason or "")[:200],
                },
            )
            from ecom_ops.audit import log_action

            log_action(
                actor=actor_obj.name,
                action="case_close",
                target="case",
                target_id=case_id,
                details={"reason": (reason or "")[:200]},
            )
            return CaseActionResult(
                ok=True,
                message="Case closed",
                case=updated.to_dict() if updated else case.to_dict(),
            )
        except AccessDenied as exc:
            ticket = self.escalation.escalate_critical(
                f"Case close denied for {actor_obj.name}",
                details={"error": str(exc), "case_id": case_id},
            )
            return CaseActionResult(
                ok=False,
                message=str(exc),
                escalated=True,
                ticket_id=ticket.id,
            )

    def bulk_close(
        self,
        case_ids: list[str],
        *,
        actor: Actor | str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Close multiple cases in one call (bulk triage).

        Returns a summary dict: {ok, closed, skipped, errors, results}.
        Each result in ``results`` is a CaseActionResult.to_dict().
        """
        actor_obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
        closed = 0
        skipped = 0
        errors = 0
        results: list[dict[str, Any]] = []
        for cid in case_ids:
            cid = (cid or "").strip()
            if not cid:
                continue
            r = self.close(cid, actor=actor_obj, reason=reason)
            results.append(r.to_dict())
            if r.ok:
                if r.message == "Already closed":
                    skipped += 1
                else:
                    closed += 1
            else:
                errors += 1
        return {
            "ok": errors == 0,
            "closed": closed,
            "skipped": skipped,
            "errors": errors,
            "results": results,
            "message": f"Bulk close: {closed} closed, {skipped} already closed, {errors} errors",
        }

    def approve_and_send(
        self,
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
        from ecom_ops.cases.approve import approve_and_send as _approve

        return _approve(
            self,
            case_id,
            actor=actor,
            body_override=body_override,
            expected_draft_sha256=expected_draft_sha256,
            expected_inbound_id=expected_inbound_id,
            expected_recipient=expected_recipient,
            expected_mailbox_id=expected_mailbox_id,
            approval_nonce=approval_nonce,
            require_snapshot=require_snapshot,
        )
