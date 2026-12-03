"""Streaming guard, tool-tag parsing, and tool-outcome helpers for ``chat_agent``."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from typing import Any

from ecom_ops.bot.change_clarifier import (
    _iter_tool_json_spans,
    has_tool_call_artifact,
    known_tool_names,
    strip_tool_call_artifacts,
)
from ecom_ops.bot.progress_events import (
    ProgressCallback,
    ProgressEvent,
    emit_progress,
)
from ecom_ops.research.tools import RESEARCH_TOOL_NAMES
from ecom_ops.wp_ops.tools.validation import parse_tool_call, parse_tool_calls

log = logging.getLogger(__name__)

_CONTROL_TAG_BLOCK_RE = re.compile(
    r"<\s*(tool_calls?|clarify|quick_replies)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.I | re.S,
)
_CONTROL_TAG_STRIP_RE = re.compile(
    r"<\s*/?\s*(?:tool_calls?|clarify|quick_replies)\b[^>]*>", re.I
)
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.I | re.S)

_STREAM_CONTROL_TAG_PUSH_RE = re.compile(
    r"<\s*/?\s*(?:tool_calls?|clarify|quick_replies)(?=[\s>/])", re.I
)
_STREAM_CONTROL_TAG_ANY_RE = re.compile(
    r"<\s*/?\s*(?:tool_calls?|clarify|quick_replies)\b", re.I
)
_NON_QR_CONTROL_TAG_ANY_RE = re.compile(r"<\s*/?\s*(?:tool_calls?|clarify)\b", re.I)
_QUICK_REPLIES_TAG_ANY_RE = re.compile(r"<\s*/?\s*quick_replies\b", re.I)
_QUICK_REPLIES_FENCE_TAIL_RE = re.compile(
    r"(?:^|\r?\n)[ \t]*```(?:[a-z0-9_-]*)?[ \t]*\r?\n?[ \t]*$", re.I
)
_FENCE_LINE_RE = re.compile(r"(?m)^[ \t]*```")
_STREAM_PREAMBLE_TOKENS = (
    "quicklich",
    "commentary",
    "analysis",
    "assistantcommentary",
    "assistant",
)
_STREAM_PREAMBLE_TO_RE = re.compile(r"^to=[a-z0-9_.:-]*$", re.I)
_STREAM_PREAMBLE_TAIL_RE = re.compile(
    r"(?i)(?:^|(?<=\n))[ \t]*(?:quicklich|commentary|analysis|assistant(?:commentary)?|to=[a-z0-9_.:-]+)[ \t\r\n]*$"
)

_HTTP_ERR_RE = re.compile(r"\bHTTP\s+([45]\d{2})\b", re.I)
_HTTP_ERR_PREFIX_RE = re.compile(r"\bHTTP\s+([45])\b", re.I)
_SOFT_ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"order lookup failed", re.I), "orderuppslag misslyckades"),
    (re.compile(r"cases list failed", re.I), "ärendelista misslyckades"),
    (re.compile(r"case show failed", re.I), "ärendeuppslag misslyckades"),
    (re.compile(r"ops snapshot failed", re.I), "driftstatus misslyckades"),
    (re.compile(r"marketing snapshot failed", re.I), "marketing-uppslag misslyckades"),
    (
        re.compile(r"saknar\s+(?:behörighet|rättighet)|lacks permission", re.I),
        "saknar behörighet",
    ),
    (re.compile(r"svarade inte", re.I), "tjänsten svarade inte"),
    (
        re.compile(
            r"hittade\s+(?:ingen|inte)|ingen\s+(?:sida|produkt|plugin)\s+matchar",
            re.I,
        ),
        "ingen träff hittades",
    ),
    (re.compile(r"kunde inte", re.I), "kunde inte hämtas"),
    (re.compile(r"fel vid", re.I), "fel vid uppslag"),
    (re.compile(r"nätverksfel", re.I), "nätverksfel"),
    (re.compile(r"\bmisslyckades\b", re.I), "åtgärden misslyckades"),
)


def _resolve_chat_agent_attr(name: str, local_val: Any, orig_val: Any) -> Any:
    """Prefer a monkeypatched attribute on ``chat_agent`` when it differs from ``orig_val``."""
    mod = sys.modules.get("ecom_ops.bot.chat_agent")
    if mod is not None and hasattr(mod, name):
        mod_val = getattr(mod, name)
        if mod_val is not orig_val:
            return mod_val
    return local_val


class _SafeTextStream:
    """Stream natural text while withholding tool-call, bare JSON, preamble, clarify, and quick_replies markers."""

    _MARKER_NAMES = ("tool_calls", "tool_call", "clarify", "quick_replies")

    def __init__(
        self,
        on_text_delta: Callable[[str], None] | None,
        on_text_reset: Callable[[], None] | None,
        on_stream_clear: Callable[[], None] | None = None,
    ) -> None:
        self.on_text_delta = on_text_delta
        self.on_text_reset = on_text_reset
        self.on_stream_clear = on_stream_clear or on_text_reset
        self.pending = ""
        self.emitted = ""
        self.blocked = False

    def _emit(self, text: str) -> None:
        if not text or not self.on_text_delta:
            return
        self.emitted += text
        try:
            self.on_text_delta(text)
        except Exception as exc:
            log.debug("on_text_delta callback failed (%s)", type(exc).__name__)

    @staticmethod
    def _strip_trailing_preamble(prefix: str) -> str:
        return _STREAM_PREAMBLE_TAIL_RE.sub("", prefix or "")

    @staticmethod
    def _strip_unclosed_trailing_fence(prefix: str, *, prior_emitted: str = "") -> str:
        """Strip a trailing code-fence opener only when total fences remain unbalanced."""
        if not prefix:
            return prefix
        total_fences = len(_FENCE_LINE_RE.findall(prior_emitted)) + len(
            _FENCE_LINE_RE.findall(prefix)
        )
        if (total_fences % 2) == 0:
            return prefix
        return _QUICK_REPLIES_FENCE_TAIL_RE.sub("", prefix)

    @classmethod
    def _trailing_partial_len(cls, combined: str) -> int:
        last_lt = combined.rfind("<")
        if last_lt < 0:
            return 0
        tail = combined[last_lt:]
        if ">" in tail or "\n" in tail or "\r" in tail or len(tail) > 24:
            return 0
        rest = tail[1:].lstrip()
        if rest.startswith("/"):
            rest = rest[1:].lstrip()
        low_rest = rest.lower()
        if not low_rest or any(name.startswith(low_rest) for name in cls._MARKER_NAMES):
            return len(tail)
        return 0

    @staticmethod
    def _inspect_bare_tool_json(tail: str) -> str:
        """Classify ``tail`` (starting at ``{`` or ``[``) as ``'confirmed'``, ``'prefix'``, or ``'no'``."""
        obj_tail = tail
        if obj_tail.startswith("["):
            inner = obj_tail[1:].lstrip()
            if not inner:
                return "prefix" if len(tail) <= 512 else "no"
            if not inner.startswith("{"):
                return "no"
            obj_tail = inner
        if not obj_tail.startswith("{"):
            return "no"
        after = obj_tail[1:].lstrip()
        if not after:
            return "prefix" if len(tail) <= 512 else "no"
        if after[0] != '"':
            return "no"
        second_quote = after.find('"', 1)
        if second_quote < 0:
            return "prefix" if (len(tail) <= 512 and '"name"'.startswith(after)) else "no"
        first_key = after[1:second_quote]
        if first_key != "name":
            return "no"
        rest = after[second_quote + 1 :].lstrip()
        if not rest:
            return "prefix" if len(tail) <= 512 else "no"
        if rest[0] != ":":
            return "no"
        val = rest[1:].lstrip()
        if not val:
            return "prefix" if len(tail) <= 512 else "no"
        if val[0] != '"':
            return "no"
        val_end = val.find('"', 1)
        known_fn = _resolve_chat_agent_attr("known_tool_names", known_tool_names, _ORIG_KNOWN_TOOL_NAMES)
        known = known_fn()
        if val_end < 0:
            if len(tail) > 512:
                return "no"
            name_prefix = val[1:]
            return "prefix" if any(tool.startswith(name_prefix) for tool in known) else "no"
        tool_name = val[1:val_end].strip()
        return "confirmed" if tool_name in known else "no"

    @classmethod
    def _confirmed_tool_json_start(cls, combined: str) -> int | None:
        n = len(combined)
        pos = 0
        while pos < n:
            brace = combined.find("{", pos)
            bracket = combined.find("[", pos)
            if brace < 0 and bracket < 0:
                return None
            if brace < 0:
                idx = bracket
            elif bracket < 0:
                idx = brace
            else:
                idx = min(brace, bracket)
            if cls._inspect_bare_tool_json(combined[idx:]) == "confirmed":
                before = combined[:idx]
                fence_open = re.search(r"```(?:json)?[ \t]*\r?\n?[ \t]*$", before, re.I)
                return fence_open.start() if fence_open else idx
            pos = idx + 1
        return None

    @classmethod
    def _could_be_bare_tool_json_prefix(cls, tail: str) -> bool:
        return cls._inspect_bare_tool_json(tail) in {"prefix", "confirmed"}

    @classmethod
    def _pending_hold_index(cls, combined: str) -> int:
        n = len(combined)
        hold = n

        # 1. Partial <tool_call / <tool_calls / <clarify tag
        lt_hold = cls._trailing_partial_len(combined)
        if lt_hold:
            hold = min(hold, n - lt_hold)

        tag_hold = hold
        # 2. Partial ```json fenced tool call (or trailing 1-2 backticks)
        if not combined.endswith("```"):
            if combined.endswith("``"):
                hold = min(hold, n - 2)
            elif combined.endswith("`"):
                hold = min(hold, n - 1)
        last_bt = combined.rfind("```", 0, tag_hold)
        if last_bt >= 0 and (tag_hold - last_bt) <= 560:
            fence_tail = combined[last_bt + 3 : tag_hold]
            if "```" not in fence_tail:
                if "\n" not in fence_tail and "{" not in fence_tail and "[" not in fence_tail:
                    hdr = fence_tail.strip().lower()
                    if not hdr or "json".startswith(hdr):
                        hold = min(hold, last_bt)
                else:
                    brace_pos = fence_tail.find("{")
                    bracket_pos = fence_tail.find("[")
                    cands = [p for p in (brace_pos, bracket_pos) if p >= 0]
                    json_pos = min(cands) if cands else -1
                    hdr_before = (fence_tail[:json_pos] if json_pos >= 0 else fence_tail).strip().lower()
                    if hdr_before in {"", "json"}:
                        if json_pos < 0:
                            if len(fence_tail) <= 16:
                                hold = min(hold, last_bt)
                        else:
                            if cls._could_be_bare_tool_json_prefix(fence_tail[json_pos:]):
                                hold = min(hold, last_bt)

        # 3. Partial bare {"name": "<known_tool>"...} or [{"name": "<known_tool>"...}
        scan_from = max(0, n - 512)
        while scan_from < n:
            brace = combined.find("{", scan_from)
            bracket = combined.find("[", scan_from)
            if brace < 0 and bracket < 0:
                break
            if brace < 0:
                start = bracket
            elif bracket < 0:
                start = brace
            else:
                start = min(brace, bracket)
            if cls._could_be_bare_tool_json_prefix(combined[start:]):
                hold = min(hold, start)
                break
            scan_from = start + 1

        # 4. Channel preamble line (e.g. "quicklich\n" before tool JSON or <clarify>)
        trimmed_right = combined.rstrip(" \t\r\n")
        line_start = trimmed_right.rfind("\n") + 1 if trimmed_right else 0
        line_body = combined[line_start:]
        stripped_line = line_body.lstrip(" \t")
        if stripped_line and len(stripped_line) <= 48:
            parts = stripped_line.split(None, 1)
            if parts:
                tok = parts[0].lower()
                if len(parts) == 1 and len(stripped_line) == len(parts[0]):
                    if any(p.startswith(tok) for p in _STREAM_PREAMBLE_TOKENS) or _STREAM_PREAMBLE_TO_RE.fullmatch(tok):
                        hold = min(hold, line_start)
                elif any(tok == p for p in _STREAM_PREAMBLE_TOKENS) or (
                    tok.startswith("to=") and _STREAM_PREAMBLE_TO_RE.fullmatch(tok)
                ):
                    rest_after = stripped_line[len(parts[0]) :].lstrip(" \t\r\n")
                    if not rest_after:
                        hold = min(hold, line_start)
                    else:
                        rest_idx = n - len(rest_after)
                        if rest_idx >= hold:
                            hold = min(hold, line_start)

        if hold < n:
            preamble_m = _STREAM_PREAMBLE_TAIL_RE.search(combined[:hold])
            if preamble_m is not None:
                hold = min(hold, preamble_m.start())

        return hold

    def push(self, delta: str) -> None:
        if self.blocked or not delta:
            return
        combined = self.pending + delta
        hit = _STREAM_CONTROL_TAG_PUSH_RE.search(combined)
        iter_spans = _resolve_chat_agent_attr(
            "_iter_tool_json_spans", _iter_tool_json_spans, _ORIG_ITER_TOOL_JSON_SPANS
        )
        spans = iter_spans(combined)
        confirmed_start = self._confirmed_tool_json_start(combined)
        cut_pos: int | None = None
        if hit is not None:
            cut_pos = hit.start()
        if spans:
            span_start = spans[0][0]
            if cut_pos is None or span_start < cut_pos:
                cut_pos = span_start
        if confirmed_start is not None:
            if cut_pos is None or confirmed_start < cut_pos:
                cut_pos = confirmed_start
        if cut_pos is not None:
            prefix = self._strip_unclosed_trailing_fence(
                combined[:cut_pos], prior_emitted=self.emitted
            )
            self._emit(self._strip_trailing_preamble(prefix))
            self.pending = ""
            self.blocked = True
            return
        hold_idx = self._pending_hold_index(combined)
        if hold_idx < len(combined):
            self._emit(combined[:hold_idx])
            self.pending = combined[hold_idx:]
        else:
            self._emit(combined)
            self.pending = ""

    @classmethod
    def _prefix_before_quick_replies(cls, text: str) -> str:
        raw = str(text or "")
        if not raw:
            return ""
        hit = _QUICK_REPLIES_TAG_ANY_RE.search(raw)
        if hit is not None:
            prefix = cls._strip_unclosed_trailing_fence(raw[: hit.start()])
        else:
            prefix = raw
        lt_hold = cls._trailing_partial_len(prefix)
        if lt_hold:
            prefix = prefix[:-lt_hold]
        return cls._strip_trailing_preamble(prefix).rstrip()

    def finish(self, content: str) -> None:
        has_artifact = _resolve_chat_agent_attr(
            "has_tool_call_artifact", has_tool_call_artifact, _ORIG_HAS_TOOL_CALL_ARTIFACT
        )
        raw_content = content or ""
        if (
            _NON_QR_CONTROL_TAG_ANY_RE.search(raw_content) is not None
            or _NON_QR_CONTROL_TAG_ANY_RE.search(self.pending) is not None
            or has_artifact(raw_content)
            or has_artifact(self.pending)
        ):
            self.pending = ""
            self.blocked = True
            return
        if (
            _QUICK_REPLIES_TAG_ANY_RE.search(raw_content) is not None
            or _QUICK_REPLIES_TAG_ANY_RE.search(self.pending) is not None
        ):
            if self.pending:
                pend_prefix = self._prefix_before_quick_replies(self.pending)
                self.pending = ""
                if pend_prefix and not raw_content:
                    self._emit(pend_prefix)
            cleaned = self._prefix_before_quick_replies(raw_content)
            self.blocked = True
            if not cleaned:
                return
            if cleaned.strip() == self.emitted.strip():
                return
            if not self.emitted:
                self._emit(cleaned)
            elif cleaned.startswith(self.emitted):
                self._emit(cleaned[len(self.emitted) :])
            elif self.emitted.rstrip() != cleaned.rstrip():
                self.clear()
                self._emit(cleaned)
                self.blocked = True
            return
        self._emit(self.pending)
        self.pending = ""
        if raw_content and raw_content.strip() == self.emitted.strip():
            return
        if raw_content and not self.emitted:
            self._emit(raw_content)
        elif self.emitted and raw_content.startswith(self.emitted):
            self._emit(raw_content[len(self.emitted) :])
        elif raw_content and self.emitted != raw_content:
            self.clear()
            self._emit(raw_content)

    def clear(self) -> None:
        self.pending = ""
        self.emitted = ""
        self.blocked = False
        if self.on_stream_clear:
            try:
                self.on_stream_clear()
            except Exception as exc:
                log.debug("on_stream_clear callback failed (%s)", type(exc).__name__)

    def reset(self) -> None:
        self.pending = ""
        self.emitted = ""
        self.blocked = False
        if self.on_text_reset:
            try:
                self.on_text_reset()
            except Exception as exc:
                log.debug("on_text_reset callback failed (%s)", type(exc).__name__)


def _provenance() -> str:
    return (
        "mock"
        if os.environ.get("AZOM_USE_MOCK", "0").strip().lower() in {"1", "true", "yes"}
        else "live"
    )


def _strip_control_tags(text: str) -> str:
    """Remove any leaked ``<tool_call>``, ``<clarify>``, or ``<quick_replies>`` blocks, bare tool JSON, and tags."""
    raw = str(text or "")
    if not raw:
        return ""
    strip_artifacts = _resolve_chat_agent_attr(
        "strip_tool_call_artifacts", strip_tool_call_artifacts, _ORIG_STRIP_TOOL_CALL_ARTIFACTS
    )
    cleaned = strip_artifacts(raw)
    cleaned = _CONTROL_TAG_BLOCK_RE.sub("", cleaned)
    cleaned = _CONTROL_TAG_STRIP_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _strip_redundant_xml_tool_instructions(system_prompt: str) -> str:
    """Replace redundant XML <tool_call>/<tool_calls> syntax instructions when native tools are active."""
    text = system_prompt
    text = text.replace(
        "Om ett läsresultat saknas, svara bara med exakt ett "
        '<tool_call>{"name":"lookup_order","arguments":{"order_id":"1001"}}</tool_call> '
        "(bara när riktigt ordernummer finns, aldrig platshållare som '...'). ",
        "Om ett läsresultat saknas, anropa lookup_order via verktyg "
        "(bara när riktigt ordernummer finns, aldrig platshållare). ",
    )
    text = text.replace(
        'WordPress-drift besvaras med ett verktyg (<tool_call>{"name":"...","arguments":{...}}</tool_call>) '
        "eller 2–4 parallella läsverktyg (<tool_calls>[...]</tool_calls>). Invänta alltid resultatet. "
        "När frågan kräver sajt-, fil-, arbetsyt- eller koddata: svara direkt med <tool_call>...</tool_call> "
        "utan att först skriva att du kan kontrollera eller läsa det.",
        "WordPress-drift besvaras med ett verktygsanrop eller 2–4 parallella läsverktyg. "
        "Invänta alltid resultatet. När frågan kräver sajt-, fil-, arbetsyt- eller koddata: "
        "anropa verktyget direkt utan att först skriva att du kan kontrollera eller läsa det.",
    )
    text = text.replace(
        'WordPress-drift & filarbete: svara med <tool_call>{"name":"...","arguments":{...}}</tool_call>, '
        "eller batcha 2–4 oberoende läsningar parallellt med <tool_calls>[...]</tool_calls>; invänta svar, utan förtext.",
        "WordPress-drift & filarbete: anropa ett verktyg eller batcha 2–4 oberoende läsningar parallellt; "
        "invänta svar, utan förtext.",
    )
    return text


def _parse_model_tool_call(content: str) -> tuple[str, dict[str, Any]] | None:
    """Parse a tagged, fenced, or bare registered tool call from model output."""
    parse_fn = _resolve_chat_agent_attr("parse_tool_call", parse_tool_call, _ORIG_PARSE_TOOL_CALL)
    known_fn = _resolve_chat_agent_attr("known_tool_names", known_tool_names, _ORIG_KNOWN_TOOL_NAMES)
    return parse_fn(
        content or "",
        allowed_names=known_fn(),
        allow_bare=True,
    )


def _parse_all_model_tool_calls(content: str) -> list[tuple[str, dict[str, Any]]]:
    """Extract up to 8 tagged, fenced, or bare registered tool calls in order."""
    parse_fn = _resolve_chat_agent_attr("parse_tool_calls", parse_tool_calls, _ORIG_PARSE_TOOL_CALLS)
    known_fn = _resolve_chat_agent_attr("known_tool_names", known_tool_names, _ORIG_KNOWN_TOOL_NAMES)
    return parse_fn(
        content or "",
        allowed_names=known_fn(),
        allow_bare=True,
        max_calls=8,
    )


def _inspect_research_tool_outcome(name: str, text: str) -> tuple[bool, str, str | None]:
    """Classify research tool output into (ok, safe_summary, provenance_override)."""
    prov_fn = _resolve_chat_agent_attr("_provenance", _provenance, _ORIG_PROVENANCE)
    raw = text.strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and "ok" in data:
            if data.get("ok") is True:
                raw_prov = str(data.get("provenance") or "").strip().lower()
                prov = raw_prov if raw_prov in {"live", "mock"} else prov_fn()
                if name == "web_search":
                    hits = int(data.get("hits_count") or 0)
                    return True, f"{hits} träffar ({prov})", prov
                if name == "web_fetch_extract":
                    return True, f"sida hämtad ({prov})", prov
                if name == "web_research_start":
                    rid = str(data.get("research_id") or "").strip()
                    summary = f"research startad {rid} ({prov})" if rid else f"research startad ({prov})"
                    return True, summary, prov
                if name == "web_research_status":
                    st = str(data.get("status") or "ok").strip()
                    return True, f"status {st} ({prov})", prov
                if name == "web_research_get":
                    cits = int(data.get("citations_count") or 0)
                    return True, f"brief hämtad, {cits} källor ({prov})", prov
                return True, f"resultat ({prov})", prov
            err_cls = str(data.get("error_class") or "").strip()
            err_code = str(data.get("error_code") or "").strip().lower()
            if "disabled" in err_code or "kill_switch" in err_code:
                return False, f"disabled ({err_code})", "disabled"
            if err_cls == "SearchPolicyError" or "policy" in err_code or "blocked" in err_code:
                return False, f"policy_blocked ({err_code or 'blocked'})", "policy_blocked"
            if err_cls == "AccessDenied" or err_code == "access_denied":
                return False, "saknar behörighet", None
            return False, err_code or err_cls or "misslyckades", None

    low = raw.lower()
    if "disabled" in low or "kill_switch" in low:
        return False, "disabled", "disabled"
    if "policy_blocked" in low or "outboundqueryblocked" in low or "searchpolicyerror" in low:
        return False, "policy_blocked", "policy_blocked"
    if "saknar behörighet" in low or "access_denied" in low:
        return False, "saknar behörighet", None
    prov = "mock" if "mock" in low else ("live" if "live" in low else prov_fn())
    return True, f"resultat ({prov})", prov


def _inspect_tool_outcome(tool: str, result_text: str) -> tuple[bool, str]:
    """Classify tool output into (ok, safe_short_summary) with zero PII/amounts."""
    text = str(result_text or "")
    name = (tool or "").strip().lower()
    if name in RESEARCH_TOOL_NAMES:
        inspect_research = _resolve_chat_agent_attr(
            "_inspect_research_tool_outcome",
            _inspect_research_tool_outcome,
            _ORIG_INSPECT_RESEARCH_TOOL_OUTCOME,
        )
        ok, summary, _prov = inspect_research(name, text)
        return ok, summary
    http_m = _HTTP_ERR_RE.search(text)
    if http_m:
        return False, f"HTTP {http_m.group(1)}"
    http_p = _HTTP_ERR_PREFIX_RE.search(text)
    if http_p:
        return False, f"HTTP {http_p.group(1)}xx"
    for rx, desc in _SOFT_ERROR_PATTERNS:
        if rx.search(text):
            return False, desc

    stripped = text.strip()
    if stripped.startswith("{") and name in {
        "wp_list_products",
        "wp_get_product",
        "wp_list_pages",
        "wp_get_page",
        "wp_site_status",
        "wp_theme_overview",
        "wp_plugin_inventory",
    }:
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and "ok" in payload:
            if payload.get("ok") is False:
                return False, str(payload.get("error_class") or "misslyckades")
            if name == "wp_list_products":
                items = payload.get("products")
                n = len(items) if isinstance(items, list) else int(payload.get("count") or 0)
                return True, f"{n} produkter"
            if name == "wp_get_product":
                return True, "produkt hämtad"
            if name == "wp_list_pages":
                items = payload.get("pages")
                n = len(items) if isinstance(items, list) else 0
                return True, f"{n} sidor"
            if name == "wp_get_page":
                return True, "sida hämtad"
            if name == "wp_site_status":
                return True, "sajtdata hämtad"
            if name == "wp_theme_overview":
                return True, "temaöversikt hämtad"
            if name == "wp_plugin_inventory":
                items = payload.get("plugins")
                n = len(items) if isinstance(items, list) else int(payload.get("returned") or 0)
                return True, f"{n} plugins"

    row_count = sum(1 for ln in text.splitlines() if ln.lstrip().startswith("- "))
    if name == "lookup_order":
        return True, "Woo svarade"
    if name == "list_recent_orders":
        return True, f"{row_count} ordrar" if row_count else "0 ordrar"
    if name == "list_cases":
        return True, f"{row_count} ärenden" if row_count else "0 öppna ärenden"
    if name == "show_case":
        return True, "ärende hämtat"
    if name == "wp_list_products":
        return True, f"{row_count} produkter" if row_count else "0 produkter"
    if name == "wp_get_product":
        return True, "produkt hämtad"
    if name == "wp_list_pages":
        return True, f"{row_count} sidor" if row_count else "0 sidor"
    if name == "wp_get_page":
        return True, "sida hämtad"
    if name == "list_posts":
        return True, f"{row_count} inlägg" if row_count else "0 inlägg"
    if name == "show_post":
        return True, "inlägg hämtat"
    if name == "wp_site_status":
        return True, "sajtdata hämtad"
    if name == "wp_theme_overview":
        return True, f"{row_count} teman" if row_count else "0 teman"
    if name == "wp_plugin_inventory":
        return True, f"{row_count} plugins" if row_count else "0 plugins"
    if name == "ops_snapshot":
        return True, "driftstatus hämtad"
    if name == "marketing_snapshot":
        return True, "marketing-data hämtad"
    if name == "catalog_write" or name.startswith("propose_"):
        return True, "förslag skapat"
    if row_count:
        return True, f"{row_count} rader"
    return True, "resultat mottaget"


def _extract_result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, tuple) and result and isinstance(result[0], str):
        return result[0]
    results_attr = getattr(result, "results", None)
    if isinstance(results_attr, list) and results_attr:
        return "\n".join(str(body) for _name, body in results_attr if body)
    return ""


def _report_tool(
    callback: ProgressCallback | None,
    label: str,
    action: Callable[[], Any],
    *,
    tool: str = "tool",
    step_id: str | None = None,
    detail: str | None = None,
    step_index: int | None = None,
    step_total: int | None = None,
) -> Any:
    sid = step_id or f"tool-{tool}-{detail or label}".lower().replace(" ", "_")[:72]
    prov_fn = _resolve_chat_agent_attr("_provenance", _provenance, _ORIG_PROVENANCE)
    emit_fn = _resolve_chat_agent_attr("emit_progress", emit_progress, _ORIG_EMIT_PROGRESS)
    time_mod = _resolve_chat_agent_attr("time", time, _ORIG_TIME)
    extract_fn = _resolve_chat_agent_attr(
        "_extract_result_text", _extract_result_text, _ORIG_EXTRACT_RESULT_TEXT
    )
    inspect_fn = _resolve_chat_agent_attr(
        "_inspect_tool_outcome", _inspect_tool_outcome, _ORIG_INSPECT_TOOL_OUTCOME
    )

    prov = prov_fn()
    emit_fn(
        callback,
        ProgressEvent(
            step_id=sid,
            tool=tool,
            label=label,
            phase="started",
            step_index=step_index,
            step_total=step_total,
            provenance=prov,
            detail=detail,
            legacy_text=f"🔧 {label} pågår…",
        ),
    )
    t0 = time_mod.monotonic()
    try:
        result = action()
    except Exception as exc:
        elapsed_ms = int(round((time_mod.monotonic() - t0) * 1000))
        emit_fn(
            callback,
            ProgressEvent(
                step_id=sid,
                tool=tool,
                label=label,
                phase="failed",
                step_index=step_index,
                step_total=step_total,
                elapsed_ms=elapsed_ms,
                provenance=prov,
                detail=detail,
                outcome="misslyckades",
                error_class=type(exc).__name__,
                legacy_text=f"⚠️ {label} misslyckades",
            ),
        )
        raise
    elapsed_ms = int(round((time_mod.monotonic() - t0) * 1000))
    if hasattr(result, "consumed") and not result.consumed:
        emit_fn(
            callback,
            ProgressEvent(
                step_id=sid,
                tool=tool,
                label=label,
                phase="skipped",
                step_index=step_index,
                step_total=step_total,
                elapsed_ms=elapsed_ms,
                provenance=prov,
                detail=detail,
                outcome="ej aktuell",
            ),
        )
        return result
    result_text = extract_fn(result)
    effective_tool = tool
    results_attr = getattr(result, "results", None)
    if isinstance(results_attr, list) and results_attr:
        effective_tool = str(results_attr[0][0] or tool)
    ok, outcome = inspect_fn(effective_tool, result_text)
    if ok:
        emit_fn(
            callback,
            ProgressEvent(
                step_id=sid,
                tool=effective_tool,
                label=label,
                phase="completed",
                step_index=step_index,
                step_total=step_total,
                elapsed_ms=elapsed_ms,
                provenance=prov,
                detail=detail,
                outcome=outcome,
                legacy_text=f"✓ {label}: {outcome}",
            ),
        )
    else:
        emit_fn(
            callback,
            ProgressEvent(
                step_id=sid,
                tool=effective_tool,
                label=label,
                phase="failed",
                step_index=step_index,
                step_total=step_total,
                elapsed_ms=elapsed_ms,
                provenance=prov,
                detail=detail,
                outcome=outcome,
                error_class="soft_error",
                legacy_text=f"⚠️ {label}: {outcome}",
            ),
        )
    return result


def _say(callback: ProgressCallback | None, message: str) -> None:
    emit_fn = _resolve_chat_agent_attr("emit_progress", emit_progress, _ORIG_EMIT_PROGRESS)
    emit_fn(callback, message)


def _clip_history_for_profile(
    hist: list[dict[str, str]],
    *,
    max_turns: int = 16,
    max_chars: int = 16000,
    max_assistant_chars: int = 2000,
) -> list[dict[str, str]]:
    """Trim conversation history by turn count and character budget for LLM calls."""
    if not hist or max_turns <= 0 or max_chars <= 0:
        return []
    has_artifact = _resolve_chat_agent_attr(
        "has_tool_call_artifact", has_tool_call_artifact, _ORIG_HAS_TOOL_CALL_ARTIFACT
    )
    strip_tags = _resolve_chat_agent_attr(
        "_strip_control_tags", _strip_control_tags, _ORIG_STRIP_CONTROL_TAGS
    )
    sliced = hist[-max_turns:]
    prepared: list[dict[str, str]] = []
    for item in sliced:
        role = str(item.get("role") or "user")
        content = str(item.get("content") or "")
        if role == "assistant":
            low_content = content.lower()
            if (
                has_artifact(content)
                or "<clarify" in low_content
                or "<quick_replies" in low_content
            ):
                content = strip_tags(content)
                if not content.strip():
                    continue
            if len(content) > max_assistant_chars:
                half = max(100, (max_assistant_chars - 24) // 2)
                content = f"{content[:half]}\n...[kortad]...\n{content[-half:]}"
        prepared.append({"role": role, "content": content})
    kept: list[dict[str, str]] = []
    total = 0
    for item in reversed(prepared):
        cost = len(item["content"])
        if kept and total + cost > max_chars:
            break
        kept.append(item)
        total += cost
    kept.reverse()
    return kept


_ORIG_KNOWN_TOOL_NAMES = known_tool_names
_ORIG_ITER_TOOL_JSON_SPANS = _iter_tool_json_spans
_ORIG_HAS_TOOL_CALL_ARTIFACT = has_tool_call_artifact
_ORIG_STRIP_TOOL_CALL_ARTIFACTS = strip_tool_call_artifacts
_ORIG_PARSE_TOOL_CALL = parse_tool_call
_ORIG_PARSE_TOOL_CALLS = parse_tool_calls
_ORIG_EMIT_PROGRESS = emit_progress
_ORIG_PROVENANCE = _provenance
_ORIG_INSPECT_RESEARCH_TOOL_OUTCOME = _inspect_research_tool_outcome
_ORIG_INSPECT_TOOL_OUTCOME = _inspect_tool_outcome
_ORIG_STRIP_CONTROL_TAGS = _strip_control_tags
_ORIG_EXTRACT_RESULT_TEXT = _extract_result_text
_ORIG_TIME = time

__all__ = [
    "_CONTROL_TAG_BLOCK_RE",
    "_CONTROL_TAG_STRIP_RE",
    "_HTTP_ERR_PREFIX_RE",
    "_HTTP_ERR_RE",
    "_SOFT_ERROR_PATTERNS",
    "_STREAM_CONTROL_TAG_ANY_RE",
    "_STREAM_CONTROL_TAG_PUSH_RE",
    "_STREAM_PREAMBLE_TAIL_RE",
    "_STREAM_PREAMBLE_TOKENS",
    "_STREAM_PREAMBLE_TO_RE",
    "_SafeTextStream",
    "_TOOL_CALL_RE",
    "_clip_history_for_profile",
    "_extract_result_text",
    "_inspect_research_tool_outcome",
    "_inspect_tool_outcome",
    "_parse_all_model_tool_calls",
    "_parse_model_tool_call",
    "_provenance",
    "_report_tool",
    "_say",
    "_strip_control_tags",
    "_strip_redundant_xml_tool_instructions",
]
