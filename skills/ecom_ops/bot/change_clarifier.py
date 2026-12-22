"""Pre-change clarification and ambiguity detection for Azom chat bots.

Detects ambiguous change requests (including references to screenshots or
annotations like "ringat in på bilden", vague UI/layout/code requests, or
missing targets/values), parses structured ``<clarify>{...}</clarify>`` blocks,
and renders scannable Swedish verification prompts with clickable options.

Clarification never writes files, executes mutations, or bypasses HITL/RBAC.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from ecom_ops.bot.seo_handlers import (
    SEO_INTENT_RE as _SEO_INTENT_RE,
)
from ecom_ops.bot.seo_handlers import (
    SEO_META_EDIT_RE as _SEO_META_EDIT_RE,
)
from ecom_ops.bot.wp_intents import (
    NEW_PAGE_CREATE_RE as _NEW_PAGE_CREATION_RE,
)
from ecom_ops.bot.wp_intents import (
    SITE_REFUSAL_RE as _SITE_REFUSAL_RE,
)
from ecom_ops.bot.wp_intents import (
    WP_CODE_FILE_RE as _CODE_FILE_RE,
)
from ecom_ops.research.clarifier import (
    RESEARCH_CLARIFY_CATEGORIES,
    is_research_clarify_category,
)

log = logging.getLogger(__name__)

MAX_CLARIFY_ROUNDS = 3
MAX_CLARIFY_OPTIONS = 4
CLARIFY_TTL_SECONDS = 12 * 3600
CLARIFY_CALLBACK_PREFIX = "clarify:"

_CLARIFY_RE = re.compile(r"<clarify>\s*(\{.*?\})\s*</clarify>", re.I | re.S)
_CLARIFY_TAG_ANY_RE = re.compile(r"</?clarify>", re.I)
_CLARIFY_BLOCK_RE = re.compile(r"<clarify>(.*?)</clarify>", re.I | re.S)
_FENCE_START_RE = re.compile(r"^\s*```(?:json)?\s*", re.I)
_FENCE_END_RE = re.compile(r"\s*```\s*$")

_VALID_MODES = frozenset({"options", "confirm"})
_VALID_DIALOG_KINDS = frozenset({"change", "research"})
VALID_CATEGORIES = frozenset(
    {
        "wp_visual",
        "wp_code",
        "page_content",
        "product",
        "site_settings",
        "order",
        "seo",
        "general_change",
        *RESEARCH_CLARIFY_CATEGORIES,
    }
)
_VALID_CATEGORIES = VALID_CATEGORIES
_OPTION_ID_RE = re.compile(r"^[a-z0-9_-]{1,12}$")

_TOOL_CALL_BLOCK_RE = re.compile(r"<(tool_calls?)>.*?</\1>", re.I | re.S)
_TOOL_CALL_TAG_RE = re.compile(r"</?tool_calls?>", re.I)
_QUICK_REPLIES_BLOCK_RE = re.compile(
    r"<\s*quick_replies\b[^>]*>.*?<\s*/\s*quick_replies\s*>", re.I | re.S
)
_QUICK_REPLIES_TAG_ANY_RE = re.compile(r"<\s*/?\s*quick_replies\b[^>]*>", re.I)
_CHANNEL_PREAMBLE_LINE_RE = re.compile(
    r"^(?:quicklich|commentary|analysis|assistant(?:commentary)?|to=[a-z0-9_.:-]+)\s*$",
    re.I,
)
_CHANNEL_PREAMBLE_INLINE_RE = re.compile(
    r"(?i)(?:^|\n)[ \t]*(?:quicklich|commentary|analysis|assistant(?:commentary)?|to=[a-z0-9_.:-]+)[ \t\r\n]*(?=$|(?:\{|\[|<\s*(?:tool_calls?|clarify|quick_replies)\b|```))",
)
_BARE_CHAT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "lookup_order",
        "list_recent_orders",
        "list_posts",
        "show_post",
        "propose_product_update",
        "propose_page_update",
        "propose_post_update",
        "propose_site_update",
        "propose_plugin_status",
        "web_search",
        "web_fetch_extract",
        "web_research_start",
        "web_research_status",
        "web_research_get",
    }
)


def known_tool_names() -> frozenset[str]:
    """Return all registered chat, research, and WP tool names."""
    names = set(_BARE_CHAT_TOOL_NAMES)
    try:
        from ecom_ops.research.tools import RESEARCH_TOOL_NAMES

        names.update(RESEARCH_TOOL_NAMES)
    except Exception as exc:
        log.debug("RESEARCH_TOOL_NAMES import skipped (%s)", type(exc).__name__)
    try:
        from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY

        names.update(TOOL_REGISTRY.keys())
    except Exception as exc:
        log.debug("TOOL_REGISTRY import skipped (%s)", type(exc).__name__)
    return frozenset(names)


def _iter_tool_json_spans(
    text: str,
    *,
    allowed_names: frozenset[str] | None = None,
) -> list[tuple[int, int, str, dict[str, Any]]]:
    """Locate bare or fenced JSON tool-call objects/arrays whose ``name`` is a registered tool."""
    raw = text or ""
    if not raw or "{" not in raw:
        return []
    known = allowed_names if allowed_names is not None else known_tool_names()
    decoder = json.JSONDecoder()
    spans: list[tuple[int, int, str, dict[str, Any]]] = []
    idx = 0
    n = len(raw)

    def _valid_item(obj: Any) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
            return None
        tool_name = obj["name"].strip()
        has_args = "arguments" in obj
        args = obj.get("arguments", {})
        if (
            tool_name in known
            and isinstance(args, dict)
            and (has_args or set(obj.keys()) <= {"name", "arguments"})
        ):
            return tool_name, dict(args)
        return None

    while idx < n:
        brace = raw.find("{", idx)
        bracket = raw.find("[", idx)
        if brace < 0 and bracket < 0:
            break
        if brace < 0:
            start = bracket
        elif bracket < 0:
            start = brace
        else:
            start = min(brace, bracket)
        try:
            payload, end_rel = decoder.raw_decode(raw[start:])
        except (json.JSONDecodeError, ValueError):
            idx = start + 1
            continue
        end = start + end_rel
        valid_items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(payload, list) and payload:
            for elem in payload:
                parsed = _valid_item(elem)
                if parsed is None:
                    valid_items = []
                    break
                valid_items.append(parsed)
        elif isinstance(payload, dict):
            parsed = _valid_item(payload)
            if parsed is not None:
                valid_items.append(parsed)
        if valid_items:
            span_start = start
            span_end = end
            # Expand to include an enclosing ```json ... ``` fence (or unclosed opening fence at EOF/stream tail).
            before = raw[:start]
            fence_open = re.search(r"```(?:json)?[ \t]*\r?\n?[ \t]*$", before, re.I)
            if fence_open:
                after = raw[end:]
                fence_close = re.match(r"[ \t]*\r?\n?[ \t]*```", after)
                if fence_close:
                    span_start = fence_open.start()
                    span_end = end + fence_close.end()
                elif not after.strip():
                    span_start = fence_open.start()
                    span_end = len(raw)
            for tool_name, args in valid_items:
                spans.append((span_start, span_end, tool_name, args))
            idx = span_end
            continue
        idx = start + 1
    return spans


def extract_bare_tool_calls(
    text: str,
    *,
    allowed_names: frozenset[str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Extract all ``<tool_call>`` / ``<tool_calls>``, fenced, and bare JSON calls."""
    raw = text or ""
    if not raw:
        return []
    known = allowed_names if allowed_names is not None else known_tool_names()
    decoder = json.JSONDecoder()
    found: list[tuple[int, str, dict[str, Any]]] = []
    covered: list[tuple[int, int]] = []
    for match in re.finditer(r"(?is)<(tool_calls?)\b[^>]*>(.*?)</\1>", raw):
        inner = match.group(2)
        if re.search(r"<tool_calls?\b", inner, re.I):
            inner = inner[inner.lower().rfind("<tool_call") :]
            inner = inner[inner.find(">") + 1 :] if ">" in inner else inner
        block = inner.strip()
        block = _FENCE_START_RE.sub("", block)
        block = _FENCE_END_RE.sub("", block).strip()
        if not block or block[0] not in "{[":
            continue
        try:
            payload, _ = decoder.raw_decode(block, idx=0)
        except (json.JSONDecodeError, ValueError):
            continue
        items = payload if isinstance(payload, list) else [payload]
        matched_any = False
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            tool_name = item["name"].strip()
            args = item.get("arguments", {})
            if tool_name in known and isinstance(args, dict):
                found.append((match.start(), tool_name, dict(args)))
                matched_any = True
        if matched_any:
            covered.append((match.start(), match.end()))

    for span_start, span_end, tool_name, args in _iter_tool_json_spans(raw, allowed_names=known):
        if any(c_start <= span_start and span_end <= c_end for c_start, c_end in covered):
            continue
        found.append((span_start, tool_name, args))

    found.sort(key=lambda item: item[0])
    return [(name, args) for _pos, name, args in found]


def has_tool_call_artifact(
    text: str,
    *,
    allowed_names: frozenset[str] | None = None,
) -> bool:
    """Return True if ``text`` contains ``<tool_call>`` or bare/fenced registered tool JSON."""
    raw = text or ""
    if not raw:
        return False
    if _TOOL_CALL_TAG_RE.search(raw):
        return True
    return bool(_iter_tool_json_spans(raw, allowed_names=allowed_names))


def strip_tool_call_artifacts(
    text: str,
    *,
    allowed_names: frozenset[str] | None = None,
) -> str:
    """Remove ``<tool_call>`` blocks, bare/fenced tool JSON, and channel preambles."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = _TOOL_CALL_BLOCK_RE.sub("", raw)
    cleaned = _TOOL_CALL_TAG_RE.sub("", cleaned)
    spans = _iter_tool_json_spans(cleaned, allowed_names=allowed_names)
    had_tool_or_clarify = (
        bool(spans)
        or (cleaned != raw)
        or bool(_CLARIFY_TAG_ANY_RE.search(raw))
        or bool(_QUICK_REPLIES_TAG_ANY_RE.search(raw))
    )
    if spans:
        parts: list[str] = []
        cursor = 0
        for s_start, s_end, _name, _args in spans:
            prefix = cleaned[cursor:s_start]
            # Strip trailing inline channel preamble immediately before the JSON block.
            prefix = re.sub(
                r"(?i)(?:^|\n)[ \t]*(?:quicklich|commentary|analysis|assistant(?:commentary)?|to=[a-z0-9_.:-]+)[ \t]*$",
                "",
                prefix,
            )
            parts.append(prefix)
            cursor = s_end
        parts.append(cleaned[cursor:])
        cleaned = "".join(parts)
    if had_tool_or_clarify:
        cleaned = _CHANNEL_PREAMBLE_INLINE_RE.sub("", cleaned)
        lines = [
            ln
            for ln in cleaned.splitlines()
            if not _CHANNEL_PREAMBLE_LINE_RE.match(ln.strip())
        ]
        cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()
_AUTH_SECRET_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_KEY_SECRET_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{6,}|"
    r"xai-[A-Za-z0-9_-]{6,}|"
    r"AIza[0-9A-Za-z_-]{8,}|"
    r"ghp_[A-Za-z0-9]{10,}|"
    r"xox[baprs]-[A-Za-z0-9-]{8,}"
    r")\b"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|access_token|refresh_token|id_token|api_key|apikey|secret|"
    r"password|authorization|code_verifier)\s*[=:]\s*\S+"
)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

CLARIFY_PROTOCOL_GUIDE = (
    "Förtydligande före ändring (<clarify>): När en ändringsbegäran är tvetydig, "
    "hänvisar till en skärmdump/bild eller markering (t.ex. 'ringat in på bilden'), "
    "gäller visuell design/layout utan exakt CSS/fil-diff, saknar mål-ID/fil eller "
    "saknar tydligt målvärde, fråga användaren kort innan du börjar ändra eller öppnar "
    "arbetsytor. Svara då med exakt ett block:\n"
    '<clarify>{"mode":"options","category":"wp_visual","target_summary":"...",'
    '"understanding":"Kort tolkning","question":"Fokuserad motfråga",'
    '"plan_steps":["Steg 1"],"options":[{"id":"1","label":"Kort val",'
    '"summary":"Vad valet innebär","action_hint":"Tekniskt spår","recommended":true}]}'
    "</clarify>\n"
    "Regler: mode='options' kräver 2–4 alternativ (högst 1 recommended=true); "
    "mode='confirm' används med 0–4 alternativ för slutlig bekräftelse. "
    f"Högst {MAX_CLARIFY_ROUNDS} rundor. "
    "Hoppa över <clarify> vid rena läsfrågor, hälsningar, slash-kommandon, "
    "tydliga skrivningar (t.ex. 'sätt order 1001 till completed', "
    "'ändra produkt 501 pris till 999', 'ändra sidan 2 titel till Kontakt', "
    "'ändra sajttitel till Butiken', 'aktivera plugin akismet') samt "
    "förankrade uppföljningsjusteringar, renderingar eller buggfixar på ett aktivt wr-*-förslag "
    "(t.ex. 'gör knappen större', 'byt till mörkblå', 'ta bort ramen', "
    "'rendera och visa screenshots', 'kundvagnsikonen är intryckt — fixa det'). "
    "När användaren redan har angett tydliga sidkrav för en ny sida/tacksida, gå direkt "
    "vidare till att bygga och förhandsvisa i wr-* med riktiga katalogprodukter + "
    "syntetisk zero-PII exempeldata utan onödiga extra rundor. "
    "När mål-URL/ID/fil är känt i wr-*, starta verktyg direkt utan extra bekräftelse. "
    "När <clarify> skickas för en WP-/visuell ändring, behåll alltid kända "
    "site_id, plan_id, path och focus_selector i target_summary och action_hint "
    "så att nästa runda aldrig tappar kontext. "
    "Förtydligande utför aldrig skrivningar och ersätter aldrig bekräftelseknappar "
    "(proposal:yes / wpfile:stage / wpreview:stage) eller RBAC."
)


_MOJIBAKE_MARKERS: tuple[str, ...] = (
    "Ã¤",
    "Ã¥",
    "Ã¶",
    "Ã„",
    "Ã…",
    "Ã–",
    "Ã©",
    "Ã¼",
    "Ã¸",
    "Ã¦",
    "Â·",
    "Â ",
)


def _repair_mojibake(text: str) -> str:
    """Repair double-encoded UTF-8 (UTF-8 decoded as Latin-1) when safe."""
    if not text or not any(marker in text for marker in _MOJIBAKE_MARKERS):
        return text
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _scrub_text(value: Any, *, max_len: int, single_line: bool = False) -> str:
    """Scrub tool-call tags, bare tool JSON, secret tokens, and control chars, then cap length."""
    raw = str(value or "")
    if not raw:
        return ""
    raw = _repair_mojibake(raw)
    cleaned = strip_tool_call_artifacts(raw)
    cleaned = _CLARIFY_BLOCK_RE.sub("", cleaned)
    cleaned = _CLARIFY_TAG_ANY_RE.sub("", cleaned)
    cleaned = _QUICK_REPLIES_BLOCK_RE.sub("", cleaned)
    cleaned = _QUICK_REPLIES_TAG_ANY_RE.sub("", cleaned)
    cleaned = _AUTH_SECRET_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _KEY_SECRET_RE.sub("[REDACTED]", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _CTRL_CHARS_RE.sub(" ", cleaned)
    if single_line:
        cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    else:
        lines = [" ".join(line.split()) for line in cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        cleaned = "\n".join(lines).strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


_RECOMMENDED_PREFIX_RE = re.compile(r"^(?:[⭐★]\s*)+")
_RECOMMENDED_TAG_EDGE_RE = re.compile(
    r"(?:^[\(\[]\s*(?:recommended|rekommenderat|rekommenderad)\s*[\)\]]\s*"
    r"|\s*[\(\[]\s*(?:recommended|rekommenderat|rekommenderad)\s*[\)\]]$)",
    re.I,
)
_RECOMMENDED_KEYS: tuple[str, ...] = ("recommended", "rekommenderat", "rekommenderad")
_TRUTHY_FLAG_STRINGS = frozenset(
    {"true", "1", "yes", "ja", "y", "j", "recommended", "rekommenderat", "rekommenderad"}
)
_FALSY_FLAG_STRINGS = frozenset({"false", "0", "no", "nej", "n", ""})


def _strip_recommended_markers(raw_label: str) -> tuple[str, bool]:
    """Strip leading star prefixes and Swedish/English ``(recommended)`` tags from an option label."""
    label = " ".join((raw_label or "").split())
    had_marker = False
    while label:
        next_label = _RECOMMENDED_PREFIX_RE.sub("", label).strip()
        next_label = _RECOMMENDED_TAG_EDGE_RE.sub("", next_label).strip()
        if next_label == label:
            break
        had_marker = True
        label = next_label
    return label, had_marker


def _parse_recommended_flag(raw: dict[str, Any], *, had_marker: bool) -> bool:
    """Resolve recommendation boolean consistently across English/Swedish keys and label markers."""
    for key in _RECOMMENDED_KEYS:
        if key in raw and raw[key] is not None:
            val = raw[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                norm = val.strip().lower()
                if norm in _TRUTHY_FLAG_STRINGS:
                    return True
                if norm in _FALSY_FLAG_STRINGS:
                    return False
            return bool(val)
    return had_marker


def _sanitize_option_id(raw_id: Any, fallback_index: int) -> str:
    token = re.sub(r"[^a-z0-9_-]+", "", str(raw_id or "").strip().lower())[:12]
    if token and _OPTION_ID_RE.fullmatch(token):
        return token
    return str(fallback_index)


@dataclass
class ClarificationOption:
    """Single clickable clarification choice."""

    id: str
    label: str
    summary: str
    action_hint: str = ""
    recommended: bool = False

    def __post_init__(self) -> None:
        self.id = _sanitize_option_id(self.id, 1)
        scrubbed_label = _scrub_text(self.label, max_len=120, single_line=True)
        clean_label, had_marker = _strip_recommended_markers(scrubbed_label)
        self.label = clean_label[:44].rstrip()
        self.summary = _scrub_text(self.summary, max_len=240, single_line=True)
        self.action_hint = _scrub_text(self.action_hint, max_len=400, single_line=True)
        self.recommended = bool(self.recommended) or had_marker

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "summary": self.summary,
            "action_hint": self.action_hint,
            "recommended": self.recommended,
        }

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any] | ClarificationOption | None, *, fallback_index: int = 1
    ) -> ClarificationOption | None:
        if isinstance(raw, cls):
            if not raw.label:
                return None
            return cls(
                id=_sanitize_option_id(raw.id, fallback_index),
                label=raw.label,
                summary=raw.summary or raw.label,
                action_hint=raw.action_hint,
                recommended=raw.recommended,
            )
        if not isinstance(raw, dict):
            return None
        scrubbed_label = _scrub_text(
            raw.get("label") or raw.get("title") or "", max_len=120, single_line=True
        )
        clean_label, had_marker = _strip_recommended_markers(scrubbed_label)
        label = clean_label[:44].rstrip()
        if not label:
            return None
        summary = _scrub_text(raw.get("summary") or raw.get("description") or label, max_len=240, single_line=True)
        action_hint = _scrub_text(raw.get("action_hint") or raw.get("hint") or "", max_len=400, single_line=True)
        opt_id = _sanitize_option_id(raw.get("id") or "", fallback_index)
        recommended = _parse_recommended_flag(raw, had_marker=had_marker)
        return cls(
            id=opt_id,
            label=label,
            summary=summary or label,
            action_hint=action_hint,
            recommended=recommended,
        )


def _scrub_spec_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= 3:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_text(value, max_len=240, single_line=True)
    if isinstance(value, (list, tuple)):
        out: list[Any] = []
        for item in value[:12]:
            cleaned = _scrub_spec_value(item, depth=depth + 1)
            if cleaned is not None and cleaned != "":
                out.append(cleaned)
        return out
    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 16:
                break
            key = _scrub_text(k, max_len=40, single_line=True)
            if not key:
                continue
            cleaned = _scrub_spec_value(v, depth=depth + 1)
            if cleaned is not None:
                out_dict[key] = cleaned
        return out_dict
    return _scrub_text(value, max_len=240, single_line=True)


def _scrub_spec(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    cleaned = _scrub_spec_value(raw, depth=0)
    return cleaned if isinstance(cleaned, dict) else {}


def _normalize_options(
    raw_options: Any, *, max_label_len: int = 44, reserve_recommended_prefix: int = 0
) -> tuple[ClarificationOption, ...]:
    if not raw_options:
        return ()
    parsed: list[ClarificationOption] = []
    for idx, item in enumerate(raw_options, start=1):
        opt = ClarificationOption.from_dict(item, fallback_index=idx)
        if opt is not None:
            effective_max = (
                max(1, max_label_len - reserve_recommended_prefix)
                if (opt.recommended and reserve_recommended_prefix > 0)
                else max_label_len
            )
            if len(opt.label) > effective_max:
                opt = ClarificationOption(
                    id=opt.id,
                    label=opt.label[:effective_max].rstrip() or opt.id,
                    summary=opt.summary,
                    action_hint=opt.action_hint,
                    recommended=opt.recommended,
                )
            parsed.append(opt)
    if not parsed:
        return ()
    # Ensure at most one recommended=True, placed first (preserving relative order).
    seen_rec = False
    deduped_rec: list[ClarificationOption] = []
    for opt in parsed:
        is_rec = bool(opt.recommended) and not seen_rec
        if is_rec:
            seen_rec = True
        deduped_rec.append(
            ClarificationOption(
                id=opt.id,
                label=opt.label,
                summary=opt.summary,
                action_hint=opt.action_hint,
                recommended=is_rec,
            )
        )
    deduped_rec.sort(key=lambda o: not o.recommended)
    capped = deduped_rec[:MAX_CLARIFY_OPTIONS]
    # Ensure option IDs are unique within this proposal.
    used_ids: set[str] = set()
    unique: list[ClarificationOption] = []
    for idx, opt in enumerate(capped, start=1):
        cid = opt.id
        if cid in used_ids:
            cid = str(idx)
            if cid in used_ids:
                for cand in ("1", "2", "3", "4"):
                    if cand not in used_ids:
                        cid = cand
                        break
        used_ids.add(cid)
        unique.append(
            ClarificationOption(
                id=cid,
                label=opt.label,
                summary=opt.summary,
                action_hint=opt.action_hint,
                recommended=opt.recommended,
            )
        )
    return tuple(unique)


@dataclass
class ClarificationProposal:
    """Structured pre-change or pre-research verification question and selectable options."""

    understanding: str
    question: str
    options: tuple[ClarificationOption, ...] = ()
    plan_steps: tuple[str, ...] = ()
    mode: str = "options"
    category: str = "general_change"
    original_request: str = ""
    target_summary: str = ""
    round_num: int = 1
    source: str = "model"
    dialog_kind: Literal["change", "research"] = "change"
    spec: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.understanding = _scrub_text(self.understanding, max_len=500, single_line=False)
        self.question = _scrub_text(self.question, max_len=500, single_line=False)
        self.original_request = _scrub_text(self.original_request, max_len=1000, single_line=False)
        self.target_summary = _scrub_text(self.target_summary, max_len=200, single_line=True)
        mode_norm = str(self.mode or "options").strip().lower()
        self.mode = mode_norm if mode_norm in _VALID_MODES else "options"
        cat_norm = str(self.category or "").strip().lower()
        kind_norm = str(self.dialog_kind or "change").strip().lower()
        if is_research_clarify_category(cat_norm):
            self.dialog_kind = "research"
        elif kind_norm == "research":
            self.dialog_kind = "research"
        else:
            self.dialog_kind = "change"
        if cat_norm in _VALID_CATEGORIES:
            self.category = cat_norm
        elif self.dialog_kind == "research":
            self.category = "research_general"
        else:
            self.category = "general_change"
        try:
            rnum = int(self.round_num or 1)
        except (TypeError, ValueError):
            rnum = 1
        self.round_num = max(1, rnum)
        self.source = _scrub_text(self.source or "model", max_len=32, single_line=True) or "model"
        self.spec = _scrub_spec(self.spec)
        steps: list[str] = []
        for s in (self.plan_steps or ())[:5]:
            cleaned = _scrub_text(s, max_len=200, single_line=True)
            if cleaned:
                steps.append(cleaned)
        self.plan_steps = tuple(steps)
        max_label_len = 20 if self.dialog_kind == "research" else 44
        self.options = _normalize_options(
            self.options,
            max_label_len=max_label_len,
            reserve_recommended_prefix=2 if self.dialog_kind == "research" else 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "understanding": self.understanding,
            "question": self.question,
            "options": [opt.to_dict() for opt in self.options],
            "plan_steps": list(self.plan_steps),
            "mode": self.mode,
            "category": self.category,
            "original_request": self.original_request,
            "target_summary": self.target_summary,
            "round_num": self.round_num,
            "source": self.source,
            "dialog_kind": self.dialog_kind,
            "spec": dict(self.spec),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ClarificationProposal | None:
        if not isinstance(raw, dict):
            return None
        understanding = _scrub_text(raw.get("understanding") or "", max_len=500, single_line=False)
        question = _scrub_text(raw.get("question") or "", max_len=500, single_line=False)
        if not understanding or not question:
            return None
        mode = str(raw.get("mode") or "options").strip().lower()
        if mode not in _VALID_MODES:
            mode = "options"
        raw_cat = str(raw.get("category") or "general_change").strip().lower()
        raw_kind = str(raw.get("dialog_kind") or "change").strip().lower()
        dialog_kind: Literal["change", "research"] = (
            "research"
            if (raw_kind == "research" or is_research_clarify_category(raw_cat))
            else "change"
        )
        max_label_len = 20 if dialog_kind == "research" else 44
        options = _normalize_options(
            raw.get("options") or (),
            max_label_len=max_label_len,
            reserve_recommended_prefix=2 if dialog_kind == "research" else 0,
        )
        if mode == "options" and len(options) < 2:
            return None
        steps_raw = raw.get("plan_steps")
        steps = tuple(steps_raw) if isinstance(steps_raw, (list, tuple)) else ()
        raw_spec = raw.get("spec")
        return cls(
            understanding=understanding,
            question=question,
            options=options,
            plan_steps=steps,
            mode=mode,
            category=raw_cat or ("research_general" if dialog_kind == "research" else "general_change"),
            original_request=str(raw.get("original_request") or ""),
            target_summary=str(raw.get("target_summary") or ""),
            round_num=raw.get("round_num", 1),
            source=str(raw.get("source") or "model"),
            dialog_kind=dialog_kind,
            spec=dict(raw_spec) if isinstance(raw_spec, dict) else {},
        )


@dataclass
class ChangeAssessment:
    """Result of heuristic ambiguity assessment on an inbound user message."""

    is_change_request: bool
    is_ambiguous: bool
    category: str
    reasons: tuple[str, ...]
    mentions_screenshot_or_annotation: bool


def has_clarify_tag(text: str) -> bool:
    """Return True if ``text`` contains any ``<clarify>`` or ``</clarify>`` tag."""
    return bool(_CLARIFY_TAG_ANY_RE.search(text or ""))


def strip_clarify_tags(text: str) -> str:
    """Remove ``<clarify>...</clarify>`` blocks, tool-call JSON/preambles, and stray tags."""
    raw = text or ""
    if not raw:
        return ""
    cleaned = _CLARIFY_BLOCK_RE.sub("", raw)
    cleaned = _CLARIFY_TAG_ANY_RE.sub("", cleaned)
    cleaned = strip_tool_call_artifacts(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def parse_clarify_block(
    content: str, *, original_request: str = "", round_num: int = 1
) -> ClarificationProposal | None:
    """Parse ``<clarify>{...}</clarify>`` into a validated ``ClarificationProposal``."""
    raw = content or ""
    if not raw:
        return None
    match = _CLARIFY_RE.search(raw)
    json_str = match.group(1) if match else ""
    if not json_str:
        block_match = _CLARIFY_BLOCK_RE.search(raw)
        if not block_match:
            return None
        inner = block_match.group(1).strip()
        inner = _FENCE_START_RE.sub("", inner)
        inner = _FENCE_END_RE.sub("", inner).strip()
        inner = re.sub(
            r"(?i)^(?:quicklich|commentary|analysis|assistant(?:commentary)?|to=[a-z0-9_.:-]+)\s*",
            "",
            inner,
        ).strip()
        rematch = _CLARIFY_RE.search(f"<clarify>{inner}</clarify>")
        if not rematch:
            return None
        json_str = rematch.group(1)

    try:
        payload = json.loads(json_str)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    understanding = _scrub_text(payload.get("understanding") or "", max_len=500, single_line=False)
    question = _scrub_text(payload.get("question") or "", max_len=500, single_line=False)
    if not understanding or not question:
        return None

    mode = str(payload.get("mode") or "options").strip().lower()
    if mode not in _VALID_MODES:
        mode = "options"

    raw_cat = str(payload.get("category") or "").strip().lower()
    raw_kind = str(payload.get("dialog_kind") or "change").strip().lower()
    dialog_kind: Literal["change", "research"] = (
        "research"
        if (raw_kind == "research" or is_research_clarify_category(raw_cat))
        else "change"
    )
    category = (
        raw_cat
        if raw_cat in _VALID_CATEGORIES
        else ("research_general" if dialog_kind == "research" else "general_change")
    )

    max_label_len = 20 if dialog_kind == "research" else 44
    options = _normalize_options(
        payload.get("options") or (),
        max_label_len=max_label_len,
        reserve_recommended_prefix=2 if dialog_kind == "research" else 0,
    )
    if mode == "options" and not (2 <= len(options) <= MAX_CLARIFY_OPTIONS):
        return None

    steps_raw = payload.get("plan_steps")
    steps = tuple(steps_raw) if isinstance(steps_raw, (list, tuple)) else ()
    orig = original_request or str(payload.get("original_request") or "")
    raw_spec = payload.get("spec")
    return ClarificationProposal(
        understanding=understanding,
        question=question,
        options=options,
        plan_steps=steps,
        mode=mode,
        category=category,
        original_request=orig,
        target_summary=str(payload.get("target_summary") or ""),
        round_num=round_num,
        source=str(payload.get("source") or "model"),
        dialog_kind=dialog_kind,
        spec=dict(raw_spec) if isinstance(raw_spec, dict) else {},
    )


# ---------------------------------------------------------------------------
# Ambiguity detection heuristics
# ---------------------------------------------------------------------------

_SHORT_ACK_RE = re.compile(
    r"^\s*(?:"
    r"hej+|tjena|hall[åa]|tja|god\s+(?:morgon|dag|kv[äa]ll)|"
    r"tack(?:ar)?(?:\s+s[åa]\s+mycket)?|ok(?:ej)?|fine|yes|no|"
    r"ja+|japp|jo|nej+|n[äa]|status|l[äa]ge(?:t)?|"
    r"hur\s+[äa]r\s+det|bra|perfekt|toppen|kanon|absolut|"
    r"st[äa]mmer|k[öo]r|avbryt|skippa|gl[öo]m\s+det|"
    r"#?\d{1,12}"
    r")\s*[.!?🙏👍👌✅✖️]*\s*$",
    re.I,
)

_EXPLICIT_CHANGE_VERB_RE = re.compile(
    r"\b(?:"
    r"[äa]ndra|uppdatera|byt|byta|justera|fixa|g[öo]r\s+om|g[öo]r\s+s[åa]|"
    r"l[äa]gg\s+till|l[äa]gga\s+till|ta\s+bort|flytta|d[öo]lj|g[öo]m|"
    r"designa|styla|f[öo]rb[äa]ttra|f[öo]rstora|f[öo]rminska|centrera|skriv\s+om|"
    r"bygg(?:a)?|skapa|s[äa]tt|markera|aktivera|inaktivera|avaktivera|deaktivera|sl[åa]\s+p[åa]|sl[åa]\s+av|st[äa]ng\s+av|"
    r"redigera|refaktorera|patcha|generera|"
    r"change|update|modify|edit|adjust|fix|redesign|move|hide|remove|add|resize|center|rewrite|build|create|set|enable|disable|style"
    r")\b",
    re.I,
)

_SOFT_CHANGE_INTENT_RE = re.compile(
    r"\b(?:"
    r"g[öo]r\s+(?:den|det|knappen|rubriken|texten|br[öo]dtexten|sektionen|hj[äa]lpsektionen|sidan|headern|footern|menyn|layouten)\s+\w+|"
    r"vill\s+(?:ha|att)\s+.{1,60}\b(?:st[öo]rre|mindre|r[öo]d|bl[åa]|gr[öo]n|svart|vit|centrerad|bort|dold|snyggare|b[äa]ttre|tydligare|kortare)|"
    r"ska\s+(?:bort|d[öo]ljas|flyttas|[äa]ndras|uppdateras|vara\s+(?:st[öo]rre|mindre|centrerad|kortare))|"
    r"beh[öo]ver\s+(?:[äa]ndras|fixas|uppdateras|justeras|f[öo]rb[äa]ttras)"
    r")\b",
    re.I,
)

_READ_ONLY_QUERY_RE = re.compile(
    r"\b(?:"
    r"visa|lista|kolla|h[äa]mta|s[öo]k|leta|vad\s+[äa]r|vad\s+heter|hur\s+m[åa]nga|"
    r"hur\s+g[åa]r|hur\s+m[åa]r|granska|vilket\s+tema|vilka\s+plugins|status\s+p[åa]|"
    r"analysera|kontrollera|inspektera|j[äa]mf[öo]r|"
    r"show|list|check|what\s+is|how\s+many|inspect|review|audit"
    r")\b",
    re.I,
)

_SCREENSHOT_ANNOTATION_RE = re.compile(
    r"\b(?:"
    r"print|printscreen|print\s+screen|sk[äa]rmdump(?:en)?|sk[äa]rmbild(?:en)?|"
    r"screenshot(?:en|et|s)?|bild(?:en)?|p[åa]\s+bilden|"
    r"ringat(?:\s+in)?|inringa(?:t|d|de)?|"
    r"markerat|markerad|markering(?:en)?|"
    r"r[öo]d(?:a)?\s+(?:ring|pil|markering)|pil(?:en)?"
    r")\b",
    re.I,
)
_MEDIA_SEO_EXEMPT_RE = re.compile(
    r"\b(?:bild-?seo|image\s+seo|alt-?text\w*|produktbild\w*\s+alt|mediabibliotek\w*)\b",
    re.I,
)
_SEO_DRAFT_OR_AUDIT_RE = re.compile(
    r"\b(?:"
    r"seo-?(?:audit|analys|genomg[åa]ng|strategi\w*|kampanj\w*)|"
    r"seo\s+(?:audit|strategy|campaign)|"
    r"l[äa]nkpaket\w*|l[äa]nkbygge|link\s+package|link\s+building|"
    r"s[öo]kords(?:analys|strategi)|nyckelordsanalys|klusterstrategi|"
    r"kannibaliser\w*|cannibalization|internl[äa]nk\w*|orphan\s+pages?"
    r")\b",
    re.I,
)

_VAGUE_WORDS_RE = re.compile(
    r"\b(?:"
    r"h[äa]r|d[äa]r|den\s+h[äa]r|det\s+h[äa]r|detta|"
    r"snyggare|b[äa]ttre|tydligare|lite|typ|n[åa]got|"
    r"modernare|st[öo]rre|mindre|fixa|fr[äa]schare|finare|proffsigare"
    r")\b",
    re.I,
)

_VISUAL_DESIGN_RE = re.compile(
    r"\b(?:"
    r"layout(?:en)?|design(?:en)?|utseende(?:t)?|visuell(?:t|a)?|"
    r"f[äa]rg(?:en|er|erna)?|r[öo]d(?:a|t)?|bl[åa](?:tt)?|m[öo]rkbl[åa](?:tt)?|ljusbl[åa](?:tt)?|"
    r"gr[öo]n(?:a|t)?|svart(?:a)?|vit(?:a|t)?|gr[åa](?:tt)?|gul(?:a|t)?|orange|lila|rosa|"
    r"knapp(?:en|ar|arna)?|k[öo]pknapp(?:en|ar|arna)?|meny(?:n)?|navigering(?:en)?|navbar|"
    r"header(?:n)?|footer(?:n)?|hero(?:n)?|banner(?:n)?|sektion(?:en)?|"
    r"kolumn(?:er)?|marginal(?:en|er|erna)?|padding|margin|ram(?:en|ar|arna)?|kant(?:en|er)?|"
    r"hover|rundad(?:e)?|h[öo]rn(?:en)?|skugga(?:n)?|bredd(?:en)?|h[öo]jd(?:en)?|avst[åa]nd(?:et)?|"
    r"kompakt|typsnitt|font(?:en)?|rubrikstorlek|logga(?:n)?|logo(?:n)?|"
    r"ikon(?:en|er|erna)?|kundvagnsikon(?:en)?|[öo]verlapp\w*|intryckt|"
    r"f[öo]rslag(?:et|en)?|sandl[åa]da(?:n)?|sandbox|f[öo]rhandsvisning(?:en)?|"
    r"mobilvy(?:n)?|desktop(?:vy)?|responsiv(?:t|a)?|sidebar|widget|kort(?:en)?|rutn[äa]t|grid|"
    r"centrera|styla|designa|f[öo]rstora|f[öo]rminska|flytta|d[öo]lj"
    r")\b",
    re.I,
)

_VISUAL_DEFECT_FOLLOWUP_RE = re.compile(
    r"\b(?:"
    r"[öo]verlapp\w*|intryckt|krockar|snett|trasig(?:t|a)?|"
    r"f[öo]r\s+(?:stor|stort|liten|litet|bred|smal|tr[åa]ng|t[äa]t)"
    r")\b",
    re.I,
)

_SWITCH_TARGET_RE = re.compile(
    r"\b(?:"
    r"n[åa]got\s+annat|annan\s+(?:sida|produkt|order)|annat\s+inl[äa]gg|"
    r"helt\s+nytt|nytt\s+[äa]rende"
    r")\b",
    re.I,
)

_POST_ONLY_RE = re.compile(r"\b(?:inl[äa]gg(?:et|en)?|blogginl[äa]gg(?:et)?)\b", re.I)

_ANCHORED_UI_CUE_RE = re.compile(
    r"\b(?:"
    r"knapp(?:en|ar|arna)?|k[öo]pknapp(?:en|ar|arna)?|ikon(?:en|er|erna)?|kundvagnsikon(?:en)?|"
    r"ram(?:en|ar|arna)?|marginal(?:en|er|erna)?|padding|margin|hover|"
    r"f[äa]rg(?:en|er|erna)?|r[öo]d(?:a|t)?|bl[åa](?:tt)?|m[öo]rkbl[åa](?:tt)?|ljusbl[åa](?:tt)?|"
    r"gr[öo]n(?:a|t)?|svart(?:a)?|vit(?:a|t)?|gr[åa](?:tt)?|"
    r"typsnitt|font(?:en)?|rubrik(?:en)?|text(?:en)?|storlek(?:en)?|st[öo]rre|mindre|"
    r"rundad(?:e)?|h[öo]rn(?:en)?|bredd(?:en)?|h[öo]jd(?:en)?|kompakt|"
    r"layout(?:en)?|design(?:en)?|css|style\.css|"
    r"f[öo]rslag(?:et|en)?|f[öo]rhandsvisning(?:en|ar)?|sandl[åa]da(?:n)?|sandbox|"
    r"rendera|preview|screenshot(?:s)?|sk[äa]rmdump(?:ar|en)?|"
    r"[öo]verlapp\w*|intryckt|wr-[a-f0-9]{4,12}|"
    r"denna|den\s+h[äa]r|det\s+h[äa]r|dessa|"
    r"footer(?:n)?|sidfot(?:en)?|header(?:n)?|sidhuvud(?:et)?|"
    r"meny(?:n)?|navigation(?:en)?|l[äa]nk(?:en|ar|arna)?|sektion(?:en)?|kolumn(?:en)?|"
    r"ta\s+bort|radera|rensa|fixa|[äa]ndra|byt"
    r")\b",
    re.I,
)
_EXPLICIT_DELETE_VERB_RE = re.compile(
    r"\b(?:ta\s+bort|radera|plocka\s+bort|rensa\s+bort|remove|delete)\b",
    re.I,
)
_QUOTED_TARGET_RE = re.compile(r'["\'”«»“]([^"\'”«»“]{1,80})["\'”«»“]')
_EXPLICIT_ELEMENT_LOCATION_RE = re.compile(
    r"\b(?:l[äa]nk(?:en|ar)?|menypost(?:en)?|rubrik(?:en)?|knapp(?:en)?|text(?:en)?|kolumn(?:en)?)\b"
    r".{0,80}\b(?:footer(?:n)?|sidfot(?:en)?|header(?:n)?|sidhuvud(?:et)?|meny(?:n)?|navigation(?:en)?|navigering(?:en)?|navbar)\b",
    re.I,
)

_EXPLICIT_FILE_PATH_RE = re.compile(
    r"\b[a-z0-9_./-]+\.(?:php|css|scss|js|json|html)\b",
    re.I,
)
_EXPLICIT_URL_OR_PATH_RE = re.compile(
    r"(?:https?://[^\s/]+/[^\s]+|"
    r"(?<!\w)/(?:product-category|product|shop|produkt-kategori|produkt|butik|category|page)/[a-z0-9_./-]+)",
    re.I,
)
_EXPLICIT_OBJECT_ID_RE = re.compile(
    r"(?:#\d{1,12}\b|"
    r"\b(?:wr|fe)-[a-f0-9]{12}\b|"
    r"\b(?:order|ordernr|produkt|product|sida|page|post|inl[äa]gg|id)\s*#?\d{1,12}\b)",
    re.I,
)


def has_explicit_clarify_target(text: str) -> bool:
    """Return True when user text names an explicit URL, WP/Woo path, file path, plan ID, or object ID."""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(
        _EXPLICIT_URL_OR_PATH_RE.search(raw)
        or _EXPLICIT_FILE_PATH_RE.search(raw)
        or _EXPLICIT_OBJECT_ID_RE.search(raw)
    )
_EXACT_CSS_OR_DIFF_RE = re.compile(
    r"(?:"
    r"[.#][a-z0-9_-]+\s*\{[^}]+\}|"
    r"\b[a-z-]+\s*:\s*[^;{}]{1,60};|"
    r"\brad\s+\d+\b|"
    r"@@\s*-\d+|"
    r"```"
    r")",
    re.I,
)

_ORDER_WORD_RE = re.compile(r"\b(?:order(?:nr|nummer)?|best[äa]llning(?:en)?)\b", re.I)
_PRODUCT_WORD_RE = re.compile(
    r"\b(?:produkt(?:en|er|beskrivning)?|product|lagerstatus|lagersaldo|lagret|lager|pris(?:et)?|sku)\b",
    re.I,
)
_SITE_SETTINGS_WORD_RE = re.compile(
    r"\b(?:sajttitel|sajtens\s+titel|webbplatsens\s+titel|tagline(?:n)?|undertitel(?:n)?|"
    r"sajtbeskrivning(?:en)?|webbplatsens\s+beskrivning|inst[äa]llning(?:ar)?)\b|"
    r"\b(?:aktivera|inaktivera|avaktivera|deaktivera|sl[åa]\s+p[åa]|sl[åa]\s+av|st[äa]ng\s+av)\s+"
    r"(?:plugin(?:et)?|till[äa]gget?)\b",
    re.I,
)
_SITE_GLOBAL_FIELD_RE = re.compile(
    r"\b(?:sajttitel|sajtens\s+titel|webbplatsens\s+titel|tagline(?:n)?|undertitel(?:n)?|"
    r"sajtbeskrivning(?:en)?|webbplatsens\s+beskrivning)\b",
    re.I,
)
_PLUGIN_ACTION_WITH_ID_RE = re.compile(
    r"\b(?:aktivera|inaktivera|avaktivera|deaktivera|sl[åa]\s+p[åa]|sl[åa]\s+av|st[äa]ng\s+av)\s+"
    r"(?:plugin(?:et)?|till[äa]gget?)\s+[a-z0-9][a-z0-9_./-]{1,80}\b",
    re.I,
)
_PAGE_CONTENT_WORD_RE = re.compile(
    r"\b(?:sid(?:an|a|or|orna)|page|startsida(?:n)?|hemsida(?:n)?|landningssid(?:a|an)|"
    r"kampanjsid(?:a|an)|tacksid(?:a|an)|thank[- ]?you|orderbekr[äa]ftelse|"
    r"kassasida(?:n)?|kontaktsida(?:n)?|inl[äa]gg(?:et|en)?|blogginl[äa]gg(?:et)?|post|"
    r"rubrik(?:en)?|underrubrik(?:en)?|titel(?:n)?|br[öo]dtext(?:en)?|inneh[åa]ll(?:et)?|text(?:en)?|"
    r"hj[äa]lpsektion(?:en)?)\b",
    re.I,
)

_NUMERIC_ID_RE = re.compile(r"(?:#|\b)\d{1,12}\b")
_TARGET_VALUE_RE = re.compile(r"(?:\b(?:till|to|fr[åa]n)\b\s+\S+|->\s*\S+|→\s*\S+|:\s*\S+)", re.I)
_EXPLICIT_PRODUCT_DESC_RE = re.compile(
    r"\b(?:generera|skriv)\s+(?:en\s+)?(?:ny\s+)?(?:produkt)?beskrivning\b.{0,40}\b(?:produkt|product|#)?\s*\d{1,12}\b",
    re.I,
)


def _classify_category(text: str, *, mentions_screenshot: bool) -> str:
    if _SEO_META_EDIT_RE.search(text) or _SEO_INTENT_RE.search(text):
        return "seo"
    if _ORDER_WORD_RE.search(text) and not _CODE_FILE_RE.search(text) and not _VISUAL_DESIGN_RE.search(text):
        return "order"
    if _PRODUCT_WORD_RE.search(text) and not _CODE_FILE_RE.search(text) and not _VISUAL_DESIGN_RE.search(text):
        return "product"
    if _SITE_SETTINGS_WORD_RE.search(text) and not _CODE_FILE_RE.search(text):
        return "site_settings"
    if _CODE_FILE_RE.search(text):
        return "wp_code"
    if _VISUAL_DESIGN_RE.search(text) or mentions_screenshot:
        return "wp_visual"
    if _PAGE_CONTENT_WORD_RE.search(text):
        return "page_content"
    return "general_change"


def _prefix_before_target_value(text: str) -> str:
    """Return text before an explicit `till/to/:/->` value clause for vague-word checks."""
    match = re.search(r"\s+(?:till|to)\s+|->|→|:\s+", text, re.I)
    if match:
        return text[: match.start()]
    return text


def detect_change_ambiguity(
    text: str,
    *,
    has_pending_action: bool = False,
    has_tool_results: bool = False,
    has_wp_site_context: bool = False,
    clarification_confirmed: bool = False,
    has_images: bool = False,
    has_active_wp_review: bool = False,
) -> ChangeAssessment:
    """Assess whether ``text`` is an ambiguous change request needing clarification."""
    del has_tool_results, has_wp_site_context  # accepted for caller contract parity
    raw = (text or "").strip()
    mentions_screenshot = bool(has_images) or (
        bool(_SCREENSHOT_ANNOTATION_RE.search(raw))
        and not bool(_MEDIA_SEO_EXEMPT_RE.search(raw))
    )

    if not raw or raw.startswith("/"):
        return ChangeAssessment(False, False, "general_change", (), False)
    if clarification_confirmed or has_pending_action:
        return ChangeAssessment(False, False, "general_change", (), mentions_screenshot)
    if _SHORT_ACK_RE.match(raw):
        return ChangeAssessment(False, False, "general_change", (), False)
    if _SITE_REFUSAL_RE.search(raw):
        return ChangeAssessment(False, False, "general_change", (), mentions_screenshot)
    if _SEO_DRAFT_OR_AUDIT_RE.search(raw):
        return ChangeAssessment(False, False, "seo", (), False)

    has_change_verb = bool(_EXPLICIT_CHANGE_VERB_RE.search(raw))
    has_soft_intent = bool(_SOFT_CHANGE_INTENT_RE.search(raw)) or (
        has_active_wp_review and bool(_VISUAL_DEFECT_FOLLOWUP_RE.search(raw))
    )
    if _READ_ONLY_QUERY_RE.search(raw) and not has_change_verb and not has_soft_intent:
        return ChangeAssessment(False, False, "general_change", (), mentions_screenshot)
    if not has_change_verb and not has_soft_intent:
        return ChangeAssessment(False, False, "general_change", (), mentions_screenshot)

    category = _classify_category(raw, mentions_screenshot=mentions_screenshot)
    if category == "seo" and _SEO_META_EDIT_RE.search(raw):
        return ChangeAssessment(
            is_change_request=True,
            is_ambiguous=False,
            category="seo",
            reasons=(),
            mentions_screenshot_or_annotation=mentions_screenshot,
        )
    if (
        has_active_wp_review
        and not _SWITCH_TARGET_RE.search(raw)
        and not _NEW_PAGE_CREATION_RE.search(raw)
        and (
            (
                category in {"wp_visual", "wp_code", "general_change"}
                and (
                    bool(_ANCHORED_UI_CUE_RE.search(raw))
                    or bool(_QUOTED_TARGET_RE.search(raw))
                    or bool(_VISUAL_DEFECT_FOLLOWUP_RE.search(raw))
                    or has_change_verb
                )
            )
            or (category == "page_content" and not _POST_ONLY_RE.search(raw))
        )
    ):
        return ChangeAssessment(
            is_change_request=True,
            is_ambiguous=False,
            category=category,
            reasons=(),
            mentions_screenshot_or_annotation=mentions_screenshot,
        )

    reasons: list[str] = []

    has_file_path = bool(_EXPLICIT_FILE_PATH_RE.search(raw))
    has_explicit_url_or_path = bool(_EXPLICIT_URL_OR_PATH_RE.search(raw))
    has_exact_diff = bool(_EXACT_CSS_OR_DIFF_RE.search(raw))
    has_numeric_id = bool(_NUMERIC_ID_RE.search(raw))
    has_target_value = bool(_TARGET_VALUE_RE.search(raw))

    if (
        _EXPLICIT_DELETE_VERB_RE.search(raw)
        and (bool(_QUOTED_TARGET_RE.search(raw)) or bool(_EXPLICIT_ELEMENT_LOCATION_RE.search(raw)))
        and not _SCREENSHOT_ANNOTATION_RE.search(raw)
        and not has_images
        and not _VAGUE_WORDS_RE.search(raw)
    ):
        return ChangeAssessment(
            is_change_request=True,
            is_ambiguous=False,
            category=category,
            reasons=(),
            mentions_screenshot_or_annotation=False,
        )

    if mentions_screenshot and not (has_file_path and has_exact_diff):
        reasons.append(
            "Hänvisar till skärmdump eller markering/inringning utan exakt teknisk specifikation"
        )

    # Check vague words outside the literal replacement value when an explicit value exists.
    vague_scope = _prefix_before_target_value(raw) if has_target_value else raw
    has_vague_words = bool(_VAGUE_WORDS_RE.search(vague_scope))

    resolved_visual_url_target = bool(
        category == "wp_visual"
        and has_explicit_url_or_path
        and (has_target_value or has_exact_diff)
        and not mentions_screenshot
        and not has_vague_words
    )

    if category == "wp_visual" and not (has_file_path and has_exact_diff) and not resolved_visual_url_target:
        reasons.append("Visuell/layoutändring utan exakt CSS-, fil- eller diff-specifikation")

    if has_vague_words:
        reasons.append("Innehåller vaga uttryck (t.ex. här, snyggare, bättre, fixa) som behöver preciseras")

    if category in {"order", "product", "page_content"}:
        if not has_numeric_id and not has_explicit_url_or_path:
            reasons.append("Saknar tydligt numeriskt mål-ID (order-, produkt-, sid- eller inläggsnummer)")
        if not has_target_value and not _EXPLICIT_PRODUCT_DESC_RE.search(raw):
            reasons.append("Saknar tydligt målvärde (vad fältet ska ändras till)")
    elif category == "site_settings":
        is_global = bool(_SITE_GLOBAL_FIELD_RE.search(raw))
        is_plugin_toggle = bool(_PLUGIN_ACTION_WITH_ID_RE.search(raw))
        if not is_global and not is_plugin_toggle:
            reasons.append("Saknar tydligt plugin-namn eller namngiven sajtinställning")
        if is_global and not has_target_value:
            reasons.append("Saknar tydligt målvärde för sajtinställningen")
    elif category == "wp_code":
        if not has_file_path:
            reasons.append("Saknar exakt filnamn eller sökväg i tema/plugin")
        if not has_exact_diff and not has_target_value:
            reasons.append("Saknar exakt kod- eller CSS-specifikation (diff/värde)")
    elif category == "wp_visual":
        if not resolved_visual_url_target:
            if not has_target_value and not has_exact_diff:
                reasons.append("Saknar tydligt målvärde eller exakt visuell specifikation")
            reasons.append("Kan lösas på flera tekniska lager (t.ex. sidinnehåll, tema-CSS eller mallfil)")
    else:
        if not has_numeric_id and not has_file_path and not has_explicit_url_or_path:
            reasons.append("Saknar tydligt mål (ID, slug eller filnamn)")
        if not has_target_value:
            reasons.append("Saknar tydligt målvärde (vad som ska ändras och till vad)")

    deduped_reasons = tuple(dict.fromkeys(reasons))
    return ChangeAssessment(
        is_change_request=True,
        is_ambiguous=bool(deduped_reasons),
        category=category,
        reasons=deduped_reasons,
        mentions_screenshot_or_annotation=mentions_screenshot,
    )


def build_clarification_prompt_hint(
    assessment: ChangeAssessment,
    *,
    has_wp_site_context: bool = False,
    site_id: str | None = None,
    round_num: int = 1,
    has_images: bool = False,
) -> str:
    """Build internal prompt hint instructing the model when/how to ask ``<clarify>``."""
    reasons_txt = "; ".join(assessment.reasons) or "tvetydig ändringsbegäran"
    lines = [
        f"CLARIFY-HINT (runda {max(1, round_num)}/{MAX_CLARIFY_ROUNDS}): "
        f"Begäran bedöms som tvetydig ändring (kategori={assessment.category}).",
        f"Orsaker: {reasons_txt}.",
    ]
    if assessment.mentions_screenshot_or_annotation:
        if has_images:
            lines.append(
                "Användaren har bifogat en bild/skärmdump och hänvisar till en visuell ändring. "
                "Beskriv kort vad du ser i bilden, bekräfta målområdet och erbjud 2–4 konkreta tolkningar/spår i <clarify>."
            )
        else:
            lines.append(
                "Användaren hänvisar till en bild/skärmdump eller inringning som du inte kan se "
                "direkt i textchatten. Bekräfta vad du tror avses och erbjud 2–4 konkreta tolkningar/spår."
            )
    if has_wp_site_context or site_id or assessment.category in {"wp_visual", "wp_code"}:
        site_note = f" (aktiv sajt: {site_id})" if site_id else ""
        lines.append(
            f"WP-kontext finns{site_note}: vid behov får du först köra skrivskyddade uppslag "
            "(t.ex. wp_list_products, wp_get_product, wp_list_pages, wp_get_page, wp_inspect_element, wp_fetch_page_html) "
            "som <tool_call> för att identifiera exakt mål innan du svarar med <clarify>{...}</clarify> "
            "(blanda aldrig <tool_call> inuti <clarify>-JSON). "
            "Öppna ingen arbetsyta (wr-*) och föreslå inga ändringar före förtydligande. "
            "Behåll kända site_id, plan_id, path och focus_selector i target_summary och action_hint."
        )
    if round_num >= MAX_CLARIFY_ROUNDS:
        lines.append(
            "Detta är sista förtydliganderundan: använd helst mode='confirm' med tydlig "
            "sammanfattning så användaren kan godkänna eller justera."
        )
    else:
        lines.append(
            "Svara användaren med ett giltigt <clarify>{...}</clarify>-block (utan <tool_call> inuti) "
            "och utför inga skrivningar."
        )
    return "\n".join(lines)


_WP_SANDBOX_CLARIFY_RE = re.compile(
    r"(?i)\b(?:sandbox|sandl[åa]d\w*|wr-[a-f0-9]{4,12}|wp_preview_page|wp_open_review_workspace|"
    r"wp_workspace_\w+|f[öo]rhandsvis\w*|produkt(?:sida\w*)?|tacksid\w*|landningssid\w*|kampanjsid\w*|"
    r"k[öo]pknapp\w*|css|tema\w*|plugin\w*|sida(?:n)?|layout\w*|rubrik\w*|knapp\w*)\b"
)


def build_clarified_request_message(
    original_request: str,
    picks: list[dict[str, Any]],
    *,
    extra_note: str = "",
    confirmed: bool = False,
    dialog_kind: str = "change",
) -> str:
    """Assemble clarified user intent context for subsequent model/handler turns."""
    orig = _scrub_text(original_request, max_len=1000, single_line=False)
    lines = [f"Ursprunglig begäran: {orig or '(saknas)'}"]
    pick_texts: list[str] = []
    if picks:
        lines.append("Valda förtydliganden:")
        for idx, pick in enumerate(picks, start=1):
            if not isinstance(pick, dict):
                continue
            label = _scrub_text(pick.get("label") or pick.get("id") or f"Val {idx}", max_len=60, single_line=True)
            summary = _scrub_text(pick.get("summary") or "", max_len=240, single_line=True)
            hint = _scrub_text(pick.get("action_hint") or "", max_len=300, single_line=True)
            pick_texts.extend((label, summary, hint))
            item = f"- {label}"
            if summary and summary != label:
                item += f": {summary}"
            if hint:
                item += f" [spår: {hint}]"
            lines.append(item)
    clean_note = _scrub_text(extra_note, max_len=600, single_line=False)
    if clean_note:
        lines.append(f"Användarens tillägg: {clean_note}")
    is_research = str(dialog_kind or "change").strip().lower() == "research"
    combined_wp_text = " ".join(part for part in (orig, clean_note, *pick_texts) if part)
    is_wp_sandbox = (not is_research) and bool(_WP_SANDBOX_CLARIFY_RE.search(combined_wp_text))
    if confirmed:
        if is_research:
            lines.append(
                "Status: Användaren har bekräftat research-uppdraget. Starta read-only "
                "research direkt med <tool_call> enligt specifikation (ändrar aldrig butik eller filer)."
            )
        elif is_wp_sandbox:
            lines.append(
                "Status: Användaren har bekräftat inriktningen. Utför hela WP-kedjan i denna vända: "
                "skicka ditt första <tool_call> direkt (svara inte bara med beskrivande text eller löften "
                "som 'jag granskar' / 'gör research' / 'bygger' utan verktygsanrop). "
                "Läs/inspektera målobjektet (t.ex. wp_get_product / wp_inspect_element / wp_fetch_page_html), "
                "öppna eller forka isolerad wr-*-arbetsyta (wp_open_review_workspace / wp_workspace_fork), "
                "gör ändringen i sandlådan och rendera med wp_preview_page (inklusive preview_url). "
                "Kör aldrig wpreview:stage, wpfile:stage eller liveskrivning utan knappbekräftelse."
            )
        else:
            lines.append(
                "Status: Användaren har bekräftat inriktningen. Börja arbeta direkt med första konkreta "
                "<tool_call> enligt vanliga läs- och bekräftelseregler (skapa förslag/arbetsyta med "
                "godkännandeknapp; utför aldrig tysta skrivningar)."
            )
    else:
        if is_research:
            lines.append(
                "Status: Användaren har valt ett research-steg. Fortsätt med fokuserad "
                "kravställning (<clarify>) om något fortfarande saknas, eller presentera mode='confirm'."
            )
        elif is_wp_sandbox:
            lines.append(
                "Status: Användaren har redan svarat på förtydligandet för en isolerad WP-sandlåda. "
                "BÖRJA ARBETA DIREKT med ditt första <tool_call> i detta svar så snart målsidan/objektet "
                "är känt (wr-*-sandlådan är helt isolerad och kräver ändå wpreview:stg_push/stg_ok och "
                "Oscars promovering för live): läs/inspektera -> wr-*-arbetsyta -> ändring i sandlådan -> "
                "wp_preview_page med preview_url (svara aldrig bara med löften utan <tool_call>). "
                "Använd <clarify mode='confirm'> ENDAST om målsidan/objektet fortfarande är helt okänt."
            )
        else:
            lines.append(
                "Status: Användaren har valt ett steg. Fortsätt med fokuserat förtydligande "
                "(<clarify>) om något fortfarande är oklart, eller starta första <tool_call> för att "
                "läsa och förbereda bekräftelseförslag."
            )
    return "\n".join(lines)


def render_clarification_message(proposal: ClarificationProposal, *, intro: str = "") -> str:
    """Render a scannable Swedish clarification card for Telegram / Messenger."""
    is_research = proposal.dialog_kind == "research"
    if is_research:
        header = (
            "✅ Bekräfta research-uppdrag"
            if proposal.mode == "confirm"
            else "🔎 Kravställning inför research"
        )
    else:
        header = (
            "✅ Bekräfta innan jag börjar arbeta"
            if proposal.mode == "confirm"
            else "🔍 Dubbelkoll innan jag börjar arbeta"
        )
    if proposal.round_num > 1:
        header = f"{header} (steg {proposal.round_num}/{MAX_CLARIFY_ROUNDS})"

    parts: list[str] = [header]
    clean_intro = _scrub_text(strip_clarify_tags(intro), max_len=600, single_line=False)
    if clean_intro and clean_intro != proposal.understanding:
        parts.append(clean_intro)
    if proposal.target_summary:
        parts.append(f"Mål: {proposal.target_summary}")
    parts.append(f"Min tolkning: {proposal.understanding}")
    parts.append(f"Fråga: {proposal.question}")

    if proposal.plan_steps:
        step_lines = ["Plan:"]
        for step in proposal.plan_steps:
            step_lines.append(f"• {step}")
        parts.append("\n".join(step_lines))

    if proposal.options:
        opt_lines = ["Välj ett spår:"]
        for idx, opt in enumerate(proposal.options, start=1):
            tag = f"⭐ {opt.label} (rekommenderat)" if opt.recommended else opt.label
            if opt.summary and opt.summary != opt.label:
                opt_lines.append(f"{idx}. {tag} — {opt.summary}")
            else:
                opt_lines.append(f"{idx}. {tag}")
        parts.append("\n".join(opt_lines))

    if proposal.mode == "confirm" or not proposal.options:
        waiting_line = (
            "⏸️ Jag väntar på din bekräftelse — klicka på knappen nedan eller svara «ja» så startar jag researchen."
            if is_research
            else "⏸️ Jag väntar på din bekräftelse — klicka på knappen nedan eller svara «ja» så börjar jag arbeta."
        )
    else:
        opt_count = len(proposal.options)
        waiting_line = (
            f"⏸️ Jag väntar på ditt svar — välj ett spår med knapparna nedan (eller svara 1–{opt_count} / egna ord) så går jag vidare."
            if is_research
            else f"⏸️ Jag väntar på ditt svar — välj ett spår med knapparna nedan (eller svara 1–{opt_count} / egna ord) så börjar jag arbeta."
        )
    parts.append(waiting_line)

    footer = (
        "Research är read-only i bakgrunden och ändrar aldrig butik eller filer."
        if is_research
        else "Ingen ändring utförs förrän vi är överens och du bekräftar slutligt förslag."
    )
    parts.append(footer)
    return "\n\n".join(parts)


@dataclass(frozen=True)
class _FallbackSpec:
    understanding: str
    question: str
    options: tuple[ClarificationOption, ...]
    screenshot_understanding: str | None = None
    screenshot_question: str | None = None


_FALLBACK_SPECS: dict[str, _FallbackSpec] = {
    "wp_visual": _FallbackSpec(
        understanding="Du vill ändra utseende, placering eller layout på webbplatsen.",
        question="Vilket spår passar bäst för att precisera ändringen?",
        screenshot_understanding=(
            "Du hänvisar till en bild eller markering som jag inte kan se direkt i textchatten, "
            "och vill göra en visuell eller layoutmässig ändring."
        ),
        screenshot_question="Vilket element eller område gäller det, och vilket spår stämmer bäst?",
        options=(
            ClarificationOption(
                id="css",
                label="Justera styling/CSS",
                summary="Ändra färg, storlek, marginal eller placering via tema-CSS.",
                action_hint="Föreslå säker CSS-justering efter läsning",
                recommended=True,
            ),
            ClarificationOption(
                id="layout",
                label="Ändra sidans block/layout",
                summary="Justera sektion, textblock eller knapp direkt i sidans innehåll eller mall.",
                action_hint="Kontrollera sidans innehåll och blockstruktur",
            ),
            ClarificationOption(
                id="inspect",
                label="Granska sidan först",
                summary="Läs nuvarande tema- och sidstruktur innan vi väljer ändringssätt.",
                action_hint="Läs sajt- och temadata utan att föreslå skrivning",
            ),
        ),
    ),
    "wp_code": _FallbackSpec(
        understanding="Du vill göra en kodändring i WordPress-tema, plugin eller mallfiler.",
        question="Hur vill du att vi förbereder ändringen innan några filer rörs?",
        options=(
            ClarificationOption(
                id="workspace",
                label="Öppna granskningsyta",
                summary="Inspektera tema-/pluginfiler i isolerad arbetsyta och ta fram granskningsbar diff.",
                action_hint="Använd isolerad wr-arbetsyta efter läsning",
                recommended=True,
            ),
            ClarificationOption(
                id="single_diff",
                label="Enfils diff-förslag",
                summary="Ta fram en riktad diffplan för en specifik tema- eller pluginfil.",
                action_hint="Föreslå enfils diffplan med bas-/resultathash",
            ),
            ClarificationOption(
                id="read_first",
                label="Läs aktiva filer först",
                summary="Lista och läs berörda tema-/pluginfiler innan vi bestämmer ändring.",
                action_hint="Endast läsning av tema/plugin-översikt",
            ),
        ),
    ),
    "page_content": _FallbackSpec(
        understanding="Du vill uppdatera innehåll, rubrik eller status på en sida eller ett inlägg.",
        question="Vilken typ av sid- eller inläggsändring vill du göra?",
        options=(
            ClarificationOption(
                id="text",
                label="Ändra text eller rubrik",
                summary="Uppdatera titel eller brödtext på en utpekad sida eller ett inlägg.",
                action_hint="Specificera sid-/inläggs-ID och ny text",
                recommended=True,
            ),
            ClarificationOption(
                id="status",
                label="Ändra publiceringsstatus",
                summary="Sätt sidan eller inlägget till publicerad, utkast eller privat.",
                action_hint="Specificera mål-ID och ny status",
            ),
            ClarificationOption(
                id="list_pages",
                label="Lista sidor/inlägg först",
                summary="Visa aktuella sidor och inlägg så att du kan peka ut rätt ID.",
                action_hint="Kör read-only lista av sidor/inlägg",
            ),
        ),
    ),
    "product": _FallbackSpec(
        understanding="Du vill uppdatera en produkt i WooCommerce, men produkt-ID eller fältvärde saknas.",
        question="Vilken produktändring gäller det?",
        options=(
            ClarificationOption(
                id="price_stock",
                label="Pris eller lagerstatus",
                summary="Ändra ordinarie pris, lagersaldo eller lagerstatus på vald produkt.",
                action_hint="Ange produkt-ID samt nytt pris eller lagervärde",
                recommended=True,
            ),
            ClarificationOption(
                id="prod_text",
                label="Produktnamn/beskrivning",
                summary="Uppdatera titel, kort beskrivning eller generera ny produktbeskrivning.",
                action_hint="Ange produkt-ID och önskad textändring",
            ),
            ClarificationOption(
                id="find_prod",
                label="Sök/lista produkter först",
                summary="Visa produkter i katalogen för att hitta rätt produkt-ID först.",
                action_hint="Läs produktlista utan skrivning",
            ),
        ),
    ),
    "site_settings": _FallbackSpec(
        understanding="Du vill ändra en övergripande sajtinställning eller plugin-status.",
        question="Vilken sajtinställning eller vilket plugin vill du hantera?",
        options=(
            ClarificationOption(
                id="identity",
                label="Sajttitel eller tagline",
                summary="Uppdatera webbplatsens titel eller undertitel (tagline).",
                action_hint="Ange fält (sajttitel/tagline) och nytt värde",
                recommended=True,
            ),
            ClarificationOption(
                id="plugin_stat",
                label="Slå på/av plugin",
                summary="Aktivera eller inaktivera ett befintligt plugin (kräver Oscar-behörighet).",
                action_hint="Ange plugin-slug och önskat läge",
            ),
            ClarificationOption(
                id="show_site",
                label="Visa nuvarande status",
                summary="Kontrollera sajtens titel, tagline och aktiva plugins först.",
                action_hint="Read-only sajt- och pluginstatus",
            ),
        ),
    ),
    "order": _FallbackSpec(
        understanding="Du vill ändra en order i WooCommerce, men ordernummer eller ny status behöver preciseras.",
        question="Vad vill du göra med ordern?",
        options=(
            ClarificationOption(
                id="status",
                label="Ändra orderstatus",
                summary="Föreslå ny status (t.ex. processing, completed, on-hold, cancelled).",
                action_hint="Ange ordernummer och ny status",
                recommended=True,
            ),
            ClarificationOption(
                id="show_order",
                label="Visa ordern först",
                summary="Slå upp orderns nuvarande status och detaljer innan förslag.",
                action_hint="Read-only orderuppslag",
            ),
            ClarificationOption(
                id="list_orders",
                label="Lista senaste ordrar",
                summary="Visa de senaste ordrarna för att välja rätt ordernummer.",
                action_hint="Read-only orderlista",
            ),
        ),
    ),
    "seo": _FallbackSpec(
        understanding="Du vill arbeta med SEO (audit, metadata, alt-text, strategi eller länkpaket) via SEO Studio.",
        question="Vilket SEO-spår vill du börja med?",
        options=(
            ClarificationOption(
                id="seo_audit",
                label="Kör SEO-audit först",
                summary="Analysera sajt, produkter, sidor eller mediabibliotek (wp_seo_audit) innan förslag.",
                action_hint="Kör read-only wp_seo_audit för att samla fakta",
                recommended=True,
            ),
            ClarificationOption(
                id="seo_meta",
                label="Skapa meta-/alt-plan",
                summary="Ta fram en låst SHA-256-förhandsvisning (seom-*) för SEO-titel, metabeskrivning eller alt-text.",
                action_hint="Föreslå seom-* via wp_seo_plan_meta (kräver Oscar HITL i /seo)",
            ),
            ClarificationOption(
                id="seo_plan",
                label="Strategi, kampanj eller länkpaket",
                summary="Skapa nordisk SEO-strategi (seos-*), kampanjplan (seoc-*) eller länkpaket-utkast (seol-*).",
                action_hint="Skapa utkast i SEO Studio utan direkt skrivning",
            ),
        ),
    ),
    "general_change": _FallbackSpec(
        understanding="Du vill göra en ändring, men mål och exakt resultat behöver förtydligas innan jag föreslår något.",
        question="Vilket område gäller din ändring?",
        options=(
            ClarificationOption(
                id="site_ui",
                label="Design, sida eller text",
                summary="Ändra utseende, layout, sidtext eller tema-/CSS-detalj på webbplatsen.",
                action_hint="Precisera sida/element och önskat utseende",
                recommended=True,
            ),
            ClarificationOption(
                id="catalog",
                label="Produkt eller order",
                summary="Uppdatera pris, lager, beskrivning eller orderstatus i WooCommerce.",
                action_hint="Precisera order-/produkt-ID och nytt värde",
            ),
            ClarificationOption(
                id="inspect",
                label="Inspektera först",
                summary="Gör en läskontroll av berörd del innan vi tar fram ett ändringsförslag.",
                action_hint="Read-only kontroll",
            ),
        ),
    ),
    "research_design": _FallbackSpec(
        understanding="Du vill samla UX- och designinspiration innan vi tar fram ett konkret upplägg.",
        question="Vilken inriktning och bredd passar bäst för din UX-research?",
        options=(
            ClarificationOption(
                id="ux_se_no",
                label="SE+NO UX standard",
                summary="Balanserad research på svenska/norska e-handlare och UX-mönster.",
                action_hint="profile=design_inspiration markets=SE,NO depth=standard",
                recommended=True,
            ),
            ClarificationOption(
                id="ux_quick",
                label="Snabb UX-koll",
                summary="Kort checklista med de viktigaste konverteringsmönstren (~45s).",
                action_hint="profile=design_inspiration depth=quick",
            ),
            ClarificationOption(
                id="ux_deep",
                label="Djup UX-analys",
                summary="Grundlig nordisk + internationell benchmark med full rapport (~3–5 min).",
                action_hint="profile=design_inspiration markets=SE,NO,EN depth=deep",
            ),
        ),
    ),
    "research_market": _FallbackSpec(
        understanding="Du vill göra en konkurrent- eller marknadsanalys med tydlig omfattning.",
        question="Vilka marknader och vilket djup ska analysen täcka?",
        options=(
            ClarificationOption(
                id="mkt_nordic",
                label="SE+NO+DK standard",
                summary="Jämför nordiska konkurrenter, prisläge, USP och garanti (~2 min).",
                action_hint="profile=competitor_market markets=SE,NO,DK depth=standard",
                recommended=True,
            ),
            ClarificationOption(
                id="mkt_se_quick",
                label="Snabb SE-koll",
                summary="Snabb överblick av svenska konkurrenter (~45s).",
                action_hint="profile=competitor_market markets=SE depth=quick",
            ),
            ClarificationOption(
                id="mkt_deep",
                label="Djup nordisk",
                summary="Omfattande konkurrent- och positioneringsanalys i Norden (~3–5 min).",
                action_hint="profile=competitor_market markets=SE,NO,DK depth=deep",
            ),
        ),
    ),
    "research_tech": _FallbackSpec(
        understanding="Du vill undersöka teknisk dokumentation, hooks eller implementationer.",
        question="Hur grundlig teknisk research vill du köra?",
        options=(
            ClarificationOption(
                id="tech_std",
                label="Docs standard",
                summary="Kolla officiell WooCommerce/WordPress-dokumentation (~2 min).",
                action_hint="profile=technical_docs markets=EN depth=standard",
                recommended=True,
            ),
            ClarificationOption(
                id="tech_quick",
                label="Snabb doc-koll",
                summary="Snabb verifiering av API, hook eller specifikation (~45s).",
                action_hint="profile=technical_docs markets=EN depth=quick",
            ),
            ClarificationOption(
                id="tech_deep",
                label="Djup kodresearch",
                summary="Utförlig genomgång med alternativa lösningar och källor (~3–5 min).",
                action_hint="profile=technical_docs markets=EN depth=deep",
            ),
        ),
    ),
    "research_general": _FallbackSpec(
        understanding="Du vill starta en research-uppgift, men mål, marknad och djup behöver avgränsas.",
        question="Vilket spår och djup passar bäst?",
        options=(
            ClarificationOption(
                id="gen_std",
                label="Standard (SE)",
                summary="Balanserad faktakollad briefing på svenska (~2 min).",
                action_hint="profile=deep_general markets=SE depth=standard",
                recommended=True,
            ),
            ClarificationOption(
                id="gen_quick",
                label="Snabb översikt",
                summary="Kort research-sammanfattning med källor (~45s).",
                action_hint="profile=deep_general markets=SE depth=quick",
            ),
            ClarificationOption(
                id="gen_deep",
                label="Djup nordisk",
                summary="Grundlig flerstegsresearch över SE/NO/DK (~3–5 min).",
                action_hint="profile=deep_general markets=SE,NO,DK depth=deep",
            ),
        ),
    ),
}


def build_fallback_clarification(
    text: str,
    assessment: ChangeAssessment,
    *,
    has_wp_site_context: bool = False,
    site_id: str | None = None,
    sticky_page_id: str | None = None,
    sticky_product_id: str | None = None,
    has_images: bool = False,
) -> ClarificationProposal:
    """Build a tailored 3-option Swedish clarification proposal without an LLM call."""
    del has_wp_site_context
    category = assessment.category if assessment.category in _VALID_CATEGORIES else "general_change"
    dialog_kind: Literal["change", "research"] = (
        "research" if is_research_clarify_category(category) else "change"
    )

    target_bits: list[str] = []
    if site_id:
        target_bits.append(f"Sajt: {site_id}")
    if sticky_page_id and category in {"page_content", "wp_visual"}:
        target_bits.append(f"Sida #{sticky_page_id}")
    if sticky_product_id and category == "product":
        target_bits.append(f"Produkt #{sticky_product_id}")
    target_summary = " · ".join(target_bits)

    spec = _FALLBACK_SPECS.get(category, _FALLBACK_SPECS["general_change"])
    use_screenshot_copy = (
        assessment.mentions_screenshot_or_annotation
        and spec.screenshot_understanding is not None
        and spec.screenshot_question is not None
    )
    if use_screenshot_copy and has_images:
        understanding = (
            "Jag ser din bifogade skärmdump/markering och förstår att du vill göra en "
            "visuell eller layoutmässig ändring."
        )
    else:
        understanding = (
            spec.screenshot_understanding
            if use_screenshot_copy and spec.screenshot_understanding
            else spec.understanding
        )
    question = (
        spec.screenshot_question if use_screenshot_copy and spec.screenshot_question else spec.question
    )

    return ClarificationProposal(
        understanding=understanding,
        question=question,
        options=spec.options,
        mode="options",
        category=category,
        original_request=text,
        target_summary=target_summary,
        round_num=1,
        source="fallback",
        dialog_kind=dialog_kind,
    )


RECENT_CLARIFY_TTL_SECONDS = 900  # 15 minutes


def _normalize_clarify_request_key(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def clarify_request_hash(text: str) -> str:
    """Return a short zero-PII SHA-256 hash for matching a re-submitted clarified request."""
    import hashlib

    norm = _normalize_clarify_request_key(text)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def build_recent_clarification_record(
    *,
    original_request: str,
    site_id: str | None,
    picks: list[dict[str, Any]],
    context: str,
    confirmed: bool = True,
    now_ts: float | None = None,
    ttl_seconds: int = RECENT_CLARIFY_TTL_SECONDS,
) -> dict[str, Any] | None:
    """Build a bounded, TTL-scoped session record of a user's recent clarification choice."""
    import time as _time

    req_hash = clarify_request_hash(original_request)
    clean_ctx = str(context or "").strip()[:1600]
    if not req_hash or not clean_ctx:
        return None
    clean_picks: list[dict[str, str]] = []
    for p in (picks or ())[-4:]:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()[:32]
        label = str(p.get("label") or "").strip()[:120]
        summary = str(p.get("summary") or "").strip()[:240]
        if pid or label or summary:
            clean_picks.append({"id": pid, "label": label, "summary": summary})
    now = float(now_ts) if now_ts is not None else _time.time()
    return {
        "request_hash": req_hash,
        "site_id": str(site_id or "").strip().lower() or None,
        "picks": clean_picks,
        "context": clean_ctx,
        "confirmed": bool(confirmed),
        "created_at": now,
        "expires_at": now + max(60, int(ttl_seconds)),
    }


def match_recent_clarification(
    record: Any,
    *,
    user_message: str,
    site_id: str | None = None,
    has_pending_wp_task: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Return ``record`` if it is unexpired and matches the re-submitted or continued request."""
    import time as _time

    if not isinstance(record, dict):
        return None
    expires_at = record.get("expires_at")
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
        return None
    now = float(now_ts) if now_ts is not None else _time.time()
    if now > float(expires_at):
        return None
    ctx = str(record.get("context") or "").strip()
    if not ctx:
        return None
    rec_site = str(record.get("site_id") or "").strip().lower()
    cur_site = str(site_id or "").strip().lower()
    if rec_site and cur_site and rec_site != cur_site:
        return None
    rec_hash = str(record.get("request_hash") or "").strip()
    msg_hash = clarify_request_hash(user_message)
    if rec_hash and msg_hash and rec_hash == msg_hash:
        return record
    # Also hydrate when resuming a paused clarify turn that failed before opening a workspace.
    if has_pending_wp_task and (not rec_site or not cur_site or rec_site == cur_site):
        return record
    return None
