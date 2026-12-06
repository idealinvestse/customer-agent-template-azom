"""Stdlib-only structural extractors & reassemblers for HTML/Gutenberg, Elementor JSON, PO, and placeholders."""

from __future__ import annotations

import copy
import html as html_lib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

# --------------------------------------------------------------------------- #
# Placeholder extraction & exact multiset parity verification
# --------------------------------------------------------------------------- #

_PLACEHOLDER_RE = re.compile(
    r"(?:"
    r"%%"
    r"|%(?:\d+\$)?[+-]?(?:0|\'.)?-?\d*(?:\.\d+)?[bcdeEfFgGiosuxX]"
    r"|\{\{[A-Za-z0-9_.-]+\}\}"
    r"|\{[A-Za-z_][A-Za-z0-9_.-]*\}"
    r"|\[/?[a-zA-Z_][a-zA-Z0-9_-]*(?:\s+[^\]]+)?\]"
    r"|(?<![A-Za-z0-9:/]):[a-z_][a-z0-9_]{1,32}\b"
    r")"
)


def extract_placeholders(text: str) -> Counter[str]:
    """Return a multiset Counter of printf, mustache, brace, shortcode, and colon placeholders."""
    return Counter(_PLACEHOLDER_RE.findall(str(text or "")))


def mask_placeholders(text: str) -> tuple[str, dict[str, str]]:
    """Replace placeholders with indexed sentinel tokens ``⟦PH_0⟧`` for safe LLM translation."""
    mapping: dict[str, str] = {}
    idx = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal idx
        token = f"⟦PH_{idx}⟧"
        mapping[token] = match.group(0)
        idx += 1
        return token

    masked = _PLACEHOLDER_RE.sub(_repl, str(text or ""))
    return masked, mapping


def unmask_placeholders(text: str, mapping: dict[str, str]) -> str:
    out = str(text or "")
    for token, original in mapping.items():
        out = out.replace(token, original)
    return out


def verify_placeholders(source: str, translated: str) -> tuple[bool, list[str]]:
    """Verify exact multiset equality of placeholders between source and translation."""
    src_counts = extract_placeholders(source)
    dst_counts = extract_placeholders(translated)
    errors: list[str] = []
    for ph, cnt in sorted(src_counts.items()):
        got = dst_counts.get(ph, 0)
        if got != cnt:
            errors.append(f"placeholder_mismatch:{ph} expected={cnt} got={got}")
    for ph, cnt in sorted(dst_counts.items()):
        if ph not in src_counts:
            errors.append(f"placeholder_unexpected:{ph} count={cnt}")
    return len(errors) == 0, errors


# --------------------------------------------------------------------------- #
# HTML & Gutenberg block extractor / reassembler (stdlib html.parser)
# --------------------------------------------------------------------------- #

_VOID_HTML_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_RAW_SKIP_TAGS = frozenset({"script", "style", "code", "pre"})
_TRANSLATABLE_ATTRS = frozenset({"alt", "title", "aria-label", "placeholder"})
_SHORTCODE_ONLY_RE = re.compile(r"^\s*(?:\[/?[a-zA-Z_][a-zA-Z0-9_-]*(?:\s+[^\]]+)?\]\s*)+$")


@dataclass
class HtmlSegment:
    segment_id: str
    kind: str  # "text" or "attr:<name>"
    text: str
    tag: str = ""


class _HtmlSegmentExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tokens: list[tuple[str, Any]] = []
        self.segments: list[HtmlSegment] = []
        self._skip_depth = 0
        self._tag_stack: list[str] = []
        self._seg_idx = 0

    def _next_id(self) -> str:
        sid = f"seg_{self._seg_idx}"
        self._seg_idx += 1
        return sid

    def _format_tag(self, tag: str, attrs: list[tuple[str, str | None]], *, closing: bool = False) -> str:
        parts = [f"<{tag}"]
        for name, val in attrs:
            if val is None:
                parts.append(f" {name}")
            else:
                if name.lower() in _TRANSLATABLE_ATTRS and val.strip():
                    sid = self._next_id()
                    decoded = html_lib.unescape(val)
                    self.segments.append(HtmlSegment(sid, f"attr:{name.lower()}", decoded, tag=tag))
                    parts.append(f' {name}="⟦{sid}⟧"')
                else:
                    escaped = html_lib.escape(html_lib.unescape(val), quote=True)
                    parts.append(f' {name}="{escaped}"')
        parts.append(" />" if closing else ">")
        return "".join(parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        self._tag_stack.append(low)
        if low in _RAW_SKIP_TAGS:
            self._skip_depth += 1
        self.tokens.append(("raw", self._format_tag(tag, attrs, closing=False)))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tokens.append(("raw", self._format_tag(tag, attrs, closing=True)))

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in _RAW_SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        if self._tag_stack and self._tag_stack[-1] == low:
            self._tag_stack.pop()
        self.tokens.append(("raw", f"</{tag}>"))

    def handle_comment(self, data: str) -> None:
        # Preserves Gutenberg block comments <!-- wp:... --> verbatim.
        self.tokens.append(("raw", f"<!--{data}-->"))

    def handle_decl(self, decl: str) -> None:
        self.tokens.append(("raw", f"<!{decl}>"))

    def handle_pi(self, data: str) -> None:
        self.tokens.append(("raw", f"<?{data}>"))

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data.strip() or _SHORTCODE_ONLY_RE.match(data):
            self.tokens.append(("raw", data))
            return
        # Keep leading/trailing whitespace intact around the translatable core.
        lead_len = len(data) - len(data.lstrip())
        trail_len = len(data) - len(data.rstrip())
        lead = data[:lead_len]
        trail = data[len(data) - trail_len :] if trail_len else ""
        core = data[lead_len : (len(data) - trail_len if trail_len else len(data))]
        if not core or _SHORTCODE_ONLY_RE.match(core):
            self.tokens.append(("raw", data))
            return
        sid = self._next_id()
        parent_tag = self._tag_stack[-1] if self._tag_stack else ""
        self.segments.append(HtmlSegment(sid, "text", html_lib.unescape(core), tag=parent_tag))
        if lead:
            self.tokens.append(("raw", lead))
        self.tokens.append(("seg", sid))
        if trail:
            self.tokens.append(("raw", trail))


def extract_html_segments(html_str: str) -> tuple[str, list[HtmlSegment]]:
    """Extract translatable text nodes & safe attributes from HTML/Gutenberg markup.

    Returns ``(template_with_tokens, segments)``. Gutenberg comments ``<!-- wp:... -->``,
    shortcodes, classes, IDs, and URLs are preserved verbatim in ``template_with_tokens``.
    """
    parser = _HtmlSegmentExtractor()
    parser.feed(str(html_str or ""))
    parser.close()
    parts: list[str] = []
    for kind, val in parser.tokens:
        if kind == "raw":
            parts.append(str(val))
        else:
            parts.append(f"⟦{val}⟧")
    return "".join(parts), parser.segments


def reassemble_html_segments(
    template: str,
    translations: dict[str, str],
    *,
    segments: list[HtmlSegment] | None = None,
) -> str:
    """Reassemble translated segments back into the HTML/Gutenberg template safely."""
    seg_kinds = {s.segment_id: s.kind for s in (segments or [])}
    out = template
    for sid, text in translations.items():
        kind = seg_kinds.get(sid, "text")
        if kind.startswith("attr:"):
            safe_val = html_lib.escape(str(text), quote=True)
        else:
            safe_val = html_lib.escape(str(text), quote=False)
        out = out.replace(f"⟦{sid}⟧", safe_val)
    return out


class _TagCounter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.open_tags: Counter[str] = Counter()
        self.close_tags: Counter[str] = Counter()
        self.comments: list[str] = []
        self.hrefs: Counter[str] = Counter()
        self.srcs: Counter[str] = Counter()

    def _record_url_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, val in attrs:
            if val is None:
                continue
            low = name.lower()
            clean = html_lib.unescape(val).strip()
            if low == "href":
                self.hrefs[clean] += 1
            elif low == "src":
                self.srcs[clean] += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.open_tags[tag.lower()] += 1
        self._record_url_attrs(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.open_tags[tag.lower()] += 1
        self._record_url_attrs(attrs)

    def handle_endtag(self, tag: str) -> None:
        self.close_tags[tag.lower()] += 1

    def handle_comment(self, data: str) -> None:
        if data.strip().startswith(("wp:", "/wp:")):
            self.comments.append(data.strip())


def check_html_tag_parity(
    source_html: str,
    translated_html: str,
    *,
    check_url_attrs: bool = True,
) -> tuple[bool, list[str]]:
    """Ensure HTML tag multiset, Gutenberg comments, and ``href``/``src`` attributes stay intact."""
    p_src = _TagCounter()
    p_src.feed(str(source_html or ""))
    p_src.close()

    p_dst = _TagCounter()
    p_dst.feed(str(translated_html or ""))
    p_dst.close()

    errors: list[str] = []
    if p_src.open_tags != p_dst.open_tags:
        errors.append(
            f"html_open_tags_mismatch: expected={dict(p_src.open_tags)} got={dict(p_dst.open_tags)}"
        )
    if p_src.close_tags != p_dst.close_tags:
        errors.append(
            f"html_close_tags_mismatch: expected={dict(p_src.close_tags)} got={dict(p_dst.close_tags)}"
        )
    if p_src.comments != p_dst.comments:
        errors.append("gutenberg_block_comments_mismatch")
    if check_url_attrs:
        if p_src.hrefs != p_dst.hrefs:
            errors.append(
                f"html_href_mismatch: expected={dict(p_src.hrefs)} got={dict(p_dst.hrefs)}"
            )
        if p_src.srcs != p_dst.srcs:
            errors.append(
                f"html_src_mismatch: expected={dict(p_src.srcs)} got={dict(p_dst.srcs)}"
            )
    return len(errors) == 0, errors


# --------------------------------------------------------------------------- #
# Elementor _elementor_data JSON walker
# --------------------------------------------------------------------------- #

ELEMENTOR_TEXT_KEYS = frozenset(
    {
        "title",
        "editor",
        "text",
        "html",
        "button_text",
        "heading",
        "description",
        "tab_title",
        "tab_content",
        "placeholder",
        "label",
        "prefix",
        "suffix",
        "caption",
        "alert_title",
        "alert_description",
    }
)


@dataclass(frozen=True)
class ElementorSegment:
    path: str  # e.g. "el_abc.settings.title" or "el_abc.settings.tabs[0].tab_title"
    widget_id: str
    key: str
    text: str


def _walk_elementor_extract(
    node: Any,
    *,
    widget_id: str,
    prefix: str,
    out: list[ElementorSegment],
) -> None:
    if isinstance(node, list):
        for idx, item in enumerate(node):
            if isinstance(item, dict) and "id" in item and ("elType" in item or "settings" in item):
                wid = str(item.get("id") or f"idx_{idx}")
                settings = item.get("settings")
                if isinstance(settings, dict):
                    _walk_elementor_extract(
                        settings,
                        widget_id=wid,
                        prefix=f"{wid}.settings",
                        out=out,
                    )
                children = item.get("elements")
                if isinstance(children, list):
                    _walk_elementor_extract(children, widget_id=wid, prefix=prefix, out=out)
            else:
                _walk_elementor_extract(
                    item,
                    widget_id=widget_id,
                    prefix=f"{prefix}[{idx}]",
                    out=out,
                )
    elif isinstance(node, dict):
        for key, val in node.items():
            cur_path = f"{prefix}.{key}" if prefix else key
            if key in ELEMENTOR_TEXT_KEYS and isinstance(val, str) and val.strip():
                out.append(ElementorSegment(path=cur_path, widget_id=widget_id, key=key, text=val))
            elif isinstance(val, (dict, list)):
                _walk_elementor_extract(val, widget_id=widget_id, prefix=cur_path, out=out)


def extract_elementor_segments(elementor_json: str | list[Any]) -> list[ElementorSegment]:
    """Extract translatable widget text fields from ``_elementor_data`` JSON."""
    data = json.loads(elementor_json) if isinstance(elementor_json, str) else elementor_json
    if not isinstance(data, list):
        raise ValueError("Elementor data must be a JSON list of elements")
    out: list[ElementorSegment] = []
    _walk_elementor_extract(data, widget_id="root", prefix="", out=out)
    return out


def _rewrite_url_str(
    url: str,
    *,
    slug_map: dict[str, str] | None = None,
    source_host: str | None = None,
    target_host: str | None = None,
) -> str:
    raw = str(url or "").strip()
    if not raw:
        return raw
    updated = raw
    if source_host and target_host:
        parsed = urlparse(updated)
        if (parsed.hostname or "").lower() == source_host.lower():
            updated = updated.replace(parsed.hostname or source_host, target_host, 1)
    if slug_map:
        for src_path, dst_path in slug_map.items():
            if src_path and src_path in updated:
                updated = updated.replace(src_path, dst_path)
    return updated


def _walk_elementor_apply(
    node: Any,
    *,
    widget_id: str,
    prefix: str,
    translations: dict[str, str],
    slug_map: dict[str, str] | None,
    source_host: str | None,
    target_host: str | None,
) -> None:
    if isinstance(node, list):
        for idx, item in enumerate(node):
            if isinstance(item, dict) and "id" in item and ("elType" in item or "settings" in item):
                wid = str(item.get("id") or f"idx_{idx}")
                settings = item.get("settings")
                if isinstance(settings, dict):
                    _walk_elementor_apply(
                        settings,
                        widget_id=wid,
                        prefix=f"{wid}.settings",
                        translations=translations,
                        slug_map=slug_map,
                        source_host=source_host,
                        target_host=target_host,
                    )
                children = item.get("elements")
                if isinstance(children, list):
                    _walk_elementor_apply(
                        children,
                        widget_id=wid,
                        prefix=prefix,
                        translations=translations,
                        slug_map=slug_map,
                        source_host=source_host,
                        target_host=target_host,
                    )
            else:
                _walk_elementor_apply(
                    item,
                    widget_id=widget_id,
                    prefix=f"{prefix}[{idx}]",
                    translations=translations,
                    slug_map=slug_map,
                    source_host=source_host,
                    target_host=target_host,
                )
    elif isinstance(node, dict):
        for key, val in list(node.items()):
            cur_path = f"{prefix}.{key}" if prefix else key
            if key in ELEMENTOR_TEXT_KEYS and cur_path in translations and isinstance(val, str):
                node[key] = translations[cur_path]
            elif key == "url" and isinstance(val, str) and (slug_map or source_host):
                node[key] = _rewrite_url_str(
                    val,
                    slug_map=slug_map,
                    source_host=source_host,
                    target_host=target_host,
                )
            elif isinstance(val, (dict, list)):
                _walk_elementor_apply(
                    val,
                    widget_id=widget_id,
                    prefix=cur_path,
                    translations=translations,
                    slug_map=slug_map,
                    source_host=source_host,
                    target_host=target_host,
                )


def reassemble_elementor_segments(
    elementor_json: str | list[Any],
    translations: dict[str, str],
    *,
    slug_map: dict[str, str] | None = None,
    source_host: str | None = None,
    target_host: str | None = None,
) -> str:
    """Apply translated text fields & deterministic URL rewrites back into Elementor JSON."""
    parsed = json.loads(elementor_json) if isinstance(elementor_json, str) else copy.deepcopy(elementor_json)
    if not isinstance(parsed, list):
        raise ValueError("Elementor data must be a JSON list of elements")
    _walk_elementor_apply(
        parsed,
        widget_id="root",
        prefix="",
        translations=translations,
        slug_map=slug_map,
        source_host=source_host,
        target_host=target_host,
    )
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Pure-Python Gettext .po / .pot parser & renderer
# --------------------------------------------------------------------------- #

DANISH_PLURAL_FORMS = "nplurals=2; plural=(n != 1);"


@dataclass
class PoEntry:
    msgid: str
    msgstr: str = ""
    msgctxt: str | None = None
    msgid_plural: str | None = None
    msgstr_plural: dict[int, str] = field(default_factory=dict)
    comments: list[str] = field(default_factory=list)


def _po_unescape(quoted: str) -> str:
    s = quoted.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "r":
                out.append("\r")
            elif nxt == '"':
                out.append('"')
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append("\\" + nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _po_escape(text: str) -> str:
    escaped = (
        str(text)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def parse_po_file(text: str) -> list[PoEntry]:
    """Parse a gettext ``.po``/``.pot`` file preserving ``msgctxt``, plurals, and comments."""
    entries: list[PoEntry] = []
    cur: PoEntry | None = None
    comments: list[str] = []
    active_field: str | None = None
    active_plural_idx: int | None = None

    def _flush() -> None:
        nonlocal cur, comments, active_field, active_plural_idx
        if cur is not None:
            entries.append(cur)
        cur = None
        comments = []
        active_field = None
        active_plural_idx = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("#"):
            if cur is not None:
                _flush()
            comments.append(line)
            continue
        if line.startswith("msgctxt "):
            if cur is not None and cur.msgid != "":
                _flush()
            if cur is None:
                cur = PoEntry(msgid="", comments=list(comments))
                comments = []
            cur.msgctxt = _po_unescape(line[len("msgctxt ") :])
            active_field = "msgctxt"
            continue
        if line.startswith("msgid_plural "):
            if cur is None:
                cur = PoEntry(msgid="", comments=list(comments))
                comments = []
            cur.msgid_plural = _po_unescape(line[len("msgid_plural ") :])
            active_field = "msgid_plural"
            continue
        if line.startswith("msgid "):
            if cur is not None and (cur.msgid != "" or cur.msgstr != "" or cur.msgstr_plural):
                _flush()
            if cur is None:
                cur = PoEntry(msgid="", comments=list(comments))
                comments = []
            cur.msgid = _po_unescape(line[len("msgid ") :])
            active_field = "msgid"
            continue
        m_pl = re.match(r"^msgstr\[(\d+)\]\s+(.*)$", line)
        if m_pl:
            if cur is None:
                cur = PoEntry(msgid="", comments=list(comments))
                comments = []
            idx = int(m_pl.group(1))
            cur.msgstr_plural[idx] = _po_unescape(m_pl.group(2))
            active_field = "msgstr_plural"
            active_plural_idx = idx
            continue
        if line.startswith("msgstr "):
            if cur is None:
                cur = PoEntry(msgid="", comments=list(comments))
                comments = []
            cur.msgstr = _po_unescape(line[len("msgstr ") :])
            active_field = "msgstr"
            continue
        if line.startswith('"') and cur is not None and active_field:
            chunk = _po_unescape(line)
            if active_field == "msgctxt":
                cur.msgctxt = (cur.msgctxt or "") + chunk
            elif active_field == "msgid":
                cur.msgid += chunk
            elif active_field == "msgid_plural":
                cur.msgid_plural = (cur.msgid_plural or "") + chunk
            elif active_field == "msgstr":
                cur.msgstr += chunk
            elif active_field == "msgstr_plural" and active_plural_idx is not None:
                cur.msgstr_plural[active_plural_idx] = (
                    cur.msgstr_plural.get(active_plural_idx, "") + chunk
                )

    _flush()
    return entries


def _format_po_value(keyword: str, value: str) -> list[str]:
    if "\n" not in value:
        return [f"{keyword} {_po_escape(value)}"]
    lines = [f'{keyword} ""']
    parts = value.splitlines(keepends=True)
    for part in parts:
        lines.append(_po_escape(part))
    return lines


def render_po_file(
    entries: list[PoEntry],
    *,
    locale: str = "da_DK",
    plural_forms: str = DANISH_PLURAL_FORMS,
) -> str:
    """Render gettext entries into a valid UTF-8 ``.po`` file with Danish Plural-Forms header."""
    blocks: list[str] = []
    has_header = any(e.msgid == "" and e.msgctxt is None for e in entries)
    rendered_entries = list(entries)
    if not has_header:
        header = PoEntry(
            msgid="",
            msgstr=(
                "Content-Type: text/plain; charset=UTF-8\n"
                "Content-Transfer-Encoding: 8bit\n"
                f"Language: {locale}\n"
                f"Plural-Forms: {plural_forms}\n"
            ),
        )
        rendered_entries.insert(0, header)

    for entry in rendered_entries:
        lines: list[str] = list(entry.comments)
        if entry.msgctxt is not None:
            lines.extend(_format_po_value("msgctxt", entry.msgctxt))
        if entry.msgid == "" and entry.msgctxt is None:
            hdr = entry.msgstr
            if "Language:" in hdr:
                hdr = re.sub(r"Language:\s*[^\n]*", f"Language: {locale}", hdr)
            else:
                hdr = hdr.rstrip("\n") + f"\nLanguage: {locale}\n"
            if "Plural-Forms:" in hdr:
                hdr = re.sub(r"Plural-Forms:\s*[^\n]*", f"Plural-Forms: {plural_forms}", hdr)
            else:
                hdr = hdr.rstrip("\n") + f"\nPlural-Forms: {plural_forms}\n"
            lines.extend(_format_po_value("msgid", ""))
            lines.extend(_format_po_value("msgstr", hdr))
        else:
            lines.extend(_format_po_value("msgid", entry.msgid))
            if entry.msgid_plural is not None:
                lines.extend(_format_po_value("msgid_plural", entry.msgid_plural))
                for idx in sorted(entry.msgstr_plural):
                    lines.extend(_format_po_value(f"msgstr[{idx}]", entry.msgstr_plural[idx]))
            else:
                lines.extend(_format_po_value("msgstr", entry.msgstr))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"
