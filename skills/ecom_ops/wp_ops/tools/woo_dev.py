"""WordPress & WooCommerce dynamic development, discovery, testing, and coverage tools."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp import woo_runtime as _woo_rt
from ecom_ops.integrations.wp.bridge_client import BridgeError
from ecom_ops.wp_ops.file_paths import sensitive_relative
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.registry import load_sites, site_by_id
from ecom_ops.wp_ops.review.theme_cache import (
    read_cached_parent_theme_files,
    resolve_or_cache_parent_theme,
)
from ecom_ops.wp_ops.review_workspace import ReviewError, iter_files, workspace_root
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.tools.components import (
    _bridge_component_tree,
    _bridge_read_component_file,
    _should_bridge_fallback,
    read_installed_index_files,
    resolve_active_theme,
)
from ecom_ops.wp_ops.tools.pages import _rest_reads_allowed
from ecom_ops.wp_ops.tools.registry import count_outcome, register_tool
from ecom_ops.wp_ops.tools.types import REVIEW_PLAN_RE, SLUG_RE, ToolContext, ToolOutput
from ecom_ops.wp_ops.tools.validation import error_payload, short_text
from ecom_ops.wp_ops.tools.workspace import _safe_workspace_subfile, read_workspace_text_files
from ecom_ops.wp_ops.tools.workspace_io import authorize_editor_site
from ecom_ops.wp_ops.verification_policy import hold_workspace_verification_lock
from ecom_ops.wp_ops.woo_dev_engine import (
    ALL_PURCHASE_FLOW_SCENARIOS,
    COMPONENT_SCOPES,
    HOOK_EXTENSION_PRESETS,
    analyze_deploy_coverage,
    build_block_template_starter,
    build_hook_extension_php,
    build_synthetic_order_fixture,
    compare_rendered_stages,
    confirmation_render_is_verified,
    infer_site_locale_currency,
    inspect_active_hooks,
    inspect_checkout_flow,
    inspect_page_builder,
    inspect_product_layout,
    render_order_confirmation_sandbox,
    resolve_render_context,
    run_purchase_flow_matrix,
    validate_block_template,
    wire_entrypoint_require,
)

_BLOCK_TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,80}(?:\.html)?$")
_MODULE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")
_STAGE_NAMES = frozenset({"before", "preview", "staging", "production"})
_VIEWPORT_NAMES = frozenset({"desktop", "mobile", "both"})
_TEXT_COMPONENT_EXTS = (".php", ".html", ".htm", ".css", ".js", ".json")
_LOG = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Outcome formatters
# ---------------------------------------------------------------------------


def _render_context_outcome(data: dict[str, Any], _reads: int | None) -> str:
    ctx_name = short_text(data.get("context"), 32)
    eng = short_text(data.get("render_engine"), 32)
    return f"{ctx_name} ({eng})" if ctx_name and eng else (ctx_name or "renderkontext löst")


def _page_builder_outcome(data: dict[str, Any], _reads: int | None) -> str:
    mode = short_text(data.get("theme_mode"), 24)
    tpls = data.get("block_templates")
    cnt = len(tpls) if isinstance(tpls, list) else 0
    return f"sidbyggare: {mode} ({cnt} blockmallar)" if mode else "sidbyggare inspekterad"


def _checkout_flow_outcome(data: dict[str, Any], _reads: int | None) -> str:
    cm = short_text(data.get("checkout_mode"), 24)
    om = short_text(data.get("order_confirmation_mode"), 28)
    return f"kassa: {cm} / {om}" if cm and om else "kassaflöde inspekterat"


def _product_layout_outcome(data: dict[str, Any], _reads: int | None) -> str:
    rk = short_text(data.get("render_kind"), 28)
    return f"produktlayout: {rk} (3 lager)" if rk else "produktlayout inspekterad"


def _fixture_outcome(data: dict[str, Any], _reads: int | None) -> str:
    fx = data.get("fixture") if isinstance(data.get("fixture"), dict) else {}
    sc = short_text(fx.get("scenario"), 32)
    return f"syntetisk orderfixtur ({sc})" if sc else "syntetisk orderfixtur skapad"


def _block_tpl_outcome(data: dict[str, Any], _reads: int | None) -> str:
    path = short_text(data.get("path"), 48)
    return f"blockmall sparad: {path}" if path else "blockmall sparad"


def _hook_ext_outcome(data: dict[str, Any], _reads: int | None) -> str:
    path = short_text(data.get("path"), 48)
    wired = " + entrypoint" if data.get("wired_entrypoint") else ""
    return f"hook-modul sparad: {path}{wired}" if path else "hook-modul sparad"


def _render_confirm_outcome(data: dict[str, Any], _reads: int | None) -> str:
    sc = short_text(data.get("scenario"), 28)
    passed = "ok" if data.get("passed") else f"fel ({len(data.get('issues') or [])})"
    return f"tacksida [{sc}]: {passed}" if sc else f"tacksida: {passed}"


def _purchase_flow_outcome(data: dict[str, Any], _reads: int | None) -> str:
    pc = int(data.get("passed_count") or 0)
    tc = int(data.get("total_count") or 0)
    st = short_text(data.get("status"), 16)
    return f"köpflödestest {pc}/{tc} ({st})"


def _compare_stages_outcome(data: dict[str, Any], _reads: int | None) -> str:
    drifts = data.get("unexpected_drifts") or []
    st = short_text(data.get("overall_status"), 20)
    comps = data.get("comparisons") or {}
    return f"stage-jämförelse ({len(comps)} par, {st or len(drifts)})"


def _deploy_cov_outcome(data: dict[str, Any], _reads: int | None) -> str:
    pct = data.get("coverage_pct")
    ready = "klar" if data.get("all_changes_deployable") else "blockerad"
    return f"deploy-täckning {pct}% ({ready})"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _read_bridge_component_files(
    tools: Any,
    site_id: str,
    kind: str,
    slug: str,
    actor: str,
    *,
    max_files: int = 35,
) -> dict[str, str]:
    tree = _bridge_component_tree(tools, site_id, kind, slug, "", actor=actor)
    if tree is None or not tree.ok or not isinstance(tree.data, dict):
        return {}
    entries = tree.data.get("entries") or []
    candidates: list[str] = []
    for row in entries:
        if not isinstance(row, dict):
            continue
        rel = str(row.get("path") or "").lstrip("/")
        if not rel or sensitive_relative(rel):
            continue
        if str(row.get("kind") or "file").lower() == "dir":
            continue
        if not rel.lower().endswith(_TEXT_COMPONENT_EXTS):
            continue
        candidates.append(rel)
    files: dict[str, str] = {}
    for rel in candidates[:max_files]:
        res = _bridge_read_component_file(tools, site_id, kind, slug, rel, actor=actor)
        if res is not None and res.ok and isinstance(res.data, dict):
            files[rel] = str(res.data.get("content") or "")
    return files


def _load_active_plugins_best_effort(tools: Any, site_id: str, actor: str) -> list[str]:
    inv_fn = getattr(tools.service, "plugin_inventory", None)
    if not callable(inv_fn):
        return []
    try:
        inv = inv_fn(site_id, actor=actor, include_updates=False, include_wporg=False)
    except Exception as exc:
        _LOG.debug("Plugin inventory unavailable for Woo dev context (%s)", type(exc).__name__)
        return []
    if not getattr(inv, "ok", False) or not isinstance(getattr(inv, "data", None), dict):
        return []
    out: list[str] = []
    for row in inv.data.get("plugins") or []:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or "").strip().lower()
        if not slug:
            raw_file = str(row.get("file") or "").strip().lower()
            slug = raw_file.split("/", 1)[0] if raw_file else ""
        if not slug:
            continue
        status = str(row.get("status") or "").strip().lower()
        active_flag = row.get("active")
        if active_flag is False or status in {"inactive", "disabled"}:
            continue
        if slug not in out:
            out.append(slug)
    return out


def _load_theme_and_plugin_context(
    tools: Any,
    editor: Any,
    site_obj: Any,
    *,
    site_id: str,
    actor: str,
    explicit_theme_slug: str | None = None,
    plan_id: str | None = None,
    include_plugins: bool = False,
) -> dict[str, Any]:
    target_theme, parent_theme, _live = resolve_active_theme(
        tools, site_id, actor, site_obj, explicit_slug=explicit_theme_slug
    )
    theme_files: dict[str, str] = {}
    file_sources: dict[str, str] = {}
    source = "none"
    if target_theme:
        try:
            installed, _ = read_installed_index_files(site_obj, "theme", target_theme, "", editor)
            for rel, txt in installed.items():
                norm_rel = str(rel).strip().replace("\\", "/")
                theme_files[norm_rel] = txt
                file_sources[norm_rel] = "installed_child"
            if installed:
                source = "installed_theme"
        except Exception as exc:
            _LOG.debug("Skipping local theme index read for %s/%s: %s", site_id, target_theme, type(exc).__name__)
        if not theme_files:
            bridged = _read_bridge_component_files(tools, site_id, "theme", target_theme, actor)
            if bridged:
                for rel, txt in bridged.items():
                    norm_rel = str(rel).strip().replace("\\", "/")
                    theme_files[norm_rel] = txt
                    file_sources[norm_rel] = "installed_child"
                source = "wp_bridge"
    if parent_theme and parent_theme != target_theme:
        parent_files: dict[str, str] = {}
        try:
            parent_files, _ = read_installed_index_files(site_obj, "theme", parent_theme, "", editor)
        except Exception as exc:
            _LOG.debug("Skipping parent theme index read for %s/%s: %s", site_id, parent_theme, type(exc).__name__)
        if not parent_files:
            try:
                plans_svc = tools._review_plans()
                transport = plans_svc._transport(site_obj) if hasattr(plans_svc, "_transport") else None
                bridge_cli = None
                try:
                    from ecom_ops.integrations.wp.bridge_client import bridge_client_for_site

                    bridge_cli = bridge_client_for_site(site_obj)
                except Exception:
                    bridge_cli = None
                cached = resolve_or_cache_parent_theme(
                    tools.service.data_dir,
                    site_obj,
                    parent_theme,
                    transport=transport,
                    bridge_client=bridge_cli,
                    fetch=False,
                )
                if cached.get("available") and cached.get("path") is not None:
                    parent_files = read_cached_parent_theme_files(Path(cached["path"]))
            except Exception as exc:
                _LOG.debug("Parent theme cache read skipped for %s/%s: %s", site_id, parent_theme, type(exc).__name__)
        for rel, txt in parent_files.items():
            norm_rel = str(rel).strip().replace("\\", "/")
            if norm_rel not in theme_files:
                theme_files[norm_rel] = txt
                file_sources[norm_rel] = "parent_theme"
    if plan_id:
        ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
        for rel, txt in ws_files.items():
            norm_rel = str(rel).strip().replace("\\", "/")
            theme_files[norm_rel] = txt
            file_sources[norm_rel] = "workspace"
        if not target_theme:
            target_theme = "workspace"
        source = "workspace"

    active_plugins = _load_active_plugins_best_effort(tools, site_id, actor)
    plugin_files: dict[str, dict[str, str]] = {}
    if include_plugins:
        for p_slug in active_plugins[:6]:
            if p_slug in {"woocommerce", "azom-ops-bridge"}:
                continue
            try:
                p_map, _ = read_installed_index_files(site_obj, "plugin", p_slug, "", editor)
            except Exception as exc:
                _LOG.debug("Plugin index read skipped for %s (%s)", p_slug, type(exc).__name__)
                p_map = {}
            if not p_map and SLUG_RE.fullmatch(p_slug) is not None:
                listed = tools.service.list_component_tree(site_id, "plugin", p_slug, "", actor=actor)
                if _should_bridge_fallback(listed):
                    p_map = _read_bridge_component_files(tools, site_id, "plugin", p_slug, actor, max_files=20)
            if p_map:
                plugin_files[p_slug] = p_map

    return {
        "theme_slug": target_theme or "",
        "parent_theme_slug": parent_theme or "",
        "theme_files": theme_files,
        "file_sources": file_sources,
        "active_plugins": active_plugins,
        "plugin_files": plugin_files,
        "source": source,
    }


def _scrub_nested(tools: Any, site_obj: Any, value: Any, *, max_len: int = 320) -> Any:
    if isinstance(value, str):
        return tools._scrub_bounded(site_obj, value, max_len=max_len)
    if isinstance(value, list):
        return [_scrub_nested(tools, site_obj, v, max_len=max_len) for v in value]
    if isinstance(value, dict):
        return {str(k): _scrub_nested(tools, site_obj, v, max_len=max_len) for k, v in value.items()}
    return value


def _validate_optional_plan_and_theme(
    arguments: dict[str, Any], site_id: str
) -> tuple[str | None, str | None, ToolOutput | None]:
    raw_plan = arguments.get("plan_id")
    plan_id: str | None = None
    if raw_plan is not None and raw_plan != "":
        if not isinstance(raw_plan, str) or REVIEW_PLAN_RE.fullmatch(raw_plan) is None:
            return None, None, ToolOutput(error_payload("InvalidPlanId"), site_id)
        plan_id = raw_plan
    raw_theme = arguments.get("theme_slug")
    theme_slug: str | None = None
    if raw_theme is not None and raw_theme != "":
        if not isinstance(raw_theme, str) or SLUG_RE.fullmatch(raw_theme.strip().lower()) is None:
            return None, None, ToolOutput(error_payload("InvalidFileTarget"), site_id)
        theme_slug = raw_theme.strip().lower()
    return plan_id, theme_slug, None


def _upsert_workspace_files(
    tools: Any,
    ops: Any,
    site_id: str,
    plan_id: str,
    actor: str,
    file_pairs: list[tuple[str, str]],
) -> ToolOutput:
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)

    resolved: list[dict[str, Any]] = []
    for rel, new_content in file_pairs:
        target = _safe_workspace_subfile(ws_root, "work", rel)
        if target is not None and target.is_file():
            try:
                cur_text = target.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                cur_text = ""
            if cur_text == "":
                resolved.append({"path": rel, "op": "delete"})
                resolved.append({"path": rel, "op": "create", "content": new_content})
            else:
                resolved.append(
                    {
                        "path": rel,
                        "op": "edit",
                        "edits": [{"old_text": cur_text, "new_text": new_content}],
                    }
                )
        else:
            resolved.append({"path": rel, "op": "create", "content": new_content})

    res = ops.workspace_apply_changes(site_id, plan_id, resolved, actor=actor)
    return tools._file_result(res, site_id)


def _normalize_block_template_rel(raw_name: Any) -> str | None:
    if not isinstance(raw_name, str):
        return None
    cleaned = raw_name.strip().replace("\\", "/").lstrip("./").lower()
    if cleaned.startswith("templates/"):
        cleaned = cleaned[len("templates/") :]
    if "/" in cleaned or ".." in cleaned or ".php" in cleaned:
        return None
    if _BLOCK_TEMPLATE_NAME_RE.fullmatch(cleaned) is None:
        return None
    stem = cleaned[:-5] if cleaned.endswith(".html") else cleaned
    return f"templates/{stem}.html"


def _read_folder_files_scrubbed(
    tools: Any, site_obj: Any, folder: Path
) -> dict[str, str]:
    files: dict[str, str] = {}
    if not folder.is_dir():
        return files
    editor = tools.service._file_editor()
    for rel, raw_bytes in iter_files(folder):
        if sensitive_relative(rel) or b"\x00" in raw_bytes or len(raw_bytes) > 256 * 1024:
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        files[rel] = editor._scrub(site_obj, text)
    return files


def _build_stage_render_snapshot(
    files: dict[str, str],
    *,
    stage_name: str,
    ws_root: Path | None = None,
) -> dict[str, Any]:
    if not files:
        return {"available": False, "reason": f"no_{stage_name}_files"}

    norm_lower = {k.lower(): k for k in files}
    html_parts: list[str] = []
    if stage_name == "preview" and ws_root is not None:
        for cand in ("artifacts/preview.html", "artifacts/preview_desktop.html"):
            art_f = ws_root / cand
            if art_f.is_file() and not art_f.is_symlink():
                try:
                    html_parts.append(art_f.read_text(encoding="utf-8", errors="replace"))
                    break
                except OSError:
                    pass

    if not html_parts:
        has_order_conf = any(
            p in norm_lower for p in ("woocommerce/checkout/thankyou.php", "templates/order-confirmation.html")
        ) or any("thankyou" in p or "azom-ty" in v.lower() for p, v in files.items() if p.lower().endswith(".php"))
        if has_order_conf:
            fx = build_synthetic_order_fixture("paid_order")
            rendered = render_order_confirmation_sandbox(files, fx)
            if rendered.get("rendered_html"):
                html_parts.append(str(rendered["rendered_html"]))

    if not html_parts and "page_draft.json" in norm_lower:
        try:
            pd = json.loads(files[norm_lower["page_draft.json"]])
            if isinstance(pd, dict):
                title = str(pd.get("title") or "")
                body = str(pd.get("body_html") or "")
                html_parts.append(f"<h1>{title}</h1>{body}")
        except json.JSONDecodeError:
            pass

    css_text = files.get(norm_lower.get("style.css", ""), "")
    if "page_draft.json" in norm_lower:
        try:
            pd = json.loads(files[norm_lower["page_draft.json"]])
            if isinstance(pd, dict) and pd.get("page_css"):
                css_text = f"{css_text}\n{pd['page_css']}"
        except json.JSONDecodeError:
            pass

    tpl_blob = "\n".join(
        f"{k}\n{files[k]}"
        for k in sorted(files)
        if k.lower().endswith((".php", ".html", ".css", ".json"))
    )
    if not html_parts and tpl_blob:
        html_parts.append(f"<div><pre>{tpl_blob[:1200]}</pre></div>")

    return {
        "available": True,
        "html": "\n".join(html_parts),
        "css": css_text,
        "template_text": tpl_blob,
        "status": "ok",
    }


# ---------------------------------------------------------------------------
# 6 Read-only preview_catalog tools
# ---------------------------------------------------------------------------


@register_tool(
    name="wp_resolve_render_context",
    group="file",
    label="Lös renderkontext",
    short_label="Lös renderkontext",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "path": {"type": "string", "description": "Publik URL-sökväg eller slug (t.ex. '/checkout/order-received/')."},
            "page_type": {"type": "string", "description": "Sidtyp/alias (t.ex. 'thankyou', 'product', 'checkout', 'landing')."},
            "slug": {"type": "string", "description": "Valfri sids-/produktslug för specifika mallkandidater."},
            "post_type": {"type": "string", "description": "Valfri WordPress post_type (t.ex. 'page', 'product')."},
            "taxonomy": {"type": "string", "description": "Valfri taxonomi (t.ex. 'product_cat')."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (standard: aktivt tema)."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID 'wr-<12 hextecken>' för att räkna med oskeppade filer."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_render_context_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_resolve_render_context(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id, theme_slug, bad_out = _validate_optional_plan_and_theme(arguments, site_id)
    if bad_out is not None:
        return bad_out

    for field in ("path", "page_type", "slug", "post_type", "taxonomy"):
        val = arguments.get(field)
        if val is not None and (not isinstance(val, str) or len(val) > 160):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ctx_data = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        explicit_theme_slug=theme_slug,
        plan_id=plan_id,
    )
    resolved = resolve_render_context(
        path=arguments.get("path"),
        page_type=arguments.get("page_type"),
        slug=arguments.get("slug"),
        post_type=arguments.get("post_type"),
        taxonomy=arguments.get("taxonomy"),
        theme_slug=ctx_data["theme_slug"] or None,
        theme_files=ctx_data["theme_files"],
        active_plugins=ctx_data["active_plugins"],
        source=str(ctx_data.get("source") or "installed_theme"),
    )
    payload = _scrub_nested(tools, site_obj, resolved, max_len=360)
    payload["ok"] = True
    payload["status"] = "resolved"
    payload["site_id"] = site_id
    payload["source"] = ctx_data["source"]
    return ToolOutput(payload, site_id)


@register_tool(
    name="wp_inspect_page_builder",
    group="file",
    label="Inspektera sidbyggare och temaarkitektur",
    short_label="Sidbyggarinspektion",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (standard: aktivt tema)."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID 'wr-<12 hextecken>'."},
            "include_pages": {"type": "boolean", "description": "Skanna sidor i mock/REST för block- och Elementor-markering (standard true)."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_page_builder_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_inspect_page_builder(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id, theme_slug, bad_out = _validate_optional_plan_and_theme(arguments, site_id)
    if bad_out is not None:
        return bad_out
    include_pages = arguments.get("include_pages", True)
    if type(include_pages) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ctx_data = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        explicit_theme_slug=theme_slug,
        plan_id=plan_id,
    )
    pages_sample: list[dict[str, Any]] = []
    if include_pages and not _rest_reads_allowed():
        try:
            wp_cli = tools._mock_wp_client()
            for p in wp_cli.list_pages(per_page=15):
                if isinstance(getattr(p, "raw", None), dict):
                    pages_sample.append(dict(p.raw))
                else:
                    pages_sample.append(
                        {"id": getattr(p, "id", 0), "title": getattr(p, "title", ""), "content": ""}
                    )
        except Exception as exc:
            _LOG.debug("Page sample lookup skipped (%s)", type(exc).__name__)
            pages_sample = []

    res = inspect_page_builder(
        theme_slug=ctx_data["theme_slug"] or None,
        theme_files=ctx_data["theme_files"],
        active_plugins=ctx_data["active_plugins"],
        pages=pages_sample,
    )
    payload = _scrub_nested(tools, site_obj, res, max_len=280)
    payload["ok"] = True
    payload["status"] = "inspected"
    payload["site_id"] = site_id
    payload["source"] = ctx_data["source"]
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_inspect_checkout_flow",
    group="file",
    label="Inspektera kassa- och tacksidesflöde",
    short_label="Kassaflödesinspektion",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (standard: aktivt tema)."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID 'wr-<12 hextecken>'."},
            "include_plugins": {"type": "boolean", "description": "Skanna aktiva plugins efter checkout-/thankyou-hooks (standard true)."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_checkout_flow_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_inspect_checkout_flow(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id, theme_slug, bad_out = _validate_optional_plan_and_theme(arguments, site_id)
    if bad_out is not None:
        return bad_out
    include_plugins = arguments.get("include_plugins", True)
    if type(include_plugins) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ctx_data = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        explicit_theme_slug=theme_slug,
        plan_id=plan_id,
        include_plugins=include_plugins,
    )
    res = inspect_checkout_flow(
        theme_files=ctx_data["theme_files"],
        plugin_files=ctx_data["plugin_files"],
        active_plugins=ctx_data["active_plugins"],
        woo_version=site_obj.woo_version or None,
    )
    payload = _scrub_nested(tools, site_obj, res, max_len=280)
    from ecom_ops.wp_ops.woo_dev_engine import canonicalize_render_engine

    canon = canonicalize_render_engine(
        str(res.get("order_confirmation_mode") or ""),
        checkout_mode=str(res.get("checkout_mode") or ""),
        source=str(ctx_data.get("source") or "installed_theme"),
    )
    payload["ok"] = True
    payload["status"] = "inspected"
    payload["site_id"] = site_id
    payload["theme_slug"] = ctx_data["theme_slug"]
    payload["source"] = ctx_data["source"]
    payload["renderer"] = canon["renderer"]
    payload["renderer_resolved"] = canon["resolved"]
    payload["builder_name"] = canon["builder_name"]
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_inspect_product_layout",
    group="file",
    label="Inspektera produktlayout och 3 lager",
    short_label="Produktlayout (3 lager)",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "product_id": {"type": ["integer", "string"], "description": "Valfritt WooCommerce produkt-ID."},
            "slug": {"type": "string", "description": "Valfri produktslug (mock/lokal läsning)."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (standard: aktivt tema)."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_product_layout_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_inspect_product_layout(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id, theme_slug, bad_out = _validate_optional_plan_and_theme(arguments, site_id)
    if bad_out is not None:
        return bad_out

    product_row: dict[str, Any] | None = None
    raw_pid = arguments.get("product_id")
    raw_slug = arguments.get("slug")
    if raw_slug is not None and (not isinstance(raw_slug, str) or len(raw_slug) > 100):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if (raw_pid is not None or raw_slug) and not _rest_reads_allowed():
        try:
            woo_cli = tools._mock_woo_client()
            if raw_pid is not None:
                cand = woo_cli.get_product(int(str(raw_pid).strip()))
                if isinstance(cand, dict):
                    product_row = cand
            elif raw_slug:
                needle = str(raw_slug).strip().lower()
                for row in woo_cli.list_products(per_page=30):
                    if isinstance(row, dict) and str(row.get("slug") or "").lower() == needle:
                        product_row = row
                        break
        except Exception as exc:
            _LOG.debug("Product row lookup skipped (%s)", type(exc).__name__)
            product_row = None

    ctx_data = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        explicit_theme_slug=theme_slug,
        plan_id=plan_id,
        include_plugins=True,
    )
    res = inspect_product_layout(
        theme_files=ctx_data["theme_files"],
        plugin_files=ctx_data["plugin_files"],
        active_plugins=ctx_data["active_plugins"],
        product=product_row,
    )
    payload = _scrub_nested(tools, site_obj, res, max_len=280)
    payload["ok"] = True
    payload["status"] = "inspected"
    payload["site_id"] = site_id
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_inspect_active_hooks",
    group="file",
    label="Inspektera körbara Woo/WP-hooks",
    short_label="Hook-inspektion",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "hook_filter": {"type": "string", "description": "Valfri delsträng att filtrera hooks på (t.ex. 'thankyou' eller 'product')."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (standard: aktivt tema)."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID 'wr-<12 hextecken>'."},
            "include_plugins": {"type": "boolean", "description": "Inkludera aktiva plugins i hook-skanningen (standard true)."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=count_outcome("total_hooks", "hooks", "hook-skanning klar"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_inspect_active_hooks(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id, theme_slug, bad_out = _validate_optional_plan_and_theme(arguments, site_id)
    if bad_out is not None:
        return bad_out
    raw_filter = arguments.get("hook_filter", "")
    if raw_filter is not None and (not isinstance(raw_filter, str) or len(raw_filter) > 80):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    include_plugins = arguments.get("include_plugins", True)
    if type(include_plugins) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ctx_data = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        explicit_theme_slug=theme_slug,
        plan_id=plan_id,
        include_plugins=include_plugins,
    )
    by_comp: dict[str, dict[str, str]] = {}
    if ctx_data["theme_files"]:
        key = f"workspace:{plan_id}" if plan_id else f"theme:{ctx_data['theme_slug'] or 'active'}"
        by_comp[key] = ctx_data["theme_files"]
    for p_slug, p_files in ctx_data["plugin_files"].items():
        by_comp[f"plugin:{p_slug}"] = p_files

    res = inspect_active_hooks(by_comp, hook_filter=str(raw_filter or ""))
    payload = _scrub_nested(tools, site_obj, res, max_len=240)
    payload["ok"] = True
    payload["status"] = "scanned"
    payload["site_id"] = site_id
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_build_order_fixture",
    group="file",
    label="Skapa syntetisk Woo-orderfixtur (noll-PII)",
    short_label="Syntetisk orderfixtur",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "scenario": {
                "type": "string",
                "enum": list(ALL_PURCHASE_FLOW_SCENARIOS),
                "description": "Köpflödesscenario (standard 'paid_order').",
            },
            "currency": {"type": "string", "description": "Valutakod (standard NOK/SEK/DKK beroende på sajt)."},
            "locale": {"type": "string", "description": "Språk/locale (t.ex. 'nb_NO', 'sv_SE', 'da_DK')."},
            "product_count": {"type": "integer", "minimum": 1, "maximum": 5, "description": "Antal syntetiska orderrader (1–5)."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_fixture_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    capability_group="preview_catalog",
)
def handle_build_order_fixture(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None

    raw_sc = arguments.get("scenario", "paid_order")
    if raw_sc is not None and not isinstance(raw_sc, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    scenario = str(raw_sc or "paid_order").strip().lower()
    raw_cur = arguments.get("currency")
    if raw_cur is not None and (not isinstance(raw_cur, str) or len(raw_cur) > 6):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_loc = arguments.get("locale")
    if raw_loc is not None and (not isinstance(raw_loc, str) or len(raw_loc) > 16):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_pc = arguments.get("product_count", 2)
    if type(raw_pc) is not int or raw_pc < 1 or raw_pc > 5:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    default_cur = "DKK" if ".dk" in str(site_obj.canonical_url or "").lower() else (
        "SEK" if ".se" in str(site_obj.canonical_url or "").lower() else "NOK"
    )
    default_loc = "da_DK" if default_cur == "DKK" else ("sv_SE" if default_cur == "SEK" else "nb_NO")
    currency = str(raw_cur or default_cur).strip().upper()
    locale = str(raw_loc or default_loc).strip()

    catalog_items: list[dict[str, Any]] = []
    if not _rest_reads_allowed():
        try:
            for idx, row in enumerate(tools._mock_woo_client().list_products(per_page=raw_pc), start=1):
                if isinstance(row, dict):
                    catalog_items.append(
                        {
                            "product_id": int(row.get("id") or (500 + idx)),
                            "name": tools._scrub_bounded(site_obj, row.get("name") or f"Syntetisk produkt {idx}", max_len=80),
                            "price": str(row.get("regular_price") or row.get("price") or "1490.00"),
                            "quantity": 1,
                        }
                    )
        except Exception as exc:
            _LOG.debug("Catalog lookup for fixture skipped (%s)", type(exc).__name__)
            catalog_items = []

    try:
        fixture = build_synthetic_order_fixture(
            scenario,
            currency=currency,
            locale=locale,
            catalog_items=catalog_items[:raw_pc] if catalog_items else None,
        )
    except ValueError as exc:
        err = error_payload("InvalidToolArguments")
        err["hint"] = str(exc)
        return ToolOutput(err, site_id)

    if contains_real_pii(fixture):
        return ToolOutput(error_payload("RealPiiRefused"), site_id)

    return ToolOutput(
        {
            "ok": True,
            "status": "generated",
            "site_id": site_id,
            "pii_free": True,
            "live_calls": False,
            "fixture": fixture,
        },
        site_id,
    )


# ---------------------------------------------------------------------------
# 2 Mutating workspace tools
# ---------------------------------------------------------------------------


@register_tool(
    name="wp_workspace_block_template",
    group="workspace",
    label="Skriv/validera FSE blockmall i arbetsyta",
    short_label="Blockmall i arbetsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "template_name": {"type": "string", "description": "Mallnamn under templates/, t.ex. 'order-confirmation', 'single-product' eller 'page-kampanj'."},
            "content": {"type": "string", "description": "Fullständig WordPress-block HTML (<!-- wp:... -->). Utelämna eller sätt use_starter=true för typsäker startmall."},
            "title": {"type": "string", "description": "Valfri rubrik i startmallen när content genereras."},
            "include_sections": {"type": "boolean", "description": "Inkludera [azom_order_confirmation_sections]-shortcode i order-confirmation-startmall (standard true)."},
            "use_starter": {"type": "boolean", "description": "Generera säker startmall automatiskt (standard true om content utelämnas)."},
        },
        "required": ["plan_id", "template_name"],
        "additionalProperties": False,
    },
    outcome=_block_tpl_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_block_template(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    _editor, _site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=True)
    if denied is not None:
        return tools._file_result(denied, site_id)
    plan_id = str(arguments["plan_id"])
    rel_path = _normalize_block_template_rel(arguments.get("template_name"))
    if rel_path is None:
        err = error_payload("InvalidFileTarget")
        err["hint"] = "template_name måste vara en giltig FSE-mall under templates/, t.ex. 'order-confirmation' eller 'single-product'."
        return ToolOutput(err, site_id)

    raw_content = arguments.get("content")
    use_starter = arguments.get("use_starter")
    if use_starter is not None and type(use_starter) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    include_sections = arguments.get("include_sections", True)
    if type(include_sections) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_title = arguments.get("title", "")
    if raw_title is not None and (not isinstance(raw_title, str) or len(raw_title) > 140):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_content is not None and not isinstance(raw_content, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ops = ops or tools._review_plans()
    plan_row = ops.get(plan_id, site_id=site_id)
    if not isinstance(plan_row, dict):
        return ToolOutput(error_payload("ReviewPlanNotFound"), site_id)
    if (plan_row.get("component_kind") or plan_row.get("kind")) == "plugin":
        err = error_payload("InvalidFileTarget")
        err["hint"] = "FSE block-mallar (templates/*.html) hör hemma i en tema-arbetsyta, inte i ett plugin."
        return ToolOutput(err, site_id)

    if use_starter is True or raw_content is None:
        html_content = build_block_template_starter(
            rel_path,
            title=str(raw_title or ""),
            include_sections=include_sections,
        )
    else:
        html_content = raw_content

    if contains_real_pii(html_content):
        return ToolOutput(error_payload("RealPiiRefused"), site_id)

    val = validate_block_template(rel_path, html_content)
    if not val.get("ok"):
        err = error_payload("InvalidBlockTemplate")
        err["findings"] = val.get("findings") or []
        err["warnings"] = val.get("warnings") or []
        err["hint"] = "Blockmallen saknar giltig <!-- wp:... -->-markering, har obalanserade blockkommentarer eller osäker HTML/PHP."
        return ToolOutput(err, site_id)

    out = _upsert_workspace_files(tools, ops, site_id, plan_id, ctx.actor, [(rel_path, html_content)])
    if not out.data.get("ok"):
        return out
    data = dict(out.data)
    data["path"] = rel_path
    data["block_count"] = val.get("block_count")
    data["warnings"] = val.get("warnings") or []
    return ToolOutput(data, site_id=out.site_id, operation_ids=out.operation_ids)


@register_tool(
    name="wp_workspace_hook_extension",
    group="workspace",
    label="Skapa ABSPATH/HPOS-säkert hook-tillägg",
    short_label="Hook-tillägg i arbetsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "preset": {
                "type": "string",
                "enum": sorted(HOOK_EXTENSION_PRESETS),
                "description": "Typsäker hook-mall (t.ex. 'thankyou_sections', 'product_button_text', 'product_badge', 'product_display_price', 'product_compatibility_box', 'conditional_upsells', 'custom').",
            },
            "scope": {
                "type": "string",
                "enum": list(COMPONENT_SCOPES),
                "description": "Obligatorisk målavgränsning för produktkomponenter: single_product, product_variation, selected_products, product_category eller global.",
            },
            "module_slug": {"type": "string", "description": "Valfri modulslug för filnamnet inc/azom-<slug>.php."},
            "hook_priority": {"type": "integer", "minimum": 1, "maximum": 999, "description": "WordPress hook-prioritet (1–999, standard 20)."},
            "config": {"type": "object", "description": "Konfigurationsnycklar för vald preset (t.ex. button_text, badge_text, delivery_text, title, body)."},
            "custom_php": {"type": "string", "description": "Egen PHP-kod när preset='custom' (måste innehålla ABSPATH-guard och escaping)."},
            "wire_entrypoint": {"type": "boolean", "description": "Koppla automatiskt require_once i temats functions.php eller pluginets huvudfil (standard true)."},
        },
        "required": ["plan_id", "preset"],
        "additionalProperties": False,
    },
    outcome=_hook_ext_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    untrusted_output=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_hook_extension(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=True)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    plan_id = str(arguments["plan_id"])

    preset = str(arguments.get("preset") or "").strip().lower()
    if preset not in HOOK_EXTENSION_PRESETS:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_mod = arguments.get("module_slug", "")
    if raw_mod is not None and raw_mod != "" and (not isinstance(raw_mod, str) or _MODULE_SLUG_RE.fullmatch(raw_mod.strip().lower()) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    raw_prio = arguments.get("hook_priority", 20)
    if type(raw_prio) is not int or raw_prio < 1 or raw_prio > 999:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_cfg = arguments.get("config")
    if raw_cfg is not None and not isinstance(raw_cfg, dict):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_php = arguments.get("custom_php", "")
    if raw_php is not None and not isinstance(raw_php, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    wire_entry = arguments.get("wire_entrypoint", True)
    if type(wire_entry) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    raw_scope = arguments.get("scope", "")
    if raw_scope is not None and not isinstance(raw_scope, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    ops = ops or tools._review_plans()
    plan_row = ops.get(plan_id, site_id=site_id)
    if not isinstance(plan_row, dict):
        return ToolOutput(error_payload("ReviewPlanNotFound"), site_id)

    built = build_hook_extension_php(
        preset,
        module_slug=str(raw_mod or ""),
        hook_priority=raw_prio,
        config=raw_cfg or {},
        custom_php=str(raw_php or ""),
        scope=str(raw_scope or ""),
    )
    if not built.get("ok"):
        err = error_payload(str(built.get("error_class") or "InvalidToolArguments"))
        if built.get("findings"):
            err["findings"] = built["findings"]
        if built.get("allowed_scopes"):
            err["allowed_scopes"] = built["allowed_scopes"]
        if built.get("hint"):
            err["hint"] = str(built["hint"])
        return ToolOutput(err, site_id)

    rel_path = str(built["default_path"])
    php_content = str(built["php_content"])
    writes: list[tuple[str, str]] = [(rel_path, php_content)]
    wired_entry_path: str | None = None

    if wire_entry:
        ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
        comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
        comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or "")
        entry_rel = ""
        if comp_kind == "plugin" and comp_slug and f"{comp_slug}.php" in ws_files:
            entry_rel = f"{comp_slug}.php"
        elif "functions.php" in ws_files or comp_kind == "theme":
            entry_rel = "functions.php"
        if entry_rel:
            existing_entry = ws_files.get(entry_rel)
            if existing_entry is None and comp_slug:
                read_res = tools.service.read_file(site_id, comp_kind, comp_slug, entry_rel, actor=ctx.actor)
                if getattr(read_res, "ok", False) and isinstance(getattr(read_res, "data", None), dict):
                    existing_entry = str(read_res.data.get("content") or "")
                else:
                    br = _bridge_read_component_file(tools, site_id, comp_kind, comp_slug, entry_rel, actor=ctx.actor)
                    if br is not None and br.ok and isinstance(br.data, dict):
                        existing_entry = str(br.data.get("content") or "")
            wired_text, changed = wire_entrypoint_require(existing_entry or "", rel_path)
            if changed:
                writes.append((entry_rel, wired_text))
                wired_entry_path = entry_rel

    out = _upsert_workspace_files(tools, ops, site_id, plan_id, ctx.actor, writes)
    if not out.data.get("ok"):
        return out
    data = dict(out.data)
    data["path"] = rel_path
    data["preset"] = preset
    data["scope"] = built.get("scope")
    data["scope_targets"] = built.get("scope_targets")
    data["is_global_scope"] = bool(built.get("is_global_scope"))
    data["requires_explicit_global_approval"] = bool(built.get("requires_explicit_global_approval"))
    data["wired_entrypoint"] = wired_entry_path
    data["hooks_registered"] = built.get("hooks_registered")
    return ToolOutput(data, site_id=out.site_id, operation_ids=out.operation_ids)


# ---------------------------------------------------------------------------
# 4 Read-only workspace verification tools
# ---------------------------------------------------------------------------


@register_tool(
    name="wc_render_order_confirmation",
    group="workspace",
    label="Rendera och testa tacksida i sandlåda",
    short_label="Rendera tacksida",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "scenario": {
                "type": "string",
                "enum": list(ALL_PURCHASE_FLOW_SCENARIOS),
                "description": "Köpflödesscenario att rendera mot (standard 'paid_order').",
            },
            "currency": {"type": "string", "description": "Valutakod (t.ex. 'NOK', 'SEK', 'DKK')."},
            "locale": {"type": "string", "description": "Språk/locale (t.ex. 'nb_NO')."},
            "viewport": {"type": "string", "enum": ["desktop", "mobile", "both"], "description": "Viewport-kontroll (standard 'both')."},
            "require_all_sections": {"type": "boolean", "description": "Kräv samtliga utökade sektioner (produkter, leverans, guider, tillbehör, support) för godkänt."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_render_confirm_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_render_order_confirmation(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id = str(arguments["plan_id"])

    ops = ops or tools._review_plans()
    st_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not st_res.ok:
        return tools._file_result(st_res, site_id)

    raw_sc = arguments.get("scenario", "paid_order")
    if raw_sc is not None and not isinstance(raw_sc, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    scenario = str(raw_sc or "paid_order").strip().lower()
    raw_vp = arguments.get("viewport", "both")
    if raw_vp is not None and not isinstance(raw_vp, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    viewport = str(raw_vp or "both").strip().lower()
    if viewport not in _VIEWPORT_NAMES:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    req_all = arguments.get("require_all_sections", False)
    if type(req_all) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    inferred_locale, inferred_currency, _cur_verified = infer_site_locale_currency(site_obj, site_id=site_id)
    raw_cur = arguments.get("currency")
    raw_loc = arguments.get("locale")
    if (raw_cur is not None and not isinstance(raw_cur, str)) or (
        raw_loc is not None and not isinstance(raw_loc, str)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    currency = str(raw_cur or inferred_currency).strip().upper()[:6]
    locale = str(raw_loc or inferred_locale).strip()[:16]

    try:
        fixture = build_synthetic_order_fixture(scenario, currency=currency, locale=locale)
    except ValueError as exc:
        err = error_payload("InvalidToolArguments")
        err["hint"] = str(exc)
        return ToolOutput(err, site_id)

    plan_row = ops.get(plan_id, site_id=site_id) or {}
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or "azom-child")
    ctx_files = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        plan_id=plan_id,
    )
    rt_res = _woo_rt.execute_woo_php_runtime(
        ctx_files["theme_files"],
        mode="render_confirmation",
        component_kind=comp_kind,
        component_slug=comp_slug,
        payload={"fixture": fixture},
    )
    rendered = render_order_confirmation_sandbox(
        ctx_files["theme_files"],
        fixture,
        viewport=viewport,
        require_all_sections=req_all,
        runtime_result=rt_res,
        file_sources=ctx_files.get("file_sources"),
    )
    if rendered.get("runtime_executed") and rendered.get("rendered_html"):
        render_verified = confirmation_render_is_verified(rendered)
        try:
            ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
            with hold_workspace_verification_lock(tools.service.data_dir, site_id, plan_id):
                atomic_write_text(
                    ws_root / "artifacts" / "runtime_last_confirmation.html",
                    str(rendered["rendered_html"]),
                )
                atomic_write_text(
                    ws_root / "artifacts" / "stage_evidence_preview.json",
                    json.dumps(
                        {
                            "evidence_source": "sandbox_runtime",
                            "render_verified": render_verified,
                            "work_sha256": str(plan_row.get("work_sha256") or ""),
                            "html": str(rendered["rendered_html"])[:24000],
                            "html_sha256": str(rendered.get("rendered_sha256") or ""),
                            "template_sha256": str(plan_row.get("work_sha256") or ""),
                            "status": "rendered" if render_verified else "failed",
                            "issues": list(rendered.get("issues") or [])[:10],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
        except ReviewError:
            pass
    rendered["rendered_html"] = tools._scrub_bounded(site_obj, rendered.get("rendered_html") or "", max_len=1600)
    payload = _scrub_nested(tools, site_obj, rendered, max_len=280)
    payload["ok"] = True
    payload["status"] = str(rendered.get("status") or ("passed" if rendered.get("passed") else "failed"))
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    payload["verdict"] = extract_tool_verdict("wc_render_order_confirmation", payload)
    return ToolOutput(payload, site_id)


@register_tool(
    name="wc_test_purchase_flow",
    group="workspace",
    label="Kör isolerat 10-scenariers köpflödestest",
    short_label="10-scenariers köpflödestest",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "scenarios": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 12,
                "description": "Valfri delmängd scenarier (standard: samtliga 10 scenarier; delmängder räknas enbart som diagnostiskt deltest).",
            },
            "currency": {"type": "string", "description": "Valutakod (t.ex. 'NOK', 'SEK', 'DKK')."},
            "locale": {"type": "string", "description": "Språk/locale (t.ex. 'nb_NO')."},
            "require_all_sections": {"type": "boolean", "description": "Kräv samtliga utökade sektioner i varje scenario (standard false)."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_purchase_flow_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=False,
    untrusted_output=True,
    parallel_safe=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_test_purchase_flow(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert editor is not None and site_obj is not None
    plan_id = str(arguments["plan_id"])

    ops = ops or tools._review_plans()
    st_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not st_res.ok:
        return tools._file_result(st_res, site_id)

    raw_scenarios = arguments.get("scenarios")
    if raw_scenarios is not None and (
        not isinstance(raw_scenarios, list) or not all(isinstance(s, str) for s in raw_scenarios)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    req_all = arguments.get("require_all_sections", False)
    if type(req_all) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    inferred_locale, inferred_currency, _cur_verified = infer_site_locale_currency(site_obj, site_id=site_id)
    raw_cur = arguments.get("currency")
    raw_loc = arguments.get("locale")
    if (raw_cur is not None and not isinstance(raw_cur, str)) or (
        raw_loc is not None and not isinstance(raw_loc, str)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    currency = str(raw_cur or inferred_currency).strip().upper()[:6]
    locale = str(raw_loc or inferred_locale).strip()[:16]

    def _run_scenario_rt(ws_files: Any, *, mode: str, payload: Any) -> dict[str, Any]:
        return _woo_rt.execute_woo_php_runtime(
            ws_files,
            mode=mode,
            component_kind=comp_kind,
            component_slug=comp_slug,
            payload=payload,
        )

    from ecom_ops.wp_ops.tools.woo_runtime_tools import (
        commit_workspace_evidence,
        snapshot_verification_state,
    )

    plan_row = ops.get(plan_id, site_id=site_id) or {}
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError:
        return ToolOutput(error_payload("ReviewPlanNotFound"), site_id)
    snap = snapshot_verification_state(plan_row, ws_root, artifact="runtime_purchase_flow.json")
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or "azom-child")
    ctx_files = _load_theme_and_plugin_context(
        tools,
        editor,
        site_obj,
        site_id=site_id,
        actor=ctx.actor,
        plan_id=plan_id,
    )
    try:
        # Derive the A+B and B-only controls on the server from the synthetic
        # catalog used by the built-in confirmation template.
        contract = plan_row.get("mission_contract") or {}
        check_guides = any(
            row.get("requirement_id") == "per_product_installation_guides"
            for row in contract.get("requirements", ()) if isinstance(row, dict)
        )
        controls = None
        if check_guides:
            controls = build_synthetic_order_fixture("multi_item_order")["line_items"]
            for item in controls:
                item["guide_url"] = {501: "/monteringsguide/volvo/", 502: "/monteringsguide/bmw-video/"}[item["product_id"]]
        res = run_purchase_flow_matrix(
            ctx_files["theme_files"],
            scenarios=raw_scenarios,
            catalog_items=controls,
            currency=currency,
            locale=locale,
            require_all_sections=req_all or check_guides,
            runtime_executor=_run_scenario_rt,
            file_sources=ctx_files.get("file_sources"),
        )
    except ValueError as exc:
        err = error_payload("InvalidToolArguments")
        err["hint"] = str(exc)
        return ToolOutput(err, site_id)

    payload = _scrub_nested(tools, site_obj, res, max_len=280)
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    payload["verdict"] = extract_tool_verdict("wc_test_purchase_flow", payload)
    _ok_commit, committed = commit_workspace_evidence(
        tools,
        ops,
        site_id=site_id,
        plan_id=plan_id,
        ws_root=ws_root,
        rel_path="artifacts/runtime_purchase_flow.json",
        snap=snap,
        payload=payload,
    )
    return ToolOutput(committed, site_id)


@register_tool(
    name="wp_compare_rendered_changes",
    group="workspace",
    label="Jämför rendering: före / preview / staging / prod",
    short_label="Stage-jämförelse",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Valfri målsökväg för jämförelse (t.ex. '/checkout/order-received/' eller '/kampanj/')."},
            "stages": {
                "type": "object",
                "description": "Valfria explicit insamlade renderdata per stage (before/preview/staging/production).",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_compare_stages_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_compare_rendered_changes(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    plan_id = str(arguments["plan_id"])

    raw_stages = arguments.get("stages")
    if raw_stages is not None:
        if not isinstance(raw_stages, dict) or not set(raw_stages).issubset(_STAGE_NAMES):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if contains_real_pii(raw_stages):
            return ToolOutput(error_payload("RealPiiRefused"), site_id)

    ops = ops or tools._review_plans()
    st_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not st_res.ok:
        return tools._file_result(st_res, site_id)
    plan_row = ops.get(plan_id, site_id=site_id)
    if not isinstance(plan_row, dict):
        return ToolOutput(error_payload("ReviewPlanNotFound"), site_id)

    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError as exc:
        return ToolOutput(error_payload(exc.error_class), site_id)

    base_files = _read_folder_files_scrubbed(tools, site_obj, ws_root / "base")
    work_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)

    def _read_stage_evidence(stage_name: str, expected_work_sha: str) -> dict[str, Any] | None:
        ev_file = ws_root / "artifacts" / f"stage_evidence_{stage_name}.json"
        if ev_file.is_symlink() or not ev_file.is_file():
            return None
        try:
            doc = json.loads(ev_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(doc, dict):
            return None
        doc_sha = str(doc.get("work_sha256") or "")
        if expected_work_sha and doc_sha and doc_sha != expected_work_sha:
            return None
        return doc

    base_snap = _build_stage_render_snapshot(base_files, stage_name="before", ws_root=ws_root)
    if base_snap is not None:
        base_snap["evidence_source"] = "workspace_snapshot"
        base_snap["render_verified"] = bool(base_snap.get("html") or base_snap.get("template_sha256"))
    prev_snap = _build_stage_render_snapshot(work_files, stage_name="preview", ws_root=ws_root)
    work_sha = str(plan_row.get("work_sha256") or "")
    prev_ev = _read_stage_evidence("preview", work_sha)
    comp_kind = str(plan_row.get("component_kind") or plan_row.get("kind") or "theme")
    comp_slug = str(plan_row.get("component_slug") or plan_row.get("slug") or "")

    def _work_file_sha(rel: str) -> str:
        wf = _safe_workspace_subfile(ws_root, "work", rel)
        if wf is not None and wf.is_file():
            try:
                return hashlib.sha256(wf.read_bytes()).hexdigest()
            except OSError:
                return ""
        return ""

    def _canonical_bundle_from_rb(
        rb_rec: Mapping[str, Any],
        *,
        target_site_id: str,
        product_results: list[Any] | None = None,
        use_work: bool = False,
    ) -> tuple[str, bool | None]:
        checked_rows = [r for r in (rb_rec.get("checked_files") or ()) if isinstance(r, Mapping)]
        if not checked_rows and not rb_rec.get("bundle_sha256"):
            return "", rb_rec.get("files_matched")
        live_bc: Any = None
        if not use_work and target_site_id and checked_rows:
            try:
                from ecom_ops.wp_ops import staging_promotion as _sp

                reg_sites = load_sites(
                    getattr(tools.service, "registry_path", None),
                    data_dir=getattr(tools.service, "data_dir", None),
                )
                t_site = site_by_id(reg_sites, target_site_id)
                if t_site is not None:
                    live_bc = _sp.bridge_client_for_site(t_site)
            except (KeyError, ValueError, OSError) as exc:
                _LOG.debug("Readback site resolution skipped for %s (%s)", target_site_id, type(exc).__name__)
                live_bc = None
        snap_kind = (
            "theme_file"
            if comp_kind == "theme"
            else ("mu_plugin_file" if comp_kind == "mu_plugin" else "plugin_file")
        )
        parts: list[str] = []
        all_matched: bool | None = True if checked_rows else rb_rec.get("files_matched")
        for r in sorted(checked_rows, key=lambda x: str(x.get("path") or "")):
            rel = str(r.get("path") or "")
            w_sha = _work_file_sha(rel)
            if use_work:
                parts.append(f"{rel}:{w_sha}")
                continue
            live_sha = str(r.get("actual_sha256") or "")
            if live_bc is not None and hasattr(live_bc, "get_snapshot") and comp_kind and comp_slug:
                try:
                    snap = live_bc.get_snapshot(kind=snap_kind, slug=comp_slug, path=rel)
                    if isinstance(snap, dict) and snap.get("exists") is not False:
                        raw_b = base64.b64decode(str(snap.get("content") or ""), validate=True)
                        live_sha = hashlib.sha256(raw_b).hexdigest()
                    else:
                        live_sha = ""
                except (BridgeError, OSError, ValueError, binascii.Error) as exc:
                    _LOG.debug("Readback snapshot fallback for %s (%s)", rel, type(exc).__name__)
                    live_sha = str(r.get("actual_sha256") or "")
            parts.append(f"{rel}:{live_sha}")
            if not live_sha or (w_sha and live_sha != w_sha) or r.get("matched") is False:
                all_matched = False
        if not checked_rows and rb_rec.get("bundle_sha256"):
            return str(rb_rec["bundle_sha256"]), rb_rec.get("files_matched")
        if rb_rec.get("page_after_sha256"):
            parts.append(f"page:{rb_rec['page_after_sha256']}")
        for pr in list(product_results or ()):
            if isinstance(pr, Mapping) and pr.get("product_id"):
                parts.append(f"product:{pr.get('product_id')}:{pr.get('after_fields_sha256') or pr.get('verified')}")
        bundle_digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest() if parts else ""
        return bundle_digest, all_matched

    if prev_snap is not None:
        prev_snap["evidence_source"] = "workspace_snapshot"
        if prev_ev and prev_ev.get("render_verified"):
            prev_snap["evidence_source"] = str(prev_ev.get("evidence_source") or "sandbox_runtime")
            if prev_ev.get("html_sha256"):
                prev_snap["html_sha256"] = str(prev_ev["html_sha256"])
            if prev_ev.get("screenshot_sha256"):
                prev_snap["screenshot_sha256"] = str(prev_ev["screenshot_sha256"])
        prev_snap["render_verified"] = bool(
            (prev_ev and prev_ev.get("render_verified")) or prev_snap.get("html") or prev_snap.get("template_sha256")
        )

    stages_input: dict[str, dict[str, Any] | None] = {
        "before": base_snap,
        "preview": prev_snap,
        "staging": {"available": False, "reason": "not_deployed_to_staging"},
        "production": {"available": False, "reason": "not_promoted_to_production"},
    }

    target_path_str = str(arguments.get("path") or "").strip().lower()
    is_pii_protected_path = any(
        tok in target_path_str for tok in ("order-received", "thankyou", "checkout", "my-account", "cart")
    )

    stg_dep = plan_row.get("staging_deploy")
    if isinstance(stg_dep, dict):
        stg_sha = str(stg_dep.get("staging_work_sha256") or stg_dep.get("work_sha256") or "")
        if stg_sha:
            stg_rb = stg_dep.get("readback_verification") if isinstance(stg_dep.get("readback_verification"), dict) else {}
            stg_ev = _read_stage_evidence("staging", stg_sha)
            stg_url = str(stg_dep.get("staging_page_url") or stg_dep.get("preview_url") or "")
            stg_site_id = str(stg_rb.get("site_id") or stg_dep.get("staging_site_id") or "")
            stg_bundle_sha, stg_files_ok = _canonical_bundle_from_rb(
                stg_rb,
                target_site_id=stg_site_id,
                product_results=stg_dep.get("product_results") if isinstance(stg_dep.get("product_results"), list) else None,
                use_work=False,
            )
            if prev_snap is not None and stg_rb:
                prev_bundle_sha, _ = _canonical_bundle_from_rb(
                    stg_rb,
                    target_site_id=site_id,
                    product_results=stg_dep.get("product_results") if isinstance(stg_dep.get("product_results"), list) else None,
                    use_work=True,
                )
                if prev_bundle_sha:
                    prev_snap["template_sha256"] = prev_bundle_sha
            stg_snap: dict[str, Any] = {
                "available": True,
                "url": stg_url,
                "template_sha256": str(stg_bundle_sha or stg_rb.get("bundle_sha256") or stg_sha),
                "artifact_parity": stg_files_ok if stg_rb else (stg_sha == work_sha),
                "evidence_source": str((stg_ev or {}).get("evidence_source") or stg_rb.get("evidence_source") or "bridge_readback"),
            }
            if stg_sha != work_sha:
                stg_snap["render_verified"] = False
                stg_snap["status"] = "stale_staging_deploy"
                stg_snap["reason"] = "staging_digest_stale"
            elif stg_ev and stg_ev.get("render_verified"):
                stg_snap["render_verified"] = True
                stg_snap["status"] = "deployed_and_rendered"
                if stg_ev.get("html"):
                    stg_snap["html"] = stg_ev["html"]
                if stg_ev.get("html_sha256"):
                    stg_snap["html_sha256"] = str(stg_ev["html_sha256"])
                if stg_ev.get("screenshot_sha256"):
                    stg_snap["screenshot_sha256"] = str(stg_ev["screenshot_sha256"])
                if stg_ev.get("css"):
                    stg_snap["css"] = stg_ev["css"]
            else:
                stg_snap["render_verified"] = False
                stg_snap["status"] = "unverified"
                stg_snap["reason"] = "independent_staging_render_missing"
            stages_input["staging"] = stg_snap

    prod_promo = plan_row.get("production_promotion")
    if isinstance(prod_promo, dict) and str(plan_row.get("status") or "") in {"deployed", "verified"}:
        prod_sha = str(prod_promo.get("work_sha256") or "")
        prod_rb = prod_promo.get("readback_verification") if isinstance(prod_promo.get("readback_verification"), dict) else {}
        prod_ev = _read_stage_evidence("production", prod_sha)
        prod_bundle_sha, prod_files_ok = _canonical_bundle_from_rb(
            prod_rb,
            target_site_id=site_id,
            product_results=prod_promo.get("product_results") if isinstance(prod_promo.get("product_results"), list) else None,
            use_work=False,
        )
        if prev_snap is not None and prod_rb and not prev_snap.get("template_sha256"):
            prev_bundle_sha, _ = _canonical_bundle_from_rb(
                prod_rb,
                target_site_id=site_id,
                product_results=prod_promo.get("product_results") if isinstance(prod_promo.get("product_results"), list) else None,
                use_work=True,
            )
            if prev_bundle_sha:
                prev_snap["template_sha256"] = prev_bundle_sha
        prod_snap: dict[str, Any] = {
            "available": True,
            "url": str(prod_promo.get("prod_page_url") or ""),
            "template_sha256": str(prod_bundle_sha or prod_rb.get("bundle_sha256") or prod_sha),
            "artifact_parity": prod_files_ok if prod_rb else (bool(prod_sha) and prod_sha == work_sha),
            "evidence_source": str((prod_ev or {}).get("evidence_source") or prod_rb.get("evidence_source") or "bridge_readback"),
        }
        if prod_ev and prod_ev.get("render_verified"):
            prod_snap["render_verified"] = True
            prod_snap["status"] = "deployed_and_rendered"
            if prod_ev.get("html"):
                prod_snap["html"] = prod_ev["html"]
            if prod_ev.get("html_sha256"):
                prod_snap["html_sha256"] = str(prod_ev["html_sha256"])
            if prod_ev.get("screenshot_sha256"):
                prod_snap["screenshot_sha256"] = str(prod_ev["screenshot_sha256"])
        elif is_pii_protected_path:
            prod_snap["render_verified"] = False
            prod_snap["status"] = "unverified_pii_protected"
            prod_snap["reason"] = "order_confirmation_live_fetch_blocked_for_pii"
        else:
            prod_snap["render_verified"] = False
            prod_snap["status"] = "unverified"
            prod_snap["reason"] = "independent_production_render_missing"
        stages_input["production"] = prod_snap

    if isinstance(raw_stages, dict):
        for k, v in raw_stages.items():
            stages_input[k] = dict(v) if isinstance(v, dict) else {"available": False, "reason": "invalid"}

    compared = compare_rendered_stages(stages_input)
    payload = _scrub_nested(tools, site_obj, compared, max_len=240)
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    if arguments.get("path"):
        payload["path"] = short_text(arguments.get("path"), 160)
    return ToolOutput(payload, site_id)


@register_tool(
    name="wp_verify_deploy_coverage",
    group="workspace",
    label="Verifiera 100 % deploy-täckning",
    short_label="Deploy-täckning",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_deploy_cov_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_only=True,
    untrusted_output=True,
    parallel_safe=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_verify_deploy_coverage(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any = None
) -> ToolOutput:
    site_id = str(ctx.site_id)
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    plan_id = str(arguments["plan_id"])

    ops = ops or tools._review_plans()
    st_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not st_res.ok:
        return tools._file_result(st_res, site_id)

    ws_files, _ = read_workspace_text_files(tools, site_id, plan_id, site_obj=site_obj)
    page_draft: dict[str, Any] | None = None
    product_edits: dict[str, Any] | None = None
    for fname, attr in (("page_draft.json", "pd"), ("product_edits.json", "pe")):
        raw_json = ws_files.get(fname)
        if not raw_json:
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if attr == "pd":
                page_draft = parsed
            else:
                product_edits = parsed

    plan_row = ops.get(plan_id, site_id=site_id) or {}
    work_sha = str(plan_row.get("work_sha256") or "")
    rt_product_res: dict[str, Any] | None = None
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
        rt_p_path = ws_root / "artifacts" / "runtime_product_test.json"
        if rt_p_path.is_file() and not rt_p_path.is_symlink():
            raw_rt = json.loads(rt_p_path.read_text(encoding="utf-8"))
            if isinstance(raw_rt, dict) and (not work_sha or str(raw_rt.get("work_sha256") or "") == work_sha):
                rt_product_res = raw_rt
    except (ReviewError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        rt_product_res = None

    cov = analyze_deploy_coverage(
        ws_files,
        page_draft=page_draft,
        product_edits=product_edits,
        work_sha256=work_sha,
        runtime_product_results=rt_product_res,
    )
    payload = _scrub_nested(tools, site_obj, cov, max_len=280)
    payload["site_id"] = site_id
    payload["plan_id"] = plan_id
    payload["work_sha256"] = work_sha
    payload["status"] = "covered" if cov.get("all_changes_deployable") else "blocked"
    return ToolOutput(payload, site_id)


__all__ = [
    "handle_build_order_fixture",
    "handle_compare_rendered_changes",
    "handle_inspect_active_hooks",
    "handle_inspect_page_builder",
    "handle_inspect_product_layout",
    "handle_render_order_confirmation",
    "handle_resolve_render_context",
    "handle_test_purchase_flow",
    "handle_verify_deploy_coverage",
    "handle_workspace_block_template",
    "handle_workspace_hook_extension",
    "handle_inspect_checkout_flow",
]
