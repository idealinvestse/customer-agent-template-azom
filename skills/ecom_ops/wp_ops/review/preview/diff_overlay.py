"""HTML fragment diff overlay with static WordPress i18n expansion, CSS diagnostics, and sandbox shim."""

from __future__ import annotations

import difflib
import html as html_lib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from ecom_ops.wp_ops.html_sanitize import _neutralize_overlay_fragment
from ecom_ops.wp_ops.review.preview.product_overlay import (
    _build_ws_regex,
    apply_product_edits_overlay,
)
from ecom_ops.wp_ops.review.preview.shell import (
    _MAX_HUNKS,
    OverlayHunk,
    OverlayResult,
    _check_html_size,
    _excerpt,
    _inject_css_blocks,
    distinctive_token,
    strip_css_header,
)

_FRAGMENT_SUFFIXES = (".php", ".html")
UNPREVIEWED_CODE_SUFFIXES = (".php", ".phtml", ".inc", ".js", ".mjs", ".cjs")
SHIM_POSITIONS = frozenset({"replace_inner", "prepend", "append", "before", "after"})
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
_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?(?:\*/|$)")
_KEYFRAMES_RE = re.compile(r"@(?:-webkit-|-moz-|-o-)?keyframes\s+[A-Za-z0-9_-]+", re.IGNORECASE)
_PSEUDO_SUFFIX_RE = re.compile(r"(?:::?[A-Za-z-]+(?:\([^)]*\))?)+$")
_ATTR_SEL_RE = re.compile(
    r"""\[\s*([A-Za-z0-9_:-]+)\s*(?:([*^$|~]?=)\s*(?:"([^"]*)"|'([^']*)'|([^\]]+)))?\s*\]"""
)
_SIMPLE_SEL_TOKEN_RE = re.compile(
    r"""(?:\*|[A-Za-z][A-Za-z0-9_-]*|#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[^\]]+\])"""
)
_PHP_I18N_TAG_RE = re.compile(
    r"<\?(?:php|=)?\s*(?:echo\s+)?(?P<fn>__|esc_html__|esc_attr__|_e|esc_html_e|esc_attr_e)\s*\(\s*"
    r"(?P<q>['\"])(?P<msg>(?:\\.|(?!(?P=q))[^\\])*?)(?P=q)"
    r"(?:\s*,\s*(?P<dq>['\"])(?:\\.|(?!(?P=dq))[^\\])*?(?P=dq))?\s*\)\s*;?\s*\?>",
)
_PHP_I18N_CONTEXT_TAG_RE = re.compile(
    r"<\?(?:php|=)?\s*(?:echo\s+)?(?P<fn>_x|_ex|esc_html_x|esc_attr_x)\s*\(\s*"
    r"(?P<q>['\"])(?P<msg>(?:\\.|(?!(?P=q))[^\\])*?)(?P=q)\s*,\s*"
    r"(?P<cq>['\"])(?:\\.|(?!(?P=cq))[^\\])*?(?P=cq)"
    r"(?:\s*,\s*(?P<dq>['\"])(?:\\.|(?!(?P=dq))[^\\])*?(?P=dq))?\s*\)\s*;?\s*\?>",
)


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str]
    classes: frozenset[str]
    node_id: str
    parent: _DomNode | None
    open_start: int
    open_end: int
    close_start: int
    close_end: int


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx == -1:
            break
        pos = idx + 1
        offsets.append(pos)
    return offsets


def _find_tag_close(html: str, start: int) -> int:
    in_quote: str | None = None
    idx = start
    length = len(html)
    while idx < length:
        ch = html[idx]
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
        elif ch in ("'", '"'):
            in_quote = ch
        elif ch == ">":
            return idx + 1
        idx += 1
    return length


class _SpanDomParser(HTMLParser):
    """Lightweight stdlib HTML parser recording element char spans and parent links."""

    def __init__(self, raw_html: str) -> None:
        super().__init__(convert_charrefs=True)
        self._html = raw_html
        self._offsets = _line_offsets(raw_html)
        self._stack: list[_DomNode] = []
        self.nodes: list[_DomNode] = []

    def _cur_offset(self) -> int:
        lineno, col = self.getpos()
        if 1 <= lineno <= len(self._offsets):
            return self._offsets[lineno - 1] + col
        return len(self._html)

    def _make_node(
        self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool
    ) -> _DomNode:
        low = tag.lower()
        attr_map: dict[str, str] = {}
        for k, v in attrs:
            if k:
                attr_map[k.lower()] = "" if v is None else str(v)
        classes = frozenset(tok for tok in attr_map.get("class", "").split() if tok)
        node_id = attr_map.get("id", "").strip()
        open_start = self._cur_offset()
        open_end = _find_tag_close(self._html, open_start)
        parent = self._stack[-1] if self._stack else None
        node = _DomNode(
            tag=low,
            attrs=attr_map,
            classes=classes,
            node_id=node_id,
            parent=parent,
            open_start=open_start,
            open_end=open_end,
            close_start=open_end if self_closing else len(self._html),
            close_end=open_end if self_closing else len(self._html),
        )
        self.nodes.append(node)
        return node

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        is_void = low in _VOID_HTML_TAGS
        node = self._make_node(low, attrs, self_closing=is_void)
        if not is_void:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._make_node(tag.lower(), attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        close_start = self._cur_offset()
        close_end = _find_tag_close(self._html, close_start)
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx].tag == low:
                node = self._stack[idx]
                node.close_start = close_start
                node.close_end = close_end
                # Close any unclosed descendants cleanly at parent's close_start.
                for child in self._stack[idx + 1 :]:
                    child.close_start = close_start
                    child.close_end = close_start
                del self._stack[idx:]
                break


def _parse_dom_nodes(raw_html: str) -> list[_DomNode]:
    parser = _SpanDomParser(raw_html)
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return parser.nodes
    return parser.nodes


def _match_attr_condition(node: _DomNode, attr_expr: str) -> bool:
    m = _ATTR_SEL_RE.fullmatch(attr_expr.strip())
    if m is None:
        return False
    name = m.group(1).lower()
    if name not in node.attrs:
        return False
    op = m.group(2)
    if not op:
        return True
    expected = m.group(3) if m.group(3) is not None else (
        m.group(4) if m.group(4) is not None else (m.group(5) or "").strip()
    )
    actual = node.attrs[name]
    if op == "=":
        return actual == expected
    if op == "~=":
        return expected in actual.split()
    if op == "|=":
        return actual == expected or actual.startswith(expected + "-")
    if op == "^=":
        return bool(expected) and actual.startswith(expected)
    if op == "$=":
        return bool(expected) and actual.endswith(expected)
    if op == "*=":
        return bool(expected) and expected in actual
    return False


def _match_compound_selector(node: _DomNode, compound: str) -> bool:
    cleaned = _PSEUDO_SUFFIX_RE.sub("", compound.strip())
    if not cleaned:
        return False
    tokens = _SIMPLE_SEL_TOKEN_RE.findall(cleaned)
    if not tokens or "".join(tokens) != cleaned:
        return False
    for tok in tokens:
        if tok == "*":
            continue
        if tok.startswith("#"):
            if node.node_id != tok[1:]:
                return False
        elif tok.startswith("."):
            if tok[1:] not in node.classes:
                return False
        elif tok.startswith("["):
            if not _match_attr_condition(node, tok):
                return False
        else:
            if node.tag != tok.lower():
                return False
    return True


def _split_selector_parts(single_selector: str) -> list[tuple[str, str]]:
    """Parse one selector (no commas) into ``[(combinator, compound), ...]`` left-to-right."""
    # Normalize spaces around '>' while keeping attribute brackets intact.
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    bracket_depth = 0
    paren_depth = 0
    pending_comb = ""
    i = 0
    s = single_selector.strip()
    while i < len(s):
        ch = s[i]
        if ch == "[":
            bracket_depth += 1
            buf.append(ch)
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            buf.append(ch)
        elif ch == "(":
            paren_depth += 1
            buf.append(ch)
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
        elif bracket_depth == 0 and paren_depth == 0 and ch in (" ", "\t", "\n", "\r", ">"):
            token = "".join(buf).strip()
            if token:
                parts.append((pending_comb, token))
                buf = []
                pending_comb = " "
            if ch == ">":
                pending_comb = ">"
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append((pending_comb, tail))
    return parts


def _node_matches_single_selector(node: _DomNode, parts: list[tuple[str, str]]) -> bool:
    if not parts:
        return False
    comb, compound = parts[-1]
    if not _match_compound_selector(node, compound):
        return False
    if len(parts) == 1:
        return True
    rest = parts[:-1]
    if comb == ">":
        return node.parent is not None and _node_matches_single_selector(node.parent, rest)
    ancestor = node.parent
    while ancestor is not None:
        if _node_matches_single_selector(ancestor, rest):
            return True
        ancestor = ancestor.parent
    return False


def _split_selector_list(selector: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    bracket_depth = 0
    paren_depth = 0
    for ch in selector:
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
        elif ch == "," and bracket_depth == 0 and paren_depth == 0:
            item = "".join(buf).strip()
            if item:
                out.append(item)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def match_dom_selector(nodes: Sequence[_DomNode], selector: str) -> list[_DomNode]:
    """Return DOM nodes matching a CSS selector (supports commas, ``>``, descendants, tag/#id/.cls/[attr])."""
    alternatives = [
        _split_selector_parts(sel) for sel in _split_selector_list(selector) if sel.strip()
    ]
    alternatives = [alt for alt in alternatives if alt]
    if not alternatives:
        return []
    matched: list[_DomNode] = []
    for node in nodes:
        if any(_node_matches_single_selector(node, alt) for alt in alternatives):
            matched.append(node)
    return matched


def _extract_css_selectors(css_text: str, *, max_selectors: int = 30) -> list[str]:
    """Extract top-level and ``@media``/``@supports`` rule selectors from CSS (skipping ``@keyframes``)."""
    cleaned = _CSS_COMMENT_RE.sub("", strip_css_header(css_text or ""))
    selectors: list[str] = []
    seen: set[str] = set()

    def _walk(src: str) -> None:
        i = 0
        n = len(src)
        while i < n and len(selectors) < max_selectors:
            while i < n and src[i] in " \t\r\n;":
                i += 1
            if i >= n:
                break
            brace_idx = src.find("{", i)
            semi_idx = src.find(";", i)
            if brace_idx == -1:
                break
            if semi_idx != -1 and semi_idx < brace_idx:
                i = semi_idx + 1
                continue
            prelude = src[i:brace_idx].strip()
            depth = 1
            j = brace_idx + 1
            while j < n and depth > 0:
                if src[j] == "{":
                    depth += 1
                elif src[j] == "}":
                    depth -= 1
                j += 1
            body = src[brace_idx + 1 : j - 1] if depth == 0 else src[brace_idx + 1 :]
            i = j
            if not prelude:
                continue
            low_prelude = prelude.lower()
            if low_prelude.startswith("@"):
                if low_prelude.startswith(("@media", "@supports", "@layer", "@container")):
                    _walk(body)
                continue
            for raw_sel in _split_selector_list(prelude):
                sel = " ".join(raw_sel.split())
                if not sel or sel in seen:
                    continue
                seen.add(sel)
                selectors.append(sel)
                if len(selectors) >= max_selectors:
                    break

    _walk(cleaned)
    return selectors


def count_css_selector_matches(
    html: str,
    css_texts: Sequence[str],
    *,
    max_selectors: int = 30,
) -> dict[str, int]:
    """Count best-effort DOM matches in ``html`` for selectors declared in ``css_texts``."""
    combined_selectors: list[str] = []
    seen: set[str] = set()
    for css_body in css_texts:
        if not css_body:
            continue
        for sel in _extract_css_selectors(css_body, max_selectors=max_selectors):
            if sel not in seen:
                seen.add(sel)
                combined_selectors.append(sel)
            if len(combined_selectors) >= max_selectors:
                break
        if len(combined_selectors) >= max_selectors:
            break
    if not combined_selectors:
        return {}
    nodes = _parse_dom_nodes(html)
    counts: dict[str, int] = {}
    for sel in combined_selectors:
        counts[sel] = len(match_dom_selector(nodes, sel))
    return counts


def has_active_keyframes(css_texts: Sequence[str]) -> bool:
    """Return True when any injected/shim CSS defines an ``@keyframes`` animation."""
    for css_body in css_texts:
        if not css_body:
            continue
        cleaned = _CSS_COMMENT_RE.sub("", str(css_body))
        if _KEYFRAMES_RE.search(cleaned):
            return True
    return False


def apply_preview_shim(
    html: str,
    *,
    selector: str,
    position: str,
    sanitized_html: str,
    shim_css: str = "",
) -> tuple[str, bool, int]:
    """Inject a sanitized HTML/CSS sandbox preview shim at ``selector``/``position``.

    Returns ``(updated_html, matched, injected_css_bytes)``.
    """
    _check_html_size(html)
    if position not in SHIM_POSITIONS:
        raise ValueError("InvalidShimPosition")
    nodes = _parse_dom_nodes(html)
    matched = match_dom_selector(nodes, selector)
    if not matched:
        return html, False, 0
    target = matched[0]
    fragment = sanitized_html or ""
    if position == "replace_inner":
        updated = html[: target.open_end] + fragment + html[target.close_start :]
    elif position == "prepend":
        updated = html[: target.open_end] + fragment + html[target.open_end :]
    elif position == "append":
        updated = html[: target.close_start] + fragment + html[target.close_start :]
    elif position == "before":
        updated = html[: target.open_start] + fragment + html[target.open_start :]
    else:  # "after"
        updated = html[: target.close_end] + fragment + html[target.close_end :]
    _check_html_size(updated)

    injected_css_bytes = 0
    if shim_css and shim_css.strip():
        updated, injected_css_bytes = _inject_css_blocks(
            updated,
            [("preview-shim", shim_css)],
            marker="preview-shim",
        )
        _check_html_size(updated)
    return updated, True, injected_css_bytes


def find_new_unpreviewed_files(
    work_paths: Sequence[str],
    existing_paths: set[str] | frozenset[str],
) -> list[str]:
    """Return newly created ``.php``/``.js`` files in ``work/`` that static overlay cannot execute."""
    found: list[str] = []
    for rel in work_paths:
        if rel in existing_paths:
            continue
        if rel.lower().endswith(UNPREVIEWED_CODE_SUFFIXES):
            found.append(rel)
    return sorted(found)


def evaluate_overlay_noop(
    live_html: str,
    overlay: OverlayResult,
    *,
    new_unpreviewed_files: Sequence[str] = (),
    has_product_edits: bool = False,
    shim_applied: bool = False,
    shim_selector_missing: str | None = None,
) -> dict[str, Any]:
    """Deterministically detect whether static overlay produced zero visible changes before Chrome."""
    counts = {
        kind_name: sum(1 for h in overlay.hunks if h.kind == kind_name)
        for kind_name in ("applied", "unmatched", "php_skipped", "insert_unanchored")
    }
    unpreviewed = sorted({str(p) for p in new_unpreviewed_files if isinstance(p, str) and p})
    is_noop = overlay.html == live_html or (
        counts["applied"] == 0
        and overlay.injected_css_bytes == 0
        and not has_product_edits
        and not shim_applied
    )
    if not is_noop:
        return {
            "overlay_noop": False,
            "preview_rendered_changes": True,
            "preview_noop_reason": None,
            "preview_hint": None,
            "new_unpreviewed_files": unpreviewed,
            "counts": counts,
        }

    has_php_unpreviewed = (
        counts["php_skipped"] > 0
        or any(p.lower().endswith((".php", ".phtml", ".inc")) for p in unpreviewed)
        or any(
            h.kind != "applied" and h.path.lower().endswith((".php", ".phtml", ".inc"))
            for h in overlay.hunks
        )
    )
    reason = (
        "php_not_executed_in_static_overlay"
        if has_php_unpreviewed
        else "no_visible_static_changes"
    )
    if shim_selector_missing:
        hint = (
            f"preview_shim.selector ('{shim_selector_missing}') matchade 0 element på sidan. "
            "Hämta sidans riktiga selektorer med wp_fetch_page_html och skicka preview_shim igen "
            "eller lägg visuell CSS i style.css."
        )
    elif has_php_unpreviewed:
        hint = (
            "Statisk live-overlay exekverar inte PHP-kod (t.ex. functions.php eller nya .php-filer), "
            "så inga synliga ändringar kunde renderas. Lägg visuell CSS/HTML i style.css eller "
            "skicka med preview_shim={selector, position, html, css} på wp_preview_page för att "
            "förhandsvisa det renderade resultatet i sandlådan medan PHP-koden ligger kvar i arbetsytan."
        )
    else:
        hint = (
            "Inga synliga statiska HTML- eller CSS-ändringar träffade sidan i förhandsvisningen. "
            "Lägg visuell CSS/HTML i style.css, kontrollera path, eller skicka med "
            "preview_shim={selector, position, html, css} på wp_preview_page."
        )
    return {
        "overlay_noop": True,
        "preview_rendered_changes": False,
        "preview_noop_reason": reason,
        "preview_hint": hint,
        "new_unpreviewed_files": unpreviewed,
        "counts": counts,
    }


def _unescape_php_literal(text: str, quote: str) -> str:
    return text.replace(f"\\{quote}", quote).replace("\\\\", "\\")


def _expand_php_i18n_literals(text: str) -> str:
    """Render static WordPress i18n string-literal tags into plain HTML text without executing PHP."""
    if "<?" not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        fn = match.group("fn")
        raw = _unescape_php_literal(match.group("msg"), match.group("q"))
        if fn.startswith("esc_"):
            return html_lib.escape(raw, quote=True)
        return _neutralize_overlay_fragment(raw)

    expanded = _PHP_I18N_TAG_RE.sub(_repl, text)
    if "<?" in expanded:
        expanded = _PHP_I18N_CONTEXT_TAG_RE.sub(_repl, expanded)
    return expanded


def _has_php(line: str) -> bool:
    return "<?" in line or "?>" in line


def _advance_php_state(line: str, in_php: bool) -> tuple[bool, bool]:
    """Return ``(line_has_php, next_in_php)`` tracking multi-line ``<?php ... ?>`` blocks."""
    has_marker = "<?" in line or "?>" in line
    if not has_marker:
        return in_php, in_php
    pos = 0
    state = in_php
    n = len(line)
    while pos < n:
        if not state:
            open_idx = line.find("<?", pos)
            if open_idx == -1:
                break
            state = True
            pos = open_idx + 2
        else:
            close_idx = line.find("?>", pos)
            if close_idx == -1:
                break
            state = False
            pos = close_idx + 2
    return True, state


def _php_open_before(lines: Sequence[str], end_idx: int) -> bool:
    """Return True if ``lines[:end_idx]`` leaves a ``<?php`` block open at ``end_idx``."""
    state = False
    for line in lines[: max(0, end_idx)]:
        _has, state = _advance_php_state(line, state)
    return state


def _split_pure_html_blocks(
    lines: Sequence[str],
    *,
    start_in_php: bool = False,
) -> tuple[list[list[str]], bool]:
    """Split a diff hunk's rendered lines into contiguous pure-HTML sub-blocks vs PHP lines."""
    blocks: list[list[str]] = []
    cur: list[str] = []
    saw_php = False
    state = start_in_php
    for line in lines:
        line_is_php, state = _advance_php_state(line, state)
        if line_is_php:
            saw_php = True
            if cur:
                trimmed = _trim_blank_lines(cur)
                if trimmed:
                    blocks.append(trimmed)
                cur = []
        else:
            cur.append(line)
    if cur:
        trimmed = _trim_blank_lines(cur)
        if trimmed:
            blocks.append(trimmed)
    return blocks, saw_php


def _trim_blank_lines(lines: Sequence[str]) -> list[str]:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return list(lines[start:end])


def _find_anchor_line(before_lines: list[str], insert_idx: int) -> str | None:
    # Precompute open-PHP state across before_lines[:insert_idx] so pure-PHP lines are never used as anchors.
    in_php_flags: list[bool] = []
    state = False
    for line in before_lines[: max(0, insert_idx)]:
        expanded = _expand_php_i18n_literals(line)
        is_php, state = _advance_php_state(expanded, state)
        in_php_flags.append(is_php)
    for idx in range(insert_idx - 1, -1, -1):
        if in_php_flags[idx]:
            continue
        candidate = _expand_php_i18n_literals(before_lines[idx])
        if candidate.strip() and not _has_php(candidate):
            return candidate
    return None


def has_previewable_static_html_diff(before_text: str, after_text: str) -> bool:
    """Fast local check (<1ms) for whether a ``.php``/``.html`` diff contains any non-PHP HTML hunk."""
    before_lines = before_text.splitlines()
    after_lines = after_text.splitlines()
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_in_php = _php_open_before(before_lines, i1)
        new_in_php = _php_open_before(after_lines, j1)
        rendered_old = [_expand_php_i18n_literals(line) for line in before_lines[i1:i2]]
        rendered_new = [_expand_php_i18n_literals(line) for line in after_lines[j1:j2]]
        old_blocks, old_php = _split_pure_html_blocks(rendered_old, start_in_php=old_in_php)
        new_blocks, new_php = _split_pure_html_blocks(rendered_new, start_in_php=new_in_php)
        if not old_php and not new_php:
            if old_blocks or new_blocks:
                return True
        elif old_blocks and len(old_blocks) == len(new_blocks):
            if any(ob != nb for ob, nb in zip(old_blocks, new_blocks, strict=True)):
                return True
        elif tag == "insert" and not old_blocks and new_blocks:
            return True
    return False


def extract_landmark_selectors(html: str, *, max_selectors: int = 6) -> list[str]:
    """Extract concise landmark CSS selectors from HTML without network I/O (for preview_shim hints)."""
    if not html:
        return []
    nodes = _parse_dom_nodes(html)
    out: list[str] = []
    seen: set[str] = set()
    landmark_tags = ("main", "header", "footer", "section", "article")
    for node in nodes:
        if len(out) >= max_selectors:
            break
        sel: str | None = None
        if node.node_id and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,48}", node.node_id):
            if node.tag in landmark_tags or node.tag == "div":
                sel = f"#{node.node_id}"
        elif node.tag in landmark_tags:
            cls = next(
                (c for c in sorted(node.classes) if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,40}", c)),
                "",
            )
            sel = f"{node.tag}.{cls}" if cls else node.tag
        if sel and sel not in seen:
            seen.add(sel)
            out.append(sel)
    return out


def apply_overlay(
    live_html: str,
    changes: list[tuple[str, str, str]],
    *,
    child_css: str | None = None,
    extra_css_files: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    product_edits: dict[str, Any] | None = None,
) -> OverlayResult:
    """Apply HTML fragments from ``changes``, optional ``child_css``, and optional ``product_edits``."""
    _check_html_size(live_html)

    html = live_html
    hunks: list[OverlayHunk] = []
    first_applied_pair: tuple[str, str] | None = None

    def _apply_replace_block(rel_path: str, old_sub: list[str], new_sub: list[str]) -> None:
        nonlocal html, first_applied_pair
        if len(hunks) >= _MAX_HUNKS:
            return
        old_ex_sub = _excerpt(old_sub)
        new_ex_sub = _excerpt(new_sub)
        old_block = "\n".join(old_sub)
        new_block = _neutralize_overlay_fragment("\n".join(new_sub))
        pattern = _build_ws_regex(old_block)
        match = pattern.search(html) if pattern is not None else None
        if match is None:
            hunks.append(OverlayHunk(rel_path, "unmatched", old_ex_sub, new_ex_sub))
            return
        html = html[: match.start()] + new_block + html[match.end() :]
        _check_html_size(html)
        hunks.append(OverlayHunk(rel_path, "applied", old_ex_sub, new_ex_sub))
        if first_applied_pair is None:
            first_applied_pair = (old_block, new_block)

    def _apply_insert_block(
        rel_path: str,
        before_lines: list[str],
        insert_idx: int,
        new_sub: list[str],
    ) -> None:
        nonlocal html, first_applied_pair
        if len(hunks) >= _MAX_HUNKS:
            return
        new_ex_sub = _excerpt(new_sub)
        anchor = _find_anchor_line(before_lines, insert_idx)
        anchor_re = _build_ws_regex(anchor) if anchor is not None else None
        match = anchor_re.search(html) if anchor_re is not None else None
        if match is None:
            hunks.append(OverlayHunk(rel_path, "insert_unanchored", "", new_ex_sub))
            return
        new_block = _neutralize_overlay_fragment("\n".join(new_sub))
        insertion = f"\n{new_block}" if new_sub else ""
        html = html[: match.end()] + insertion + html[match.end() :]
        _check_html_size(html)
        hunks.append(OverlayHunk(rel_path, "applied", "", new_ex_sub))
        if first_applied_pair is None:
            first_applied_pair = ("", new_block)

    for rel_path, before_text, after_text in changes:
        if len(hunks) >= _MAX_HUNKS:
            break
        if not rel_path.lower().endswith(_FRAGMENT_SUFFIXES):
            continue

        before_lines = before_text.splitlines()
        after_lines = after_text.splitlines()
        matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)

        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if len(hunks) >= _MAX_HUNKS:
                break

            old_lines = before_lines[i1:i2]
            new_lines = after_lines[j1:j2]
            rendered_old_lines = [_expand_php_i18n_literals(line) for line in old_lines]
            rendered_new_lines = [_expand_php_i18n_literals(line) for line in new_lines]
            old_ex = _excerpt(old_lines)
            new_ex = _excerpt(new_lines)

            old_in_php = _php_open_before(before_lines, i1)
            new_in_php = _php_open_before(after_lines, j1)
            old_blocks, old_had_php = _split_pure_html_blocks(rendered_old_lines, start_in_php=old_in_php)
            new_blocks, new_had_php = _split_pure_html_blocks(rendered_new_lines, start_in_php=new_in_php)

            if old_had_php or new_had_php:
                hunks.append(OverlayHunk(rel_path, "php_skipped", old_ex, new_ex))
                # Mixed PHP+HTML hunk: salvage contiguous pure-HTML sub-blocks instead of dropping all HTML.
                if old_blocks and len(old_blocks) == len(new_blocks):
                    for ob, nb in zip(old_blocks, new_blocks, strict=True):
                        if ob == nb:
                            continue
                        _apply_replace_block(rel_path, ob, nb)
                elif tag == "insert" and not old_blocks and new_blocks:
                    for nb in new_blocks:
                        _apply_insert_block(rel_path, before_lines, i1, nb)
                continue

            is_insert = tag == "insert" or not "".join(rendered_old_lines).strip()
            if is_insert:
                _apply_insert_block(rel_path, before_lines, i1, rendered_new_lines)
                continue

            _apply_replace_block(rel_path, rendered_old_lines, rendered_new_lines)

    css_blocks: list[tuple[str, str]] = []
    if child_css:
        css_blocks.append(("", child_css))
    for css_label, css_body in extra_css_files:
        if css_body:
            css_blocks.append((css_label, css_body))
    html, injected_css_bytes = _inject_css_blocks(html, css_blocks, marker="child-css")
    _check_html_size(html)

    highlight = (
        distinctive_token(first_applied_pair[0], first_applied_pair[1])
        if first_applied_pair is not None
        else None
    )

    if isinstance(product_edits, dict) and product_edits:
        prod_res = apply_product_edits_overlay(html, product_edits)
        html = prod_res.html
        hunks.extend(prod_res.hunks)
        if prod_res.highlight_token:
            highlight = prod_res.highlight_token

    return OverlayResult(
        html=html,
        hunks=tuple(hunks),
        injected_css_bytes=injected_css_bytes,
        highlight_token=highlight,
    )


__all__ = [
    "SHIM_POSITIONS",
    "UNPREVIEWED_CODE_SUFFIXES",
    "_extract_css_selectors",
    "apply_overlay",
    "apply_preview_shim",
    "count_css_selector_matches",
    "evaluate_overlay_noop",
    "extract_landmark_selectors",
    "find_new_unpreviewed_files",
    "has_active_keyframes",
    "has_previewable_static_html_diff",
    "match_dom_selector",
]
