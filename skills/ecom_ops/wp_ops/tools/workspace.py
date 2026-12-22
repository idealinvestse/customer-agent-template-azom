"""Review workspace lifecycle/editing/checks tools and single-file (fe-*) plan tools."""

from __future__ import annotations

import difflib
import hashlib
import inspect
from pathlib import Path
from typing import Any

from ecom_ops.rbac import Permission, resolve_actor
from ecom_ops.wp_ops.config import is_mock_mode, ssh_files_enabled
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.file_changes import _MAX_BYTES, sensitive_relative
from ecom_ops.wp_ops.files import (
    LocalTree,
    PathRejected,
    TransportError,
    component_dir,
    resolve_file,
)
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.review.preview_coordinator import PREVIEW_OVERLAY_SHIM_FILE
from ecom_ops.wp_ops.review_workspace import (
    ReviewError,
    VerifiedPlugin,
    VerifiedTheme,
    iter_files,
    list_work_changes,
    site_plugin_slug,
    workspace_root,
)
from ecom_ops.wp_ops.static_checks import run_static_checks
from ecom_ops.wp_ops.tools.bridge import staging_push_readiness
from ecom_ops.wp_ops.tools.components import (
    _call_component_rest_source,
    _call_load_live_plugin_rows,
    _rest_reads_allowed,
    active_live_theme,
    build_file_outline,
    is_parent_theme_on_site,
    known_parent_slug,
    parse_style_headers,
    scan_local_themes,
)
from ecom_ops.wp_ops.tools.registry import (
    count_outcome,
    plan_id_outcome,
    read_budget_outcome,
    register_tool,
    status_outcome,
)
from ecom_ops.wp_ops.tools.types import (
    CODE_INDEX_EXTENSIONS,
    FILE_PATH_RE,
    FILE_SHA_RE,
    REVIEW_PLAN_RE,
    SCAFFOLD_ONLY_FILES,
    SITE_ID_RE,
    SLUG_RE,
    VARIANT_GROUP_RE,
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import (
    error_payload,
    parse_line_range,
    short_text,
    utf8_window,
)
from ecom_ops.wp_ops.tools.workspace_io import (
    authorize_editor_site,
    resolve_sandbox_preview_meta,
)

_SHIM_CODE_EXTS = (".php", ".phtml", ".inc", ".js", ".jsx", ".ts", ".tsx", ".mjs")
_DIRECT_PREVIEW_EXTS = (".css", ".scss", ".html", ".htm")
_DIRECT_PREVIEW_FILES = frozenset({"page_draft.json", "product_edits.json"})


def _safe_workspace_subfile(ws_root: Path, folder: str, rel_path: str) -> Path | None:
    if not isinstance(rel_path, str) or not rel_path or FILE_PATH_RE.fullmatch(rel_path) is None:
        return None
    if sensitive_relative(rel_path):
        return None
    base_dir = ws_root / folder
    if not base_dir.is_dir() or base_dir.is_symlink():
        return None
    cur = base_dir
    for part in rel_path.split("/"):
        if not part or part in {".", ".."}:
            return None
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        resolved_base = base_dir.resolve()
        resolved_cur = cur.resolve()
        if resolved_base not in resolved_cur.parents and resolved_cur != resolved_base:
            return None
    except OSError:
        return None
    return cur


def _current_work_file_sha256(ws_root: Path, rel_path: str) -> str | None:
    target = _safe_workspace_subfile(ws_root, "work", rel_path)
    if target is None or not target.is_file():
        return None
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return None


def _maybe_add_preview_requires_shim(
    data_dir: Path,
    site_id: str,
    plan_id: str,
    out: ToolOutput,
) -> ToolOutput:
    if out.data.get("ok") is not True:
        return out
    try:
        ws_root = workspace_root(data_dir, site_id, plan_id)
        changed = list_work_changes(ws_root)
    except ReviewError:
        return out
    if not changed:
        return out
    has_code_only = False
    has_direct_preview = False
    for row in changed:
        p = str(row.get("path") or "").lower()
        if p in _DIRECT_PREVIEW_FILES or p.endswith(_DIRECT_PREVIEW_EXTS):
            has_direct_preview = True
        elif p.endswith(_SHIM_CODE_EXTS):
            has_code_only = True
    has_shim = (ws_root / "artifacts" / PREVIEW_OVERLAY_SHIM_FILE).is_file() or (
        ws_root / "work" / PREVIEW_OVERLAY_SHIM_FILE
    ).is_file()
    if not has_code_only or has_direct_preview or has_shim:
        return out
    data = dict(out.data)
    data["preview_requires_shim"] = True
    shim_hint = (
        "Arbetsytan innehåller bara PHP/JS-ändringar (ingen CSS/HTML/shim ännu). "
        "Statisk live-overlay exekverar inte PHP — skicka med preview_shim={selector, position, html, css} "
        "till wp_preview_page för att visuellt verifiera renderat resultat."
    )
    data["preview_shim_hint"] = shim_hint
    data.setdefault("hint", shim_hint)
    return ToolOutput(
        data,
        site_id=out.site_id,
        operation_ids=out.operation_ids,
        attachments=out.attachments,
        review_stage_plan_id=out.review_stage_plan_id,
    )


def _diagnose_apply_changes_failure(
    ws_root: Path,
    changes: list[dict[str, Any]],
    error_class: str,
) -> dict[str, Any]:
    """Read-only diagnostics returning failing item index and current_sha256."""
    diag: dict[str, Any] = {}
    for idx, item in enumerate(changes):
        rel = str(item.get("path") or "")
        op = str(item.get("op") or "")
        target = _safe_workspace_subfile(ws_root, "work", rel)
        exists = target is not None and target.is_file()
        cur_sha = _current_work_file_sha256(ws_root, rel) if exists else None
        if error_class == "AlreadyExists" and op == "create" and exists:
            diag = {
                "failed_index": idx,
                "failed_path": rel,
                "current_sha256": cur_sha,
                "hint": f"Ändring #{idx} ('{rel}') misslyckades eftersom filen redan finns. Använd op='edit' eller op='upsert'.",
            }
            break
        if error_class == "FileMissing" and op in {"edit", "delete"} and not exists:
            diag = {
                "failed_index": idx,
                "failed_path": rel,
                "current_sha256": None,
                "hint": f"Ändring #{idx} ('{rel}') misslyckades eftersom filen saknas i work/. Använd op='create'/'upsert' eller wp_workspace_copy_from_parent.",
            }
            break
        if error_class in {"DigestMismatch", "ShaMismatch"} and exists:
            req_sha = item.get("base_sha256")
            if isinstance(req_sha, str) and req_sha and cur_sha and req_sha != cur_sha:
                diag = {
                    "failed_index": idx,
                    "failed_path": rel,
                    "current_sha256": cur_sha,
                    "hint": f"Ändring #{idx} ('{rel}') har fel base_sha256. Uppdatera till current_sha256='{cur_sha}' eller läs om filen.",
                }
                break
        if error_class in {"PatchTargetNotFound", "OldTextNotFound", "PatchAmbiguous"} and op == "edit" and exists and target is not None:
            try:
                text = target.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                continue
            edits = item.get("edits") if isinstance(item.get("edits"), list) else []
            for patch in edits:
                old_t = patch.get("old_text") if isinstance(patch, dict) else None
                if not isinstance(old_t, str):
                    continue
                cnt = 0 if old_t == "" else text.count(old_t)
                if (error_class in {"PatchTargetNotFound", "OldTextNotFound"} and cnt == 0) or (
                    error_class == "PatchAmbiguous" and cnt > 1
                ):
                    diag = {
                        "failed_index": idx,
                        "failed_path": rel,
                        "current_sha256": cur_sha,
                        "hint": (
                            f"Ändring #{idx} ('{rel}') kunde inte matcha old_text "
                            f"({'0 träffar' if cnt == 0 else f'{cnt} träffar — ange mer kontext'}). "
                            f"Läs om filen med wp_workspace_read_file (current_sha256='{cur_sha}')."
                        ),
                    }
                    break
            if diag:
                break
    return diag


def _compute_change_line_stats(
    ws_root: Path,
    changed: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Compute +added/-removed line counts without exposing raw file content."""
    enriched: list[dict[str, Any]] = []
    total_added = 0
    total_removed = 0
    for row in changed:
        rel = str(row.get("path") or "")
        change = str(row.get("change") or "modified")
        base_f = _safe_workspace_subfile(ws_root, "base", rel)
        work_f = _safe_workspace_subfile(ws_root, "work", rel)
        base_lines: list[str] = []
        work_lines: list[str] = []
        if base_f is not None and base_f.is_file():
            try:
                raw_b = base_f.read_bytes()
                if b"\x00" not in raw_b:
                    base_lines = raw_b.decode("utf-8", errors="replace").splitlines()
            except OSError:
                pass
        if work_f is not None and work_f.is_file():
            try:
                raw_w = work_f.read_bytes()
                if b"\x00" not in raw_w:
                    work_lines = raw_w.decode("utf-8", errors="replace").splitlines()
            except OSError:
                pass
        added = 0
        removed = 0
        if change == "created":
            added = len(work_lines)
        elif change == "deleted":
            removed = len(base_lines)
        else:
            sm = difflib.SequenceMatcher(a=base_lines, b=work_lines)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag in {"replace", "insert"}:
                    added += j2 - j1
                if tag in {"replace", "delete"}:
                    removed += i2 - i1
        total_added += added
        total_removed += removed
        enriched.append(
            {
                **row,
                "added_lines": added,
                "removed_lines": removed,
            }
        )
    return enriched, {
        "files": len(enriched),
        "added_lines": total_added,
        "removed_lines": total_removed,
    }


def workspace_file_list(data_dir: Path, site_id: str, plan_id: str, *, limit: int = 30) -> list[str]:
    try:
        ws_root = workspace_root(data_dir, site_id, plan_id)
    except ReviewError:
        return []
    files: list[str] = []
    for rel, _raw in iter_files(ws_root / "work"):
        if sensitive_relative(rel):
            continue
        files.append(rel)
        if len(files) >= limit:
            break
    return files


def workspace_parent_slug(tools: Any, site_id: str, plan_id: str, *, actor: str) -> str | None:
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError:
        ws_root = None
    if ws_root is not None:
        for folder in ("work", "base"):
            style_path = ws_root / folder / "style.css"
            if style_path.is_file() and not style_path.is_symlink():
                try:
                    headers = parse_style_headers(style_path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    headers = {}
                tpl = headers.get("template")
                if tpl and SLUG_RE.fullmatch(tpl):
                    return tpl
    return known_parent_slug(tools, site_id, actor)


_SSH_HINT_ERROR_CLASSES = frozenset(
    {
        "FileMissing",
        "ComponentMissing",
        "ThirdPartyPluginRefused",
        "SshIdentityMissing",
        "SshHostKeyMissing",
        "TransportFailed",
    }
)


def _ssh_disabled_live_note() -> str:
    return (
        "Live SFTP-filläsning är avstängd (AZOM_WP_FILES_SSH=0), så tema-/pluginfiler "
        "kan inte hämtas från servern. Använd wp_workspace_page_draft, wp_workspace_product_edit, "
        "wp_workspace_scaffold eller wp_workspace_create_file i arbetsytan, eller be Oscar aktivera "
        "AZOM_WP_FILES_SSH=1."
    )


def _with_ssh_disabled_hint(out: ToolOutput, *, site_id: str | None = None) -> ToolOutput:
    if is_mock_mode() or ssh_files_enabled():
        return out
    if out.data.get("ok") is True:
        return out
    if out.data.get("error_class") not in _SSH_HINT_ERROR_CLASSES:
        return out
    if "hint" in out.data:
        return out
    data = dict(out.data)
    data["ssh_disabled"] = True
    data["hint"] = _ssh_disabled_live_note()
    return ToolOutput(data, site_id=out.site_id or site_id)


def enrich_workspace_missing(
    tools: Any,
    out: ToolOutput,
    site_id: str,
    plan_id: str,
    rel_path: str,
    *,
    actor: str,
    ops: Any,
) -> ToolOutput:
    if out.data.get("error_class") != "FileMissing":
        return out
    data = dict(out.data)
    ws_files = workspace_file_list(tools.service.data_dir, site_id, plan_id)
    data["workspace_files"] = ws_files
    plan_row = ops.get(plan_id, site_id=site_id)
    is_theme = isinstance(plan_row, dict) and plan_row.get("kind") == "theme"
    parent_slug = workspace_parent_slug(tools, site_id, plan_id, actor=actor) if is_theme else None
    if parent_slug:
        data["parent_theme_slug"] = parent_slug
        data["recovery_tool"] = "wp_workspace_copy_from_parent"
        data["hint"] = (
            f"Filen '{rel_path}' finns inte i arbetsytans work/ "
            f"(nuvarande filer: {', '.join(ws_files) or 'inga'}). "
            f"Kopiera den från föräldratemat '{parent_slug}' med "
            f"wp_workspace_copy_from_parent(site_id='{site_id}', plan_id='{plan_id}', path='{rel_path}') först."
        )
    else:
        data["recovery_tool"] = "wp_workspace_list_files"
        data["hint"] = (
            f"Filen '{rel_path}' finns inte i arbetsytans work/ "
            f"(nuvarande filer: {', '.join(ws_files) or 'inga'}). "
            "Lista filer med wp_workspace_list_files eller skapa filen med wp_workspace_create_file."
        )
    if not is_mock_mode() and not ssh_files_enabled():
        data["ssh_disabled"] = True
        data["hint"] = f"{data['hint']} {_ssh_disabled_live_note()}"
    return ToolOutput(data, site_id=out.site_id)


def read_workspace_text_files(
    tools: Any,
    site_id: str,
    plan_id: str,
    *,
    rel_prefix: str = "",
    allowed_exts: frozenset[str] | None = None,
    site_obj: Site | None = None,
) -> tuple[dict[str, str], bool]:
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError:
        return {}, False
    clean_prefix = rel_prefix.strip().replace("\\", "/").strip("/")
    files: dict[str, str] = {}
    total_bytes = 0
    truncated = False
    editor = tools.service._file_editor() if site_obj is not None else None
    for rel, raw_bytes in iter_files(ws_root / "work"):
        if sensitive_relative(rel):
            continue
        if clean_prefix and rel != clean_prefix and not rel.startswith(clean_prefix + "/"):
            continue
        if allowed_exts is not None and Path(rel).suffix.lower() not in allowed_exts:
            continue
        if len(raw_bytes) > _MAX_BYTES or b"\x00" in raw_bytes:
            continue
        if len(files) >= 200 or total_bytes + len(raw_bytes) > 1024 * 1024:
            truncated = True
            break
        try:
            body = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if editor is not None and site_obj is not None:
            body = editor._scrub(site_obj, body)
        files[rel] = body
        total_bytes += len(raw_bytes)
    return files, truncated


def verified_theme_pair(tools: Any, site_id: str, actor: str, requested_slug: str = "") -> VerifiedTheme | None:
    shown = tools.service.show_site(site_id, actor=actor)
    if not shown.ok:
        return None
    site = (shown.data or {}).get("site") or {}
    canonical = site.get("canonical_url") if isinstance(site, dict) else ""
    site_model = tools._site_model(site_id)
    active_row, _live = active_live_theme(canonical, site=site_model)
    if active_row is not None:
        template = active_row.get("template") or ""
        stylesheet = active_row.get("stylesheet") or ""
        if (
            isinstance(template, str)
            and isinstance(stylesheet, str)
            and template
            and stylesheet
            and (not requested_slug or requested_slug in {stylesheet, template})
        ):
            return VerifiedTheme(stylesheet=stylesheet, template=template)

    if not requested_slug or not SLUG_RE.fullmatch(requested_slug):
        return None
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, actor, write=False)
    if denied is not None or site_obj is None:
        return None
    local_themes = scan_local_themes(tools, site_obj)
    if not local_themes:
        return None
    for other_slug, meta in local_themes.items():
        if other_slug != requested_slug and meta.get("template") == requested_slug:
            return VerifiedTheme(stylesheet=other_slug, template=requested_slug)
    if requested_slug not in local_themes:
        return None
    meta = local_themes[requested_slug]
    tpl = meta.get("template") or ""
    if tpl and tpl != requested_slug:
        return VerifiedTheme(stylesheet=requested_slug, template=tpl)
    if meta.get("theme_name"):
        return VerifiedTheme(stylesheet=requested_slug, template=requested_slug)
    return None


def verified_plugin(tools: Any, site_id: str, actor: str, requested_slug: str) -> VerifiedPlugin | None:
    if not SLUG_RE.fullmatch(requested_slug) or requested_slug == "woocommerce":
        return None
    shown = tools.service.show_site(site_id, actor=actor)
    if not shown.ok:
        return None
    site = (shown.data or {}).get("site") or {}
    canonical = site.get("canonical_url") if isinstance(site, dict) else ""
    site_model = tools._site_model(site_id)
    if _rest_reads_allowed() and isinstance(canonical, str) and _call_component_rest_source(canonical, site=site_model) == "live":
        for row in _call_load_live_plugin_rows(canonical, site=site_model):
            plugin_path = row.get("plugin") or ""
            slug = plugin_path.split("/", 1)[0]
            if row.get("status") == "active" and slug == requested_slug:
                return VerifiedPlugin(slug=slug)

    try:
        reserved_site_plugin = site_plugin_slug(site_id)
    except ReviewError:
        return None
    if requested_slug != reserved_site_plugin:
        return None
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, actor, write=False)
    if denied is not None or site_obj is None:
        return None
    transport = editor._transport(site_obj)
    if not isinstance(transport, LocalTree):
        return None
    try:
        plugin_path = component_dir(site_obj.files_root, "plugin", requested_slug)
        names = [name for name in transport.list_dir(plugin_path) if name not in {".", ".."} and not sensitive_relative(name)]
    except (PathRejected, TransportError):
        return None
    if names:
        return VerifiedPlugin(slug=requested_slug)
    return None


# --- Outcome formatters ---

def _workspace_status_outcome(data: dict[str, Any], _reads: int | None) -> str:
    pid = short_text(data.get("plan_id"), 32)
    st = short_text(data.get("status"), 24)
    if pid and st:
        return f"{pid} ({st})"
    return f"status: {st}" if st else "arbetsytans status hämtad"


def _bulk_replace_outcome(data: dict[str, Any], _reads: int | None) -> str:
    if data.get("dry_run") is True:
        return "torrkörning klar"
    files = data.get("files")
    if isinstance(files, list):
        return f"{len(files)} filer ändrade"
    return "massersättning klar"


def _run_checks_outcome(data: dict[str, Any], _reads: int | None) -> str:
    st = short_text(data.get("status"), 24) or "klar"
    ready = " · staging klar" if data.get("staging_ready") is True else ""
    return f"kontroller: {st}{ready}"


# --- Single-file fe-* plan tools (3 tools) ---

_PROPOSE_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "site_id": {"type": "string", "description": "Registrerat sajt-ID (t.ex. 'mock-staging' eller 'azom-no')."},
        "kind": {
            "type": "string",
            "enum": ["theme", "plugin", "mu_plugin"],
            "description": "Komponenttyp: 'theme', 'plugin' eller 'mu_plugin'.",
        },
        "slug": {"type": "string", "description": "Komponentens slug (a-z, 0-9, -, _)."},
        "path": {"type": "string", "description": "Relativ filsökväg inom komponenten (t.ex. 'style.css')."},
        "new_text": {"type": "string", "description": "Fullständigt nytt filinnehåll (UTF-8-text)."},
        "base_sha256": {"type": "string", "description": "64 tecken lång hex-SHA-256 på källfilen före ändring."},
        "summary": {"type": "string", "description": "Kort sammanfattning av filändringen."},
    },
    "required": ["kind", "slug", "path", "new_text", "base_sha256"],
    "additionalProperties": False,
}

_FE_PLAN_ID_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
        "plan_id": {"type": "string", "description": "Plan-ID på formatet 'fe-<12 hextecken>'."},
    },
    "required": ["plan_id"],
    "additionalProperties": False,
}


def _propose_file_common(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, is_new: bool) -> ToolOutput:
    site_id = str(ctx.site_id)
    kind = arguments.get("kind")
    slug = arguments.get("slug")
    relative = arguments.get("path", "")
    if (
        not isinstance(kind, str)
        or kind not in {"theme", "plugin", "mu_plugin"}
        or not isinstance(slug, str)
        or not SLUG_RE.fullmatch(slug)
        or not isinstance(relative, str)
        or (relative and FILE_PATH_RE.fullmatch(relative) is None)
    ):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    new_text = arguments.get("new_text")
    base = arguments.get("base_sha256")
    summary = arguments.get("summary", "")
    if not isinstance(new_text, str) or not isinstance(base, str) or not FILE_SHA_RE.fullmatch(base):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not isinstance(summary, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    parent = known_parent_slug(tools, site_id, ctx.actor) if kind == "theme" else None
    if is_new:
        proposed = tools.service.propose_new_file(
            site_id, kind, slug, relative, new_text, base, summary, actor=ctx.actor, parent_slug=parent
        )
    else:
        proposed = tools.service.propose_file_diff(
            site_id, kind, slug, relative, new_text, base, summary, actor=ctx.actor, parent_slug=parent
        )
    return _with_ssh_disabled_hint(tools._file_result(proposed, site_id), site_id=site_id)


@register_tool(
    name="wp_propose_file_diff",
    group="file",
    label="Skapa filändringsplan",
    short_label="Diffplan",
    schema=_PROPOSE_FILE_SCHEMA,
    outcome=plan_id_outcome("plan {pid} skapad", "filplan skapad", nested_plan=True),
    in_file_schemas=True,
    in_core_file_tools=True,
    deep_phase=True,
    capability_group="fe_plan",
)
def handle_propose_file_diff(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    return _propose_file_common(tools, ctx, arguments, is_new=False)


@register_tool(
    name="wp_propose_new_file",
    group="file",
    label="Skapa ny-fil-plan",
    short_label="Ny filplan",
    schema=_PROPOSE_FILE_SCHEMA,
    outcome=plan_id_outcome("plan {pid} skapad", "filplan skapad", nested_plan=True),
    in_file_schemas=True,
    in_core_file_tools=True,
    deep_phase=True,
    capability_group="fe_plan",
)
def handle_propose_new_file(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    return _propose_file_common(tools, ctx, arguments, is_new=True)


@register_tool(
    name="wp_validate_plan",
    group="file",
    label="Validera filplan",
    short_label="Plangranskning",
    schema=_FE_PLAN_ID_SCHEMA,
    outcome=status_outcome("validering", default_status="validerad"),
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="fe",
    deep_phase=True,
    capability_group="fe_plan",
)
def handle_validate_plan(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    return tools._file_result(tools.service.validate_file_plan(site_id, str(arguments["plan_id"]), actor=ctx.actor), site_id)


# --- Workspace tools (17 tools in this module; 2 sandbox_edits tools live in sandbox_edits.py) ---

def _fork_workspace_impl(
    tools: Any,
    site_id: str,
    plan_id: str,
    arguments: dict[str, Any],
    *,
    actor: str,
    ops: Any,
    copy_page_draft: bool = True,
    chat_binding: str = "",
) -> ToolOutput:
    summary = arguments.get("summary", "")
    variant_group = arguments.get("variant_group", "")
    if not isinstance(summary, str) or len(summary) > 200:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not isinstance(variant_group, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    clean_vg = variant_group.strip().lower()
    if clean_vg and VARIANT_GROUP_RE.fullmatch(clean_vg) is None:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    fork_kwargs: dict[str, Any] = {
        "actor": actor,
        "summary": summary,
        "variant_group": clean_vg,
    }
    if not copy_page_draft:
        fork_kwargs["copy_page_draft"] = False
    if chat_binding:
        fork_kwargs["chat_binding"] = chat_binding
    forked = ops.fork(site_id, plan_id, **fork_kwargs)
    data = dict(forked.data or {})
    data["executed"] = False
    data["live_calls"] = False
    data["ok"] = forked.ok
    if forked.ok:
        new_pid = data.get("plan_id")
        if isinstance(new_pid, str) and REVIEW_PLAN_RE.fullmatch(new_pid):
            data["workspace_files"] = workspace_file_list(tools.service.data_dir, site_id, new_pid)
    return tools._file_result(WpOpsResult(forked.ok, forked.message, data), site_id)


@register_tool(
    name="wp_open_review_workspace",
    group="file",
    label="Öppna granskningsyta",
    short_label="Granskningsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {
                "type": "string",
                "enum": ["theme", "plugin", "mu_plugin"],
                "description": "Komponenttyp: 'theme' (även för page_draft), 'plugin' eller 'mu_plugin'.",
            },
            "slug": {"type": "string", "description": "Komponentens slug, eller '' för aktivt tema/page_draft."},
            "summary": {"type": "string", "description": "Kort beskrivning av arbetet (max 200 tecken)."},
            "variant_group": {"type": "string", "description": "Valfri gruppetikett (a-z, 0-9, -, _, max 48 tecken) för A/B-varianter."},
            "base_plan_id": {"type": "string", "description": "Valfritt wr-*-plan-ID att utgå från via fork."},
            "copy_page_draft": {"type": "boolean", "description": "Om true kopieras page_draft.json vid fork från base_plan_id."},
        },
        "required": ["kind"],
        "additionalProperties": False,
    },
    outcome=plan_id_outcome("granskningsyta {pid}", "granskningsyta öppnad"),
    in_file_schemas=True,
    in_core_file_tools=True,
    requires_site=False,
    deep_phase=True,
    capability_group="workspace",
)
def handle_open_review_workspace(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = arguments.get("site_id", ctx.sticky_site_id)
    if site_id is None and callable(getattr(tools, "_resolve_single_live_site", None)):
        site_id = tools._resolve_single_live_site(ctx.actor)
    kind = arguments.get("kind")
    slug = arguments.get("slug", "")
    summary = arguments.get("summary", "")
    variant_group = arguments.get("variant_group", "")
    base_plan_id = arguments.get("base_plan_id", "")
    copy_page_draft = arguments.get("copy_page_draft", False)
    def _invalid_open_args(hint: str) -> ToolOutput:
        err = error_payload("InvalidToolArguments")
        err["allowed_kinds"] = ["theme", "plugin", "mu_plugin"]
        err["hint"] = hint
        return ToolOutput(err, site_id)

    if not isinstance(site_id, str) or not SITE_ID_RE.fullmatch(site_id):
        return tools._site_required_error(ctx.actor)
    if type(copy_page_draft) is not bool:
        return _invalid_open_args("Ogiltig copy_page_draft. Ange true eller false.")
    if kind not in {"theme", "plugin", "mu_plugin"}:
        return _invalid_open_args(
            "Ogiltig kind. Använd kind='theme' (även för ny sida / page_draft; "
            "lämna slug tom för aktivt tema), 'plugin' eller 'mu_plugin'."
        )
    if not isinstance(slug, str):
        return _invalid_open_args(
            "Ogiltig slug. Lämna slug tom ('') för aktivt tema/page_draft eller "
            "ange en giltig tema-/plugin-slug (a-z, 0-9, -, _)."
        )
    if not isinstance(summary, str):
        return _invalid_open_args("Ogiltig summary. Ange en textsträng på max 200 tecken.")
    if not isinstance(variant_group, str):
        return _invalid_open_args(
            "Ogiltig variant_group. Ange en sträng (a-z, 0-9, -, _, max 48 tecken) eller lämna tom."
        )
    if not isinstance(base_plan_id, str):
        return _invalid_open_args(
            "Ogiltig base_plan_id. Ange ett giltigt wr-*-plan-ID (wr- + 12 hextecken) eller lämna tom."
        )
    clean_vg = variant_group.strip().lower()
    clean_base = base_plan_id.strip().strip("`")
    if clean_vg and VARIANT_GROUP_RE.fullmatch(clean_vg) is None:
        return _invalid_open_args(
            "Ogiltig variant_group. Ange a-z, 0-9, - eller _ (börjar med a-z/0-9, max 48 tecken) eller lämna tom."
        )
    if clean_base and REVIEW_PLAN_RE.fullmatch(clean_base) is None:
        return _invalid_open_args(
            "Ogiltig base_plan_id. Ange ett giltigt wr-*-plan-ID (wr- + 12 hextecken) eller lämna tom."
        )
    if slug and SLUG_RE.fullmatch(slug) is None:
        return _invalid_open_args(
            "Ogiltig slug. Lämna slug tom ('') för aktivt tema/page_draft eller "
            "ange en giltig tema-/plugin-slug (a-z, 0-9, -, _)."
        )
    if len(summary) > 200:
        return _invalid_open_args("summary får vara max 200 tecken.")
    ops = tools._review_plans()
    if clean_base:
        return _fork_workspace_impl(
            tools,
            site_id,
            clean_base,
            {"summary": summary, "variant_group": clean_vg},
            actor=ctx.actor,
            ops=ops,
            copy_page_draft=copy_page_draft,
            chat_binding=ctx.chat_binding,
        )
    v_theme = verified_theme_pair(tools, site_id, ctx.actor, slug) if kind == "theme" else None
    plugin_target = slug
    if kind == "plugin" and not plugin_target:
        try:
            plugin_target = site_plugin_slug(site_id)
        except ReviewError:
            plugin_target = ""
    v_plugin = verified_plugin(tools, site_id, ctx.actor, plugin_target) if kind == "plugin" and plugin_target else None
    mc_for_site = (
        dict(ctx.mission_contract)
        if isinstance(ctx.mission_contract, dict)
        and str(ctx.mission_contract.get("site_id") or "").strip().lower() == site_id
        else None
    )
    opened = ops.open(
        site_id,
        str(kind),
        slug,
        actor=ctx.actor,
        summary=summary,
        verified_theme=v_theme,
        verified_plugin=v_plugin,
        variant_group=clean_vg,
        mission_contract=mc_for_site,
        chat_binding=ctx.chat_binding or (f"{ctx.channel}:{ctx.conversation_id}" if (ctx.channel and ctx.conversation_id) else ""),
    )
    data = dict(opened.data or {})
    data["executed"] = False
    data["live_calls"] = False
    data["ok"] = opened.ok
    if opened.ok:
        data["status"] = data.get("status") or "draft"
        opened_pid = data.get("plan_id")
        if isinstance(opened_pid, str) and REVIEW_PLAN_RE.fullmatch(opened_pid):
            ws_files = workspace_file_list(tools.service.data_dir, site_id, opened_pid)
            data["workspace_files"] = ws_files
            if kind == "theme":
                parent_slug: str | None = None
                if v_theme is not None and v_theme.template != v_theme.stylesheet:
                    parent_slug = v_theme.template
                else:
                    parent_slug = workspace_parent_slug(tools, site_id, opened_pid, actor=ctx.actor)
                if v_theme is not None and v_theme.stylesheet:
                    data["active_theme"] = v_theme.stylesheet
                elif data.get("theme_relationship") == "no_child" and parent_slug:
                    data["active_theme"] = parent_slug
                if parent_slug:
                    data["parent_theme_slug"] = parent_slug
                    is_scaffold_only = not ws_files or set(ws_files).issubset(SCAFFOLD_ONLY_FILES)
                    if is_scaffold_only:
                        if data.get("theme_relationship") == "no_child":
                            data["hint"] = (
                                f"Sajtets aktiva installerade tema är '{parent_slug}' (inget installerat barntema). "
                                f"Arbetsytan skapade ett nytt barntema-skelett; sök och läs i installerat tema "
                                f"'{parent_slug}' med wp_search_component(site_id='{site_id}', kind='theme', slug='{parent_slug}', query=...) "
                                f"utan plan_id och kopiera in filen med wp_workspace_copy_from_parent(plan_id='{opened_pid}', path=...) före patch."
                            )
                        else:
                            data["hint"] = (
                                f"Barntemats arbetsyta innehåller bara {', '.join(ws_files) or 'grundfiler'}. "
                                f"Mallfiler ligger i föräldratemat '{parent_slug}'. Sök där med "
                                f"wp_search_component(site_id='{site_id}', kind='theme', slug='{parent_slug}', query=...) "
                                f"utan plan_id och kopiera in filen med wp_workspace_copy_from_parent(plan_id='{opened_pid}', path=...) före patch."
                            )
            if not is_mock_mode() and not ssh_files_enabled() and (
                data.get("error_class") == "ComponentMissing" or not ws_files
            ):
                data["ssh_disabled"] = True
                existing_hint = str(data.get("hint") or "").strip()
                ssh_note = _ssh_disabled_live_note()
                data["hint"] = f"{existing_hint} {ssh_note}".strip() if existing_hint else ssh_note
    out = _with_ssh_disabled_hint(
        tools._file_result(WpOpsResult(opened.ok, opened.message, data), site_id),
        site_id=site_id,
    )
    if not out.data.get("ok") and kind == "theme" and slug and "hint" not in out.data:
        enriched = dict(out.data)
        enriched["hint"] = (
            "Om du skapar en ny sida (page_draft), lämna slug tom ('') med kind='theme' "
            "så används sajtens aktiva tema. Ange inte sidsluggen i slug."
        )
        return ToolOutput(enriched, out.site_id)
    return out


@register_tool(
    name="wp_list_workspaces",
    group="file",
    label="Lista arbetsytor",
    short_label="Arbetsytelista",
    schema={
        "type": "object",
        "properties": {"site_id": {"type": "string", "description": "Filtrera på sajt-ID (valfritt; tomt listar alla)."}},
        "additionalProperties": False,
    },
    outcome=count_outcome("plans", "arbetsytor", "arbetsytor listade"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    requires_site=False,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_list_workspaces(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    target_site: str | None
    if "site_id" in arguments:
        raw_site = arguments.get("site_id")
        if raw_site == "":
            target_site = None
        elif isinstance(raw_site, str) and SITE_ID_RE.fullmatch(raw_site):
            target_site = raw_site
        else:
            return ToolOutput(error_payload("InvalidToolArguments"))
    elif isinstance(ctx.sticky_site_id, str) and SITE_ID_RE.fullmatch(ctx.sticky_site_id):
        target_site = ctx.sticky_site_id
    else:
        target_site = None
    listed = tools.service.list_workspaces(target_site, actor=ctx.actor)
    if listed.ok and isinstance(listed.data, dict):
        payload = dict(listed.data)
        payload.setdefault("ok", True)
        payload.setdefault("status", "listed")
        listed = WpOpsResult(True, listed.message, payload)
    return tools._file_result(listed, target_site)


@register_tool(
    name="wp_workspace_fork",
    group="workspace",
    label="Klona/förgrena granskningsyta",
    short_label="Klona arbetsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {
                "type": "string",
                "description": (
                    "Befintligt arbetsyte-ID ('wr-<12 hextecken>') att klona. "
                    "Använd bara på låst wr-* (staging_deployed/staging_approved/deployed) eller uttrycklig A/B-variant; "
                    "uppdatera öppen wr-* på plats."
                ),
            },
            "summary": {"type": "string", "description": "Kort beskrivning för den klonade varianten (max 200 tecken)."},
            "variant_group": {"type": "string", "description": "Valfri gruppetikett (a-z, 0-9, -, _, max 48 tecken)."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=plan_id_outcome("granskningsyta {pid} klonad", "granskningsyta klonad"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_fork(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    return _fork_workspace_impl(tools, str(ctx.site_id), str(arguments["plan_id"]), arguments, actor=ctx.actor, ops=ops)


@register_tool(
    name="wp_workspace_list_files",
    group="workspace",
    label="Lista filer i arbetsyta",
    short_label="Arbetsytans filer",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Valfri relativ underkatalog i arbetsytans work/."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=count_outcome("files", "filer i arbetsyta", "arbetsytans filer listade"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_workspace_list_files(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_dir = arguments.get("path", "")
    if not isinstance(rel_dir, str) or (rel_dir and FILE_PATH_RE.fullmatch(rel_dir) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    res = ops.workspace_list_files(site_id, plan_id, rel_dir, actor=ctx.actor)
    out = tools._file_result(res, site_id)
    if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("files"), list):
        data = dict(out.data)
        data["status"] = "listed"
        data["files"] = res.data["files"]
        return ToolOutput(data, site_id=out.site_id)
    return out


@register_tool(
    name="wp_workspace_read_file",
    group="workspace",
    label="Läs fil i arbetsyta",
    short_label="Arbetsytefil",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Relativ filsökväg i arbetsytans work/ (t.ex. 'style.css'; krävs om paths utelämnas)."},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 4,
                "description": "Valfri lista med upp till 4 relativa filsökvägar att läsa i ett anrop.",
            },
            "start_line": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "1-baserat startradnummer (1–50000)."},
            "end_line": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "1-baserat slutradnummer (>= start_line, max 50000)."},
            "outline": {"type": "boolean", "description": "Om true returneras radnumrerad symbol-/selektoröversikt i stället för hel fil."},
            "mode": {
                "type": "string",
                "enum": ["content", "outline"],
                "description": "Läsläge: 'content' (standard) eller 'outline' (kompakt strukturöversikt).",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=read_budget_outcome("läsning", fallback="fil läst", with_truncated=True),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_budget=True,
    deep_phase=True,
    untrusted_output=True,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_workspace_read_file(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_path = arguments.get("path")
    raw_paths = arguments.get("paths")
    raw_outline = arguments.get("outline", False)
    raw_mode = arguments.get("mode")
    if type(raw_outline) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_mode is not None and (not isinstance(raw_mode, str) or raw_mode not in {"content", "outline"}):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    want_outline = raw_outline or raw_mode == "outline"

    has_paths = raw_paths is not None
    if has_paths:
        if (
            not isinstance(raw_paths, list)
            or not raw_paths
            or len(raw_paths) > 4
            or any(not isinstance(p, str) or not p or FILE_PATH_RE.fullmatch(p) is None for p in raw_paths)
        ):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if rel_path is None and not has_paths:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange antingen path (en fil i work/) eller paths (lista med 1–4 relativa sökvägar)."
        return ToolOutput(err, site_id)
    if rel_path is not None and (not isinstance(rel_path, str) or not rel_path or FILE_PATH_RE.fullmatch(rel_path) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)

    start_line, end_line, range_ok = parse_line_range(arguments)
    if not range_ok:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if "start_line" not in arguments:
        start_line = None
    if "end_line" not in arguments:
        end_line = None

    editor, site_obj, denied = authorize_editor_site(
        tools.service,
        site_id,
        ctx.actor,
        write=False,
        extra_permission=Permission.WP_OPS_ADMIN,
        action="wp_ops_file_read",
    )
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None

    def _read_and_format_one(target_rel: str, byte_cap: int) -> tuple[dict[str, Any] | None, Any]:
        res_one = ops.workspace_read_file(
            site_id,
            plan_id,
            target_rel,
            actor=ctx.actor,
            start_line=1 if want_outline else start_line,
            end_line=50000 if want_outline else end_line,
        )
        if not res_one.ok:
            return None, res_one
        data_one = dict(res_one.data or {})
        if want_outline:
            raw_source = ""
            try:
                ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
                sf = _safe_workspace_subfile(ws_root, "work", target_rel)
                if sf is not None and sf.is_file():
                    raw_b = sf.read_bytes()
                    if b"\x00" not in raw_b and len(raw_b) <= _MAX_BYTES:
                        raw_source = raw_b.decode("utf-8", errors="replace")
            except (ReviewError, OSError):
                raw_source = ""
            if not raw_source:
                raw_source = str(data_one.get("content") or "")
            scrubbed = redact_secret_text(editor._scrub(site_obj, raw_source), redact_whole_lines=True)
            ol = build_file_outline(target_rel, scrubbed)
            formatted_text, next_off = utf8_window(ol["formatted"].encode("utf-8"), 0, byte_cap)
            data_one["mode"] = "outline"
            data_one["outline"] = ol["entries"]
            data_one["outline_count"] = ol["count"]
            data_one["content"] = formatted_text
            data_one["truncated"] = bool(ol["truncated"] or next_off is not None)
            data_one.setdefault("status", "read")
            return data_one, res_one

        body = data_one.get("content")
        if isinstance(body, str):
            scrubbed = redact_secret_text(editor._scrub(site_obj, body), redact_whole_lines=True)
            encoded = scrubbed.encode("utf-8")
            if len(encoded) > byte_cap:
                scrubbed, _ = utf8_window(encoded, 0, byte_cap)
                data_one["truncated"] = True
            data_one["content"] = scrubbed
        data_one.setdefault("status", "read")
        return data_one, res_one

    if has_paths:
        target_paths: list[str] = []
        if isinstance(rel_path, str) and rel_path:
            target_paths.append(rel_path)
        for p in raw_paths:
            if p not in target_paths:
                target_paths.append(p)
        target_paths = target_paths[:4]
        remaining = 20480
        files_out: list[dict[str, Any]] = []
        combined_chunks: list[str] = []
        any_truncated = False
        ok_count = 0
        last_fail: Any = None
        for idx, target_rel in enumerate(target_paths):
            slots_left = max(1, len(target_paths) - idx)
            per_cap = max(512, remaining // slots_left)
            item_data, raw_res = _read_and_format_one(target_rel, per_cap)
            if item_data is None:
                last_fail = raw_res
                err_cls = str((raw_res.data or {}).get("error_class") or "FileMissing")
                files_out.append({"path": target_rel, "ok": False, "error_class": err_cls})
                continue
            used = len(str(item_data.get("content") or "").encode("utf-8"))
            remaining = max(512, remaining - used)
            any_truncated = any_truncated or bool(item_data.get("truncated"))
            ok_count += 1
            files_out.append(item_data)
            combined_chunks.append(f"=== {target_rel} ===\n{item_data.get('content', '')}")
        if ok_count == 0 and last_fail is not None:
            return enrich_workspace_missing(
                tools,
                tools._file_result(last_fail, site_id),
                site_id,
                plan_id,
                target_paths[0],
                actor=ctx.actor,
                ops=ops,
            )
        return tools._file_result(
            WpOpsResult(
                True,
                "Filer lästa från arbetsytan.",
                {
                    "plan_id": plan_id,
                    "site_id": site_id,
                    "status": "read",
                    "mode": "outline" if want_outline else "content",
                    "paths": target_paths,
                    "files": files_out,
                    "count": ok_count,
                    "content": "\n\n".join(combined_chunks),
                    "truncated": any_truncated,
                },
            ),
            site_id,
        )

    assert isinstance(rel_path, str)
    data, res = _read_and_format_one(rel_path, 20480)
    if data is None:
        return enrich_workspace_missing(
            tools, tools._file_result(res, site_id), site_id, plan_id, rel_path, actor=ctx.actor, ops=ops
        )
    return tools._file_result(WpOpsResult(True, res.message, data), site_id)


@register_tool(
    name="wp_workspace_diff",
    group="workspace",
    label="Visa diff i arbetsyta",
    short_label="Arbetsytediff",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Valfri relativ underkatalog i arbetsytans work/."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=read_budget_outcome("diff", fallback="diff hämtad", parenthesized=True),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    read_budget=True,
    deep_phase=True,
    untrusted_output=True,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_workspace_diff(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_path: str | None = None
    if "path" in arguments:
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str):
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
        if raw_path != "":
            if FILE_PATH_RE.fullmatch(raw_path) is None:
                return ToolOutput(error_payload("InvalidFileTarget"), site_id)
            rel_path = raw_path

    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    for perm in (Permission.WP_OPS_ADMIN, Permission.CODE_EDIT):
        perm_denied = editor.need(ctx.actor, perm, site=site_obj, action="wp_ops_file_read")
        if perm_denied is not None:
            return tools._file_result(perm_denied, site_id)

    res = ops.workspace_diff(site_id, plan_id, rel_path, actor=ctx.actor)
    if not res.ok:
        return _with_ssh_disabled_hint(tools._file_result(res, site_id), site_id=site_id)
    data = dict(res.data or {})
    raw_diff = data.pop("diff", "")
    if isinstance(raw_diff, str):
        scrubbed = editor._scrub(site_obj, raw_diff)
        scrubbed = redact_secret_text(scrubbed, redact_whole_lines=True)
    else:
        scrubbed = ""
    data["unified_diff"] = scrubbed
    data.setdefault("status", "diff")
    return tools._file_result(WpOpsResult(True, res.message, data), site_id)


@register_tool(
    name="wp_workspace_patch_file",
    group="workspace",
    label="Patcha fil i arbetsyta",
    short_label="Arbetsytepatch",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Relativ filsökväg i arbetsytans work/ som ska patchas."},
            "old_text": {"type": "string", "description": "Exakt befintlig textsträng i filen som ska ersättas."},
            "new_text": {"type": "string", "description": "Ny textsträng som ersätter old_text."},
            "base_sha256": {"type": "string", "description": "Valfri 64-teckens SHA-256-kontrollsumma på filen före patch."},
        },
        "required": ["plan_id", "path", "old_text", "new_text"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_patch_file(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_path = arguments.get("path")
    if not isinstance(rel_path, str) or not rel_path or FILE_PATH_RE.fullmatch(rel_path) is None:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    old_text = arguments.get("old_text")
    new_text = arguments.get("new_text")
    base_sha256 = arguments.get("base_sha256")
    if not isinstance(old_text, str) or not isinstance(new_text, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if "base_sha256" in arguments and (
        not isinstance(base_sha256, str) or not FILE_SHA_RE.fullmatch(base_sha256)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    patched_out = tools._file_result(
        ops.patch_file(site_id, plan_id, rel_path, old_text, new_text, actor=ctx.actor, base_sha256=base_sha256),
        site_id,
    )
    if patched_out.data.get("ok") is True:
        return _maybe_add_preview_requires_shim(tools.service.data_dir, site_id, plan_id, patched_out)
    err_cls = str(patched_out.data.get("error_class") or "")
    if err_cls in {"PatchTargetNotFound", "PatchAmbiguous", "DigestMismatch", "ShaMismatch"}:
        try:
            ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
            cur_sha = _current_work_file_sha256(ws_root, rel_path)
        except ReviewError:
            cur_sha = None
        if cur_sha:
            enriched = dict(patched_out.data)
            enriched["current_sha256"] = cur_sha
            enriched.setdefault(
                "hint",
                f"Filen '{rel_path}' har current_sha256='{cur_sha}'. Läs om med wp_workspace_read_file före ny patch.",
            )
            return ToolOutput(enriched, site_id=patched_out.site_id)
    return enrich_workspace_missing(tools, patched_out, site_id, plan_id, rel_path, actor=ctx.actor, ops=ops)


@register_tool(
    name="wp_workspace_create_file",
    group="workspace",
    label="Skapa fil i arbetsyta",
    short_label="Ny fil i arbetsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Relativ filsökväg för den nya filen i arbetsytans work/."},
            "content": {"type": "string", "description": "Fullständigt filinnehåll (UTF-8-text)."},
        },
        "required": ["plan_id", "path", "content"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_create_file(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_path = arguments.get("path")
    if not isinstance(rel_path, str) or not rel_path or FILE_PATH_RE.fullmatch(rel_path) is None:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    content = arguments.get("content")
    if not isinstance(content, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    created_out = tools._file_result(ops.create_file(site_id, plan_id, rel_path, content, actor=ctx.actor), site_id)
    return _maybe_add_preview_requires_shim(tools.service.data_dir, site_id, plan_id, created_out)


@register_tool(
    name="wp_workspace_apply_changes",
    group="workspace",
    label="Applicera ändringar i arbetsyta",
    short_label="Flera arbetsyteändringar",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "changes": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "description": "Lista med 1–50 atomiska filoperationer i arbetsytan.",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relativ filsökväg i arbetsytans work/."},
                        "op": {
                            "type": "string",
                            "enum": ["edit", "create", "delete", "revert", "upsert"],
                            "description": "Operationstyp: 'edit', 'create', 'delete', 'revert' eller 'upsert' (skapa eller uppdatera).",
                        },
                        "edits": {
                            "type": "array",
                            "minItems": 1,
                            "description": "Lista med old_text/new_text-patchar (krävs för op='edit'; valfritt för op='upsert').",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "old_text": {"type": "string", "description": "Befintlig text att ersätta."},
                                    "new_text": {"type": "string", "description": "Ny ersättningstext."},
                                },
                                "required": ["old_text", "new_text"],
                                "additionalProperties": False,
                            },
                        },
                        "content": {"type": "string", "description": "Filinnehåll (krävs för op='create' eller op='upsert' utan edits)."},
                        "base_sha256": {"type": "string", "description": "Valfri 64-teckens SHA-256 före ändring."},
                    },
                    "required": ["path", "op"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["plan_id", "changes"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_apply_changes(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    changes = arguments.get("changes")
    if not isinstance(changes, list) or not changes or len(changes) > 50:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    allowed_item_keys = {"path", "op", "edits", "content", "base_sha256"}
    for idx, item in enumerate(changes):
        if not isinstance(item, dict) or (set(item) - allowed_item_keys):
            err = error_payload("InvalidToolArguments")
            err["failed_index"] = idx
            err["hint"] = f"Ändring #{idx} har okända fält. Tillåtna fält: path, op, edits, content, base_sha256."
            return ToolOutput(err, site_id)
        op = item.get("op")
        rel = item.get("path")
        if op not in {"edit", "create", "delete", "revert", "upsert"}:
            err = error_payload("InvalidToolArguments")
            err["failed_index"] = idx
            err["hint"] = f"Ändring #{idx} har ogiltig op. Använd 'edit', 'create', 'delete', 'revert' eller 'upsert'."
            return ToolOutput(err, site_id)
        if not isinstance(rel, str) or not rel or FILE_PATH_RE.fullmatch(rel) is None:
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
        if "base_sha256" in item and item["base_sha256"] is not None:
            if not isinstance(item["base_sha256"], str) or not FILE_SHA_RE.fullmatch(item["base_sha256"]):
                err = error_payload("InvalidToolArguments")
                err["failed_index"] = idx
                return ToolOutput(err, site_id)
        if op == "edit":
            edits = item.get("edits")
            if not isinstance(edits, list) or not edits:
                err = error_payload("InvalidToolArguments")
                err["failed_index"] = idx
                err["hint"] = f"Ändring #{idx} (op='edit') kräver edits=[{{old_text, new_text}}] (eller platta old_text+new_text)."
                return ToolOutput(err, site_id)
            for patch in edits:
                if (
                    not isinstance(patch, dict)
                    or set(patch) != {"old_text", "new_text"}
                    or not isinstance(patch.get("old_text"), str)
                    or not isinstance(patch.get("new_text"), str)
                ):
                    err = error_payload("InvalidToolArguments")
                    err["failed_index"] = idx
                    return ToolOutput(err, site_id)
        elif op == "create":
            if not isinstance(item.get("content"), str):
                err = error_payload("InvalidToolArguments")
                err["failed_index"] = idx
                err["hint"] = f"Ändring #{idx} (op='create') kräver content (textsträng)."
                return ToolOutput(err, site_id)
        elif op == "upsert":
            has_content = isinstance(item.get("content"), str)
            edits = item.get("edits")
            has_edits = isinstance(edits, list) and bool(edits)
            if not has_content and not has_edits:
                err = error_payload("InvalidToolArguments")
                err["failed_index"] = idx
                err["hint"] = f"Ändring #{idx} (op='upsert') kräver antingen content eller edits."
                return ToolOutput(err, site_id)
            if has_edits:
                for patch in edits:
                    if (
                        not isinstance(patch, dict)
                        or set(patch) != {"old_text", "new_text"}
                        or not isinstance(patch.get("old_text"), str)
                        or not isinstance(patch.get("new_text"), str)
                    ):
                        err = error_payload("InvalidToolArguments")
                        err["failed_index"] = idx
                        return ToolOutput(err, site_id)

    ws_root: Path | None = None
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError:
        ws_root = None

    resolved_changes: list[dict[str, Any]] = []
    for item in changes:
        if item.get("op") != "upsert":
            resolved_changes.append(item)
            continue
        rel = str(item["path"])
        target = _safe_workspace_subfile(ws_root, "work", rel) if ws_root is not None else None
        exists = target is not None and target.is_file()
        if not exists:
            if isinstance(item.get("content"), str):
                resolved_changes.append({"path": rel, "op": "create", "content": item["content"]})
            else:
                # Let underlying handler return FileMissing consistently
                resolved_changes.append({"path": rel, "op": "edit", "edits": item.get("edits")})
        else:
            if isinstance(item.get("edits"), list) and item["edits"]:
                entry: dict[str, Any] = {"path": rel, "op": "edit", "edits": item["edits"]}
                if item.get("base_sha256"):
                    entry["base_sha256"] = item["base_sha256"]
                resolved_changes.append(entry)
            else:
                new_content = str(item.get("content") or "")
                assert target is not None
                try:
                    cur_text = target.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    cur_text = ""
                if cur_text == "":
                    del_entry: dict[str, Any] = {"path": rel, "op": "delete"}
                    if item.get("base_sha256"):
                        del_entry["base_sha256"] = item.get("base_sha256")
                    resolved_changes.append(del_entry)
                    resolved_changes.append({"path": rel, "op": "create", "content": new_content})
                else:
                    entry = {
                        "path": rel,
                        "op": "edit",
                        "edits": [{"old_text": cur_text, "new_text": new_content}],
                    }
                    if item.get("base_sha256"):
                        entry["base_sha256"] = item["base_sha256"]
                    resolved_changes.append(entry)

    res = ops.workspace_apply_changes(site_id, plan_id, resolved_changes, actor=ctx.actor)
    out = tools._file_result(res, site_id)
    if out.data.get("ok") is True:
        return _maybe_add_preview_requires_shim(tools.service.data_dir, site_id, plan_id, out)
    err_cls = str(out.data.get("error_class") or "")
    if ws_root is not None and err_cls in {
        "PatchTargetNotFound",
        "PatchAmbiguous",
        "OldTextNotFound",
        "DigestMismatch",
        "ShaMismatch",
        "FileMissing",
        "AlreadyExists",
    }:
        diag = _diagnose_apply_changes_failure(ws_root, resolved_changes, err_cls)
        if diag:
            enriched = dict(out.data)
            enriched.update(diag)
            out = ToolOutput(enriched, site_id=out.site_id)
    if err_cls == "FileMissing":
        first_path = str(out.data.get("failed_path") or (changes[0].get("path") if changes else "") or "")
        return enrich_workspace_missing(tools, out, site_id, plan_id, first_path, actor=ctx.actor, ops=ops)
    return out


@register_tool(
    name="wp_workspace_bulk_replace",
    group="workspace",
    label="Massersätt i arbetsyta",
    short_label="Massersättning i arbetsyta",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "find": {"type": "string", "description": "Söktext eller reguljärt uttryck att ersätta."},
            "replace": {"type": "string", "description": "Ersättningstext."},
            "mode": {"type": "string", "enum": ["literal", "regex"], "description": "Matchningsläge: 'literal' eller 'regex'."},
            "extensions": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
                "description": "Valfri lista med filändelser (max 10, t.ex. ['.php', '.css']).",
            },
            "path_prefix": {"type": "string", "description": "Valfritt relativt sökvägsprefix för att begränsa filer."},
            "dry_run": {"type": "boolean", "description": "Om true simuleras ändringarna utan att skriva till arbetsytan."},
            "include_parent": {"type": "boolean", "description": "Om true på ett barntema hämtas matchande föräldratemafiler in automatiskt och uppdateras i samma steg."},
        },
        "required": ["plan_id", "find", "replace"],
        "additionalProperties": False,
    },
    outcome=_bulk_replace_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_bulk_replace(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    find = arguments.get("find")
    replace = arguments.get("replace")
    if not isinstance(find, str) or not isinstance(replace, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    mode = arguments.get("mode", "literal")
    if mode not in {"literal", "regex"}:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    dry_run = arguments.get("dry_run", False)
    if type(dry_run) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    include_parent = arguments.get("include_parent", False)
    if type(include_parent) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    extensions = arguments.get("extensions")
    if "extensions" in arguments and (
        not isinstance(extensions, list)
        or not extensions
        or len(extensions) > 10
        or any(not isinstance(item, str) for item in extensions)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    path_prefix = arguments.get("path_prefix")
    if "path_prefix" in arguments:
        if not isinstance(path_prefix, str):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if path_prefix and FILE_PATH_RE.fullmatch(path_prefix) is None:
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    res = ops.workspace_bulk_replace(
        site_id,
        plan_id,
        find,
        replace,
        actor=ctx.actor,
        mode=mode,
        extensions=extensions,
        path_prefix=path_prefix,
        dry_run=dry_run,
        include_parent=include_parent,
    )
    out = tools._file_result(res, site_id)
    if res.ok and isinstance(res.data, dict):
        data = dict(out.data)
        if isinstance(res.data.get("files"), list):
            data["files"] = res.data["files"]
        if isinstance(res.data.get("copied_from_parent"), list):
            data["copied_from_parent"] = res.data["copied_from_parent"]
        if res.data.get("parent_slug"):
            data["parent_slug"] = res.data["parent_slug"]
        return ToolOutput(data, site_id=out.site_id)
    return out


_SCAFFOLD_TEMPLATES = (
    "child_theme_basics",
    "site_plugin_basics",
    "woo_compat_declaration",
    "mu_plugin_basics",
    "mu_plugin_loader",
    "plugin_hook_extension",
    "custom_plugin_full",
)


@register_tool(
    name="wp_workspace_scaffold",
    group="workspace",
    label="Skapa grundfiler i arbetsyta",
    short_label="Sajtplugin-/barntemamall",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "template": {
                "type": "string",
                "enum": list(_SCAFFOLD_TEMPLATES),
                "description": "Namn på startmall för barntema, sajtplugin eller MU-plugin.",
            },
        },
        "required": ["plan_id", "template"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_scaffold(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    template = arguments.get("template")
    if template not in _SCAFFOLD_TEMPLATES:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    return tools._file_result(ops.workspace_scaffold(site_id, plan_id, str(template), actor=ctx.actor), site_id)


@register_tool(
    name="wp_workspace_theme_json",
    group="workspace",
    label="Uppdatera theme.json i arbetsyta",
    short_label="theme.json-uppdatering",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "operations": {
                "type": "array",
                "minItems": 1,
                "maxItems": 128,
                "description": "Lista med 1–128 JSON-Pointer-operationer mot theme.json.",
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["set", "remove"], "description": "Operation: 'set' eller 'remove'."},
                        "pointer": {"type": "string", "description": "RFC 6901 JSON-Pointer (t.ex. '/settings/color/palette')."},
                        "value": {"description": "JSON-värde som sätts när op='set'."},
                    },
                    "required": ["op", "pointer"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["plan_id", "operations"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_theme_json(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    operations = arguments.get("operations")
    if not isinstance(operations, list) or not operations or len(operations) > 128:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    for item in operations:
        if not isinstance(item, dict) or (set(item) - {"op", "pointer", "value"}):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        op = item.get("op")
        pointer = item.get("pointer")
        if op not in {"set", "remove"} or not isinstance(pointer, str) or not pointer:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
        if op == "set" and "value" not in item:
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    return tools._file_result(ops.workspace_theme_json(site_id, plan_id, operations, actor=ctx.actor), site_id)


@register_tool(
    name="wp_workspace_copy_from_parent",
    group="workspace",
    label="Kopiera från föräldratema",
    short_label="Kopiera mall från föräldratema",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "path": {"type": "string", "description": "Relativ filsökväg i föräldratemat att kopiera till arbetsytan (krävs om paths utelämnas)."},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 30,
                "description": "Valfri lista med upp till 30 relativa filsökvägar att kopiera från föräldratemat i ett anrop.",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=status_outcome("arbetsyta"),
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_copy_from_parent(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any
) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    rel_path = arguments.get("path")
    raw_paths = arguments.get("paths")
    has_paths = raw_paths is not None
    if has_paths:
        if (
            not isinstance(raw_paths, list)
            or not raw_paths
            or len(raw_paths) > 30
            or any(not isinstance(p, str) or not p or FILE_PATH_RE.fullmatch(p) is None for p in raw_paths)
        ):
            return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    if rel_path is not None and (not isinstance(rel_path, str) or not rel_path or FILE_PATH_RE.fullmatch(rel_path) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    if rel_path is None and not has_paths:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    parent = workspace_parent_slug(tools, site_id, plan_id, actor=ctx.actor)
    res = ops.copy_from_parent(
        site_id,
        plan_id,
        str(rel_path or ""),
        actor=ctx.actor,
        parent_slug=parent,
        paths=[str(p) for p in raw_paths] if has_paths else None,
    )
    out = tools._file_result(res, site_id)
    if res.ok:
        data = dict(out.data)
        data["workspace_files"] = workspace_file_list(tools.service.data_dir, site_id, plan_id)
        copied_list = data.get("copied_paths") or ([rel_path] if rel_path else [])
        data["hint"] = (
            f"{len(copied_list)} fil(er) finns nu i arbetsytans work/ "
            "och är redo att patchas direkt med wp_workspace_patch_file / wp_workspace_apply_changes / wp_workspace_bulk_replace."
        )
        return ToolOutput(data, site_id=out.site_id)
    if out.data.get("error_class") == "FileMissing":
        data = dict(out.data)
        if parent:
            data["parent_theme_slug"] = parent
        data["recovery_tool"] = "wp_search_component"
        missing_target = rel_path or (raw_paths[0] if raw_paths else "")
        data["hint"] = (
            f"Filen '{missing_target}' hittades inte i föräldratemat"
            + (f" '{parent}'" if parent else "")
            + ". Använd wp_search_component eller wp_list_component_tree på föräldratemat för att hitta rätt sökväg."
        )
        if not is_mock_mode() and not ssh_files_enabled():
            data["ssh_disabled"] = True
            data["hint"] = f"{data['hint']} {_ssh_disabled_live_note()}"
        return ToolOutput(data, site_id=out.site_id)
    return _with_ssh_disabled_hint(out, site_id=site_id)


@register_tool(
    name="wp_workspace_copy_woo_template",
    group="workspace",
    label="Kopiera WooCommerce-mall",
    short_label="Kopiera WooCommerce-mall",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "template": {"type": "string", "description": "Relativ sökväg till WooCommerce-mallen (t.ex. 'single-product/price.php')."},
        },
        "required": ["plan_id", "template"],
        "additionalProperties": False,
    },
    outcome=read_budget_outcome("mall kopierad", fallback="mall kopierad", parenthesized=True),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    mutates_workspace=True,
    read_budget=True,
    deep_phase=True,
    capability_group="workspace",
)
def handle_workspace_copy_woo_template(
    tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any
) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    raw_tpl = arguments.get("template")
    if not isinstance(raw_tpl, str) or not raw_tpl or FILE_PATH_RE.fullmatch(raw_tpl) is None:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    clean_tpl = raw_tpl[len("woocommerce/") :] if raw_tpl.startswith("woocommerce/") else raw_tpl
    if not clean_tpl or FILE_PATH_RE.fullmatch(clean_tpl) is None or sensitive_relative(clean_tpl):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)

    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    for perm in (Permission.WP_OPS_OPERATE, Permission.WP_OPS_ADMIN):
        perm_denied = editor.need(ctx.actor, perm, site=site_obj, action="wp_review_copy_woo_template")
        if perm_denied is not None:
            return tools._file_result(perm_denied, site_id)

    plan_row = ops.get(plan_id, site_id=site_id)
    if plan_row is None:
        return ToolOutput(error_payload("UnknownPlan"), site_id)
    status_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not status_res.ok:
        return tools._file_result(status_res, site_id)
    if plan_row.get("kind") != "theme":
        return ToolOutput(error_payload("InvalidTarget"), site_id)
    plan_slug = str(plan_row.get("slug") or "")
    if plan_slug and is_parent_theme_on_site(tools, site_obj, plan_slug, site_id=site_id, actor=ctx.actor):
        return ToolOutput(error_payload("ParentThemeBlocked"), site_id)

    try:
        source_abs = resolve_file(site_obj.files_root, "plugin", "woocommerce", f"templates/{clean_tpl}")
        source_text = editor._read_text(site_obj, source_abs)
    except PathRejected:
        return ToolOutput(error_payload("PathRejected"), site_id)
    except TransportError as exc:
        return _with_ssh_disabled_hint(
            tools._file_result(
                editor._fail(exc.error_class, "WooCommerce template read failed.", ssh=editor._ssh(site_obj)),
                site_id,
            ),
            site_id=site_id,
        )

    dest_rel = f"woocommerce/{clean_tpl}"
    created = ops.create_file(site_id, plan_id, dest_rel, source_text, actor=ctx.actor)
    if not created.ok:
        return tools._file_result(created, site_id)
    data = dict(created.data or {})
    data["source_template"] = f"woocommerce/templates/{clean_tpl}"
    return tools._file_result(WpOpsResult(True, created.message, data), site_id)


@register_tool(
    name="wp_workspace_status",
    group="workspace",
    label="Kontrollera arbetsytans status",
    short_label="Arbetsytestatus",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
            "include_diff_summary": {
                "type": "boolean",
                "description": "Om true (standard) inkluderas +added/-removed radstatistik, preview_status och staging_ready (noll råfilsinnehåll).",
            },
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_workspace_status_outcome,
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_workspace_status(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    include_diff_summary = arguments.get("include_diff_summary", True)
    if type(include_diff_summary) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    status_kwargs: dict[str, Any] = {"actor": ctx.actor}
    try:
        sig = inspect.signature(ops.workspace_status)
        if "include_diff_summary" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            status_kwargs["include_diff_summary"] = include_diff_summary
    except (TypeError, ValueError):
        pass
    res = ops.workspace_status(site_id, plan_id, **status_kwargs)
    out = tools._file_result(res, site_id)
    if not res.ok or not include_diff_summary:
        return out

    data = dict(out.data)
    changed_files = list(data.get("changed_files") or [])
    try:
        ws_root = workspace_root(tools.service.data_dir, site_id, plan_id)
    except ReviewError:
        ws_root = None

    if "diff_summary" in data and isinstance(data["diff_summary"], dict):
        # Authoritative stats already computed by ReviewPlans.workspace_status
        ds = data["diff_summary"]
        normalized_files: list[dict[str, Any]] = []
        for row in changed_files:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            if "added" in item and "added_lines" not in item:
                item["added_lines"] = int(item["added"] or 0)
            if "removed" in item and "removed_lines" not in item:
                item["removed_lines"] = int(item["removed"] or 0)
            normalized_files.append(item)
        data["changed_files"] = normalized_files
        data["diff_stats"] = {
            "files": int(ds.get("files_changed", len(normalized_files))),
            "added_lines": int(ds.get("total_added", 0)),
            "removed_lines": int(ds.get("total_removed", 0)),
        }
    elif ws_root is not None:
        enriched_files, diff_stats = _compute_change_line_stats(ws_root, changed_files)
        data["changed_files"] = enriched_files
        data["diff_stats"] = diff_stats
        data["diff_summary"] = {
            "files_changed": diff_stats["files"],
            "total_added": diff_stats["added_lines"],
            "total_removed": diff_stats["removed_lines"],
        }
    else:
        data["diff_stats"] = {"files": len(changed_files), "added_lines": 0, "removed_lines": 0}
        data["diff_summary"] = {"files_changed": len(changed_files), "total_added": 0, "total_removed": 0}

    plan_dict: dict[str, Any] = {}
    if (
        "preview_status" not in data
        or "staging_ready" not in data
        or "next_required_step" not in data
    ):
        plan_row = ops.get(plan_id, site_id=site_id) if callable(getattr(ops, "get", None)) else None
        plan_dict = plan_row if isinstance(plan_row, dict) else {}

    if "preview_status" not in data:
        preview_path_val, preview_url_val, preview_html_ready = resolve_sandbox_preview_meta(
            tools.service.data_dir, site_id, plan_id, plan_dict
        )
        screenshots: list[str] = []
        if ws_root is not None:
            art_dir = ws_root / "artifacts"
            if art_dir.is_dir() and not art_dir.is_symlink():
                try:
                    screenshots = sorted(
                        p.name
                        for p in art_dir.iterdir()
                        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".png"
                    )[:12]
                except OSError:
                    screenshots = []
        data["preview_status"] = {
            "preview_path": preview_path_val,
            "preview_url": preview_url_val,
            "preview_html_ready": preview_html_ready,
            "preview_rendered_changes": bool(preview_html_ready or screenshots),
            "visual_health_ok": None,
            "screenshots": screenshots,
        }

    if "staging_ready" not in data:
        staging_ready = False
        staging_reason = ""
        staging_fn = getattr(ops, "staging_readiness", None)
        if callable(staging_fn) and plan_dict:
            try:
                staging_ready, staging_reason = staging_fn(plan_dict, changed_count=len(changed_files))
            except Exception:
                staging_ready, staging_reason = False, ""
        data["staging_ready"] = bool(staging_ready)
        if staging_reason:
            data["staging_reason"] = str(staging_reason)

    if "next_required_step" not in data:
        st = str(data.get("status") or "")
        pv_rendered = bool((data.get("preview_status") or {}).get("preview_rendered_changes"))
        if st in {"deployed", "verified"}:
            next_step = "done"
        elif st == "staging_approved":
            next_step = "promote_to_production"
        elif st == "staging_deployed":
            next_step = "human_staging_approval"
        elif data.get("staging_ready"):
            next_step = "deploy_to_staging"
        elif len(changed_files) == 0:
            next_step = "make_workspace_changes"
        elif st != "tests_passed":
            next_step = "run_checks" if pv_rendered else "preview_and_run_checks"
        else:
            next_step = "review_and_stage"
        data["next_required_step"] = next_step
    return ToolOutput(data, site_id=out.site_id)


@register_tool(
    name="wp_workspace_static_checks",
    group="workspace",
    label="Kör statisk kodkontroll",
    short_label="Statiska kodkontroller",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=count_outcome("findings", "statiska fynd", "statisk kontroll klar"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    untrusted_output=True,
    parallel_safe=True,
    read_only=True,
    capability_group="workspace",
)
def handle_workspace_static_checks(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    status_res = ops.workspace_status(site_id, plan_id, actor=ctx.actor)
    if not status_res.ok:
        return tools._file_result(status_res, site_id)
    try:
        has_admin = resolve_actor(ctx.actor).has(Permission.WP_OPS_ADMIN)
    except Exception:
        has_admin = False

    files_dict, _truncated_read = read_workspace_text_files(
        tools,
        site_id,
        plan_id,
        allowed_exts=CODE_INDEX_EXTENSIONS,
        site_obj=site_obj,
    )
    baseline_files: dict[str, str] = {}
    try:
        from ecom_ops.wp_ops.review.workspace_io import iter_files as _iter_ws_files
        from ecom_ops.wp_ops.review.workspace_io import workspace_root as _ws_root

        ws_root = _ws_root(tools.service.data_dir, site_id, plan_id)
        for folder_name in ("base", "origin"):
            folder = ws_root / folder_name
            if folder.is_dir():
                for rel_b, raw_b in _iter_ws_files(folder):
                    if b"\x00" not in raw_b and len(raw_b) <= 65536:
                        baseline_files[rel_b] = raw_b.decode("utf-8", errors="replace")
    except Exception:
        baseline_files = {}
    report = run_static_checks(
        files_dict,
        baseline_files=baseline_files or None,
        fail_on_medium=False,
    )
    findings: list[dict[str, Any]] = []
    for item in report.get("findings") or []:
        if not isinstance(item, dict):
            continue
        if has_admin:
            entry = dict(item)
            entry["excerpt"] = tools._scrub_bounded(site_obj, item.get("excerpt") or "", max_len=120)
        else:
            entry = {k: v for k, v in item.items() if k != "excerpt"}
        findings.append(entry)

    checks_ok = bool(report.get("ok"))
    return ToolOutput(
        {
            "ok": True,
            "status": "passed" if checks_ok else "findings",
            "checks_passed": checks_ok,
            "plan_id": plan_id,
            "site_id": site_id,
            "summary": tools._scrub_bounded(site_obj, report.get("summary") or "", max_len=200),
            "counts": report.get("counts") or {},
            "findings": findings,
            "truncated": bool(report.get("truncated")),
            "review_path": f"/wp/{site_id}/reviews/{plan_id}",
            "login_required": True,
            "executed": True,
            "live_calls": False,
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_workspace_run_checks",
    group="workspace",
    label="Kör arbetsytans kontroller",
    short_label="Granskningskontroller",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID på formatet 'wr-<12 hextecken>'."},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
    outcome=_run_checks_outcome,
    in_file_schemas=True,
    in_core_file_tools=True,
    plan_kind="wr",
    workspace_tool=True,
    deep_phase=True,
    untrusted_output=True,
    capability_group="workspace",
)
def handle_workspace_run_checks(tools: Any, ctx: ToolContext, arguments: dict[str, Any], *, ops: Any) -> ToolOutput:
    site_id = str(ctx.site_id)
    plan_id = str(arguments["plan_id"])
    res = ops.run_checks(site_id, plan_id, actor=ctx.actor)
    if not res.ok:
        return _with_ssh_disabled_hint(tools._file_result(res, site_id), site_id=site_id)
    cdata = dict(res.data or {})
    site_obj = tools._site_model(site_id)
    plan_row = ops.get(plan_id, site_id=site_id)
    raw_paths = tuple(str(p) for p in cdata.get("screenshot_paths") or [] if isinstance(p, str))[:4]
    compact_checks: list[dict[str, Any]] = []
    top_findings: list[str] = []
    for row in cdata.get("checks") or []:
        if not isinstance(row, dict):
            continue
        row_summary = tools._scrub_bounded(site_obj, row.get("summary") or "", max_len=200)
        raw_findings = row.get("findings")
        clean_findings = (
            [tools._scrub_bounded(site_obj, str(item), max_len=120) for item in raw_findings[:10]]
            if isinstance(raw_findings, list)
            else []
        )
        compact_checks.append(
            {
                "job": row.get("job"),
                "status": row.get("status"),
                "reason": str(row.get("reason") or "")[:80],
                "summary": row_summary,
                "findings": clean_findings,
                "executed": row.get("executed") is True,
                "simulated": row.get("simulated") is True,
            }
        )
        for item in clean_findings:
            if len(top_findings) < 10 and item:
                top_findings.append(item)
        if not clean_findings and row.get("status") == "failed" and row_summary:
            if len(top_findings) < 10:
                top_findings.append(row_summary[:120])

    resolved_plan_id = str(cdata.get("plan_id") or plan_id)
    check_run = cdata.get("check_run") if isinstance(cdata.get("check_run"), dict) else {}
    env = (
        site_obj.environment
        if site_obj is not None
        else (plan_row.get("environment") if isinstance(plan_row, dict) else None)
    )
    risk = plan_row.get("risk") if isinstance(plan_row, dict) else cdata.get("risk")
    status_val = cdata.get("status")
    paired_staging_id = ""
    paired_staging_url = ""
    if site_obj is not None:
        if env == "production" and site_obj.staging_site_id:
            stg_model = tools._site_model(site_obj.staging_site_id)
            if stg_model is not None and stg_model.environment == "staging":
                paired_staging_id = stg_model.id
                paired_staging_url = tools._scrub_bounded(
                    stg_model, stg_model.canonical_url or "", max_len=160
                )
        elif env == "staging":
            paired_staging_id = site_obj.id
            paired_staging_url = tools._scrub_bounded(
                site_obj, site_obj.canonical_url or "", max_len=160
            )
    has_paired_staging = bool(env == "production" and paired_staging_id)
    is_standalone_page_draft = isinstance(plan_row, dict) and isinstance(
        plan_row.get("page_draft"), dict
    )
    checks_ready = (
        status_val == "tests_passed"
        and check_run.get("published") is True
        and REVIEW_PLAN_RE.fullmatch(resolved_plan_id) is not None
        and (plan_row is None or plan_row.get("status") == "tests_passed")
    )
    publishable = checks_ready and (env == "staging" or has_paired_staging)
    readiness = staging_push_readiness(
        tools.service,
        site_obj,
        site_lookup=getattr(tools, "_site_model", None),
    )
    if not paired_staging_id and readiness.get("staging_site_id"):
        paired_staging_id = str(readiness["staging_site_id"])
    if not paired_staging_url and readiness.get("staging_url"):
        paired_staging_url = tools._scrub_bounded(site_obj, str(readiness["staging_url"]), max_len=160)
    staging_ready_live = bool(publishable and readiness.get("staging_ready"))
    review_stage_id = (
        resolved_plan_id
        if (publishable or (checks_ready and is_standalone_page_draft))
        else None
    )
    summary_bits = ", ".join(f"{c['job']}={c['status']}" for c in compact_checks)
    overall_summary = tools._scrub_bounded(
        site_obj,
        f"{status_val or 'unknown'}: {summary_bits}" if summary_bits else (res.message or ""),
        max_len=200,
    )
    preview_obj = cdata.get("preview") if isinstance(cdata.get("preview"), dict) else {}
    preview_ok = bool(preview_obj)
    preview_path_val, preview_url_val, preview_html_ready = resolve_sandbox_preview_meta(
        tools.service.data_dir, site_id, resolved_plan_id, preview_obj
    )
    preview_status = cdata.get("preview_status") or (
        "ok" if preview_ok else ("failed" if cdata.get("preview_error") else "skipped")
    )
    preview_note = cdata.get("preview_note") or (
        f"Live-förhandsvisning lyckades ({len(cdata.get('screenshots') or [])} skärmdumpar); "
        "syntetisk browser_smoke=unavailable påverkar inte live-förhandsvisningen."
        if preview_ok
        else ""
    )
    unavailable_jobs = [
        str(c.get("job"))
        for c in compact_checks
        if c.get("status") == "unavailable" and c.get("job")
    ]
    non_retryable_reasons = [
        str(r) for r in (cdata.get("non_retryable_reasons") or []) if isinstance(r, str) and r
    ]
    if not non_retryable_reasons and unavailable_jobs:
        for c in compact_checks:
            if c.get("status") == "unavailable":
                rsn = str(c.get("reason") or "runtime_unavailable").strip()
                if rsn and rsn not in non_retryable_reasons:
                    non_retryable_reasons.append(rsn)
    retryable = bool(
        cdata.get(
            "retryable",
            not (status_val == "checks_incomplete" and not top_findings and bool(unavailable_jobs)),
        )
    )
    work_sha = str(
        cdata.get("work_sha256")
        or check_run.get("work_sha256")
        or (plan_row.get("work_sha256") if isinstance(plan_row, dict) else "")
        or ""
    )
    summary_data = {
        "ok": True,
        "plan_id": resolved_plan_id,
        "site_id": cdata.get("site_id") or site_id,
        "status": status_val,
        "summary": overall_summary,
        "findings": top_findings[:10],
        "checks": compact_checks,
        "check_run": check_run,
        "screenshots": list(cdata.get("screenshots") or []),
        "preview_status": preview_status,
        "preview_note": tools._scrub_bounded(site_obj, preview_note, max_len=240) if preview_note else "",
        "preview_path": preview_path_val,
        "preview_url": preview_url_val,
        "preview_html_ready": preview_html_ready,
        "staging_ready": staging_ready_live,
        "staging_deploy_enabled": bool(readiness.get("staging_deploy_enabled")),
        "staging_mirror_state": str(readiness.get("staging_mirror_state") or ""),
        "staging_blocker": str(readiness.get("missing_reason") or ""),
        "staging_site_id": paired_staging_id,
        "staging_url": paired_staging_url,
        "review_path": f"/wp/{site_id}/reviews/{plan_id}",
        "login_required": True,
        "executed": False,
        "live_calls": preview_ok,
        "cached": bool(cdata.get("cached", False)),
        "page_draft_only": bool(cdata.get("page_draft_only", False)),
        "risk": risk or "",
        "high_risk_warning": str(risk or "").lower() == "high",
        "work_sha256": work_sha,
        "retryable": retryable,
        "non_retryable_reasons": non_retryable_reasons,
        "unavailable_jobs": unavailable_jobs,
        "environment_fingerprint": str(
            cdata.get("environment_fingerprint") or check_run.get("environment_fingerprint") or ""
        ),
        "host_capabilities": dict(cdata.get("host_capabilities") or {}),
        "missing_capabilities": list(cdata.get("missing_capabilities") or []),
        "rerun_jobs": list(cdata.get("rerun_jobs") or []),
        "reused_jobs": list(cdata.get("reused_jobs") or []),
    }
    from ecom_ops.wp_ops.verdict_contract import extract_tool_verdict

    summary_data["verdict"] = extract_tool_verdict("wp_workspace_run_checks", summary_data)
    if not retryable:
        summary_data["do_not_rerun"] = True
        summary_data["hint"] = (
            f"Kör inte wp_workspace_run_checks igen för samma work_sha256 ({work_sha[:10]}): "
            f"servern saknar externa kontrollmiljöer ({', '.join(unavailable_jobs)}). "
            "Avsluta svaret tydligt och hänvisa till förhandsvisning/dashboard."
        )
    elif not readiness.get("staging_ready"):
        blocker = str(readiness.get("missing_reason") or readiness.get("staging_mirror_state") or "unprovisioned")
        summary_data["hint"] = (
            f"Staging-kopia är inte tillgänglig ännu ({blocker}, "
            f"staging_mirror_state={readiness.get('staging_mirror_state')}, "
            f"staging_deploy_enabled={readiness.get('staging_deploy_enabled')}). "
            "Påstå INTE att 'Skicka till staging' är tillgänglig; hänvisa till granskningslänk i dashboarden."
        )
    out = tools._file_result(WpOpsResult(True, res.message, summary_data), site_id)
    return ToolOutput(
        out.data,
        site_id=out.site_id,
        operation_ids=out.operation_ids,
        attachments=raw_paths,
        review_stage_plan_id=review_stage_id,
    )


__all__ = [
    "enrich_workspace_missing",
    "handle_list_workspaces",
    "handle_open_review_workspace",
    "handle_propose_file_diff",
    "handle_propose_new_file",
    "handle_validate_plan",
    "handle_workspace_apply_changes",
    "handle_workspace_bulk_replace",
    "handle_workspace_copy_from_parent",
    "handle_workspace_copy_woo_template",
    "handle_workspace_create_file",
    "handle_workspace_diff",
    "handle_workspace_fork",
    "handle_workspace_list_files",
    "handle_workspace_patch_file",
    "handle_workspace_read_file",
    "handle_workspace_run_checks",
    "handle_workspace_scaffold",
    "handle_workspace_static_checks",
    "handle_workspace_status",
    "handle_workspace_theme_json",
    "read_workspace_text_files",
    "verified_plugin",
    "verified_theme_pair",
    "workspace_file_list",
    "workspace_parent_slug",
]
