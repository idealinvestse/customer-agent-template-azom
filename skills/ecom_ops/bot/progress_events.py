"""Structured live-progress events and Telegram status-card state.

Provides a typed event contract between tool loops, the model router, and
Telegram's editable live-status card while staying backward-compatible with
plain ``Callable[[str], None]`` listeners in existing callers and tests.

Security invariants (SOUL.md / AGENTS.md):
- Never store or render tokens, OAuth codes, API keys, passwords, raw HTTP
  bodies, chain-of-thought text, source-code excerpts, or customer emails/SSNs.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

log = logging.getLogger(__name__)


_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|access_token|refresh_token|id_token|api_key|apikey|secret|"
    r"password|authorization|code|code_verifier|query|sökfråga)\s*[=:]\s*\S+"
)
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_KEY_PREFIX_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{10,}|xai-[A-Za-z0-9_\-]{10,})\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SSN_RE = re.compile(r"\b(?:19|20)?\d{6}[-+]?\d{4}\b|\b\d{12}\b")


def utf16_length(text: str) -> int:
    """Return Telegram Bot API UTF-16 code unit length."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in (text or ""))


def clip_utf16(text: str, limit: int) -> str:
    """Clip ``text`` to at most ``limit`` UTF-16 code units."""
    if not text or limit <= 0:
        return ""
    if utf16_length(text) <= limit:
        return text
    units = 0
    out: list[str] = []
    budget = max(1, limit - 1)
    for ch in text:
        w = 2 if ord(ch) > 0xFFFF else 1
        if units + w > budget:
            break
        out.append(ch)
        units += w
    return "".join(out).rstrip() + "…"


def sanitize_status_fragment(value: object, *, max_len: int = 160) -> str:
    """Redact credentials/PII and collapse whitespace for safe status display."""
    raw = " ".join(str(value or "").split())
    if not raw:
        return ""
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", raw)
    cleaned = _SECRET_KV_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1", cleaned)
    cleaned = _KEY_PREFIX_RE.sub("[REDACTED_KEY]", cleaned)
    cleaned = _EMAIL_RE.sub("[e-post]", cleaned)
    cleaned = _SSN_RE.sub("[id]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 1)].rstrip() + "…"
    return cleaned


def format_elapsed(seconds: float | None) -> str:
    """Format elapsed seconds compactly in Swedish ops style."""
    if seconds is None or seconds < 0:
        return ""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{int(round(seconds))}s"
    mins, secs = divmod(int(round(seconds)), 60)
    return f"{mins}m {secs:02d}s"


_ALLOWED_WORKFLOW_PHASES = frozenset(
    {"discovery", "workspace_open", "authoring", "verification"}
)

_WORKFLOW_PHASE_PILLS: dict[str, str] = {
    "discovery": "🧭 Inspektion",
    "workspace_open": "🛠 Bygger",
    "authoring": "🛠 Bygger",
    "verification": "🧪 Verifierar",
}


@dataclass(frozen=True)
class ProgressEvent:
    """Structured progress update for a named tool step or model phase."""

    step_id: str
    tool: str
    label: str
    phase: str  # started | running | completed | failed | skipped | steer | route_switch | info
    step_index: int | None = None
    step_total: int | None = None
    elapsed_ms: int | None = None
    provenance: str | None = None  # live | mock | preview | unavailable
    detail: str | None = None
    outcome: str | None = None
    error_class: str | None = None
    legacy_text: str | None = None
    retry_count: int = 0
    batch_id: str | None = None
    batch_size: int | None = None
    budget_extended_to: int | None = None
    workflow_phase: str | None = None
    cache_hit: bool = False
    time_budget_s: int | None = None

    def sanitized(self) -> ProgressEvent:
        try:
            retry_val = max(0, min(99, int(self.retry_count or 0)))
        except (TypeError, ValueError):
            retry_val = 0
        batch_id_val = (
            sanitize_status_fragment(self.batch_id, max_len=48) or None
            if self.batch_id
            else None
        )
        batch_size_val: int | None = None
        if self.batch_size is not None:
            try:
                parsed_bs = int(self.batch_size)
                if parsed_bs >= 1:
                    batch_size_val = min(99, parsed_bs)
            except (TypeError, ValueError):
                batch_size_val = None
        budget_ext_val: int | None = None
        if self.budget_extended_to is not None and not isinstance(self.budget_extended_to, bool):
            try:
                parsed_ext = int(self.budget_extended_to)
                if parsed_ext >= 1:
                    budget_ext_val = min(999, parsed_ext)
            except (TypeError, ValueError):
                budget_ext_val = None
        wf_phase_raw = str(self.workflow_phase or "").strip().lower()
        wf_phase_val = wf_phase_raw if wf_phase_raw in _ALLOWED_WORKFLOW_PHASES else None
        cache_hit_val = bool(self.cache_hit)
        time_budget_val: int | None = None
        if self.time_budget_s is not None and not isinstance(self.time_budget_s, bool):
            try:
                parsed_tb = int(self.time_budget_s)
                if parsed_tb >= 1:
                    time_budget_val = min(3600, parsed_tb)
            except (TypeError, ValueError):
                time_budget_val = None
        return replace(
            self,
            step_id=sanitize_status_fragment(self.step_id, max_len=80) or "step",
            tool=sanitize_status_fragment(self.tool, max_len=60) or "tool",
            label=sanitize_status_fragment(self.label, max_len=90) or "Steg",
            phase=sanitize_status_fragment(self.phase, max_len=24) or "info",
            provenance=(
                sanitize_status_fragment(self.provenance, max_len=24)
                if self.provenance
                else None
            ),
            detail=(
                sanitize_status_fragment(self.detail, max_len=100)
                if self.detail
                else None
            ),
            outcome=(
                sanitize_status_fragment(self.outcome, max_len=140)
                if self.outcome
                else None
            ),
            error_class=(
                sanitize_status_fragment(self.error_class, max_len=60)
                if self.error_class
                else None
            ),
            legacy_text=(
                sanitize_status_fragment(self.legacy_text, max_len=380)
                if self.legacy_text
                else None
            ),
            retry_count=retry_val,
            batch_id=batch_id_val,
            batch_size=batch_size_val,
            budget_extended_to=budget_ext_val,
            workflow_phase=wf_phase_val,
            cache_hit=cache_hit_val,
            time_budget_s=time_budget_val,
        )


ProgressCallback = Callable[[Any], None]

_PHASE_ICONS = {
    "started": "🔧",
    "running": "⏳",
    "completed": "✓",
    "failed": "⚠️",
    "skipped": "⏭",
    "steer": "↪",
    "route_switch": "↻",
    "info": "•",
    "research:planning": "🧭",
    "research:searching": "🔎",
    "research:fetching": "🌐",
    "research:evaluating": "⚖️",
    "research:synthesizing": "📝",
}

RESEARCH_PHASE_LABELS: dict[str, str] = {
    "research:planning": "Planerar sökfrågor",
    "research:searching": "Söker externa källor",
    "research:fetching": "Hämtar källsidor",
    "research:evaluating": "Utvärderar källor",
    "research:synthesizing": "Sammanställer brief",
    "planning": "Planerar sökfrågor",
    "searching": "Söker externa källor",
    "fetching": "Hämtar källsidor",
    "evaluating": "Utvärderar källor",
    "synthesizing": "Sammanställer brief",
}


def progress_event_from_research_event(event: dict[str, Any]) -> ProgressEvent:
    """Convert a ``research_events`` row into a sanitized ``ProgressEvent``."""
    raw_phase = str(event.get("phase") or "info").strip().lower()
    round_num = int(event.get("round_num") or 0)
    provenance_raw = str(event.get("provenance") or "").strip().lower()
    provenance = provenance_raw if provenance_raw in {"live", "mock", "mock_fixture", "system"} else None
    if provenance == "mock_fixture":
        provenance = "mock"
    elif provenance == "system":
        provenance = None

    research_key = (
        raw_phase
        if raw_phase.startswith("research:")
        else (f"research:{raw_phase}" if f"research:{raw_phase}" in RESEARCH_PHASE_LABELS else "")
    )
    if research_key in RESEARCH_PHASE_LABELS:
        label = RESEARCH_PHASE_LABELS[research_key]
        phase = research_key
    elif raw_phase in {"completed", "partial"}:
        label = "Research klar" if raw_phase == "completed" else "Delvis research klar"
        phase = "completed"
    elif raw_phase in {"failed", "cancelled"}:
        label = "Research avbruten" if raw_phase == "cancelled" else "Research misslyckades"
        phase = "failed"
    elif raw_phase in {"steer_queued", "steer_applied"}:
        label = "Styrning till research"
        phase = "steer"
    else:
        label = "Djupresearch"
        phase = "info"

    detail = f"runda {round_num}" if round_num > 0 else None
    raw_msg = str(event.get("message") or "").strip()
    # Keep only safe phase/count status messages; never forward raw search query strings.
    safe_outcome: str | None = None
    if raw_msg and not re.search(r"(?i)\b(?:query|queries|sökfråga|url)\s*[:=]", raw_msg):
        safe_outcome = sanitize_status_fragment(raw_msg, max_len=100)
    if not safe_outcome and research_key in RESEARCH_PHASE_LABELS:
        safe_outcome = "pågår…"

    return ProgressEvent(
        step_id=f"research:{raw_phase}:{round_num}",
        tool="research",
        label=label,
        phase=phase,
        provenance=provenance,
        detail=detail,
        outcome=safe_outcome,
    )


_BUDGET_ARROW_RE = re.compile(r"(?:→|->)\s*(\d{1,3})\b")
_ANTI_LOOP_MARKERS = (
    "anti_loop",
    "anti-loop",
    "stagnation",
    "oscillation",
    "loop-skydd",
    "loop_skydd",
    "loopskydd",
    "loop_guard",
    "loop-guard",
)


def _is_budget_extension_event(ev: ProgressEvent) -> bool:
    """Return True when ``ev`` represents a non-failing loop budget extension."""
    return (
        ev.tool == "wp_loop_controller"
        and ev.phase != "failed"
        and (
            ev.step_id.startswith("wp-budget-ext-")
            or ev.budget_extended_to is not None
            or ev.phase == "info"
        )
    )


def _extract_budget_target(ev: ProgressEvent) -> int | None:
    """Extract the expanded step total from a budget-extension or progress event."""
    if ev.budget_extended_to is not None and ev.budget_extended_to > 0:
        return ev.budget_extended_to
    if ev.step_total is not None and ev.step_total > 0:
        return ev.step_total
    if _is_budget_extension_event(ev):
        for text in (ev.outcome, ev.detail):
            if not text:
                continue
            match = _BUDGET_ARROW_RE.search(text)
            if match:
                val = int(match.group(1))
                if 1 <= val <= 999:
                    return val
    return None


def _is_anti_loop_controller_failure(ev: ProgressEvent) -> bool:
    """Return True when ``ev`` is a failed controller/loop-guard anti-loop termination."""
    if ev.phase != "failed":
        return False
    is_controller = ev.tool in {"wp_loop_controller", "loop_controller"} or ev.step_id.startswith(
        ("wp-file-controller", "wp-loop-", "loop-guard", "anti-loop")
    )
    if not is_controller:
        return False
    haystack = " ".join(
        part for part in (ev.step_id, ev.label, ev.detail, ev.outcome, ev.error_class) if part
    ).lower()
    return any(marker in haystack for marker in _ANTI_LOOP_MARKERS)


def format_progress_line(event: ProgressEvent) -> str:
    """Format one ``ProgressEvent`` into a rich, concise Swedish status line."""
    ev = event.sanitized()
    icon = _PHASE_ICONS.get(ev.phase, "•")
    label = ev.label
    if ev.phase in RESEARCH_PHASE_LABELS and (
        not label or label == "Steg" or label == ev.phase or label == ev.phase.removeprefix("research:")
    ):
        label = RESEARCH_PHASE_LABELS[ev.phase]
    step_prefix = ""
    if ev.step_index is not None and ev.step_total is not None and ev.step_total > 0:
        step_prefix = f"[{ev.step_index}/{ev.step_total}] "
    elif ev.step_index is not None:
        step_prefix = f"[#{ev.step_index}] "

    retry_tag = f" ↻{ev.retry_count}" if ev.retry_count > 0 else ""

    meta_parts: list[str] = []
    if ev.detail:
        meta_parts.append(ev.detail)
    if ev.provenance:
        meta_parts.append(ev.provenance)
    meta = f" ({' · '.join(meta_parts)})" if meta_parts else ""

    dur = ""
    if ev.elapsed_ms is not None and ev.elapsed_ms >= 0:
        dur = f" · {format_elapsed(ev.elapsed_ms / 1000.0)}"
    cache_tag = " ⚡ cache" if ev.cache_hit else ""

    if _is_budget_extension_event(ev):
        ext_label = label if label and label != "Steg" else "Stegbudget utökad"
        if not meta_parts and ev.outcome:
            if "(" not in ev.outcome and ")" not in ev.outcome:
                return f"➕ {step_prefix}{ext_label} ({ev.outcome}){dur}"
            return f"➕ {step_prefix}{ext_label}: {ev.outcome}{dur}"
        if not meta_parts and ev.budget_extended_to is not None:
            return f"➕ {step_prefix}{ext_label} (→ {ev.budget_extended_to}){dur}"
        tail = f": {ev.outcome}" if ev.outcome else ""
        return f"➕ {step_prefix}{ext_label}{retry_tag}{meta}{tail}{dur}"

    if ev.phase in {"started", "running"} or ev.phase in RESEARCH_PHASE_LABELS:
        tail = ev.outcome or "pågår…"
        return f"{icon} {step_prefix}{label}{retry_tag}{meta} — {tail}{dur}{cache_tag}"
    if ev.phase == "failed":
        err = f" ({ev.error_class})" if ev.error_class else ""
        tail = ev.outcome or f"misslyckades{err}"
        if err and ev.error_class not in tail:
            tail = f"{tail}{err}"
        return f"{icon} {step_prefix}{label}{retry_tag}{meta} — {tail}{dur}{cache_tag}"
    if ev.phase == "skipped":
        tail = ev.outcome or "ej körd"
        return f"{icon} {step_prefix}{label}{retry_tag}{meta} — {tail}{dur}{cache_tag}"
    if ev.phase in {"steer", "route_switch", "info"}:
        tail = f": {ev.outcome}" if ev.outcome else ""
        return f"{icon} {step_prefix}{label}{retry_tag}{meta}{tail}{dur}{cache_tag}"
    tail = ev.outcome or "resultat mottaget"
    return f"{icon} {step_prefix}{label}{retry_tag}{meta} — {tail}{dur}{cache_tag}"


def mark_event_consumer(fn: Callable[[Any], None]) -> Callable[[Any], None]:
    """Mark a callback as accepting structured ``ProgressEvent`` instances."""
    fn.accepts_progress_event = True  # type: ignore[attr-defined]
    return fn


def emit_progress(
    callback: ProgressCallback | None,
    event: ProgressEvent | str,
) -> None:
    """Deliver a ``ProgressEvent`` to rich consumers or formatted string to legacy ones."""
    if callback is None:
        return
    try:
        if isinstance(event, ProgressEvent):
            safe_ev = event.sanitized()
            if getattr(callback, "accepts_progress_event", False):
                callback(safe_ev)
            else:
                callback(safe_ev.legacy_text or format_progress_line(safe_ev))
        else:
            text = " ".join(str(event or "").split())[:420]
            if text:
                callback(text)
    except Exception as exc:
        log.debug("Progress callback failed (%s)", type(exc).__name__)


_MODEL_PHASE_LABELS = {
    "starting": "Kontaktar modell",
    "waiting": "Väntar på modellsvar",
    "reasoning": "Analyserar och resonerar",
    "streaming": "Skriver svar",
    "oauth_refresh": "Förnyar OAuth-session",
}


class LiveStatusBoard:
    """In-place live status card model for one Telegram task."""

    MAX_UTF16 = 3800
    MAX_VISIBLE_STEPS = 12

    def __init__(
        self,
        *,
        job_id: str | None = None,
        task_id: str | None = None,
        kind: str = "read_turn",
        title: str | None = None,
        started_at: float | None = None,
    ) -> None:
        raw_jid = str(job_id or "")
        raw_tid = str(task_id or "")
        self.job_id = raw_jid[:16] if raw_jid.startswith("res-") else raw_jid[:8]
        self.task_id = raw_tid[:16] if raw_tid.startswith("res-") else raw_tid[:8]
        self.kind = kind or "read_turn"
        self.title = sanitize_status_fragment(title or "", max_len=72)
        self.started_at = started_at if started_at is not None else time.monotonic()
        self.step_order: list[str] = []
        self.steps_by_id: dict[str, str] = {}
        self.events_by_id: dict[str, ProgressEvent] = {}
        self.raw_lines: list[str] = ["⏳ Tar hand om din fråga…"]
        self.model_phase: str = ""
        self.model_route: str = ""
        self.model_name: str = ""
        self.model_phase_started_at: float | None = None
        self.hard_timeout_s: int | None = None
        self.steer_count: int = 0
        self.effective_step_total: int | None = None
        self.budget_extensions: int = 0
        self._counted_budget_ext_ids: set[str] = set()
        self.workflow_phase: str | None = None
        self.time_budget_s: int | None = None
        self._has_wp_tool_activity: bool = False
        self._has_tool_activity: bool = False
        self.repair_note: str = ""
        self.checklist_summary: str = ""
        self.terminal_line: str = ""
        self.finished_ok: bool | None = None

    def set_supervisor_progress(
        self,
        *,
        repair_note: str = "",
        checklist_summary: str = "",
    ) -> None:
        """Store sanitized checklist & self-healing note for the live Telegram card."""
        if checklist_summary is not None:
            self.checklist_summary = sanitize_status_fragment(checklist_summary, max_len=160)
        if repair_note is not None:
            self.repair_note = sanitize_status_fragment(repair_note, max_len=160)

    def _refresh_step_totals(self, old_total: int, new_total: int) -> None:
        """Re-render stored active-run step lines when ``step_total`` grows dynamically."""
        if new_total <= old_total:
            return
        for sid, stored_ev in list(self.events_by_id.items()):
            if stored_ev.step_index is not None and stored_ev.step_total == old_total:
                updated_ev = replace(stored_ev, step_total=new_total)
                self.events_by_id[sid] = updated_ev
                self.steps_by_id[sid] = format_progress_line(updated_ev)

    def _find_failed_controller(self) -> tuple[ProgressEvent | None, bool]:
        """Return ``(event, is_anti_loop)`` for any failed loop-controller event."""
        for sid in reversed(self.step_order):
            ev = self.events_by_id.get(sid)
            if ev is None or ev.phase != "failed":
                continue
            if _is_anti_loop_controller_failure(ev):
                return ev, True
        controller = self.events_by_id.get("wp-file-controller")
        if controller is not None and controller.phase == "failed":
            return controller, _is_anti_loop_controller_failure(controller)
        for sid in reversed(self.step_order):
            ev = self.events_by_id.get(sid)
            if ev is not None and ev.tool == "wp_loop_controller" and ev.phase == "failed":
                return ev, False
        return None, False

    def record(self, item: ProgressEvent | str, *, now: float | None = None) -> str:
        """Record a structured event (in-place by step_id) or plain progress string."""
        ts = now if now is not None else time.monotonic()
        if isinstance(item, ProgressEvent):
            ev = item.sanitized()
            if ev.workflow_phase:
                self.workflow_phase = ev.workflow_phase
            if ev.time_budget_s is not None:
                self.time_budget_s = ev.time_budget_s
            if ev.tool.startswith("wp_") or ev.tool == "wp_loop_controller":
                self._has_wp_tool_activity = True
            elif ev.tool not in {"model_router", "steer", "tool", ""}:
                self._has_tool_activity = True
            if ev.phase == "steer":
                self.steer_count += 1
            is_budget_ext = _is_budget_extension_event(ev)
            target_total = _extract_budget_target(ev)
            if is_budget_ext:
                if ev.step_id not in self._counted_budget_ext_ids:
                    self._counted_budget_ext_ids.add(ev.step_id)
                    self.budget_extensions += 1
                if target_total is not None:
                    prev_total = self.effective_step_total
                    if prev_total is None:
                        self.effective_step_total = target_total
                    elif target_total > prev_total:
                        self.effective_step_total = target_total
                        self._refresh_step_totals(prev_total, target_total)
            elif ev.step_total is not None and ev.step_total > 0:
                prev_total = self.effective_step_total
                if prev_total is None:
                    self.effective_step_total = ev.step_total
                elif ev.step_total > prev_total:
                    restarting_new_loop = (
                        ev.step_index == 1
                        and ev.step_id not in self.events_by_id
                        and any(
                            s_ev.step_index == 1 and s_ev.step_total == prev_total
                            for s_ev in self.events_by_id.values()
                        )
                    )
                    self.effective_step_total = ev.step_total
                    if not restarting_new_loop:
                        self.budget_extensions += 1
                        self._refresh_step_totals(prev_total, ev.step_total)
                elif ev.step_total < prev_total and (
                    (
                        ev.step_id in self.events_by_id
                        and self.events_by_id[ev.step_id].step_total == prev_total
                    )
                    or (ev.step_index is not None and ev.step_index > ev.step_total)
                ):
                    ev = replace(ev, step_total=prev_total)
            line = format_progress_line(ev)
            if ev.tool == "wp_loop_controller" and ev.step_id in self.steps_by_id:
                self.step_order.remove(ev.step_id)
                self.step_order.append(ev.step_id)
            elif ev.step_id not in self.steps_by_id:
                self.step_order.append(ev.step_id)
            self.steps_by_id[ev.step_id] = line
            self.events_by_id[ev.step_id] = ev
            if not self.raw_lines or self.raw_lines[-1] != line:
                self.raw_lines.append(line)
            # Clear active model phase banner once a concrete tool step starts after it
            if (
                ev.phase in {"started", "running"} or ev.phase in RESEARCH_PHASE_LABELS
            ) and ev.tool != "model_router":
                self.model_phase = ""
                self.model_phase_started_at = None
            del ts
            return line

        clean = " ".join(str(item or "").split())[:420]
        if not clean:
            return ""
        # Skip boilerplate line in structured step view while preserving raw_lines
        if clean not in {"Arbetet körs i bakgrunden."}:
            synthetic_id = f"line-{len(self.step_order) + 1}"
            # Deduplicate consecutive identical raw lines
            if not self.step_order or self.steps_by_id.get(self.step_order[-1]) != clean:
                self.step_order.append(synthetic_id)
                self.steps_by_id[synthetic_id] = clean
        if not self.raw_lines or self.raw_lines[-1] != clean:
            self.raw_lines.append(clean)
        return clean

    def set_model_phase(self, info: dict[str, Any], *, now: float | None = None) -> str | None:
        """Update live model phase/route state without exposing CoT."""
        ts = now if now is not None else time.monotonic()
        phase = str(info.get("phase") or "").strip().lower()
        route_id = sanitize_status_fragment(info.get("route_id") or "", max_len=40)
        model = sanitize_status_fragment(info.get("model") or "", max_len=60)
        hard_timeout = info.get("hard_timeout")
        if isinstance(hard_timeout, (int, float)) and hard_timeout > 0:
            self.hard_timeout_s = int(hard_timeout)

        if phase == "route_switch":
            from_route = sanitize_status_fragment(info.get("from_route") or route_id, max_len=40)
            err_cls = sanitize_status_fragment(info.get("error_class") or "fel", max_len=40)
            to_route = sanitize_status_fragment(info.get("to_route") or "", max_len=40)
            arrow = f" → {to_route}" if to_route else " → nästa rutt"
            ev = ProgressEvent(
                step_id=f"route-switch-{len(self.step_order) + 1}",
                tool="model_router",
                label="Byter modellrutt",
                phase="route_switch",
                outcome=f"{from_route} ({err_cls}){arrow}",
            )
            self.model_phase = ""
            self.model_phase_started_at = None
            return self.record(ev, now=ts)

        if phase == "model_fallback":
            from_m = sanitize_status_fragment(info.get("from_model") or "", max_len=40)
            to_m = sanitize_status_fragment(info.get("to_model") or "", max_len=40)
            ev = ProgressEvent(
                step_id="model-fast-fallback",
                tool="model_router",
                label="Modell-fallback",
                phase="route_switch",
                outcome=f"{from_m} → {to_m}",
            )
            return self.record(ev, now=ts)

        if phase == "profile_switch":
            from_p = sanitize_status_fragment(info.get("from_profile") or "", max_len=40)
            to_p = sanitize_status_fragment(info.get("to_profile") or "", max_len=40)
            ev = ProgressEvent(
                step_id=f"profile-switch-{len(self.step_order) + 1}",
                tool="model_router",
                label="Byter modellprofil",
                phase="route_switch",
                outcome=f"{from_p} → {to_p}",
            )
            return self.record(ev, now=ts)

        if phase == "circuit_skipped":
            br_state = sanitize_status_fragment(info.get("breaker_state") or "open", max_len=24)
            ev = ProgressEvent(
                step_id=f"circuit-skip-{route_id or 'route'}",
                tool="model_router",
                label=f"Hoppade över {route_id or 'rutt'}",
                phase="skipped",
                outcome=f"viloläge ({br_state})",
            )
            return self.record(ev, now=ts)

        if phase == "completed":
            self.model_phase = ""
            self.model_phase_started_at = None
            if route_id:
                self.model_route = route_id
            if model:
                self.model_name = model
            return None

        if phase in _MODEL_PHASE_LABELS:
            if phase != self.model_phase:
                self.model_phase_started_at = ts
            self.model_phase = phase
            if route_id:
                self.model_route = route_id
            if model:
                self.model_name = model
            return _MODEL_PHASE_LABELS[phase]
        return None

    def mark_finished(self, *, ok: bool = True, cancelled: bool = False, error_class: str | None = None, now: float | None = None) -> None:
        ts = now if now is not None else time.monotonic()
        total_dur = format_elapsed(max(0.0, ts - self.started_at))
        self.model_phase = ""
        self.model_phase_started_at = None
        if cancelled:
            self.finished_ok = False
            self.terminal_line = f"🛑 Avbrutet efter {total_dur}"
            self.raw_lines.append("🛑 Arbetet avbröts")
        elif not ok:
            self.finished_ok = False
            err = f" ({sanitize_status_fragment(error_class, max_len=50)})" if error_class else ""
            self.terminal_line = f"⚠️ Arbetet avbröts av ett fel{err} · {total_dur}"
            self.raw_lines.append("⚠️ Arbetet avbröts av ett tekniskt fel")
        elif (failed_ctrl := self._find_failed_controller())[0] is not None:
            self.finished_ok = False
            if failed_ctrl[1]:
                self.terminal_line = (
                    f"⚠️ Avbröts av loop-skydd · {total_dur}"
                    if total_dur
                    else "⚠️ Avbröts av loop-skydd"
                )
            else:
                self.terminal_line = f"⚠️ WordPress-uppgiften är inte klar · {total_dur}"
            self.raw_lines.append(self.terminal_line)
        else:
            self.finished_ok = True
            total_steps = len(self.step_order)
            batch_count = len(
                {ev.batch_id for ev in self.events_by_id.values() if ev.batch_id}
            )
            total_retries = sum(ev.retry_count for ev in self.events_by_id.values())
            summary_parts = ["✓ Svar klart"]
            if total_steps > 0:
                summary_parts.append(f"{total_steps} steg")
            if batch_count > 0:
                summary_parts.append(f"{batch_count} parallell")
            if total_retries > 0:
                summary_parts.append(f"↻{total_retries}")
            if total_dur:
                summary_parts.append(total_dur)
            if self.model_route:
                summary_parts.append(self.model_route)
            self.terminal_line = " · ".join(summary_parts)
            self.raw_lines.append("✓ Svar klart")

    def _is_important_finished_step(self, sid: str) -> bool:
        ev = self.events_by_id.get(sid)
        line = self.steps_by_id.get(sid, "")
        if ev is not None:
            if ev.phase in {"failed", "steer", "route_switch"}:
                return True
            if ev.tool in {
                "wp_loop_controller",
                "wp_preview_page",
                "wp_open_review_workspace",
                "wp_workspace_fork",
                "wp_propose_file_edit",
                "wp_workspace_page_draft",
            }:
                return True
        low = line.lower()
        return any(
            marker in low
            for marker in ("⚠️", "🛑", "wr-", "fe-", "förhandsvis", "preview", "sandlåda")
        )

    def _select_finished_step_ids(self) -> tuple[list[str], int]:
        """Select up to 6 key steps for a compact finished card (warnings/previews + recent)."""
        total = len(self.step_order)
        if total <= 6:
            return list(self.step_order), 0
        important = {sid for sid in self.step_order if self._is_important_finished_step(sid)}
        tail_budget = max(2, 6 - min(len(important), 4))
        tail = set(self.step_order[-tail_budget:])
        keep_set = important | tail
        # Preserve original order and keep total compact (<= 6 unless all are important)
        ordered = [sid for sid in self.step_order if sid in keep_set]
        if len(ordered) > 6:
            # Prefer important steps first, then latest tail steps
            imp_ordered = [sid for sid in self.step_order if sid in important]
            if len(imp_ordered) >= 6:
                ordered = imp_ordered[-6:]
            else:
                needed = 6 - len(imp_ordered)
                tail_only = [sid for sid in self.step_order if sid not in important][-needed:]
                final_set = set(imp_ordered) | set(tail_only)
                ordered = [sid for sid in self.step_order if sid in final_set]
        return ordered, max(0, total - len(ordered))

    def _render_step_ids(self, step_ids: list[str]) -> list[str]:
        """Render step lines, grouping concurrent ``batch_id`` steps under a tree header."""
        batch_counts: dict[str, int] = {}
        for sid in step_ids:
            ev = self.events_by_id.get(sid)
            if ev is not None and ev.batch_id:
                batch_counts[ev.batch_id] = batch_counts.get(ev.batch_id, 0) + 1

        out: list[str] = []
        emitted_batches: set[str] = set()
        for sid in step_ids:
            ev = self.events_by_id.get(sid)
            bid = ev.batch_id if ev is not None else None
            is_batch = bool(
                bid
                and (
                    batch_counts.get(bid, 0) > 1
                    or (ev is not None and (ev.batch_size or 0) > 1)
                )
            )
            if not is_batch or bid is None:
                out.append(self.steps_by_id[sid])
                continue
            if bid in emitted_batches:
                continue
            emitted_batches.add(bid)
            group_sids = [
                cand
                for cand in step_ids
                if self.events_by_id.get(cand) is not None
                and self.events_by_id[cand].batch_id == bid
            ]
            declared_size = max(
                (self.events_by_id[g].batch_size or 0) for g in group_sids
            )
            display_size = max(len(group_sids), declared_size)
            out.append(f"⚡ Parallellt ({display_size} verktyg)")
            for idx, gsid in enumerate(group_sids):
                branch = "└─" if idx == len(group_sids) - 1 else "├─"
                out.append(f"{branch} {self.steps_by_id[gsid]}")
        return out

    def render(self, *, now: float | None = None) -> str:
        """Render the complete live status card within Telegram's UTF-16 budget."""
        ts = now if now is not None else time.monotonic()
        elapsed = max(0.0, ts - self.started_at)
        lines: list[str] = []

        # Header with job badge, task title, and live elapsed time
        kind_labels = {
            "read_turn": "Analys & verktyg",
            "page_review": "Startsidegranskning",
            "action": "Godkänd åtgärd",
            "callback": "Snabbval",
            "research": "Djupresearch",
        }
        kind_label = kind_labels.get(self.kind, self.kind)
        if self.kind == "callback":
            if self._has_wp_tool_activity:
                kind_label = "WordPress-sandlåda"
            elif self._has_tool_activity:
                kind_label = "Analys & verktyg"
        badge = f"#{self.job_id}" if self.job_id else ""
        phase_pill = (
            _WORKFLOW_PHASE_PILLS.get(self.workflow_phase or "", "")
            if not self.terminal_line
            else ""
        )
        time_display = (
            f"tid {format_elapsed(elapsed)}/{self.time_budget_s}s"
            if (self.time_budget_s is not None and not self.terminal_line)
            else format_elapsed(elapsed)
        )
        header_parts = [
            p
            for p in [
                f"⚡ Azom Live {badge}".strip(),
                kind_label,
                phase_pill,
                time_display,
            ]
            if p
        ]
        lines.append(" · ".join(header_parts))
        if self.title:
            lines.append(f"Uppgift: {self.title}")

        # Steps: compact finished card for successful long runs (>6 steps), else trailing window
        if self.terminal_line and self.finished_ok is True and len(self.step_order) > 6:
            visible_ids, hidden = self._select_finished_step_ids()
        else:
            visible_ids = self.step_order[-self.MAX_VISIBLE_STEPS :]
            hidden = len(self.step_order) - len(visible_ids)
        if hidden > 0:
            lines.append(f"… ({hidden} tidigare steg klara)")
        if visible_ids:
            lines.extend(self._render_step_ids(visible_ids))
        elif not self.terminal_line:
            lines.append("⏳ Tar hand om din fråga…")

        # Active model phase / long-running heartbeat indicator
        if not self.terminal_line and self.model_phase:
            phase_label = _MODEL_PHASE_LABELS.get(self.model_phase, "Bearbetar")
            phase_elapsed = (
                max(0.0, ts - self.model_phase_started_at)
                if self.model_phase_started_at is not None
                else elapsed
            )
            route_bits = [b for b in (self.model_route, self.model_name) if b]
            route_str = f" ({' · '.join(route_bits)})" if route_bits else ""
            cap_str = (
                f" / tak {format_elapsed(self.hard_timeout_s)}"
                if self.hard_timeout_s and phase_elapsed >= 10.0
                else ""
            )
            lines.append(
                f"💭 {phase_label}{route_str} — {format_elapsed(phase_elapsed)}{cap_str}"
            )
        elif not self.terminal_line and elapsed >= 12.0:
            lines.append(f"⏳ Körning aktiv ({format_elapsed(elapsed)}) — arbetar fortfarande…")

        # Helpful hint during longer runs (> 15s) while still running
        if not self.terminal_line and elapsed >= 15.0 and self.job_id:
            lines.append(
                f"💡 Svara (reply) på kortet för att styra · /cancel {self.job_id} för att avbryta"
            )

        if not self.terminal_line and self.checklist_summary:
            lines.append(f"📋 {self.checklist_summary}")
        if not self.terminal_line and self.repair_note:
            lines.append(f"🩹 {self.repair_note}")

        if self.terminal_line:
            lines.append(self.terminal_line)

        return clip_utf16("\n".join(lines), self.MAX_UTF16)

    def compact_phase_summary(self) -> str:
        """Render a concise single-line phase summary for ``/status`` and event logs."""
        if self.terminal_line:
            return sanitize_status_fragment(self.terminal_line, max_len=160)
        if self.step_order:
            last_sid = self.step_order[-1]
            ev = self.events_by_id.get(last_sid)
            if ev is not None:
                prefix = ""
                if ev.step_index is not None and ev.step_total is not None and ev.step_total > 0:
                    prefix = f"[{ev.step_index}/{ev.step_total}] "
                elif ev.step_index is not None:
                    prefix = f"[#{ev.step_index}] "

                label = ev.label
                if ev.phase in RESEARCH_PHASE_LABELS and (
                    not label
                    or label == "Steg"
                    or label == ev.phase
                    or label == ev.phase.removeprefix("research:")
                ):
                    label = RESEARCH_PHASE_LABELS[ev.phase]

                batch_prefix = ""
                if ev.batch_id:
                    group_count = sum(
                        1 for cand in self.events_by_id.values() if cand.batch_id == ev.batch_id
                    )
                    bsize = max(group_count, ev.batch_size or 0)
                    if bsize > 1:
                        batch_prefix = f"⚡ Parallellt ({bsize}) · "

                meta_parts: list[str] = []
                if ev.detail:
                    meta_parts.append(ev.detail)
                if ev.provenance:
                    meta_parts.append(ev.provenance)
                if ev.retry_count > 0:
                    meta_parts.append(f"↻{ev.retry_count}")
                meta = f" ({' · '.join(meta_parts)})" if meta_parts else ""
                if (ev.phase in {"route_switch", "steer"} or ev.tool == "wp_loop_controller") and ev.outcome and not meta_parts:
                    meta = f" ({ev.outcome})"
                elif _is_budget_extension_event(ev) and ev.budget_extended_to is not None and not meta_parts:
                    meta = f" (→ {ev.budget_extended_to})"
                elif ev.phase == "failed" and ev.error_class and not ev.detail:
                    meta = f" ({' · '.join([ev.error_class, *meta_parts])})"
                return sanitize_status_fragment(f"{prefix}{batch_prefix}{label}{meta}", max_len=160)
            line = self.steps_by_id.get(last_sid, "")
            if line:
                return sanitize_status_fragment(line, max_len=160)
        if self.model_phase:
            phase_label = _MODEL_PHASE_LABELS.get(self.model_phase, "Bearbetar")
            route_bits = [b for b in (self.model_route, self.model_name) if b]
            route_str = f" ({' · '.join(route_bits)})" if route_bits else ""
            return sanitize_status_fragment(f"💭 {phase_label}{route_str}", max_len=160)
        return "⏳ Tar hand om din fråga…"
