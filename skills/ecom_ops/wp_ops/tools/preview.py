"""Live HTML fetch, DOM/CSS element inspection, and screenshot preview WordPress tools."""

from __future__ import annotations

import inspect
import json
import re
import secrets
import urllib.parse
from pathlib import Path
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.file_changes import _MAX_BYTES
from ecom_ops.wp_ops.models import Site
from ecom_ops.wp_ops.review.preview_coordinator import (
    resolve_self_check_image_path,
    save_preview_shim,
    validate_preview_shim,
)
from ecom_ops.wp_ops.review_workspace import ReviewError, workspace_root
from ecom_ops.wp_ops.tools.arg_normalizer import normalize_same_site_url_path
from ecom_ops.wp_ops.tools.html_parse import parse_html_meta
from ecom_ops.wp_ops.tools.registry import register_tool
from ecom_ops.wp_ops.tools.scrub import scrub_nested
from ecom_ops.wp_ops.tools.types import (
    DASHBOARD_REVIEW_PATH_RE,
    PREVIEW_FOCUS_SECTIONS,
    PRODUCT_EDITS_FILE,
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import error_payload, safe_failure
from ecom_ops.wp_ops.tools.workspace_io import (
    resolve_sandbox_preview_meta,
    safe_sandbox_preview_url,
)


def _live_preview_disabled_output(site_id: str) -> ToolOutput:
    err = error_payload("LivePreviewDisabled")
    err["hint"] = (
        "Live-förhandsvisning och live-HTML-hämtning är avstängda "
        "(kräver AZOM_USE_MOCK=0 och AZOM_WP_LIVE_PREVIEW=1 i processmiljön). "
        "Använd wp_list_products/wp_get_product eller wp_list_pages/wp_get_page för metadata, "
        "eller skapa en fristående page_draft i wr-*-arbetsyta."
    )
    return ToolOutput(err, site_id)


def supported_kwargs(fn: Any, extra: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return extra
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return extra
    return {k: v for k, v in extra.items() if k in sig.parameters}


def site_for_preview(tools: Any, site_id: str, actor: str) -> tuple[Site | None, ToolOutput | None]:
    shown = tools.service.show_site(site_id, actor=actor)
    if not shown.ok:
        return None, ToolOutput(safe_failure(shown), site_id)
    site_obj = tools._site_model(site_id)
    if site_obj is None:
        return None, ToolOutput(error_payload("SiteUnavailable"), site_id)
    return site_obj, None


def workspace_product_path(data_dir: Path, site_id: str, plan_id: str) -> str | None:
    from ecom_ops.integrations.wp_live_preview import validate_preview_path

    try:
        ws_root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return None
    edits_file = ws_root / "work" / PRODUCT_EDITS_FILE
    if edits_file.is_symlink() or not edits_file.is_file():
        return None
    try:
        raw = edits_file.read_bytes()
        if len(raw) > _MAX_BYTES or b"\x00" in raw:
            return None
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    raw_path = parsed.get("product_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        clean = validate_preview_path(raw_path)
    except ReviewError:
        return None
    return clean if clean != "/" else None


def _fetch_html_outcome(data: dict[str, Any], _reads: int | None) -> str:
    size = data.get("bytes")
    return f"HTML hämtad ({size} B)" if isinstance(size, int) else "HTML hämtad"


def _inspect_element_outcome(data: dict[str, Any], _reads: int | None) -> str:
    vps = data.get("viewports")
    if isinstance(vps, dict):
        desktop = vps.get("desktop") if isinstance(vps.get("desktop"), dict) else {}
        if desktop.get("found") is True:
            return "element & CSS inspekterat"
        return "element saknades på sidan"
    return "element inspekterat"


def _preview_page_outcome(data: dict[str, Any], _reads: int | None) -> str:
    if data.get("preview_rendered_changes") is False:
        return "ingen synlig ändring i overlay"
    shots = data.get("screenshots")
    n = len(shots) if isinstance(shots, list) else 0
    return f"{n} skärmdumpar" if n else "förhandsvisning klar"


_LANDMARK_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9-]*)\b([^>]*)>", re.S)
_ID_ATTR_RE = re.compile(r"""\bid\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""", re.I)
_CLASS_ATTR_RE = re.compile(r"""\bclass\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""", re.I)
_CSS_IDENT_RE = re.compile(r"^[A-Za-z_-][A-Za-z0-9_-]{1,50}$")
_LANDMARK_TAGS = frozenset(
    {"header", "nav", "main", "section", "article", "aside", "footer", "form", "button", "h1", "h2"}
)
_SKIP_SELECTOR_TAGS = frozenset({"html", "head", "meta", "link", "script", "style", "title", "svg", "path"})


def _extract_landmark_selectors(raw_html: str, *, limit: int = 12) -> list[str]:
    """Extract top landmark/structural CSS selectors (#id, .class) from HTML."""
    prioritized: list[str] = []
    secondary: list[str] = []
    seen: set[str] = set()
    for match in _LANDMARK_TAG_RE.finditer(raw_html[:200_000]):
        tag = match.group(1).lower()
        if tag in _SKIP_SELECTOR_TAGS:
            continue
        attrs = match.group(2) or ""
        is_landmark = tag in _LANDMARK_TAGS
        target_list = prioritized if is_landmark else secondary
        id_m = _ID_ATTR_RE.search(attrs)
        if id_m:
            raw_id = (id_m.group(1) or id_m.group(2) or id_m.group(3) or "").strip()
            if _CSS_IDENT_RE.fullmatch(raw_id):
                sel = f"#{raw_id}"
                if sel not in seen:
                    seen.add(sel)
                    target_list.append(sel)
        cls_m = _CLASS_ATTR_RE.search(attrs)
        if cls_m:
            raw_cls = cls_m.group(1) or cls_m.group(2) or cls_m.group(3) or ""
            for tok in raw_cls.split()[:4]:
                clean_tok = tok.strip()
                if _CSS_IDENT_RE.fullmatch(clean_tok):
                    sel = f".{clean_tok}"
                    if sel not in seen:
                        seen.add(sel)
                        target_list.append(sel)
        if len(prioritized) >= limit:
            break
    combined = prioritized + secondary
    return combined[:limit]


@register_tool(
    name="wp_fetch_page_html",
    group="file",
    label="Hämta renderad HTML",
    short_label="Live-HTML",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "path": {"type": "string", "description": "Publik URL-sökväg på sajten (t.ex. '/' eller '/produkt/...', ej /checkout)."},
            "selector": {"type": "string", "description": "Valfri CSS-selektor för att extrahera ett HTML-snitt."},
            "include_styles": {"type": "boolean", "description": "Om true inkluderas inline-<style>-block (upp till 4 KiB)."},
        },
        "additionalProperties": False,
    },
    outcome=_fetch_html_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_fetch_page_html(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    from ecom_ops.integrations.wp_live_preview import (
        fetch_live_html,
        live_preview_enabled,
        validate_focus_options,
        validate_preview_path,
    )

    site_id = str(ctx.site_id)
    site_obj, denied_out = site_for_preview(tools, site_id, ctx.actor)
    if denied_out is not None:
        return denied_out
    assert site_obj is not None
    if not live_preview_enabled():
        return _live_preview_disabled_output(site_id)
    raw_path = arguments.get("path", "/")
    if raw_path is not None and not isinstance(raw_path, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_selector = arguments.get("selector")
    if raw_selector is not None and not isinstance(raw_selector, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    include_styles = arguments.get("include_styles", False)
    if type(include_styles) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    raw_path_str = str(raw_path or "/").strip()
    if raw_path_str.lower().startswith(("http://", "https://")):
        raw_path_str = normalize_same_site_url_path(
            raw_path_str, site_obj.canonical_url, site_aliases=site_obj.aliases
        )
    dash_match = DASHBOARD_REVIEW_PATH_RE.fullmatch(raw_path_str)
    if dash_match is not None or raw_path_str.lower().startswith(("http://127.0.0.1", "http://localhost")):
        matched_pid = dash_match.group(2) if dash_match is not None else ""
        err = error_payload("InvalidPreviewPath")
        err["recovery_tool"] = "wp_inspect_element"
        err["hint"] = (
            "wp_fetch_page_html hämtar bara publika sidor från livesajten (t.ex. '/produkt/...'), "
            "inte lokala dashboard-länkar (/wp/.../reviews/wr-.../preview). "
            + (
                f"Använd wp_inspect_element(site_id='{site_id}', plan_id='{matched_pid}', selector=...) "
                f"för att inspektera renderad HTML/CSS i sandlådan eller wp_workspace_read_file(plan_id='{matched_pid}', path='style.css')."
                if matched_pid
                else f"Använd wp_inspect_element(site_id='{site_id}', plan_id='wr-...', selector=...) för att inspektera sandlådeförhandsvisningen."
            )
        )
        return ToolOutput(err, site_id)

    try:
        clean_path = validate_preview_path(raw_path_str)
        _sec, clean_selector, _txt, _full = validate_focus_options(focus_selector=raw_selector)
        fetched = fetch_live_html(
            site_obj,
            clean_path,
            **supported_kwargs(fetch_live_html, {"use_cache": True}),
        )
    except ReviewError as exc:
        err = error_payload(exc.error_class)
        if exc.error_class == "PreviewPathRefused":
            err["recovery_tool"] = "wp_search_component"
            err["hint"] = (
                f"Sökvägen '{raw_path_str}' är spärrad av kunddata-/checkout-skyddet "
                "(/checkout, /cart, /my-account, /order-received, /wp-admin får aldrig hämtas direkt). "
                "Inspektera i stället tema-/FunnelKit-mallar med wp_search_component eller wp_list_component_tree, "
                "eller bygg en fristående sandlådeprototyp med wp_workspace_page_draft(shell_path='/')."
            )
        return ToolOutput(err, site_id)

    raw_html = str(fetched.get("html") or "")
    site_host = (urllib.parse.urlparse(str(site_obj.canonical_url or "")).hostname or "").lower()
    parser = parse_html_meta(raw_html, site_host=site_host)

    selector_matched = False
    selector_matches = 0
    extracted_styles = ""
    if include_styles:
        style_blocks = re.findall(r"(?is)<style\b[^>]*>.*?</style>", raw_html)
        if style_blocks:
            extracted_styles, _ = tools._scrub_keep_newlines(
                site_obj, "\n".join(style_blocks), max_bytes=4096
            )
    if clean_selector:
        extracted, selector_matches = tools._extract_html_by_selector(raw_html, clean_selector)
        if extracted:
            selector_matched = True
            source_for_excerpt = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "<script>…</script>", extracted)
        else:
            source_for_excerpt = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "<script>…</script>", raw_html)
            if not include_styles:
                source_for_excerpt = re.sub(r"(?is)<style\b[^>]*>.*?</style>", "<style>…</style>", source_for_excerpt)
    else:
        source_for_excerpt = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "<script>…</script>", raw_html)
        if not include_styles:
            source_for_excerpt = re.sub(r"(?is)<style\b[^>]*>.*?</style>", "<style>…</style>", source_for_excerpt)
    excerpt, excerpt_clipped = tools._scrub_keep_newlines(site_obj, source_for_excerpt, max_bytes=9000)

    payload: dict[str, Any] = {
        "ok": True,
        "status": "read",
        "site_id": site_id,
        "path": clean_path,
        "final_url": str(fetched.get("final_url") or ""),
        "http_status": int(fetched.get("status") or 200),
        "bytes": int(fetched.get("bytes") or len(raw_html.encode("utf-8"))),
        "title": tools._scrub_bounded(site_obj, "".join(parser.title_parts), max_len=200),
        "lang": tools._scrub_bounded(site_obj, parser.lang, max_len=24),
        "meta_description": tools._scrub_bounded(site_obj, parser.meta_desc, max_len=300),
        "canonical": tools._scrub_bounded(site_obj, parser.canonical, max_len=240),
        "h1": [tools._scrub_bounded(site_obj, h, max_len=160) for h in parser.h1_list],
        "counts": {
            "links": parser.links,
            "images": parser.images,
            "images_missing_alt": parser.images_missing_alt,
            "scripts": parser.scripts,
        },
        "external_hosts": parser.external_hosts[:10],
        "html_excerpt": excerpt,
        "truncated": excerpt_clipped,
        "live_calls": True,
    }
    if clean_selector:
        payload["selector"] = clean_selector
        payload["selector_matched"] = selector_matched
        payload["selector_matches"] = selector_matches
        if not selector_matched:
            suggested = _extract_landmark_selectors(raw_html)
            payload["suggested_selectors"] = suggested
            if suggested:
                payload["hint"] = (
                    f"Selektorn '{clean_selector}' matchade 0 element på {clean_path}. "
                    f"Prova t.ex. {', '.join(suggested[:5])} eller använd "
                    f"wp_inspect_element(site_id='{site_id}', path='{clean_path}', selector=...) för renderad DOM/CSS."
                )
            else:
                payload["hint"] = (
                    f"Selektorn '{clean_selector}' matchade 0 element på {clean_path}. "
                    f"Använd wp_inspect_element(site_id='{site_id}', path='{clean_path}', selector=...) eller utelämna selector."
                )
    if include_styles:
        payload["include_styles"] = True
        payload["styles"] = extracted_styles
    return ToolOutput(payload, site_id=site_id)


def _split_multi_css_selector(raw: str) -> list[str]:
    """Split a comma-separated CSS selector list outside brackets/quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    paren_depth = 0
    bracket_depth = 0
    for ch in raw:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
        elif ch == "(":
            paren_depth += 1
            buf.append(ch)
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
        elif ch == "[":
            bracket_depth += 1
            buf.append(ch)
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            buf.append(ch)
        elif ch == "," and paren_depth == 0 and bracket_depth == 0:
            item = " ".join("".join(buf).split()).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = " ".join("".join(buf).split()).strip()
    if tail:
        parts.append(tail)
    return parts


def _invalid_focus_target_output(site_id: str, *, plan_id: Any = None) -> ToolOutput:
    err = error_payload("InvalidFocusTarget")
    err["recovery_tool"] = "wp_inspect_element"
    if isinstance(plan_id, str) and plan_id:
        err["hint"] = (
            "Ogiltig CSS-selektor eller fokusmål för wp_inspect_element. "
            "Varje selektor får vara max 120 tecken utan kontrolltecken/unsafe uttryck; "
            "använd selectors: [...] för upp till 8 selektorer eller utelämna selector "
            f"för att inspektera .azom-page-draft-root i {plan_id}."
        )
    else:
        err["hint"] = (
            "Ogiltig CSS-selektor eller fokusmål för wp_inspect_element. "
            "Ange en giltig CSS-selektor (max 120 tecken), selectors: [...] (upp till 8) eller text."
        )
    return ToolOutput(err, site_id)


@register_tool(
    name="wp_inspect_element",
    group="file",
    label="Inspektera element & CSS",
    short_label="Elementinspektion",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "path": {
                "type": "string",
                "description": (
                    "Publik URL-sökväg på sajten (standard '/'). "
                    "Aldrig /checkout, /cart, /my-account eller /order-received (spärrade för kunddata)."
                ),
            },
            "selector": {"type": "string", "description": "CSS-selektor för elementet som ska inspekteras (t.ex. '.single_add_to_cart_button')."},
            "selectors": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 8,
                "description": "Valfri lista med upp till 8 CSS-selektorer att inspektera i en enda sidladdning.",
            },
            "text": {"type": "string", "description": "Synlig text i elementet att matcha om selector utelämnas."},
            "viewports": {
                "type": "array",
                "items": {"type": "string", "enum": ["desktop", "mobile"]},
                "maxItems": 2,
                "description": "Valfria vyer att inspektera (standard ['desktop', 'mobile']).",
            },
            "plan_id": {"type": "string", "description": "Valfritt wr-*-plan-ID för att inspektera renderad sandlåde-overlay."},
        },
        "additionalProperties": False,
    },
    outcome=_inspect_element_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    deep_phase=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_inspect_element(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    from ecom_ops.integrations.wp_live_preview import (
        inspect_element,
        live_preview_enabled,
        validate_focus_options,
        validate_preview_path,
    )

    site_id = str(ctx.site_id)
    site_obj, denied_out = site_for_preview(tools, site_id, ctx.actor)
    if denied_out is not None:
        return denied_out
    assert site_obj is not None
    if not live_preview_enabled():
        return _live_preview_disabled_output(site_id)

    raw_path = arguments.get("path")
    raw_selector = arguments.get("selector")
    raw_selectors = arguments.get("selectors")
    raw_text = arguments.get("text")
    raw_viewports = arguments.get("viewports")
    plan_id = arguments.get("plan_id")
    if raw_path is not None and not isinstance(raw_path, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_selector is not None and not isinstance(raw_selector, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_text is not None and not isinstance(raw_text, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if isinstance(raw_selector, str):
        raw_selector = " ".join(raw_selector.split()).strip() or None
        if raw_selector and len(raw_selector) > 120 and raw_selectors is None and "," in raw_selector:
            split_sels = _split_multi_css_selector(raw_selector)
            if len(split_sels) > 1:
                raw_selectors = split_sels[:8]
                raw_selector = None
    clean_selectors: list[str] | None = None
    if raw_selectors is not None:
        if (
            not isinstance(raw_selectors, list)
            or not raw_selectors
            or len(raw_selectors) > 8
            or any(not isinstance(item, str) or not item.strip() for item in raw_selectors)
        ):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        raw_selectors = [" ".join(item.split()).strip() for item in raw_selectors]
    clean_viewports: list[str] | None = None
    if raw_viewports is not None:
        if (
            not isinstance(raw_viewports, list)
            or not raw_viewports
            or len(raw_viewports) > 2
            or any(not isinstance(v, str) or v not in {"desktop", "mobile"} for v in raw_viewports)
        ):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        clean_viewports = list(dict.fromkeys(raw_viewports))

    if isinstance(raw_path, str) and raw_path.strip():
        if raw_path.strip().lower().startswith(("http://", "https://")):
            raw_path = normalize_same_site_url_path(
                raw_path.strip(), site_obj.canonical_url, site_aliases=site_obj.aliases
            )
        dm = DASHBOARD_REVIEW_PATH_RE.fullmatch(raw_path.strip())
        if dm is not None:
            if plan_id is None:
                plan_id = dm.group(2)
            raw_path = None

    try:
        _sec, clean_selector, clean_text, _full = validate_focus_options(
            focus_selector=raw_selector,
            focus_text=raw_text,
        )
        if raw_selectors is not None:
            validated_sels: list[str] = []
            for sel in raw_selectors:
                _, v_sel, _, _ = validate_focus_options(focus_selector=sel)
                if v_sel and v_sel not in validated_sels:
                    validated_sels.append(v_sel)
            if clean_selector and clean_selector not in validated_sels:
                validated_sels.insert(0, clean_selector)
            clean_selectors = validated_sels[:8] if validated_sels else None
    except ReviewError as exc:
        if exc.error_class == "InvalidFocusTarget":
            return _invalid_focus_target_output(site_id, plan_id=plan_id)
        return ToolOutput(error_payload(exc.error_class), site_id)

    html_override: str | None = None
    target_url: str | None = None
    effective_path = str(raw_path or "/").strip() or "/"
    overlay_meta: dict[str, Any] | None = None
    preview_kind_out: str | None = None

    if isinstance(plan_id, str) and plan_id:
        ops = tools._review_plans()
        requested_path = raw_path if (isinstance(raw_path, str) and raw_path.strip()) else "/"
        built, err = ops.build_overlay_html(
            site_id,
            plan_id,
            actor=ctx.actor,
            path=requested_path,
            use_cache=True,
        )
        if (err is not None or built is None) and requested_path != "/":
            err_cls = str(((err.data if err is not None else None) or {}).get("error_class") or "")
            if err_cls in {"PreviewPathRefused", "LiveFetchFailed", "InvalidPreviewPath"}:
                try:
                    ws_obj = workspace_root(tools.service.data_dir, site_id, plan_id)
                    ws_draft_file = ws_obj / "work" / "page_draft.json"
                    ws_ref_file = ws_obj / "artifacts" / "design_reference.json"
                    has_draft_file = (ws_draft_file.is_file() and not ws_draft_file.is_symlink()) or (
                        ws_ref_file.is_file() and not ws_ref_file.is_symlink()
                    )
                except ReviewError:
                    has_draft_file = False
                plan_meta = ops.get(plan_id, site_id=site_id) if hasattr(ops, "get") else None
                if has_draft_file or (isinstance(plan_meta, dict) and isinstance(plan_meta.get("page_draft"), dict)):
                    built, err = ops.build_overlay_html(
                        site_id,
                        plan_id,
                        actor=ctx.actor,
                        path="/",
                        use_cache=True,
                    )
        if err is not None or built is None:
            return tools._file_result(err, site_id) if err is not None else ToolOutput(error_payload("LiveFetchFailed"), site_id)
        effective_path = str(built["clean_path"])
        html_override = str(built["overlay"].html)
        target_url = str((built.get("fetched") or {}).get("final_url") or "") or None
        plan_row = built.get("plan") if isinstance(built.get("plan"), dict) else {}
        draft_obj = (
            built.get("page_draft")
            if isinstance(built.get("page_draft"), dict)
            else (plan_row.get("page_draft") if isinstance(plan_row.get("page_draft"), dict) else None)
        )
        is_standalone_draft = built.get("mode") in {"standalone_page", "design_reference"} or draft_obj is not None
        if is_standalone_draft:
            preview_kind_out = (
                "design_reference" if built.get("mode") == "design_reference" else "standalone_page"
            )
        if not clean_selector and not clean_selectors and not clean_text:
            stored_sel = ""
            for cand_sel in (
                plan_row.get("focus_selector"),
                draft_obj.get("focus_selector") if isinstance(draft_obj, dict) else None,
            ):
                if isinstance(cand_sel, str) and cand_sel.strip():
                    try:
                        _, validated_stored, _, _ = validate_focus_options(focus_selector=cand_sel.strip())
                    except ReviewError:
                        validated_stored = None
                    if validated_stored:
                        stored_sel = validated_stored
                        break
            if not stored_sel and is_standalone_draft:
                stored_sel = ".azom-page-draft-root"
            if stored_sel:
                clean_selector = stored_sel
        overlay_meta = {
            "injected_css_bytes": built["overlay"].injected_css_bytes,
            "hunks": len(built["overlay"].hunks),
        }
    else:
        try:
            effective_path = validate_preview_path(effective_path)
        except ReviewError as exc:
            err = error_payload(exc.error_class)
            if exc.error_class == "PreviewPathRefused":
                err["recovery_tool"] = "wp_search_component"
                err["hint"] = (
                    f"Sökvägen '{effective_path}' är spärrad av kunddata-/checkout-skyddet "
                    "(/checkout, /cart, /my-account, /order-received, /wp-admin får aldrig inspekteras live). "
                    "Inspektera tema-/pluginmallar via wp_search_component / wp_template_hierarchy(context='checkout'), "
                    "eller inspektera din sandlåda med plan_id='wr-...' (och shell_path='/')."
                )
            return ToolOutput(err, site_id)

    if not clean_selector and not clean_selectors and not clean_text:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange minst en av selector, selectors (upp till 8 CSS-selektorer) eller text (synlig knapptext) för wp_inspect_element."
        return ToolOutput(err, site_id)

    extra_inspect: dict[str, Any] = {}
    if clean_selectors is not None:
        extra_inspect["selectors"] = clean_selectors
    if clean_viewports is not None:
        extra_inspect["viewports"] = clean_viewports
    supported_extra = supported_kwargs(inspect_element, extra_inspect)

    try:
        if clean_selectors is not None and "selectors" not in supported_extra:
            per_selector: dict[str, Any] = {}
            primary_inspected: dict[str, Any] | None = None
            vp_only = {k: v for k, v in supported_extra.items() if k != "selectors"}
            for sel in clean_selectors:
                one = inspect_element(
                    site_obj,
                    path=effective_path,
                    html_override=html_override,
                    selector=sel,
                    text=None,
                    target_url=target_url,
                    **vp_only,
                )
                one_dict = dict(one) if isinstance(one, dict) else {}
                per_selector[sel] = one_dict
                if primary_inspected is None or (
                    not primary_inspected.get("found") and one_dict.get("found")
                ):
                    primary_inspected = one_dict
            inspected = dict(primary_inspected or {})
            inspected["elements"] = per_selector
        else:
            primary_sel = clean_selector or (clean_selectors[0] if clean_selectors else None)
            inspected = inspect_element(
                site_obj,
                path=effective_path,
                html_override=html_override,
                selector=primary_sel,
                text=clean_text,
                target_url=target_url,
                **supported_extra,
            )
    except ReviewError as exc:
        if exc.error_class == "InvalidFocusTarget":
            return _invalid_focus_target_output(site_id, plan_id=plan_id)
        return ToolOutput(error_payload(exc.error_class), site_id)

    safe_inspected = scrub_nested(inspected) if isinstance(inspected, dict) else {}
    payload: dict[str, Any] = {
        "ok": True,
        "status": "inspected" if safe_inspected.get("found") else "not_found",
        "site_id": site_id,
        "plan_id": plan_id,
        "source_scope": "workspace_overlay" if plan_id else "live",
        "path": effective_path,
        **safe_inspected,
        "live_calls": True,
    }
    if preview_kind_out:
        payload["preview_kind"] = preview_kind_out
    if clean_selectors is not None:
        payload.setdefault("selectors", clean_selectors)
    if clean_viewports is not None:
        payload.setdefault("viewports_requested", clean_viewports)
    if overlay_meta is not None:
        payload["overlay"] = overlay_meta
    return ToolOutput(payload, site_id=site_id)


@register_tool(
    name="wp_preview_page",
    group="file",
    label="Skärmdump/förhandsvisning",
    short_label="Förhandsvisning",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "path": {"type": "string", "description": "Publik sidväg att rendera (standard '/', eller produkt-/utkastväg)."},
            "plan_id": {"type": "string", "description": "Valfritt wr-*-plan-ID för att rendera arbetsyte-overlay eller page_draft."},
            "focus_section": {
                "type": "string",
                "enum": list(PREVIEW_FOCUS_SECTIONS),
                "description": "Valfri sidsektion att fokusera skärmdumpen på ('top', 'header', 'hero', 'main', 'footer', 'bottom').",
            },
            "focus_selector": {"type": "string", "description": "Valfri CSS-selektor att skrolla till och markera i förhandsvisningen."},
            "focus_text": {"type": "string", "description": "Valfri synlig text att fokusera i förhandsvisningen."},
            "full_page": {"type": "boolean", "description": "Om true tas helsidesbild i stället för viewport-beskuren skärmdump."},
            "reuse_live_baseline": {"type": "boolean", "description": "Om true återanvänds hämtad live-HTML som bas för overlay (standard true)."},
            "mode": {
                "type": "string",
                "enum": ["full", "quick"],
                "description": "Förhandsvisningsläge: 'full' (standard) eller 'quick' (snabb en-vy vid iteration).",
            },
            "viewports": {
                "type": "array",
                "items": {"type": "string", "enum": ["desktop", "mobile"]},
                "maxItems": 2,
                "description": "Valfria vyer att rendera (t.ex. ['desktop'] eller ['mobile']).",
            },
            "preview_shim": {
                "type": "object",
                "description": (
                    "Valfri sandbox-only HTML/CSS-förhandsvisning (exkluderas från diff/staging/deploy) "
                    "för att visa renderad HTML/CSS-output från PHP-kod i sandlådan: {selector, position, html, css}."
                ),
                "properties": {
                    "selector": {"type": "string", "description": "CSS-selektor för mål-element i sidans DOM."},
                    "position": {
                        "type": "string",
                        "enum": ["replace_inner", "prepend", "append", "before", "after"],
                        "description": "Placering av HTML-fragmentet relativt selector.",
                    },
                    "html": {"type": "string", "description": "Sanerad HTML (inga <script>, on*, javascript: eller PII)."},
                    "css": {"type": "string", "description": "Valfri säker CSS (t.ex. @keyframes; ingen expression()/javascript:/@import)."},
                },
                "required": ["selector", "position", "html"],
                "additionalProperties": False,
            },
        },
        "additionalProperties": False,
    },
    outcome=_preview_page_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    untrusted_output=True,
    capability_group="preview_catalog",
)
def handle_preview_page(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    from ecom_ops.bot.reply import safe_workspace_attachments
    from ecom_ops.integrations.wp_live_preview import (
        _STATIC_ASSET_HOSTS,
        _allowed_site_hosts,
        capture_preview,
        fetch_live_html,
        live_preview_enabled,
        validate_focus_options,
        validate_preview_path,
    )

    site_id = str(ctx.site_id)
    raw_path = arguments.get("path", "/")
    if raw_path is not None and not isinstance(raw_path, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    path_provided = isinstance(arguments.get("path"), str) and arguments["path"].strip() != ""
    raw_section = arguments.get("focus_section")
    raw_selector = arguments.get("focus_selector")
    raw_text = arguments.get("focus_text")
    raw_full = arguments.get("full_page", False)
    raw_reuse = arguments.get("reuse_live_baseline", True)
    raw_mode = arguments.get("mode", "full")
    raw_viewports = arguments.get("viewports")
    raw_shim = arguments.get("preview_shim")
    if raw_section is not None and not isinstance(raw_section, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_selector is not None and not isinstance(raw_selector, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_text is not None and not isinstance(raw_text, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if type(raw_full) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if type(raw_reuse) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not isinstance(raw_mode, str) or raw_mode not in {"full", "quick"}:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    clean_viewports: list[str] | None = None
    if raw_viewports is not None:
        if (
            not isinstance(raw_viewports, list)
            or not raw_viewports
            or len(raw_viewports) > 2
            or any(not isinstance(v, str) or v not in {"desktop", "mobile"} for v in raw_viewports)
        ):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        clean_viewports = list(dict.fromkeys(raw_viewports))
    if raw_shim is not None and not isinstance(raw_shim, dict):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    plan_id = arguments.get("plan_id")
    if raw_shim is not None and not (isinstance(plan_id, str) and plan_id.strip()):
        err = error_payload("InvalidToolArguments")
        err["hint"] = "preview_shim kräver ett aktivt plan_id (wr-*) för sandlådeförhandsvisning."
        return ToolOutput(err, site_id)
    if isinstance(raw_path, str) and raw_path.strip().lower().startswith(("http://", "https://")):
        site_for_url = tools._site_model(site_id)
        if site_for_url is not None and site_for_url.canonical_url:
            raw_path = normalize_same_site_url_path(
                raw_path.strip(), site_for_url.canonical_url, site_aliases=site_for_url.aliases
            )
    try:
        clean_path = validate_preview_path(raw_path)
        focus_section, focus_selector, focus_text, full_page = validate_focus_options(
            focus_section=raw_section,
            focus_selector=raw_selector,
            focus_text=raw_text,
            full_page=raw_full,
        )
    except ReviewError as exc:
        err_payload = error_payload(exc.error_class)
        if exc.error_class == "PreviewPathRefused" and isinstance(plan_id, str) and plan_id.strip():
            try:
                ops_hint = tools._review_plans()
                plan_hint = ops_hint.get(str(plan_id), site_id=site_id)
            except Exception:
                plan_hint = None
            if isinstance(plan_hint, dict) and isinstance(plan_hint.get("page_draft"), dict):
                shell_p = str(plan_hint["page_draft"].get("shell_path") or "/")
                err_payload["hint"] = (
                    "Kassasökvägar (/checkout, /cart, /varukorg m.fl.) är blockerade för live-hämtning. "
                    f"Utelämna 'path' (eller ange publik shell_path '{shell_p}') så renderas "
                    "work/page_draft.json som fristående förhandsvisning i sajtens skal."
                )
            else:
                try:
                    ws_ref = workspace_root(tools.service.data_dir, site_id, str(plan_id)) / "artifacts" / "design_reference.json"
                    if ws_ref.is_file() and not ws_ref.is_symlink():
                        err_payload["hint"] = (
                            "Kassasökvägar (/checkout, /cart, /varukorg m.fl.) är blockerade för live-hämtning. "
                            "Utelämna 'path' (eller ange '/') så renderas artifacts/design_reference.json som "
                            "visuell designreferens i sajtens skal."
                        )
                except ReviewError:
                    pass
        return ToolOutput(err_payload, site_id)

    focus_kwargs: dict[str, Any] = {
        "focus_section": focus_section,
        "focus_selector": focus_selector,
        "focus_text": focus_text,
        "full_page": full_page,
    }
    if raw_mode != "full":
        focus_kwargs["mode"] = raw_mode
    if clean_viewports is not None:
        focus_kwargs["viewports"] = clean_viewports

    if plan_id is not None:
        ops = tools._review_plans()
        plan_row = ops.get(str(plan_id), site_id=site_id)
        if raw_shim is not None:
            need_fn = getattr(ops, "_need", None)
            if callable(need_fn):
                denied = need_fn(ctx.actor, Permission.WP_OPS_OPERATE, action="wp_review_live_preview")
                if denied is not None:
                    return tools._file_result(denied, site_id)
            if plan_row is None:
                return ToolOutput(error_payload("UnknownPlan"), site_id)
            site_model = tools._site_model(site_id)
            allowed_hosts = _STATIC_ASSET_HOSTS
            if site_model is not None and site_model.canonical_url:
                site_host = (urllib.parse.urlparse(str(site_model.canonical_url)).hostname or "").strip().lower()
                if site_host:
                    allowed_hosts = _allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS
            try:
                clean_shim = validate_preview_shim(raw_shim, allowed_hosts=allowed_hosts)
                ws_root = workspace_root(tools.service.data_dir, site_id, str(plan_id))
                save_preview_shim(ws_root, clean_shim)
            except ReviewError as exc:
                err_p = error_payload(exc.error_class)
                if str(exc) and str(exc) != exc.error_class:
                    err_p["hint"] = str(exc)
                return ToolOutput(err_p, site_id)
        if not path_provided:
            inferred_path = workspace_product_path(tools.service.data_dir, site_id, str(plan_id))
            if not inferred_path and isinstance(plan_row, dict) and isinstance(plan_row.get("preview_path"), str):
                stored_p = plan_row["preview_path"].strip()
                if stored_p and stored_p != "/" and not isinstance(plan_row.get("page_draft"), dict):
                    inferred_path = stored_p
            if inferred_path:
                clean_path = inferred_path
        live_kwargs = {**focus_kwargs, "reuse_live_baseline": raw_reuse}
        res = ops.live_preview(
            site_id,
            str(plan_id),
            actor=ctx.actor,
            path=clean_path,
            **supported_kwargs(ops.live_preview, live_kwargs),
        )
        if not res.ok:
            out = tools._file_result(res, site_id)
            if out.data.get("error_class") == "LivePreviewDisabled" and "hint" not in out.data:
                return _live_preview_disabled_output(site_id)
            return out
        pdata = dict(res.data or {})
        effective_path = str(pdata.get("path") or clean_path)
        rendered_changes = pdata.get("preview_rendered_changes") is not False
        if rendered_changes:
            preview_path_val, preview_url_val, preview_html_ready = resolve_sandbox_preview_meta(
                tools.service.data_dir, site_id, str(plan_id), pdata
            )
            validated_paths = safe_workspace_attachments(
                [str(p) for p in pdata.get("screenshot_paths") or [] if isinstance(p, str)],
                data_dir=tools.service.data_dir,
            )
        else:
            preview_path_val = pdata.get("preview_path")
            preview_url_val = pdata.get("preview_url")
            preview_html_ready = False
            validated_paths = ()

        raw_self_check = pdata.get("self_check_image_path")
        safe_self_check: str | None = (
            raw_self_check
            if (
                rendered_changes
                and isinstance(raw_self_check, str)
                and raw_self_check.startswith("wp_workspaces/")
                and ".." not in raw_self_check
                and "\\" not in raw_self_check
            )
            else None
        )
        note = str(pdata.get("note") or "")
        if rendered_changes and preview_url_val:
            note = (f"{note} " if note else "") + f"Interaktiv sandbox-URL: {preview_url_val}"
        resolved_risk = (
            str(pdata.get("risk") or "")
            or (str(plan_row.get("risk") or "") if isinstance(plan_row, dict) else "")
            or "okänd"
        )
        forked_from = (
            pdata.get("forked_from")
            or (str(plan_row.get("forked_from") or "").strip() if isinstance(plan_row, dict) else "")
            or None
        )
        variant_group = (
            pdata.get("variant_group")
            or (str(plan_row.get("variant_group") or "").strip() if isinstance(plan_row, dict) else "")
            or None
        )
        visual_health_ok = bool(pdata.get("visual_health_ok", True))
        needs_visual_fix = bool(
            pdata.get("needs_visual_fix", (not rendered_changes) or (not visual_health_ok))
        )
        payload = {
            "ok": True,
            "status": "preview" if rendered_changes else "preview_noop",
            "plan_id": str(plan_id),
            "site_id": site_id,
            "risk": resolved_risk,
            "forked_from": forked_from,
            "base_plan_id": forked_from,
            "variant_group": variant_group,
            "path": effective_path,
            "preview_kind": pdata.get("preview_kind") or "live_overlay",
            "preview_mode": pdata.get("preview_mode") or (pdata.get("preview_kind") or "live_overlay"),
            "render_mode": pdata.get("render_mode") or raw_mode,
            "preview_disclaimer": pdata.get("preview_disclaimer"),
            "preview_rendered_changes": rendered_changes,
            "preview_noop_reason": pdata.get("preview_noop_reason"),
            "preview_requires_shim": bool(pdata.get("preview_requires_shim", False)),
            "preflight_noop": bool(pdata.get("preflight_noop", False)),
            "suggested_selectors": list(pdata.get("suggested_selectors") or []),
            "preview_hint": pdata.get("preview_hint"),
            "new_unpreviewed_files": list(pdata.get("new_unpreviewed_files") or []),
            "css_selector_match_counts": dict(pdata.get("css_selector_match_counts") or {}),
            "keyframes_active": bool(pdata.get("keyframes_active")),
            "pixel_diff_ratio": pdata.get("pixel_diff_ratio"),
            "pixel_diff_advisory": bool(pdata.get("pixel_diff_advisory", raw_reuse)),
            "visual_health_ok": visual_health_ok,
            "needs_visual_fix": needs_visual_fix,
            "self_check_image_path": safe_self_check,
            "reused_live_baseline": bool(pdata.get("reused_live_baseline")),
            "synthetic_data": bool(pdata.get("synthetic_data")),
            "design_reference_only": bool(pdata.get("design_reference_only")),
            "deliverable": bool(pdata.get("deliverable", not pdata.get("design_reference_only"))),
            "render_verified": (
                False
                if pdata.get("design_reference_only")
                else pdata.get("render_verified")
            ),
            "page_draft": pdata.get("page_draft"),
            "screenshots": list(pdata.get("screenshots") or []) if rendered_changes else [],
            "attachments_count": len(validated_paths),
            "focus_section": focus_section,
            "focus_selector": focus_selector,
            "focus_text": focus_text,
            "full_page": full_page,
            "focus_matched": bool(pdata.get("focus_matched")),
            "focus_target": pdata.get("focus_target"),
            "visual_health": pdata.get("visual_health"),
            "overlay": pdata.get("overlay") or {},
            "blocked_counts": pdata.get("blocked_counts") or {},
            "preview_path": preview_path_val,
            "preview_url": preview_url_val,
            "preview_html_ready": preview_html_ready,
            "review_path": f"/wp/{site_id}/reviews/{plan_id}",
            "login_required": True,
            "note": note,
            "live_calls": bool(pdata.get("live_calls", True)),
        }
        from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

        payload["verdict"] = extract_tool_verdict("wp_preview_page", payload)
        return ToolOutput(payload, site_id=site_id, attachments=validated_paths)

    site_obj, denied_out = site_for_preview(tools, site_id, ctx.actor)
    if denied_out is not None:
        return denied_out
    assert site_obj is not None
    if not live_preview_enabled():
        return _live_preview_disabled_output(site_id)
    artifact_dir = Path(tools.service.data_dir) / "wp_workspaces" / site_id / f"pv-{secrets.token_hex(6)}" / "artifacts"
    capture_kwargs = dict(focus_kwargs)
    if raw_mode == "quick":
        capture_kwargs.setdefault("viewports", ["desktop"])
        capture_kwargs["skip_visible_focus_crop"] = True
    try:
        fetched = fetch_live_html(
            site_obj,
            clean_path,
            **supported_kwargs(fetch_live_html, {"use_cache": raw_reuse}),
        )
        rendered = capture_preview(
            site_obj,
            path=clean_path,
            artifact_dir=artifact_dir,
            revisions=[("live", str(fetched.get("html") or ""))],
            target_url=str(fetched.get("final_url") or "") or None,
            **supported_kwargs(capture_preview, capture_kwargs),
        )
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)

    shot_names = [s for s in (rendered.get("screenshots") or []) if isinstance(s, str)]
    validated_paths = safe_workspace_attachments(
        [str(artifact_dir / name) for name in shot_names],
        data_dir=tools.service.data_dir,
    )
    live_revs = (rendered.get("revisions") or {}).get("live") or {}
    console_errors: list[str] = []
    network_errors: list[dict[str, Any]] = []
    for vp_name in ("desktop", "mobile"):
        vp = live_revs.get(vp_name) or {}
        for err in vp.get("console_errors") or []:
            if err not in console_errors:
                console_errors.append(str(err))
        for nerr in vp.get("network_errors") or []:
            if nerr not in network_errors:
                network_errors.append(nerr)
    return ToolOutput(
        {
            "ok": True,
            "status": "preview",
            "site_id": site_id,
            "path": clean_path,
            "preview_kind": "live_read_only",
            "render_mode": raw_mode,
            "screenshots": shot_names,
            "attachments_count": len(validated_paths),
            "focus_section": focus_section,
            "focus_selector": focus_selector,
            "focus_text": focus_text,
            "full_page": full_page,
            "focus_matched": bool(rendered.get("focus_matched")),
            "focus_target": rendered.get("focus_target"),
            "blocked_counts": rendered.get("blocked_counts") or {},
            "console_errors": console_errors[:10],
            "network_errors": network_errors[:10],
            "note": (
                f"{len(validated_paths)} PNG-skärmdumpar bifogas automatiskt i svaret. "
                "Endast skrivskyddad live-GET utan cookies. Inga ändringar har gjorts."
            ),
            "live_calls": True,
        },
        site_id=site_id,
        attachments=validated_paths,
    )


__all__ = [
    "handle_fetch_page_html",
    "handle_inspect_element",
    "handle_preview_page",
    "resolve_sandbox_preview_meta",
    "resolve_self_check_image_path",
    "safe_sandbox_preview_url",
    "site_for_preview",
    "supported_kwargs",
    "workspace_product_path",
]
