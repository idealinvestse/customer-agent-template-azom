"""Component inspection, tree walking, search, code index, hierarchy, intel, and playbook tools."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.skill_loader import DEFAULT_MAX_CHARS as _SKILL_DEFAULT_MAX_CHARS
from ecom_ops.skill_loader import get_skill, list_skills
from ecom_ops.wp_ops.code_index import index_sources
from ecom_ops.wp_ops.credentials import bind_credential, redact_secret_text
from ecom_ops.wp_ops.file_changes import (
    _MAX_BYTES,
    _SKIP_DIRS,
    _directory,
    search_texts,
    sensitive_relative,
)
from ecom_ops.wp_ops.file_changes import (
    rest_reads_allowed as _default_rest_reads_allowed,
)
from ecom_ops.wp_ops.files import (
    LocalTree,
    PathRejected,
    TransportError,
    component_dir,
    components_parent,
    resolve_file,
)
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS, get_playbook
from ecom_ops.wp_ops.review_knowledge import TEMPLATE_CONTEXTS, template_candidates
from ecom_ops.wp_ops.review_workspace import ReviewError, site_plugin_slug
from ecom_ops.wp_ops.tools.registry import count_outcome, read_budget_outcome, register_tool
from ecom_ops.wp_ops.tools.types import (
    CODE_INDEX_EXTENSIONS,
    FILE_PATH_RE,
    FILE_READ_DEFAULT,
    FILE_READ_MAX,
    HOOK_RE,
    INTEL_SLUG_RE,
    SITE_ID_RE,
    SLUG_RE,
    WC_TESTED_RE,
    ToolContext,
    ToolOutput,
)
from ecom_ops.wp_ops.tools.validation import (
    error_payload,
    parse_line_range,
    safe_failure,
    short_text,
    utf8_window,
)
from ecom_ops.wp_ops.tools.workspace_io import authorize_editor_site
from ecom_ops.wp_ops.wporg_intel import fetch_component_intel

logger = logging.getLogger(__name__)

_COMPONENT_KINDS = frozenset({"theme", "plugin", "mu_plugin"})
_DEFAULT_CRITICAL_PLUGIN_SLUGS = frozenset(
    {
        "woocommerce",
        "klarna-checkout-for-woocommerce",
        "klarna-payments-for-woocommerce",
        "woo-vipps",
        "woocommerce-gateway-stripe",
        "svea-checkout-for-woocommerce",
        "azom-ops-bridge",
    }
)
_REQUIRES_PLUGINS_RE = re.compile(r"(?im)^\s*(?:\*\s*)?Requires\s+Plugins:\s*([^\r\n*]+)")
_HOOK_PRIORITY_RE = re.compile(
    r"""\b(add_action|add_filter|do_action|apply_filters)\s*\(\s*(['"])([A-Za-z0-9_.:/-]{1,100})\2(?:\s*,\s*([^,\)\r\n]{1,80}))?(?:\s*,\s*(-?\d+))?"""
)


_BRIDGE_FALLBACK_ERRORS = frozenset(
    {
        "SshDisabled",
        "NoFilesAccess",
        "NotConfigured",
        "SshKeyMissing",
        "HostUnreachable",
        "SshIdentityMissing",
        "SshIdentityRejected",
        "SshIdentityPermissions",
        "SshHostKeyMissing",
        "SshHostKeyMismatch",
        "SshHostRefused",
        "SshUserRefused",
        "SshDedicatedUserRequired",
        "SshAuthenticationFailed",
        "SftpUnavailable",
        "SshFailed",
        "TransportFailed",
    }
)


def _should_bridge_fallback(res: WpOpsResult | None) -> bool:
    if res is None or res.ok:
        return False
    err_cls = str((res.data or {}).get("error_class") or "")
    return err_cls in _BRIDGE_FALLBACK_ERRORS


def _bridge_read_component_file(
    tools: Any,
    site_id: str,
    kind: str,
    slug: str,
    relative: str,
    *,
    actor: str,
) -> WpOpsResult | None:
    snap_fn = getattr(getattr(tools, "service", None), "bridge_get_snapshot", None)
    if not callable(snap_fn):
        return None
    snap_kind = "theme_file" if kind == "theme" else ("mu_plugin_file" if kind == "mu_plugin" else "plugin_file")
    res = snap_fn(site_id, kind=snap_kind, slug=slug, path=relative, actor=actor)
    if not getattr(res, "ok", False) or not isinstance(getattr(res, "data", None), dict):
        return None
    raw_snap = dict(res.data.get("snapshot") or res.data or {})
    if not raw_snap.get("exists", True):
        return WpOpsResult(
            False,
            f"Filen '{relative}' saknas.",
            {"error_class": "FileMissing", "live_calls": bool(res.data.get("live_calls"))},
        )
    raw_b64 = str(raw_snap.get("content") or "")
    try:
        content = base64.b64decode(raw_b64, validate=False).decode("utf-8", errors="replace") if raw_b64 else ""
    except Exception:
        return None
    digest = str(raw_snap.get("sha256") or hashlib.sha256(content.encode("utf-8")).hexdigest())
    return WpOpsResult(
        True,
        "Fil hämtad via Azom Ops Bridge.",
        {
            "content": content,
            "digest": digest,
            "ssh": False,
            "source": "wp_bridge",
            "transport": "wp_bridge",
            "live_calls": bool(res.data.get("live_calls")),
        },
    )


def _bridge_list_component_slugs(
    tools: Any, site_id: str, kind: str, *, actor: str
) -> WpOpsResult | None:
    svc = getattr(tools, "service", None)
    if svc is None:
        return None
    if kind == "theme":
        fn = getattr(svc, "bridge_theme_architecture", None)
        if not callable(fn):
            return None
        res = fn(site_id, include_theme_json=False, actor=actor)
        if not getattr(res, "ok", False) or not isinstance(getattr(res, "data", None), dict):
            return None
        arch = dict(res.data.get("theme_architecture") or res.data or {})
        theme_obj = arch.get("theme") if isinstance(arch.get("theme"), dict) else {}
        slugs = []
        for cand in (theme_obj.get("stylesheet"), theme_obj.get("template"), arch.get("stylesheet")):
            val = str(cand or "").strip()
            if val and val not in slugs:
                slugs.append(val)
        return WpOpsResult(
            True,
            "Teman listade via Bridge.",
            {"slugs": slugs, "source": "wp_bridge", "transport": "wp_bridge", "ssh": False, "live_calls": bool(res.data.get("live_calls"))},
        )
    inv_fn = getattr(svc, "plugin_inventory", None)
    if not callable(inv_fn):
        return None
    inv = inv_fn(site_id, actor=actor, include_updates=False, include_wporg=False)
    if not getattr(inv, "ok", False) or not isinstance(getattr(inv, "data", None), dict):
        return None
    key = "mu_plugins" if kind == "mu_plugin" else "plugins"
    slugs = sorted(
        {
            str(r.get("slug") or r.get("file") or "").strip()
            for r in (inv.data.get(key) or [])
            if isinstance(r, dict) and str(r.get("slug") or r.get("file") or "").strip()
        }
    )
    return WpOpsResult(
        True,
        "Komponenter listade via Bridge.",
        {"slugs": slugs, "source": "wp_bridge", "transport": "wp_bridge", "ssh": False, "live_calls": bool(inv.data.get("live_calls"))},
    )


def _bridge_component_tree(
    tools: Any, site_id: str, kind: str, slug: str, relative: str, *, actor: str
) -> WpOpsResult | None:
    fn = getattr(getattr(tools, "service", None), "bridge_files_tree", None)
    if not callable(fn):
        return None
    res = fn(site_id, kind=kind, slug=slug, depth=4, max_entries=500, actor=actor)
    if not getattr(res, "ok", False) or not isinstance(getattr(res, "data", None), dict):
        return None
    tree_obj = dict(res.data.get("tree") or res.data or {})
    rel_prefix = relative.strip("/")
    entries = []
    for item in tree_obj.get("entries") or []:
        if not isinstance(item, dict):
            continue
        p = str(item.get("path") or "").lstrip("/")
        if rel_prefix and not (p == rel_prefix or p.startswith(rel_prefix + "/")):
            continue
        entries.append({"path": p, "kind": item.get("kind") or "file", "size": int(item.get("size") or 0)})
    return WpOpsResult(
        True,
        "Filträd hämtat via Bridge.",
        {
            "ok": True,
            "status": "listed",
            "site_id": site_id,
            "kind": kind,
            "slug": slug,
            "entries": entries,
            "truncated": bool(tree_obj.get("truncated")),
            "source": "wp_bridge",
            "transport": "wp_bridge",
            "ssh": False,
            "live_calls": bool(res.data.get("live_calls")),
        },
    )


def _bridge_component_search(
    tools: Any,
    site_id: str,
    kind: str,
    slug: str,
    relative: str,
    query: str,
    *,
    mode: str,
    context_lines: int,
    actor: str,
) -> WpOpsResult | None:
    fn = getattr(getattr(tools, "service", None), "bridge_files_search", None)
    if not callable(fn):
        return None
    res = fn(
        site_id,
        kind=kind,
        slug=slug,
        query=query,
        mode=mode,
        max_matches=60,
        context_lines=context_lines,
        actor=actor,
    )
    if not getattr(res, "ok", False) or not isinstance(getattr(res, "data", None), dict):
        return None
    search_obj = dict(res.data.get("search") or res.data or {})
    rel_prefix = relative.strip("/")
    hits = []
    for m in search_obj.get("matches") or []:
        if not isinstance(m, dict):
            continue
        p = str(m.get("path") or "").lstrip("/")
        if rel_prefix and not (p == rel_prefix or p.startswith(rel_prefix + "/")):
            continue
        hits.append({"path": p, "line": int(m.get("line") or 0), "excerpt": str(m.get("text") or "")})
    return WpOpsResult(
        True,
        "Sökning klar via Bridge.",
        {
            "ok": True,
            "status": "searched",
            "site_id": site_id,
            "kind": kind,
            "slug": slug,
            "hits": hits,
            "truncated": bool(search_obj.get("truncated")),
            "source": "wp_bridge",
            "transport": "wp_bridge",
            "ssh": False,
            "live_calls": bool(res.data.get("live_calls")),
        },
    )


def _critical_plugin_slugs() -> frozenset[str]:
    try:
        from ecom_ops.wp_ops.plugin_policy import CRITICAL_PLUGIN_SLUGS

        return frozenset(CRITICAL_PLUGIN_SLUGS)
    except Exception:
        return _DEFAULT_CRITICAL_PLUGIN_SLUGS


def _parse_requires_plugins(body: str) -> list[str]:
    if not body:
        return []
    match = _REQUIRES_PLUGINS_RE.search(body[:8192])
    if not match:
        return []
    out: list[str] = []
    for raw_part in match.group(1).split(","):
        slug = raw_part.strip().lower()
        if slug and INTEL_SLUG_RE.fullmatch(slug) and slug not in out:
            out.append(slug)
        if len(out) >= 16:
            break
    return out


def _extract_hook_priorities(body: str) -> list[dict[str, Any]]:
    if not body:
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int | None]] = set()
    for kind_fn, _quote, hook_name, raw_cb, raw_prio in _HOOK_PRIORITY_RE.findall(body):
        cb = (raw_cb or "").strip().strip("'\"")[:80] if raw_cb else ""
        if kind_fn in {"add_action", "add_filter"}:
            prio: int | None = int(raw_prio) if raw_prio is not None and raw_prio != "" else 10
        else:
            prio = None
        key = (kind_fn, hook_name, cb, prio)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind_fn, "hook": hook_name, "callback": cb, "priority": prio})
        if len(out) >= 30:
            break
    return out


def _facade_attr(name: str, default: Any) -> Any:
    facade = sys.modules.get("ecom_ops.wp_ops.agent_tools")
    if facade is not None:
        val = getattr(facade, name, None)
        if val is not None:
            return val
    return default


def _rest_reads_allowed() -> bool:
    return bool(_facade_attr("rest_reads_allowed", _default_rest_reads_allowed)())


def has_site_rest_credentials(site: Site | None) -> bool:
    if site is None:
        return False
    try:
        bound = bind_credential(site)
        return bound.present and ":" in bound.value
    except Exception:
        return False


def same_configured_host(canonical_url: str) -> bool:
    configured = os.environ.get("WP_BASE_URL") or os.environ.get("WOO_BASE_URL") or ""
    left = (urlparse(canonical_url).hostname or "").lower()
    right = (urlparse(configured).hostname or "").lower()
    return bool(left and right and left == right)


def component_rest_source(canonical_url: str, *, site: Site | None = None) -> str:
    """Live component reads only when mock is explicitly off and host or credentials match."""
    if not _rest_reads_allowed():
        return "not_called"
    if has_site_rest_credentials(site) or same_configured_host(canonical_url):
        return "live"
    return "not_bound"


def load_live_theme_rows(canonical_url: str, *, site: Site | None = None) -> list[dict[str, str]]:
    if not _rest_reads_allowed():
        return []
    src_fn = _facade_attr("component_rest_source", component_rest_source)
    if not (has_site_rest_credentials(site) or src_fn(canonical_url) == "live"):
        return []
    try:
        from ecom_ops.integrations.wp_component_reads import load_theme_rows

        return load_theme_rows(site=site)
    except Exception:
        return []


def load_live_plugin_rows(canonical_url: str, *, site: Site | None = None) -> list[dict[str, str]]:
    if not _rest_reads_allowed():
        return []
    src_fn = _facade_attr("component_rest_source", component_rest_source)
    if not (has_site_rest_credentials(site) or src_fn(canonical_url) == "live"):
        return []
    try:
        from ecom_ops.integrations.wp_component_reads import load_plugin_rows

        return load_plugin_rows(site=site)
    except Exception:
        return []


def _call_component_rest_source(canonical_url: str, *, site: Site | None = None) -> str:
    fn = _facade_attr("component_rest_source", component_rest_source)
    try:
        return str(fn(canonical_url, site=site))
    except TypeError:
        return str(fn(canonical_url))


def _call_load_live_theme_rows(canonical_url: str, *, site: Site | None = None) -> list[dict[str, str]]:
    fn = _facade_attr("load_live_theme_rows", load_live_theme_rows)
    try:
        return list(fn(canonical_url, site=site))
    except TypeError:
        return list(fn(canonical_url))


def _call_load_live_plugin_rows(canonical_url: str, *, site: Site | None = None) -> list[dict[str, str]]:
    fn = _facade_attr("load_live_plugin_rows", load_live_plugin_rows)
    try:
        return list(fn(canonical_url, site=site))
    except TypeError:
        return list(fn(canonical_url))


def active_live_theme(canonical_url: str, *, site: Site | None = None) -> tuple[dict[str, str] | None, bool]:
    """Return ``(active_theme_row, live_called)`` using facade hooks for monkeypatch safety."""
    if not (_rest_reads_allowed() and isinstance(canonical_url, str) and _call_component_rest_source(canonical_url, site=site) == "live"):
        return None, False
    for row in _call_load_live_theme_rows(canonical_url, site=site):
        if isinstance(row, dict) and row.get("status") == "active":
            return row, True
    return None, True


def open_transport_batch(transport: Any) -> Any:
    """Return a batch context manager when supported by ``transport``, else ``nullcontext``."""
    if hasattr(transport, "open_batch") and callable(transport.open_batch):
        return transport.open_batch()
    return contextlib.nullcontext()


def _list_dir_entries(transport: Any, directory: str) -> list[tuple[str, bool]]:
    if hasattr(transport, "list_entries") and callable(transport.list_entries):
        return list(transport.list_entries(directory))
    return [(name, Path(name).suffix == "") for name in transport.list_dir(directory)]


def walk_component_tree(
    transport: Any,
    base_dir: str,
    *,
    max_depth: int,
    max_entries: int,
    max_woo_overrides: int = 0,
) -> tuple[list[str], list[dict[str, str]], list[str], bool, bool]:
    """Bounded BFS component tree walker using ``transport.list_entries()`` when available."""
    try:
        root_entries = _list_dir_entries(transport, base_dir)
    except (PathRejected, TransportError):
        return [], [], [], False, False
    root_names = [name for name, _is_dir in root_entries]
    root_readable = bool(root_names)
    entries: list[dict[str, str]] = []
    woo_overrides: list[str] = []
    truncated = False
    queue: list[tuple[str, str, int, list[tuple[str, bool]] | None]] = [("", base_dir, 1, list(root_entries))]
    woo_visited = False
    while queue:
        prefix, current_dir, depth, preloaded = queue.pop(0)
        if prefix == "woocommerce":
            woo_visited = True
        if preloaded is not None:
            dir_entries = preloaded
        else:
            try:
                dir_entries = _list_dir_entries(transport, current_dir)
            except (PathRejected, TransportError):
                continue
        for name, is_dir in dir_entries:
            if name in {".", ".."} or name.lower() in _SKIP_DIRS or sensitive_relative(name):
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if sensitive_relative(rel):
                continue
            if len(entries) >= max_entries:
                truncated = True
                break
            entries.append({"path": rel, "kind": "directory" if is_dir else "file"})
            if max_woo_overrides > 0 and not is_dir and rel.startswith("woocommerce/"):
                if len(woo_overrides) < max_woo_overrides:
                    woo_overrides.append(rel)
                else:
                    truncated = True
            if is_dir and depth < max_depth:
                queue.append((rel, f"{current_dir}/{name}", depth + 1, None))
        if truncated:
            break
    if (
        max_woo_overrides > 0
        and any(name == "woocommerce" and is_dir for name, is_dir in root_entries)
        and (not woo_visited or (not truncated and len(woo_overrides) < max_woo_overrides))
    ):
        woo_seen = set(woo_overrides)
        woo_queue: list[tuple[str, str, int]] = [("woocommerce", f"{base_dir}/woocommerce", 2)]
        woo_steps = 0
        while woo_queue and len(woo_overrides) < max_woo_overrides and woo_steps < 40:
            woo_steps += 1
            w_prefix, w_dir, w_depth = woo_queue.pop(0)
            try:
                w_entries = _list_dir_entries(transport, w_dir)
            except (PathRejected, TransportError):
                continue
            for name, is_dir in w_entries:
                if name in {".", ".."} or name.lower() in _SKIP_DIRS or sensitive_relative(name):
                    continue
                rel = f"{w_prefix}/{name}"
                if sensitive_relative(rel):
                    continue
                if is_dir:
                    if w_depth < 4:
                        woo_queue.append((rel, f"{w_dir}/{name}", w_depth + 1))
                elif rel not in woo_seen:
                    if len(woo_overrides) >= max_woo_overrides:
                        truncated = True
                        break
                    woo_seen.add(rel)
                    woo_overrides.append(rel)
    return root_names, entries, woo_overrides, root_readable, truncated


def parse_style_headers(style_text: str) -> dict[str, str]:
    head = (style_text or "")[:8192]
    out: dict[str, str] = {}
    theme_match = re.search(r"^[ \t/*#]*Theme\s+Name\s*:\s*([^\r\n*]+)", head, re.I | re.M)
    if theme_match:
        val = theme_match.group(1).strip()
        if val:
            out["theme_name"] = val
    tpl_match = re.search(
        r"^[ \t/*#]*Template\s*:\s*([a-z0-9][a-z0-9_-]{0,60})\b",
        head,
        re.I | re.M,
    )
    if tpl_match:
        tpl = tpl_match.group(1).strip().lower()
        if SLUG_RE.fullmatch(tpl):
            out["template"] = tpl
    return out


def scan_local_themes(tools: Any, site_obj: Site) -> dict[str, dict[str, str]]:
    editor = tools.service._file_editor()
    transport = editor._transport(site_obj)
    if not isinstance(transport, LocalTree):
        return {}
    try:
        parent_dir = components_parent(site_obj.files_root, "theme")
        slugs = [name for name in transport.list_dir(parent_dir) if SLUG_RE.fullmatch(name)]
    except (PathRejected, TransportError):
        return {}
    themes: dict[str, dict[str, str]] = {}
    for slug in slugs:
        headers: dict[str, str] = {}
        try:
            style_path = resolve_file(site_obj.files_root, "theme", slug, "style.css")
            raw_bytes = transport.read_bytes(style_path)
            if len(raw_bytes) <= _MAX_BYTES and b"\x00" not in raw_bytes:
                headers = parse_style_headers(raw_bytes.decode("utf-8", errors="replace"))
        except (PathRejected, TransportError):
            headers = {}
        themes[slug] = headers
    return themes


def known_parent_slug(tools: Any, site_id: str, actor: str) -> str | None:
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
        if template and stylesheet and template != stylesheet:
            return template
    _editor, site_obj, denied = authorize_editor_site(tools.service, site_id, actor, write=False)
    if denied is not None or site_obj is None:
        return None
    local_themes = scan_local_themes(tools, site_obj)
    parents = {
        meta["template"]
        for slug_name, meta in local_themes.items()
        if meta.get("template") and meta["template"] != slug_name
    }
    if len(parents) == 1:
        return next(iter(parents))
    return None


def is_parent_theme_on_site(tools: Any, site_obj: Site, slug: str, *, site_id: str, actor: str) -> bool:
    if not slug or not SLUG_RE.fullmatch(slug):
        return False
    if known_parent_slug(tools, site_id, actor) == slug:
        return True
    local_themes = scan_local_themes(tools, site_obj)
    return any(other_slug != slug and meta.get("template") == slug for other_slug, meta in local_themes.items())


def resolve_active_theme(
    tools: Any,
    site_id: str,
    actor: str,
    site_obj: Site,
    explicit_slug: str | None = None,
) -> tuple[str | None, str | None, bool]:
    parent_theme: str | None = None
    active_theme: str | None = None
    active_row, live_calls = active_live_theme(site_obj.canonical_url, site=site_obj)
    if active_row is not None:
        stylesheet = active_row.get("stylesheet") or ""
        template = active_row.get("template") or ""
        if isinstance(stylesheet, str) and stylesheet:
            active_theme = stylesheet
        if isinstance(template, str) and template and template != stylesheet:
            parent_theme = template
    if explicit_slug:
        if active_theme == explicit_slug:
            return explicit_slug, parent_theme, live_calls
        local_themes = scan_local_themes(tools, site_obj)
        if explicit_slug in local_themes:
            tpl = local_themes[explicit_slug].get("template") or None
            if tpl and tpl != explicit_slug:
                parent_theme = tpl
        return explicit_slug, parent_theme, live_calls
    if active_theme:
        return active_theme, parent_theme, live_calls
    local_themes = scan_local_themes(tools, site_obj)
    for slug_name, meta in local_themes.items():
        if meta.get("template") and meta["template"] != slug_name:
            return slug_name, meta["template"], live_calls
    for slug_name, meta in local_themes.items():
        if meta.get("theme_name"):
            return slug_name, None, live_calls
    listed = tools.service.list_components(site_id, "theme", actor=actor)
    slugs = (listed.data or {}).get("slugs") or [] if listed.ok else []
    return (slugs[0] if slugs else None), None, live_calls


def read_installed_index_files(
    site_obj: Site,
    kind: str,
    slug: str,
    relative: str,
    editor: Any,
) -> tuple[dict[str, str], bool]:
    transport = editor._transport(site_obj)
    files: dict[str, str] = {}
    total_bytes = 0
    truncated = False
    has_entries = hasattr(transport, "list_entries") and callable(transport.list_entries)
    with open_transport_batch(transport):
        if relative and Path(relative).suffix:
            try:
                single_abs = resolve_file(site_obj.files_root, kind, slug, relative)
                raw_bytes = transport.read_bytes(single_abs)
                if len(raw_bytes) <= _MAX_BYTES and b"\x00" not in raw_bytes:
                    decoded = raw_bytes.decode("utf-8")
                    files[relative.strip("/")] = editor._scrub(site_obj, decoded)
                    return files, False
            except (PathRejected, TransportError, UnicodeDecodeError):
                pass

        start_dir = _directory(site_obj.files_root, kind, slug, relative)
        base_prefix = relative.strip("/")
        stack = [(base_prefix, start_dir)]
        while stack and len(files) < 120 and total_bytes < 768 * 1024:
            prefix, current = stack.pop(0)
            try:
                if has_entries:
                    dir_entries = list(transport.list_entries(current))
                else:
                    dir_entries = [
                        (item_name, Path(item_name).suffix.lower() not in CODE_INDEX_EXTENSIONS)
                        for item_name in transport.list_dir(current)
                    ]
            except (PathRejected, TransportError):
                continue
            for item_name, is_dir in dir_entries:
                if item_name in {".", ".."} or sensitive_relative(item_name) or item_name.lower() in _SKIP_DIRS:
                    continue
                rel = f"{prefix}/{item_name}" if prefix else item_name
                if sensitive_relative(rel):
                    continue
                if is_dir:
                    try:
                        stack.append((rel, _directory(site_obj.files_root, kind, slug, rel)))
                    except PathRejected:
                        continue
                    continue
                if Path(item_name).suffix.lower() not in CODE_INDEX_EXTENSIONS:
                    continue
                if len(files) >= 120 or total_bytes >= 768 * 1024:
                    truncated = True
                    break
                try:
                    raw_bytes = transport.read_bytes(resolve_file(site_obj.files_root, kind, slug, rel))
                except (PathRejected, TransportError):
                    continue
                if len(raw_bytes) > _MAX_BYTES or b"\x00" in raw_bytes:
                    continue
                try:
                    body = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                files[rel] = editor._scrub(site_obj, body)
                total_bytes += len(raw_bytes)
            if truncated:
                break
    return files, truncated


# --- Outcome formatters ---

def _component_context_outcome(data: dict[str, Any], _reads: int | None) -> str:
    wp = short_text(data.get("wordpress_version"), 16)
    php = short_text(data.get("php_version"), 16)
    bits = [bit for bit in (f"WP {wp}" if wp else "", f"PHP {php}" if php else "") if bit]
    return " · ".join(bits) if bits else "kontext hämtad"


def _theme_overview_outcome(data: dict[str, Any], _reads: int | None) -> str:
    theme = short_text(data.get("active_theme"), 32)
    kind = short_text(data.get("theme_kind"), 16)
    bits = [bit for bit in (theme or "", kind or "") if bit]
    return " · ".join(bits) if bits else "temaöversikt hämtad"


def _plugin_overview_outcome(data: dict[str, Any], _reads: int | None) -> str:
    slug = short_text(data.get("slug"), 32)
    return f"plugin {slug} läst" if slug else "pluginöversikt hämtad"


def _hierarchy_outcome(data: dict[str, Any], _reads: int | None) -> str:
    fm = short_text(data.get("first_match"), 40)
    return f"första träff: {fm}" if fm else "mallhierarki kontrollerad"


def _intel_outcome(data: dict[str, Any], _reads: int | None) -> str:
    ver = short_text(data.get("latest_version") or data.get("version"), 20)
    return f"senaste: {ver}" if ver else "komponentmetadata hämtad"


def _playbook_outcome(data: dict[str, Any], _reads: int | None) -> str:
    topic = short_text(data.get("topic"), 32)
    if topic:
        return f"guide: {topic}"
    skill = short_text(data.get("skill"), 32)
    if skill:
        return "skill-katalog" if skill == "list" else f"skill: {skill}"
    cap = short_text(data.get("capability"), 32)
    if cap:
        return "kapabilitetslista" if cap == "list" else f"kapabilitet: {cap}"
    if data.get("query"):
        return f"verktygssök: {data.get('count', 0)} träffar"
    if data.get("name") and data.get("parameters"):
        return f"schema: {short_text(data.get('name'), 32)}"
    return "åtgärdsguide hämtad"


_CSS_OUTLINE_RULE_RE = re.compile(
    r"(?m)^[ \t]*(@media\b[^{;\n]{1,120}|@keyframes\b[^{;\n]{1,80}|[.#A-Za-z_][^{};/\n]{0,120})\s*\{"
)
_HTML_OUTLINE_LANDMARK_RE = re.compile(
    r"<(header|nav|main|section|article|aside|footer|form|h1|h2)\b([^>]{0,200})>",
    re.IGNORECASE,
)
_HTML_ATTR_ID_RE = re.compile(r"""\bid\s*=\s*["']([A-Za-z0-9_-]{1,64})["']""", re.IGNORECASE)
_HTML_ATTR_CLS_RE = re.compile(r"""\bclass\s*=\s*["']([^"']{1,120})["']""", re.IGNORECASE)
_OUTLINE_CSS_EXTS = frozenset({".css", ".scss", ".sass", ".less"})
_OUTLINE_HTML_EXTS = frozenset({".php", ".phtml", ".html", ".htm"})


def build_file_outline(
    rel_path: str,
    content: str,
    *,
    max_entries: int = 80,
) -> dict[str, Any]:
    """Build a compact line-numbered outline (PHP/JS symbols, CSS selectors, HTML landmarks)."""
    entries: list[dict[str, Any]] = []
    seen: set[tuple[int, str, str]] = set()

    def _add(line: int, kind: str, name: str, signature: str) -> None:
        key = (line, kind, name)
        if key in seen:
            return
        seen.add(key)
        entries.append(
            {
                "line": line,
                "kind": kind,
                "name": short_text(name, 80),
                "signature": short_text(signature, 140),
            }
        )

    indexed = index_sources({rel_path: content}, max_results=max_entries)
    for item in indexed.get("entries") or []:
        _add(
            int(item.get("line") or 1),
            str(item.get("kind") or "symbol"),
            str(item.get("name") or ""),
            str(item.get("signature") or item.get("name") or ""),
        )

    lower = rel_path.lower()
    if any(lower.endswith(ext) for ext in _OUTLINE_CSS_EXTS):
        for match in _CSS_OUTLINE_RULE_RE.finditer(content):
            raw_sel = " ".join(match.group(1).split()).strip()
            if not raw_sel or raw_sel.startswith(("/*", "*")):
                continue
            line_no = content.count("\n", 0, match.start()) + 1
            kind = "at_rule" if raw_sel.startswith("@") else "css_selector"
            _add(line_no, kind, raw_sel, raw_sel)
            if len(entries) >= max_entries * 2:
                break

    if any(lower.endswith(ext) for ext in _OUTLINE_HTML_EXTS):
        for match in _HTML_OUTLINE_LANDMARK_RE.finditer(content):
            tag = match.group(1).lower()
            attrs = match.group(2) or ""
            id_m = _HTML_ATTR_ID_RE.search(attrs)
            cls_m = _HTML_ATTR_CLS_RE.search(attrs)
            label = tag
            if id_m:
                label += f"#{id_m.group(1)}"
            if cls_m:
                classes = [c for c in cls_m.group(1).split() if c and not c.startswith("<?")][:3]
                if classes:
                    label += "." + ".".join(classes)
            line_no = content.count("\n", 0, match.start()) + 1
            _add(line_no, "html_landmark", label, f"<{label}>")
            if len(entries) >= max_entries * 2:
                break

    entries.sort(key=lambda it: (int(it["line"]), str(it["kind"]), str(it["name"])))
    truncated = len(entries) > max_entries
    bounded = entries[:max_entries]
    formatted = "\n".join(
        f"{it['line']}: [{it['kind']}] {it['signature']}" for it in bounded
    )
    return {
        "entries": bounded,
        "count": len(bounded),
        "truncated": truncated,
        "formatted": formatted,
    }


# --- Tool handlers (12 tools) ---

@register_tool(
    name="wp_read_theme_plugin_file",
    group="file",
    label="Läs tema-/pluginfil",
    short_label="Temafilsuppslag",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "pattern": SITE_ID_RE.pattern, "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {"type": "string", "enum": ["theme", "plugin", "mu_plugin"], "description": "Komponenttyp: 'theme', 'plugin' eller 'mu_plugin'."},
            "slug": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9_-]{0,60}$", "description": "Komponentens slug (a-z, 0-9, -, _)."},
            "path": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,219}$", "description": "Relativ filsökväg inom komponenten (t.ex. 'style.css'; krävs om paths utelämnas)."},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 4,
                "description": "Valfri lista med upp till 4 relativa filsökvägar att läsa i ett anrop (delar byte-taket).",
            },
            "offset": {"type": "integer", "minimum": 0, "maximum": 65536, "description": "Byte-offset för sidbläddring (ej tillsammans med start_line/end_line)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": FILE_READ_MAX, "description": f"Max antal byte att läsa (1–{FILE_READ_MAX}, standard {FILE_READ_DEFAULT})."},
            "start_line": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "1-baserat startradnummer (1–50000)."},
            "end_line": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "1-baserat slutradnummer (>= start_line, max 50000)."},
            "outline": {"type": "boolean", "description": "Om true returneras radnumrerad symbol-/selektoröversikt i stället för hel fil."},
            "mode": {
                "type": "string",
                "enum": ["content", "outline"],
                "description": "Läsläge: 'content' (standard) eller 'outline' (kompakt strukturöversikt).",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=read_budget_outcome("läsning", fallback="fil läst", with_truncated=True),
    in_wp_schemas=False,
    in_file_schemas=True,
    in_core_file_tools=True,
    read_budget=True,
    untrusted_output=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_read_theme_plugin_file(
    tools: Any,
    ctx: ToolContext,
    arguments: dict[str, Any],
    **_kw: Any,
) -> ToolOutput:
    site_id = str(ctx.site_id)
    kind = arguments.get("kind")
    slug = arguments.get("slug")
    relative = arguments.get("path")
    raw_paths = arguments.get("paths")
    raw_outline = arguments.get("outline", False)
    raw_mode = arguments.get("mode")
    if type(raw_outline) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if raw_mode is not None and (not isinstance(raw_mode, str) or raw_mode not in {"content", "outline"}):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    want_outline = raw_outline or raw_mode == "outline"

    if kind is None and not slug:
        kind = "theme"
    if kind == "theme" and not slug:
        _ed_r, site_r, denied_r = authorize_editor_site(
            tools.service,
            site_id,
            ctx.actor,
            write=False,
            extra_permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_file_read",
        )
        if denied_r is not None:
            return tools._file_result(denied_r, site_id)
        if site_r is not None:
            resolved_theme, _parent, _live = resolve_active_theme(tools, site_id, ctx.actor, site_r)
            if resolved_theme:
                slug = resolved_theme
    if (
        not isinstance(kind, str)
        or kind not in _COMPONENT_KINDS
        or not isinstance(slug, str)
        or not SLUG_RE.fullmatch(slug)
    ):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)

    has_paths = raw_paths is not None
    if has_paths:
        if (
            not isinstance(raw_paths, list)
            or not raw_paths
            or len(raw_paths) > 4
            or any(not isinstance(p, str) or not p or len(p) > 220 for p in raw_paths)
        ):
            return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if relative is None and not has_paths:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange antingen path (en fil) eller paths (lista med 1–4 relativa filsökvägar)."
        return ToolOutput(err, site_id)
    if relative is not None and (not isinstance(relative, str) or len(relative) > 220):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)

    has_offset = "offset" in arguments
    has_start = "start_line" in arguments
    has_end = "end_line" in arguments
    if has_offset and (has_start or has_end):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    start_line, end_line, range_ok = parse_line_range(arguments)
    if not range_ok:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if not has_start:
        start_line = None
    if not has_end:
        end_line = None
    offset = arguments.get("offset", 0)
    limit = arguments.get("limit", FILE_READ_DEFAULT)
    if type(offset) is not int or type(limit) is not int:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    if offset < 0 or offset > 65536 or limit < 1 or limit > FILE_READ_MAX:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    def _read_one_raw(rel_target: str) -> Any:
        read_res = tools.service.read_file(
            site_id,
            kind,
            slug,
            rel_target,
            actor=ctx.actor,
            admin_only=True,
        )
        if _should_bridge_fallback(read_res):
            bridged = _bridge_read_component_file(tools, site_id, kind, slug, rel_target, actor=ctx.actor)
            if bridged is not None:
                read_res = bridged
        return read_res

    def _format_single_body(
        rel_target: str,
        body_text: str,
        data_dict: dict[str, Any],
        byte_limit: int,
    ) -> dict[str, Any]:
        clean_body = redact_secret_text(body_text, redact_whole_lines=True)
        lines = clean_body.splitlines()
        total_lines = len(lines)
        live = data_dict.get("live_calls") is True
        source_name = str(data_dict.get("source") or ("sftp" if data_dict.get("ssh") is True else "mock"))
        transport_name = str(data_dict.get("transport") or source_name)
        if want_outline:
            ol = build_file_outline(rel_target, clean_body)
            formatted_text, next_off = utf8_window(ol["formatted"].encode("utf-8"), 0, byte_limit)
            return {
                "ok": True,
                "status": "read",
                "site_id": site_id,
                "path": rel_target,
                "mode": "outline",
                "source": source_name,
                "transport": transport_name,
                "outline": ol["entries"],
                "outline_count": ol["count"],
                "content": formatted_text,
                "total_lines": total_lines,
                "truncated": bool(ol["truncated"] or next_off is not None),
                "sha256": data_dict.get("digest"),
                "ssh": source_name == "sftp",
                "live_calls": live,
            }
        if start_line is not None or end_line is not None:
            s_line = start_line if start_line is not None else 1
            e_line = end_line if end_line is not None else min(total_lines, s_line + 199)
            out_lines: list[str] = []
            used_bytes = 0
            actual_end = total_lines if s_line > total_lines else s_line - 1
            for idx in range(s_line, min(e_line, total_lines) + 1):
                formatted = f"{idx}: {lines[idx - 1]}"
                chunk = formatted.encode("utf-8")
                sep_bytes = 1 if out_lines else 0
                if out_lines and used_bytes + sep_bytes + len(chunk) > byte_limit:
                    break
                if not out_lines and len(chunk) > byte_limit:
                    formatted, _ = utf8_window(chunk, 0, byte_limit)
                    out_lines.append(formatted)
                    actual_end = idx
                    break
                out_lines.append(formatted)
                used_bytes += sep_bytes + len(chunk)
                actual_end = idx
            next_line = actual_end + 1 if actual_end < total_lines else None
            return {
                "ok": True,
                "status": "read",
                "site_id": site_id,
                "path": rel_target,
                "source": source_name,
                "transport": transport_name,
                "content": "\n".join(out_lines),
                "start_line": s_line,
                "end_line": actual_end,
                "total_lines": total_lines,
                "next_line": next_line,
                "truncated": next_line is not None,
                "sha256": data_dict.get("digest"),
                "ssh": source_name == "sftp",
                "live_calls": live,
            }
        encoded_body = clean_body.encode()
        preview, next_offset = utf8_window(encoded_body, offset, byte_limit)
        return {
            "ok": True,
            "status": "read",
            "site_id": site_id,
            "path": rel_target,
            "source": source_name,
            "transport": transport_name,
            "content": preview,
            "offset": offset,
            "next_offset": next_offset,
            "total_lines": total_lines,
            "truncated": next_offset is not None,
            "sha256": data_dict.get("digest"),
            "ssh": source_name == "sftp",
            "live_calls": live,
        }

    if has_paths:
        target_paths: list[str] = []
        if isinstance(relative, str) and relative:
            target_paths.append(relative)
        for p in raw_paths:
            if p not in target_paths:
                target_paths.append(p)
        target_paths = target_paths[:4]
        explicit_limit = "limit" in arguments
        remaining_bytes = max(512, limit if explicit_limit else max(limit, FILE_READ_MAX))
        file_entries: list[dict[str, Any]] = []
        combined_chunks: list[str] = []
        any_truncated = False
        any_live = False
        any_ssh = False
        ok_count = 0
        last_failure: dict[str, Any] | None = None
        for idx, rel_target in enumerate(target_paths):
            slots_left = max(1, len(target_paths) - idx)
            if explicit_limit:
                per_cap = max(256, remaining_bytes // slots_left)
            else:
                per_cap = max(min(FILE_READ_DEFAULT, 8192), remaining_bytes // slots_left)
            read_res = _read_one_raw(rel_target)
            if not read_res.ok:
                fail_dict = safe_failure(read_res)
                last_failure = fail_dict
                file_entries.append({"path": rel_target, "ok": False, "error_class": fail_dict.get("error_class")})
                continue
            rdata = read_res.data or {}
            body = rdata.get("content")
            if not isinstance(body, str):
                file_entries.append({"path": rel_target, "ok": False, "error_class": "FileUnavailable"})
                continue
            item = _format_single_body(rel_target, body, rdata, per_cap)
            content_bytes = len(str(item.get("content") or "").encode("utf-8"))
            remaining_bytes = max(256, remaining_bytes - content_bytes)
            any_truncated = any_truncated or bool(item.get("truncated"))
            any_live = any_live or bool(item.get("live_calls"))
            any_ssh = any_ssh or bool(item.get("ssh"))
            ok_count += 1
            file_entries.append(item)
            combined_chunks.append(f"=== {rel_target} ===\n{item.get('content', '')}")
        if ok_count == 0 and last_failure is not None:
            return ToolOutput(last_failure, site_id)
        return ToolOutput(
            {
                "ok": True,
                "status": "read",
                "site_id": site_id,
                "mode": "outline" if want_outline else "content",
                "paths": target_paths,
                "files": file_entries,
                "count": ok_count,
                "content": "\n\n".join(combined_chunks),
                "truncated": any_truncated,
                "ssh": any_ssh,
                "live_calls": any_live,
            },
            site_id=site_id,
        )

    assert isinstance(relative, str)
    read = _read_one_raw(relative)
    if not read.ok:
        failure = safe_failure(read)
        if failure.get("error_class") == "FileMissing":
            failure["recovery_tool"] = "wp_search_component"
            failure["hint"] = (
                f"Filen '{relative}' finns inte i {kind} '{slug}'. "
                f"Använd wp_search_component(site_id='{site_id}', kind='{kind}', slug='{slug}', query=...) "
                f"eller wp_list_component_tree(site_id='{site_id}', kind='{kind}', slug='{slug}') "
                "för att hitta rätt mallfil."
            )
        return ToolOutput(failure, site_id)
    data = read.data or {}
    body = data.get("content")
    if not isinstance(body, str):
        return ToolOutput(error_payload("FileUnavailable"), site_id)
    return ToolOutput(_format_single_body(relative, body, data, limit), site_id=site_id)


@register_tool(
    name="wp_component_context",
    group="file",
    label="Hämta komponentkontext",
    short_label="Komponentkontext",
    schema={
        "type": "object",
        "properties": {"site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."}},
        "additionalProperties": False,
    },
    outcome=_component_context_outcome,
    in_file_schemas=True,
    in_core_file_tools=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_component_context(tools: Any, ctx: ToolContext, _arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    shown = tools.service.show_site(site_id, actor=ctx.actor)
    if not shown.ok:
        return ToolOutput(safe_failure(shown), site_id)
    site = dict((shown.data or {}).get("site") or {})
    if not isinstance(site, dict):
        return ToolOutput(error_payload("SiteUnavailable"), site_id)
    canonical = site.get("canonical_url") if isinstance(site.get("canonical_url"), str) else ""
    for key in list(site):
        if key.startswith("ssh_") or key in {"secret_ref", "files_root", "host_public_key"}:
            site.pop(key, None)
    php = site.get("php_version") if isinstance(site.get("php_version"), str) else ""
    php_known = bool(php) and php not in {"unknown", "unconfigured"}
    wordpress = site.get("wordpress_version") if isinstance(site.get("wordpress_version"), str) else ""
    site_model = tools._site_model(site_id)
    source = _call_component_rest_source(canonical, site=site_model)
    themes: dict[str, Any] = {"source": source, "items": None}
    plugins: dict[str, Any] = {"source": source, "items": None}
    if source == "live":
        themes = {"source": "live", "items": _call_load_live_theme_rows(canonical, site=site_model)}
        plugins = {"source": "live", "items": _call_load_live_plugin_rows(canonical, site=site_model)}
    theme_relationship = "unknown"
    theme_items = themes.get("items")
    if isinstance(theme_items, list):
        for row in theme_items:
            if not isinstance(row, dict) or row.get("status") != "active":
                continue
            template = row.get("template") or ""
            stylesheet = row.get("stylesheet") or ""
            if isinstance(template, str) and isinstance(stylesheet, str) and template and stylesheet:
                theme_relationship = "child" if template != stylesheet else "no_child"
                break
    return ToolOutput(
        {
            "ok": True,
            "status": "context",
            "site_id": site_id,
            "environment": site.get("environment"),
            "wordpress_version": wordpress or None,
            "version_source": "registry" if wordpress and wordpress not in {"unknown", "unconfigured"} else "unknown",
            "php_version": php if php_known else None,
            "php_source": "registry" if php_known else "unknown",
            "woocommerce": site.get("woocommerce"),
            "woo_version": site.get("woo_version") or None,
            "capabilities": site.get("capabilities") if isinstance(site.get("capabilities"), dict) else {},
            "themes": themes,
            "plugins": plugins,
            "system_status": {"source": "not_called"},
            "theme_relationship": theme_relationship,
            "live_calls": source == "live",
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_list_components",
    group="file",
    label="Lista komponenter",
    short_label="Komponentlista",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {"type": "string", "enum": ["theme", "plugin", "mu_plugin"], "description": "Komponenttyp: 'theme', 'plugin' eller 'mu_plugin'."},
        },
        "required": ["kind"],
        "additionalProperties": False,
    },
    outcome=count_outcome("slugs", "komponenter", "komponenter listade"),
    in_file_schemas=True,
    in_core_file_tools=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_list_components(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    kind = arguments.get("kind")
    if not isinstance(kind, str) or kind not in _COMPONENT_KINDS:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    listed = tools.service.list_components(site_id, kind, actor=ctx.actor)
    if _should_bridge_fallback(listed):
        bridged = _bridge_list_component_slugs(tools, site_id, kind, actor=ctx.actor)
        if bridged is not None:
            listed = bridged
    if listed.ok and isinstance(listed.data, dict):
        payload = dict(listed.data)
        payload.setdefault("ok", True)
        payload.setdefault("status", "listed")
        listed = WpOpsResult(True, listed.message, payload)
    return tools._file_result(listed, site_id)


@register_tool(
    name="wp_theme_overview",
    group="file",
    label="Temaöversikt",
    short_label="Temaöversikt",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "slug": {"type": "string", "description": "Valfri tema-slug (utelämnas för aktivt tema)."},
        },
        "additionalProperties": False,
    },
    outcome=_theme_overview_outcome,
    in_file_schemas=True,
    in_core_file_tools=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_theme_overview(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    shown = tools.service.show_site(site_id, actor=ctx.actor)
    if not shown.ok:
        return ToolOutput(safe_failure(shown), site_id)
    slug_arg = arguments.get("slug")
    if "slug" in arguments and (not isinstance(slug_arg, str) or not SLUG_RE.fullmatch(slug_arg)):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    site_dict = (shown.data or {}).get("site") or {}
    canonical = site_dict.get("canonical_url") if isinstance(site_dict, dict) else ""
    site_model = tools._site_model(site_id)
    active_theme: str | None = None
    parent_theme: str | None = None
    theme_relationship = "unknown"
    version: str | None = None
    active_row, live_calls = active_live_theme(canonical, site=site_model)
    if active_row is not None:
        stylesheet = active_row.get("stylesheet") or ""
        template = active_row.get("template") or ""
        if isinstance(stylesheet, str) and stylesheet:
            active_theme = stylesheet
        if isinstance(template, str) and isinstance(stylesheet, str) and template and stylesheet:
            if template != stylesheet:
                theme_relationship = "child"
                parent_theme = template
            else:
                theme_relationship = "no_child"
        ver = active_row.get("version") or ""
        if isinstance(ver, str) and ver:
            version = ver
    chosen_slug = slug_arg or active_theme
    if not chosen_slug:
        listed = tools.service.list_components(site_id, "theme", actor=ctx.actor)
        if _should_bridge_fallback(listed):
            bridged_slugs = _bridge_list_component_slugs(tools, site_id, "theme", actor=ctx.actor)
            if bridged_slugs is not None:
                listed = bridged_slugs
        if not listed.ok:
            return ToolOutput(safe_failure(listed), site_id)
        slugs = (listed.data or {}).get("slugs") or []
        if not slugs:
            return ToolOutput(error_payload("ComponentNotFound"), site_id)
        chosen_slug = slugs[0]
        if active_theme is None:
            active_theme = chosen_slug
    elif active_theme is None:
        active_theme = chosen_slug

    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    try:
        base_dir = component_dir(site_obj.files_root, "theme", chosen_slug)
    except PathRejected:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    transport = editor._transport(site_obj)
    ssh = editor._ssh(site_obj)
    with open_transport_batch(transport):
        root_names, entries, woo_overrides, root_readable, truncated = walk_component_tree(
            transport,
            base_dir,
            max_depth=3,
            max_entries=120,
            max_woo_overrides=40,
        )
    if not root_readable:
        arch_fn = getattr(tools.service, "bridge_theme_architecture", None)
        if callable(arch_fn):
            arch_res = arch_fn(site_id, include_theme_json=True, actor=ctx.actor)
            if getattr(arch_res, "ok", False) and isinstance(getattr(arch_res, "data", None), dict):
                arch = dict(arch_res.data.get("theme_architecture") or arch_res.data or {})
                theme_meta = arch.get("theme") if isinstance(arch.get("theme"), dict) else {}
                active_theme = str(theme_meta.get("stylesheet") or active_theme or chosen_slug)
                parent_theme = str(theme_meta.get("parent") or "") or parent_theme
                theme_relationship = (
                    "child" if theme_meta.get("is_child") else ("no_child" if active_theme else theme_relationship)
                )
                version = str(theme_meta.get("version") or version or "") or version
                woo_overrides = list(arch.get("woocommerce_overrides") or [])
                tj = arch.get("theme_json") if isinstance(arch.get("theme_json"), dict) else {}
                has_block = bool(theme_meta.get("is_block") or tj.get("exists") or arch.get("wp_templates"))
                tree_res = _bridge_component_tree(tools, site_id, "theme", chosen_slug, "", actor=ctx.actor)
                if tree_res and tree_res.ok and isinstance(tree_res.data, dict):
                    entries = list(tree_res.data.get("entries") or [])[:120]
                    truncated = bool(tree_res.data.get("truncated"))
                return ToolOutput(
                    {
                        "ok": True,
                        "status": "overview",
                        "site_id": site_id,
                        "environment": site_obj.environment,
                        "active_theme": active_theme,
                        "parent_theme": parent_theme,
                        "theme_relationship": theme_relationship,
                        "theme_kind": "block" if has_block else "classic",
                        "version": version,
                        "entries": entries,
                        "woocommerce_overrides": woo_overrides,
                        "truncated": truncated,
                        "source": "wp_bridge",
                        "transport": "wp_bridge",
                        "ssh": False,
                        "live_calls": bool(arch_res.data.get("live_calls") or live_calls),
                    },
                    site_id=site_id,
                )
    has_theme_json = "theme.json" in root_names
    has_html_templates = any(
        row["kind"] == "file"
        and row["path"].startswith("templates/")
        and row["path"].lower().endswith(".html")
        for row in entries
    )
    if has_theme_json or has_html_templates:
        theme_kind = "block"
    elif root_readable:
        theme_kind = "classic"
    else:
        theme_kind = "unknown"
    return ToolOutput(
        {
            "ok": True,
            "status": "overview",
            "site_id": site_id,
            "environment": site_obj.environment,
            "active_theme": active_theme,
            "parent_theme": parent_theme,
            "theme_relationship": theme_relationship,
            "theme_kind": theme_kind,
            "version": version,
            "entries": entries,
            "woocommerce_overrides": woo_overrides,
            "truncated": truncated,
            "ssh": ssh,
            "live_calls": live_calls or ssh,
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_plugin_overview",
    group="file",
    label="Pluginöversikt",
    short_label="Pluginöversikt",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "slug": {"type": "string", "description": "Plugin-slug att inspektera (a-z, 0-9, -, _)."},
        },
        "required": ["slug"],
        "additionalProperties": False,
    },
    outcome=_plugin_overview_outcome,
    in_file_schemas=True,
    in_core_file_tools=True,
    untrusted_output=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_plugin_overview(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    shown = tools.service.show_site(site_id, actor=ctx.actor)
    if not shown.ok:
        return ToolOutput(safe_failure(shown), site_id)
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
    slug = arguments.get("slug")
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    try:
        base_dir = component_dir(site_obj.files_root, "plugin", slug)
    except PathRejected:
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    site_dict = (shown.data or {}).get("site") or {}
    canonical = site_dict.get("canonical_url") if isinstance(site_dict, dict) else ""
    live_calls = False
    rest_meta: dict[str, str | None] = {
        "version": None,
        "status": None,
        "requires_wp": None,
        "requires_php": None,
    }
    if _rest_reads_allowed() and isinstance(canonical, str) and _call_component_rest_source(canonical, site=site_obj) == "live":
        live_calls = True
        for row in _call_load_live_plugin_rows(canonical, site=site_obj):
            plugin_path = row.get("plugin") or ""
            row_slug = plugin_path.split("/", 1)[0]
            if row_slug == slug or plugin_path == f"{slug}.php":
                rest_meta = {
                    "version": row.get("version") or None,
                    "status": row.get("status") or None,
                    "requires_wp": row.get("requires_wp") or None,
                    "requires_php": row.get("requires_php") or None,
                }
                break
    transport = editor._transport(site_obj)
    ssh = editor._ssh(site_obj)
    main_file: str | None = None
    main_body = ""
    with open_transport_batch(transport):
        root_names, entries, _, _, truncated = walk_component_tree(
            transport,
            base_dir,
            max_depth=2,
            max_entries=80,
            max_woo_overrides=0,
        )
        php_files = [name for name in root_names if name.lower().endswith(".php") and not sensitive_relative(name)]
        preferred = f"{slug}.php"
        candidates = ([preferred] if preferred in php_files else []) + [name for name in php_files if name != preferred][:9]
        fallback_name: str | None = None
        fallback_body = ""
        for fname in candidates:
            try:
                raw_bytes = transport.read_bytes(f"{base_dir}/{fname}")
            except (PathRejected, TransportError):
                continue
            if len(raw_bytes) > 65536 or b"\x00" in raw_bytes:
                continue
            try:
                decoded = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if fname == preferred:
                main_file = fname
                main_body = decoded
                break
            if fallback_name is None:
                fallback_name = fname
                fallback_body = decoded
            if re.search(r"(?im)^\s*(?:\*\s*)?Plugin\s+Name:", decoded):
                main_file = fname
                main_body = decoded
                break
        if main_file is None and fallback_name is not None:
            main_file = fallback_name
            main_body = fallback_body
    scrubbed_body = editor._scrub(site_obj, main_body) if main_body else ""
    if scrubbed_body:
        scrubbed_body = redact_secret_text(scrubbed_body, redact_whole_lines=True)
    has_hpos = bool(
        scrubbed_body and "declare_compatibility" in scrubbed_body and "custom_order_tables" in scrubbed_body
    )
    wc_match = WC_TESTED_RE.search(scrubbed_body) if scrubbed_body else None
    wc_tested = wc_match.group(1).strip()[:32] if wc_match and wc_match.group(1).strip() else None
    requires_plugins = _parse_requires_plugins(scrubbed_body)
    hooks: list[str] = []
    seen_hooks: set[str] = set()
    if scrubbed_body:
        for _, hook_name in HOOK_RE.findall(scrubbed_body):
            if hook_name not in seen_hooks:
                seen_hooks.add(hook_name)
                hooks.append(hook_name)
                if len(hooks) >= 30:
                    break
    hook_priorities = _extract_hook_priorities(scrubbed_body)
    auto_update: bool | None = None
    update_available: bool | None = None
    new_version: str | None = None
    is_critical = slug.lower() in _critical_plugin_slugs()
    inv_fn = getattr(tools.service, "plugin_inventory", None)
    if callable(inv_fn):
        try:
            inv_res = inv_fn(site_id, actor=ctx.actor, include_updates=True, include_wporg=False)
            if inv_res.ok and isinstance(inv_res.data, dict):
                for prow in inv_res.data.get("plugins") or []:
                    if not isinstance(prow, dict):
                        continue
                    prow_slug = str(prow.get("slug") or "")
                    if prow_slug != slug:
                        continue
                    if isinstance(prow.get("auto_update"), bool):
                        auto_update = prow["auto_update"]
                    if isinstance(prow.get("update_available"), bool):
                        update_available = prow["update_available"]
                    if isinstance(prow.get("new_version"), str) and prow["new_version"]:
                        new_version = short_text(prow["new_version"], 32)
                    if prow.get("is_critical") is True:
                        is_critical = True
                    inv_req = prow.get("requires_plugins")
                    if isinstance(inv_req, list):
                        for req_slug in inv_req:
                            if isinstance(req_slug, str) and req_slug.strip() and req_slug.strip() not in requires_plugins:
                                requires_plugins.append(req_slug.strip())
                    if not rest_meta["version"] and isinstance(prow.get("version"), str) and prow["version"]:
                        rest_meta["version"] = short_text(prow["version"], 32)
                    if not rest_meta["requires_wp"] and isinstance(prow.get("requires_wp"), str) and prow["requires_wp"]:
                        rest_meta["requires_wp"] = short_text(prow["requires_wp"], 24)
                    if not rest_meta["requires_php"] and isinstance(prow.get("requires_php"), str) and prow["requires_php"]:
                        rest_meta["requires_php"] = short_text(prow["requires_php"], 24)
                    break
        except Exception as exc:
            logger.debug("Plugin inventory enrichment failed in wp_plugin_overview for %s: %s", site_id, exc)
    try:
        recommended: str | None = site_plugin_slug(site_id)
    except ReviewError:
        recommended = None
    policy = (
        "site_plugin_target"
        if recommended is not None and slug == recommended
        else "read_only_extend_via_site_plugin"
    )
    return ToolOutput(
        {
            "ok": True,
            "status": "overview",
            "site_id": site_id,
            "environment": site_obj.environment,
            "slug": slug,
            "main_file": main_file,
            "version": rest_meta["version"],
            "plugin_status": rest_meta["status"],
            "requires_wp": rest_meta["requires_wp"],
            "requires_php": rest_meta["requires_php"],
            "requires_plugins": requires_plugins,
            "auto_update": auto_update,
            "update_available": update_available,
            "new_version": new_version,
            "is_critical": is_critical,
            "has_woo_hpos_declaration": has_hpos,
            "wc_tested_up_to": wc_tested,
            "hooks": hooks,
            "hook_priorities": hook_priorities,
            "entries": entries,
            "truncated": truncated,
            "third_party_edit_policy": policy,
            "recommended_site_plugin": recommended,
            "ssh": ssh,
            "live_calls": live_calls or ssh,
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_list_component_tree",
    group="file",
    label="Lista katalogstruktur",
    short_label="Filträd",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {"type": "string", "enum": ["theme", "plugin", "mu_plugin"], "description": "Komponenttyp: 'theme', 'plugin' eller 'mu_plugin'."},
            "slug": {"type": "string", "description": "Komponentens slug (a-z, 0-9, -, _)."},
            "path": {"type": "string", "description": "Valfri relativ underkatalog att lista."},
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=count_outcome("entries", "katalogposter", "katalog listad", truncated_suffix=True),
    in_file_schemas=True,
    in_core_file_tools=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_list_component_tree(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    kind = arguments.get("kind")
    slug = arguments.get("slug")
    relative = arguments.get("path", "")
    if kind is None and not slug:
        kind = "theme"
    if kind == "theme" and not slug:
        _ed_t, site_t, denied_t = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
        if denied_t is not None:
            return tools._file_result(denied_t, site_id)
        if site_t is not None:
            resolved_theme, _parent, _live = resolve_active_theme(tools, site_id, ctx.actor, site_t)
            if resolved_theme:
                slug = resolved_theme
    if (
        not isinstance(kind, str)
        or kind not in _COMPONENT_KINDS
        or not isinstance(slug, str)
        or not SLUG_RE.fullmatch(slug)
        or not isinstance(relative, str)
        or (relative and FILE_PATH_RE.fullmatch(relative) is None)
    ):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    listed = tools.service.list_component_tree(site_id, kind, slug, relative, actor=ctx.actor)
    if _should_bridge_fallback(listed):
        bridged = _bridge_component_tree(tools, site_id, kind, slug, relative, actor=ctx.actor)
        if bridged is not None:
            listed = bridged
    out = tools._file_result(listed, site_id)
    if (
        isinstance(out.data, dict)
        and out.data.get("ok") is False
        and out.data.get("error_class") == "FileMissing"
        and not out.data.get("hint")
    ):
        patched = dict(out.data)
        patched["recovery_tool"] = "wp_list_components"
        patched["hint"] = (
            f"Komponenten {kind}/{slug}"
            + (f"/{relative}" if relative else "")
            + f" hittades inte på {site_id}. Kör wp_list_components(site_id='{site_id}', kind='{kind}') "
            "för att se exakta installerade slugs i stället för att gissa."
        )
        return ToolOutput(patched, site_id=out.site_id, operation_ids=out.operation_ids)
    return out


@register_tool(
    name="wp_search_component",
    group="file",
    label="Sök i komponent",
    short_label="Filsökning",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {"type": "string", "description": "Komponenttyp ('theme', 'plugin' eller 'mu_plugin'); kombineras ej med plan_id."},
            "slug": {"type": "string", "description": "Komponentens slug; krävs med kind när plan_id utelämnas."},
            "path": {"type": "string", "description": "Valfri relativ underkatalog/filprefix att begränsa sökningen till."},
            "plan_id": {"type": "string", "description": "Arbetsyte-ID ('wr-<12 hextecken>') för sökning i arbetsytans work/ (och automatiskt även föräldratemat om include_parent=true)."},
            "include_parent": {"type": "boolean", "description": "Om true söks även föräldratemat automatiskt när plan_id anges på ett barntema (standard true)."},
            "query": {"type": "string", "description": "Söksträng eller regex-mönster (2–200 tecken)."},
            "mode": {"type": "string", "enum": ["literal", "regex"], "description": "Sökläge: 'literal' (standard) eller 'regex'."},
            "context_lines": {"type": "integer", "minimum": 0, "maximum": 3, "description": "Antal kontextrader före/efter träff (0–3, standard 0)."},
            "extensions": {"type": "array", "items": {"type": "string"}, "maxItems": 6, "description": "Valfri lista med filändelser att filtrera på (max 6)."},
            "case_insensitive": {"type": "boolean", "description": "Skiftlägesokänslig sökning (standard true)."},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    outcome=count_outcome("hits", "sökträffar", "sökning klar", truncated_suffix=True),
    in_file_schemas=True,
    in_core_file_tools=True,
    search_budget=True,
    untrusted_output=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_search_component(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    query = arguments.get("query")
    if not isinstance(query, str):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    relative = arguments.get("path", "")
    if not isinstance(relative, str) or (relative and FILE_PATH_RE.fullmatch(relative) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    extensions = arguments.get("extensions")
    if "extensions" in arguments and (
        not isinstance(extensions, list)
        or not extensions
        or len(extensions) > 6
        or any(not isinstance(item, str) for item in extensions)
    ):
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    case_insensitive = arguments.get("case_insensitive", True)
    if type(case_insensitive) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    mode = arguments.get("mode", "literal")
    if not isinstance(mode, str) or mode not in {"literal", "regex"}:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    context_lines = arguments.get("context_lines", 0)
    if type(context_lines) is not int or context_lines < 0 or context_lines > 3:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)
    include_parent = arguments.get("include_parent", True)
    if type(include_parent) is not bool:
        return ToolOutput(error_payload("InvalidToolArguments"), site_id)

    plan_id = arguments.get("plan_id")
    kind = arguments.get("kind")
    slug = arguments.get("slug")
    if plan_id is not None:
        if "kind" in arguments or "slug" in arguments:
            err = error_payload("InvalidSearch")
            err["hint"] = (
                "Kombinera inte plan_id med kind/slug i wp_search_component. "
                "Skicka bara plan_id för att söka i arbetsytans work/, "
                "eller utelämna plan_id och skicka kind + slug för att söka i ett installerat tema/plugin (t.ex. föräldratemat)."
            )
            return ToolOutput(err, site_id)
        _editor, site_obj, denied = authorize_editor_site(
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
        ops = tools._review_plans()
        status_res = ops.workspace_status(site_id, str(plan_id), actor=ctx.actor)
        if not status_res.ok:
            return tools._file_result(status_res, site_id)
        if sensitive_relative(relative):
            return ToolOutput(error_payload("PathRejected"), site_id)
        files_dict, _ = tools._read_workspace_text_files(
            site_id,
            str(plan_id),
            rel_prefix=relative,
            site_obj=site_obj,
        )
        bound = bind_credential(site_obj)
        extra_secrets = [bound.value] if bound.present else []
        try:
            found = search_texts(
                files_dict,
                query,
                mode=mode,
                context_lines=context_lines,
                case_insensitive=case_insensitive,
                extensions=extensions,
                path_prefix=relative or None,
                max_matches=60,
                extra_secrets=extra_secrets,
            )
        except ValueError:
            err = error_payload("InvalidSearch")
            err["hint"] = (
                "Ogiltig sökning: query måste vara 2–200 tecken (och giltig regex vid mode='regex'). "
                "För att söka i ett installerat tema/föräldratema: utelämna plan_id och ange kind='theme' + slug."
            )
            return ToolOutput(err, site_id)
        hits_list = list(found.get("hits") or [])
        for h in hits_list:
            if isinstance(h, dict):
                h.setdefault("source", "workspace")
        payload: dict[str, Any] = {
            "ok": True,
            "status": "searched",
            "site_id": site_id,
            "plan_id": str(plan_id),
            "source_scope": "workspace",
            **found,
            "hits": hits_list,
            "ssh": False,
            "live_calls": False,
        }
        plan_row = ops.get(str(plan_id), site_id=site_id)
        parent_slug = (
            tools._workspace_parent_slug(site_id, str(plan_id), actor=ctx.actor)
            if isinstance(plan_row, dict) and plan_row.get("kind") == "theme"
            else None
        )
        if parent_slug:
            payload["parent_theme_slug"] = parent_slug
            payload["parent_slug"] = parent_slug
        if include_parent and parent_slug and len(hits_list) < 60:
            p_res = tools.service.search_component(
                site_id,
                "theme",
                parent_slug,
                relative,
                query,
                actor=ctx.actor,
                extensions=extensions,
                case_insensitive=case_insensitive,
                mode=mode,
                context_lines=context_lines,
            )
            if _should_bridge_fallback(p_res):
                p_bridged = _bridge_component_search(
                    tools,
                    site_id,
                    "theme",
                    parent_slug,
                    relative,
                    query,
                    mode=mode,
                    context_lines=context_lines,
                    actor=ctx.actor,
                )
                if p_bridged is not None:
                    p_res = p_bridged
            if getattr(p_res, "ok", False) and isinstance(getattr(p_res, "data", None), dict):
                pdata = p_res.data
                overridden_paths = {k.strip("/") for k in files_dict}
                parent_hits: list[dict[str, Any]] = []
                for ph in pdata.get("hits") or []:
                    if not isinstance(ph, dict):
                        continue
                    p_path = str(ph.get("path") or "").strip("/")
                    if p_path in overridden_paths:
                        continue
                    if len(hits_list) + len(parent_hits) >= 60:
                        payload["truncated"] = True
                        break
                    item = dict(ph)
                    item["source"] = "parent_theme"
                    item["parent_slug"] = parent_slug
                    parent_hits.append(item)
                hits_list.extend(parent_hits)
                payload["hits"] = hits_list
                payload["source_scope"] = "workspace+parent"
                payload["parent_matched_files"] = sorted(
                    {str(h.get("path") or "") for h in parent_hits if h.get("path")}
                )
                payload["ssh"] = bool(pdata.get("ssh"))
                payload["live_calls"] = bool(pdata.get("live_calls"))
                payload["truncated"] = bool(payload.get("truncated") or pdata.get("truncated"))
                if parent_hits:
                    payload["hint"] = (
                        f"Träffar i föräldratemat '{parent_slug}' kan ändras direkt i ett steg med "
                        f"wp_workspace_bulk_replace(plan_id='{plan_id}', find=..., replace=..., include_parent=True) "
                        "eller kopieras in i grupp med wp_workspace_copy_from_parent(plan_id=..., paths=[...])."
                    )
        if not payload["hits"] and parent_slug and "hint" not in payload:
            payload["hint"] = (
                "Inga träffar i arbetsytans work/ eller föräldratemat. "
                f"Prova bredare sökord i wp_search_component(site_id='{site_id}', kind='theme', slug='{parent_slug}', query=...)."
            )
        return ToolOutput(payload, site_id=site_id)

    if kind is None and slug is None:
        kind = "theme"
    if kind == "theme" and not slug:
        _ed_s, site_s, denied_s = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
        if denied_s is not None:
            return tools._file_result(denied_s, site_id)
        if site_s is not None:
            resolved_theme, _parent, _live = resolve_active_theme(tools, site_id, ctx.actor, site_s)
            if resolved_theme:
                slug = resolved_theme
    if not kind or not slug:
        err = error_payload("InvalidToolArguments")
        err["hint"] = (
            "Ange antingen plan_id (för att söka i arbetsytan) eller både kind och slug "
            "(för att söka i ett installerat tema/plugin/MU-plugin)."
        )
        return ToolOutput(err, site_id)
    if kind is None and not slug:
        kind = "theme"
    if kind == "theme" and not slug:
        _ed_r, site_r, denied_r = authorize_editor_site(
            tools.service,
            site_id,
            ctx.actor,
            write=False,
            extra_permission=Permission.WP_OPS_ADMIN,
            action="wp_ops_file_read",
        )
        if denied_r is not None:
            return tools._file_result(denied_r, site_id)
        if site_r is not None:
            resolved_theme, _parent, _live = resolve_active_theme(tools, site_id, ctx.actor, site_r)
            if resolved_theme:
                slug = resolved_theme
    if (
        not isinstance(kind, str)
        or kind not in _COMPONENT_KINDS
        or not isinstance(slug, str)
        or not SLUG_RE.fullmatch(slug)
    ):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    found_res = tools.service.search_component(
        site_id,
        kind,
        slug,
        relative,
        query,
        actor=ctx.actor,
        extensions=extensions,
        case_insensitive=case_insensitive,
        mode=mode,
        context_lines=context_lines,
    )
    if _should_bridge_fallback(found_res):
        bridged = _bridge_component_search(
            tools,
            site_id,
            kind,
            slug,
            relative,
            query,
            mode=mode,
            context_lines=context_lines,
            actor=ctx.actor,
        )
        if bridged is not None:
            found_res = bridged
    out = tools._file_result(found_res, site_id)
    if not found_res.ok and out.data.get("error_class") == "InvalidSearch":
        data = dict(out.data)
        data["hint"] = (
            "Ogiltig sökning: query måste vara 2–200 tecken (och giltig regex vid mode='regex'). "
            "Kombinera inte plan_id med kind/slug."
        )
        return ToolOutput(data, site_id=out.site_id)
    return out


@register_tool(
    name="wp_code_index",
    group="file",
    label="Indexera källkod",
    short_label="Kodindexering",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "kind": {"type": "string", "enum": ["theme", "plugin", "mu_plugin"], "description": "Komponenttyp när plan_id utelämnas."},
            "slug": {"type": "string", "description": "Komponentens slug när plan_id utelämnas."},
            "path": {"type": "string", "description": "Valfri relativ underkatalog/fil att indexera."},
            "plan_id": {"type": "string", "description": "Valfritt arbetsyte-ID ('wr-<12 hextecken>') för att indexera work/."},
            "query": {"type": "string", "description": "Valfri symbol-/hook-filtersträng (max 80 tecken)."},
            "symbols": {"type": "array", "items": {"type": "string"}, "maxItems": 12, "description": "Valfri lista med symboltyper/namn att filtrera på (max 12)."},
        },
        "additionalProperties": False,
    },
    outcome=count_outcome("entries", "symboler indexerade", "kodindex klart"),
    in_file_schemas=True,
    in_extra_file_tools=True,
    search_budget=True,
    untrusted_output=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_code_index(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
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

    plan_id = arguments.get("plan_id")
    kind = arguments.get("kind")
    slug = arguments.get("slug")
    relative = arguments.get("path", "")
    query = arguments.get("query")
    symbols = arguments.get("symbols")

    if isinstance(query, str) and not query.strip():
        query = None
    if isinstance(symbols, str):
        symbols = [symbols.strip()] if symbols.strip() else None
    elif isinstance(symbols, list) and not symbols:
        symbols = None

    if "kind" in arguments and kind is not None and (not isinstance(kind, str) or kind not in _COMPONENT_KINDS):
        err = error_payload("InvalidToolArguments")
        err["hint"] = "Ange kind='theme', 'plugin' eller 'mu_plugin' (eller utelämna kind/slug och ange plan_id)."
        return ToolOutput(err, site_id)
    if "slug" in arguments and slug is not None and (not isinstance(slug, str) or not SLUG_RE.fullmatch(slug)):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    if plan_id is None:
        if kind is None and not slug:
            kind = "theme"
        if kind == "theme" and not slug:
            resolved_theme, _parent, _live = resolve_active_theme(tools, site_id, ctx.actor, site_obj)
            if resolved_theme:
                slug = resolved_theme
    if plan_id is None and (not isinstance(kind, str) or not isinstance(slug, str)):
        err = error_payload("InvalidToolArguments")
        err["hint"] = (
            "wp_code_index kräver antingen plan_id='wr-...' (för arbetsytan) "
            "ELLER både kind ('theme'|'plugin'|'mu_plugin') och slug (t.ex. från wp_list_components)."
        )
        return ToolOutput(err, site_id)
    if not isinstance(relative, str) or (relative and FILE_PATH_RE.fullmatch(relative) is None):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    if sensitive_relative(relative):
        return ToolOutput(error_payload("PathRejected"), site_id)
    if query is not None and (not isinstance(query, str) or len(query) > 80):
        err = error_payload("InvalidToolArguments")
        err["hint"] = "query måste vara en textsträng på högst 80 tecken (eller utelämnas)."
        return ToolOutput(err, site_id)
    if symbols is not None and (
        not isinstance(symbols, list)
        or len(symbols) > 12
        or any(not isinstance(item, str) or not item.strip() for item in symbols)
    ):
        err = error_payload("InvalidToolArguments")
        err["hint"] = "symbols ska vara en lista med 1–12 symbolnamn/typer (t.ex. ['function', 'hook']) eller utelämnas."
        return ToolOutput(err, site_id)

    if plan_id is not None:
        ops = tools._review_plans()
        status_res = ops.workspace_status(site_id, str(plan_id), actor=ctx.actor)
        if not status_res.ok:
            return tools._file_result(status_res, site_id)
        source_files, files_truncated = tools._read_workspace_text_files(
            site_id,
            str(plan_id),
            rel_prefix=relative,
            allowed_exts=CODE_INDEX_EXTENSIONS,
            site_obj=site_obj,
        )
        ssh = False
    else:
        try:
            source_files, files_truncated = read_installed_index_files(
                site_obj, str(kind), str(slug), relative, editor
            )
        except PathRejected:
            return ToolOutput(error_payload("PathRejected"), site_id)
        ssh = editor._ssh(site_obj)

    indexed = index_sources(source_files, query=query, symbols=symbols, max_results=60)
    for entry in indexed.get("entries") or []:
        if isinstance(entry, dict) and isinstance(entry.get("signature"), str):
            entry["signature"] = tools._scrub_bounded(site_obj, entry["signature"], max_len=160)

    return ToolOutput(
        {
            "ok": True,
            "status": "indexed",
            "site_id": site_id,
            "source_scope": "workspace" if plan_id is not None else "installed",
            "plan_id": plan_id,
            "kind": kind,
            "slug": slug,
            "path": relative,
            "files_truncated": files_truncated,
            **indexed,
            "ssh": ssh,
            "live_calls": ssh,
        },
        site_id=site_id,
    )


@register_tool(
    name="wp_template_hierarchy",
    group="file",
    label="Kontrollera mallhierarki",
    short_label="Mallhierarki",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "context": {
                "type": "string",
                "enum": list(TEMPLATE_CONTEXTS),
                "description": (
                    "WordPress/WooCommerce-sidkontext (t.ex. 'woo_order_confirmation', 'woo_checkout', 'woo_cart', "
                    "'woo_product', 'woo_shop', 'woo_category', 'page', 'single', 'front_page'). "
                    "Alias som 'order-received', 'thankyou', 'checkout', 'cart' normaliseras automatiskt."
                ),
            },
            "slug": {"type": "string", "description": "Valfri post-/sidslug för att beräkna specifika mallkandidater."},
            "post_type": {"type": "string", "description": "Valfri post_type (t.ex. 'product', 'page')."},
            "taxonomy": {"type": "string", "description": "Valfri taxonomi (t.ex. 'product_cat')."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (utelämnas för aktivt tema)."},
        },
        "required": ["context"],
        "additionalProperties": False,
    },
    outcome=_hierarchy_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_template_hierarchy(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None

    context = arguments.get("context")
    if not isinstance(context, str) or not context.strip():
        err = error_payload("InvalidToolArguments")
        err["allowed_contexts"] = list(TEMPLATE_CONTEXTS)
        err["hint"] = (
            "Ange ett giltigt context för wp_template_hierarchy "
            "(t.ex. 'woo_order_confirmation' för order-received/thankyou, 'woo_checkout', 'woo_cart', 'woo_product', "
            "'woo_shop', 'woo_category', 'page', 'single', 'front_page', 'archive', 'search', '404')."
        )
        return ToolOutput(err, site_id)
    for opt_key in ("slug", "post_type", "taxonomy", "theme_slug"):
        if opt_key in arguments and arguments[opt_key] is not None and not isinstance(arguments[opt_key], str):
            err = error_payload("InvalidToolArguments")
            err["hint"] = f"Parametern '{opt_key}' måste vara en textsträng."
            return ToolOutput(err, site_id)

    explicit_theme = arguments.get("theme_slug")
    if explicit_theme is not None and explicit_theme != "" and SLUG_RE.fullmatch(explicit_theme) is None:
        err = error_payload("InvalidToolArguments")
        err["hint"] = "theme_slug måste vara en giltig tema-slug (a-z, 0-9, -, _) eller utelämnas för aktivt tema."
        return ToolOutput(err, site_id)
    target_theme, parent_theme, live_calls = resolve_active_theme(
        tools,
        site_id,
        ctx.actor,
        site_obj,
        explicit_slug=explicit_theme or None,
    )
    try:
        hierarchy = template_candidates(
            context,
            slug=arguments.get("slug"),
            post_type=arguments.get("post_type"),
            taxonomy=arguments.get("taxonomy"),
            theme_slug=target_theme,
        )
    except ValueError:
        err = error_payload("InvalidToolArguments")
        err["allowed_contexts"] = list(TEMPLATE_CONTEXTS)
        err["hint"] = (
            f"Ogiltigt context '{context}' för wp_template_hierarchy. "
            f"Tillåtna värden: {', '.join(TEMPLATE_CONTEXTS)} "
            "(alias som 'order-received', 'thankyou', 'checkout', 'cart', 'product', 'shop' stöds också)."
        )
        return ToolOutput(err, site_id)

    existing_set: set[str] = set()
    theme_kind = "unknown"
    if target_theme and SLUG_RE.fullmatch(target_theme):
        transport = editor._transport(site_obj)
        with open_transport_batch(transport):
            try:
                base_dir = component_dir(site_obj.files_root, "theme", target_theme)
            except PathRejected:
                base_dir = ""
            if base_dir:
                try:
                    root_names = set(transport.list_dir(base_dir))
                except (PathRejected, TransportError):
                    root_names = set()
                for name in root_names:
                    if "." in name and not sensitive_relative(name):
                        existing_set.add(name)
                if "templates" in root_names:
                    try:
                        for name in transport.list_dir(f"{base_dir}/templates"):
                            if "." in name and not sensitive_relative(name):
                                existing_set.add(f"templates/{name}")
                    except (PathRejected, TransportError):
                        pass
                if "woocommerce" in root_names:
                    for sub in ("", "single-product", "cart", "checkout", "myaccount", "loop", "global"):
                        sub_dir = f"{base_dir}/woocommerce/{sub}" if sub else f"{base_dir}/woocommerce"
                        prefix = f"woocommerce/{sub}" if sub else "woocommerce"
                        try:
                            for name in transport.list_dir(sub_dir):
                                if "." in name and not sensitive_relative(name):
                                    existing_set.add(f"{prefix}/{name}")
                        except (PathRejected, TransportError):
                            continue
                has_html = any(p.startswith("templates/") and p.lower().endswith(".html") for p in existing_set)
                if "theme.json" in root_names or has_html:
                    theme_kind = "block"
                elif root_names:
                    theme_kind = "classic"

    ordered_all = list(hierarchy.get("woo_candidates") or []) + (
        list(hierarchy.get("block_candidates") or [])
        if theme_kind == "block"
        else list(hierarchy.get("candidates") or [])
    )
    existing_candidates = [cand for cand in ordered_all if cand in existing_set]
    ssh = editor._ssh(site_obj)
    return ToolOutput(
        {
            "ok": True,
            "status": "hierarchy",
            "site_id": site_id,
            "theme_slug": target_theme,
            "parent_theme": parent_theme,
            "theme_kind": theme_kind,
            "existing_candidates": existing_candidates,
            "first_match": existing_candidates[0] if existing_candidates else None,
            **hierarchy,
            "ssh": ssh,
            "live_calls": live_calls or ssh,
        },
        site_id=site_id,
    )


@register_tool(
    name="wc_template_overrides_audit",
    group="file",
    label="Granska Woo-malloverrides",
    short_label="WooCommerce-mallgranskning",
    schema={
        "type": "object",
        "properties": {
            "site_id": {"type": "string", "description": "Registrerat sajt-ID (valfritt om sticky site_id finns)."},
            "theme_slug": {"type": "string", "description": "Valfri tema-slug (utelämnas för aktivt tema)."},
        },
        "additionalProperties": False,
    },
    outcome=read_budget_outcome("override-granskning", fallback="override-granskning klar", parenthesized=True),
    in_file_schemas=True,
    in_extra_file_tools=True,
    read_budget=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_woo_overrides_audit(tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    from ecom_ops.wp_ops.review_workspace import read_theme_woo_files
    from ecom_ops.wp_ops.woo_templates import audit_overrides as run_override_audit

    site_id = str(ctx.site_id)
    editor, site_obj, denied = authorize_editor_site(tools.service, site_id, ctx.actor, write=False)
    if denied is not None:
        return tools._file_result(denied, site_id)
    assert site_obj is not None
    explicit_slug = arguments.get("theme_slug")
    if "theme_slug" in arguments and (not isinstance(explicit_slug, str) or not SLUG_RE.fullmatch(explicit_slug)):
        return ToolOutput(error_payload("InvalidFileTarget"), site_id)
    target_slug, _parent, live_calls = resolve_active_theme(
        tools,
        site_id,
        ctx.actor,
        site_obj,
        explicit_slug=explicit_slug,
    )
    if not target_slug:
        return ToolOutput(error_payload("ComponentNotFound"), site_id)
    ssh = editor._ssh(site_obj)
    transport = editor._transport(site_obj)
    used_bridge = False
    try:
        scanned = read_theme_woo_files(transport, site_obj.files_root, target_slug)
    except ReviewError as exc:
        bridge_tree = _bridge_component_tree(tools, site_id, "theme", target_slug, "", actor=ctx.actor)
        if bridge_tree is None or not bridge_tree.ok or not isinstance(bridge_tree.data, dict):
            return tools._file_result(editor._fail(exc.error_class, exc.error_class, ssh=ssh), site_id)
        entries = [
            row
            for row in (bridge_tree.data.get("entries") or [])
            if isinstance(row, dict)
        ]
        woo_tuples: list[tuple[str, str]] = []
        root_wc: list[str] = []
        woo_paths: list[str] = []
        has_woo_dir = False
        skipped = 0
        for row in entries:
            p = str(row.get("path") or "").lstrip("/")
            if not p or sensitive_relative(p):
                continue
            rkind = str(row.get("kind") or "file").lower()
            if p == "woocommerce" or p.startswith("woocommerce/"):
                has_woo_dir = True
            if "/" not in p and rkind != "dir" and p.lower().startswith("wc-") and p.lower().endswith(".php"):
                root_wc.append(p)
            elif (
                p.startswith("woocommerce/")
                and rkind != "dir"
                and "." in p.rsplit("/", 1)[-1]
                and p.rsplit(".", 1)[-1].lower() in {"php", "css", "js", "html", "json", "txt"}
            ):
                woo_paths.append(p)
        for rel in woo_paths[:30]:
            f_res = _bridge_read_component_file(
                tools, site_id, "theme", target_slug, rel, actor=ctx.actor
            )
            if f_res is not None and f_res.ok and isinstance(f_res.data, dict):
                woo_tuples.append((rel, str(f_res.data.get("content") or "")))
            else:
                skipped += 1
        scanned = {
            "has_woocommerce_dir": has_woo_dir,
            "root_wc_templates": sorted(root_wc),
            "woo_files": sorted(woo_tuples),
            "skipped_files": skipped,
        }
        used_bridge = True
        live_calls = True
    report = run_override_audit(
        scanned["woo_files"],
        woo_version=site_obj.woo_version or None,
    )
    payload = {
        "ok": True,
        "status": "audited",
        "site_id": site_obj.id,
        "slug": target_slug,
        "has_woocommerce_dir": bool(scanned["has_woocommerce_dir"]),
        "root_wc_templates": list(scanned["root_wc_templates"]),
        "skipped_files": int(scanned.get("skipped_files") or 0),
        **report,
        "ssh": ssh,
        "live_calls": bool(ssh or live_calls),
    }
    if used_bridge:
        payload["source"] = "wp_bridge"
        payload["transport"] = "wp_bridge"
    try:
        woo_res = tools.service.bridge_woo_config(site_obj.id, actor=ctx.actor)
        woo_cfg = (woo_res.data or {}).get("woo_config") if woo_res.ok and isinstance(woo_res.data, dict) else None
        if isinstance(woo_cfg, dict):
            payload["woo_currency"] = str(
                (woo_cfg.get("settings_summary") or {}).get("currency") or ""
            )
            payload["enabled_payment_gateways"] = [
                {
                    "id": str(gw.get("id") or ""),
                    "title": str(gw.get("title") or gw.get("method_title") or ""),
                }
                for gw in (woo_cfg.get("payment_gateways") or [])
                if isinstance(gw, dict) and gw.get("enabled")
            ]
            if isinstance(woo_cfg.get("checkout_flow"), dict):
                payload["checkout_flow"] = dict(woo_cfg["checkout_flow"])
            if (woo_res.data or {}).get("live_calls"):
                payload["live_calls"] = True
    except Exception as exc:
        logger.debug("bridge_woo_config enrichment skipped for %s (%s)", site_obj.id, type(exc).__name__)
    return tools._file_result(WpOpsResult(True, "woo overrides audited", payload), site_id)


@register_tool(
    name="wp_component_intel",
    group="file",
    label="Hämta komponentmetadata",
    short_label="Komponentinformation",
    schema={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["theme", "plugin"], "description": "Komponenttyp på WordPress.org: 'theme' eller 'plugin'."},
            "slug": {"type": "string", "description": "Komponentens slug på WordPress.org (a-z, 0-9, -, _)."},
            "installed_version": {"type": "string", "description": "Valfri installerad versionssträng för jämförelse (max 40 tecken)."},
        },
        "required": ["kind", "slug"],
        "additionalProperties": False,
    },
    outcome=_intel_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    requires_site=False,
    untrusted_output=True,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_component_intel(_tools: Any, ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    try:
        actor_obj = resolve_actor(ctx.actor)
        require_permission(actor_obj, Permission.WP_OPS_READ)
    except AccessDenied:
        denied = error_payload("AccessDenied")
        denied["status"] = "denied"
        return ToolOutput(denied)

    kind = arguments.get("kind")
    slug = arguments.get("slug")
    installed_version = arguments.get("installed_version")
    if kind not in {"theme", "plugin"} or not isinstance(slug, str) or not INTEL_SLUG_RE.fullmatch(slug):
        return ToolOutput(error_payload("InvalidToolArguments"))
    if "installed_version" in arguments and (
        not isinstance(installed_version, str) or len(installed_version) > 40
    ):
        return ToolOutput(error_payload("InvalidToolArguments"))

    try:
        intel = fetch_component_intel(kind, slug, installed_version=installed_version)
    except ValueError:
        return ToolOutput(error_payload("InvalidToolArguments"))
    err = intel.get("error_class")
    return ToolOutput(
        {
            "ok": not bool(err),
            "status": "unknown" if err else (intel.get("source") or "ok"),
            "live_calls": bool(intel.get("intel_enabled") and not err),
            **intel,
        }
    )


_PLAYBOOK_TOPIC_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "child_theme_edit": ("workspace", "preview_catalog"),
    "theme_json_design": ("workspace", "preview_catalog"),
    "template_hierarchy_debug": ("workspace", "drift_analysis", "preview_catalog"),
    "woo_template_overrides": ("workspace", "preview_catalog", "drift_analysis"),
    "plugin_hooks_and_compat": ("workspace", "drift_analysis"),
    "site_plugin_scaffold": ("workspace", "drift_analysis"),
    "bulk_refactor": ("workspace", "fe_plan"),
    "static_and_sandbox_qa": ("workspace", "drift_analysis"),
    "staging_and_hitl": ("workspace", "fe_plan", "preview_catalog"),
    "staging_mirror_and_promotion": ("workspace", "drift_analysis", "preview_catalog"),
    "component_intel_and_audit": ("preview_catalog", "drift_analysis"),
    "new_page_and_sample_data": ("preview_catalog", "workspace"),
    "live_overlay_ui_iteration": ("preview_catalog", "workspace", "fe_plan"),
    "plugin_safe_updates": ("drift_analysis",),
    "plugin_autoupdate_policy": ("drift_analysis",),
    "plugin_emergency_recovery": ("drift_analysis",),
    "mu_plugins_and_dropins": ("drift_analysis", "workspace"),
    "seo_technical_and_onpage": ("seo", "preview_catalog"),
    "seo_product_and_media": ("seo", "preview_catalog"),
    "seo_strategy_and_campaigns": ("seo", "web_research"),
    "seo_link_packages": ("seo",),
    "shop_intel_learning": ("shop_intel",),
    "shop_intel_security_drift": ("shop_intel", "drift_analysis"),
    "i18n_market_localization": ("i18n",),
    "i18n_staging_verification": ("i18n", "preview_catalog"),
    "woo_order_confirmation_dev": ("preview_catalog", "workspace", "drift_analysis"),
    "woo_product_page_layers": ("preview_catalog", "workspace"),
}

_SKILL_CAPABILITY_GROUPS: dict[str, tuple[str, ...]] = {
    "wordpress-seo": ("seo", "preview_catalog"),
    "wordpress-plugin-ops": ("drift_analysis",),
    "wordpress-plugin-dev": ("workspace", "drift_analysis"),
    "wordpress-theme-dev": ("workspace", "preview_catalog"),
    "wordpress-ui-iteration": ("preview_catalog", "workspace"),
    "wordpress-page-builder": ("preview_catalog", "workspace"),
    "wordpress-review": ("workspace", "drift_analysis"),
    "webshop-intelligence": ("shop_intel",),
    "nordic-localization": ("i18n",),
    "web-research": ("web_research",),
    "research-profiles": ("web_research",),
}


def _valid_capabilities(*names: str) -> list[str]:
    from ecom_ops.wp_ops.tools.registry import TOOL_CAPABILITIES

    out: list[str] = []
    seen: set[str] = set()
    for raw in names:
        clean = str(raw or "").strip().lower()
        if clean and clean in TOOL_CAPABILITIES and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return sorted(out)


def _skill_capabilities(skill: str) -> list[str]:
    clean = str(skill or "").strip().lower()
    return _valid_capabilities(*_SKILL_CAPABILITY_GROUPS.get(clean, ()))


def _topic_capabilities(topic: str) -> list[str]:
    clean = str(topic or "").strip().lower()
    return _valid_capabilities(*_PLAYBOOK_TOPIC_CAPABILITIES.get(clean, ()))


@register_tool(
    name="wp_playbook",
    group="file",
    label="Hämta åtgärdsguide och verktygskatalog",
    short_label="WP/Woo-playbook",
    schema={
        "type": "object",
        "properties": {
            "topic": {"type": "string", "enum": list(PLAYBOOK_TOPICS), "description": "Ämnesnyckel för WordPress-/WooCommerce-/SEO-åtgärdsguide."},
            "skill": {
                "type": "string",
                "description": (
                    "Valfritt skill-namn att ladda progressivt från skills/*/SKILL.md "
                    "(t.ex. 'wordpress-seo', 'web-research') eller 'list' för att lista "
                    "tillgängliga skills. Gör 'topic' valfri när 'skill' anges."
                ),
            },
            "capability": {
                "type": "string",
                "description": (
                    "Valfri kapabilitetsgrupp att lista verktyg för ('list' för alla kapabiliteter, "
                    "eller t.ex. 'preview_catalog', 'workspace', 'drift_analysis', 'seo', 'shop_intel', 'i18n', 'web_research')."
                ),
            },
            "find_tools": {
                "type": "string",
                "description": (
                    "Valfri sökfråga för att hitta relevanta WordPress-/WooCommerce-verktyg "
                    "för ett delproblem (t.ex. 'produkt pris', 'mobil css', 'seo', 'plugin')."
                ),
            },
            "tool_schema": {
                "type": "string",
                "description": (
                    "Valfritt verktygsnamn för att hämta fullständigt JSON-schema, argument, "
                    "begränsningar och exempel (t.ex. 'wp_workspace_product_edit')."
                ),
            },
            "max_chars": {
                "type": "integer",
                "minimum": 200,
                "maximum": 20000,
                "description": "Valfri maxlängd i tecken vid hämtning av SKILL.md (200–20000, standard 12000).",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
    outcome=_playbook_outcome,
    in_file_schemas=True,
    in_extra_file_tools=True,
    requires_site=False,
    read_only=True,
    capability_group="drift_analysis",
)
def handle_playbook(_tools: Any, _ctx: ToolContext, arguments: dict[str, Any]) -> ToolOutput:
    selector_keys = [
        key
        for key in ("topic", "skill", "capability", "find_tools", "tool_schema")
        if key in arguments
    ]
    if len(selector_keys) != 1:
        err = error_payload("InvalidToolArguments")
        err["hint"] = (
            "Ange exakt en av 'topic', 'skill', 'capability', 'find_tools' eller 'tool_schema'."
        )
        return ToolOutput(err)

    has_skill = "skill" in arguments
    has_capability = "capability" in arguments
    has_find_tools = "find_tools" in arguments
    has_tool_schema = "tool_schema" in arguments

    max_chars: int = _SKILL_DEFAULT_MAX_CHARS
    if "max_chars" in arguments:
        raw_max = arguments.get("max_chars")
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or not (200 <= raw_max <= 20000):
            return ToolOutput(error_payload("InvalidToolArguments"))
        max_chars = raw_max

    if has_capability:
        from ecom_ops.wp_ops.tools.registry import TOOL_CAPABILITIES, list_tool_capabilities

        raw_cap = arguments.get("capability")
        if not isinstance(raw_cap, str) or not raw_cap.strip() or len(raw_cap) > 64:
            return ToolOutput(error_payload("InvalidToolArguments"))
        clean_cap = raw_cap.strip().lower()
        caps = list_tool_capabilities()
        if clean_cap == "list":
            return ToolOutput(
                {
                    "ok": True,
                    "status": "ok",
                    "live_calls": False,
                    "capability": "list",
                    "capabilities": caps,
                    "count": len(caps),
                    "unlocked_capabilities": [],
                }
            )
        if clean_cap not in TOOL_CAPABILITIES:
            err = error_payload("UnknownCapability")
            err["hint"] = f"Tillgängliga kapabiliteter: {', '.join(sorted(TOOL_CAPABILITIES))}."
            return ToolOutput(err)
        matched = [c for c in caps if c["capability"] == clean_cap]
        return ToolOutput(
            {
                "ok": True,
                "status": "ok",
                "live_calls": False,
                "capability": clean_cap,
                "tools": matched[0]["tools"] if matched else [],
                "count": matched[0]["tool_count"] if matched else 0,
                "unlocked_capabilities": [clean_cap],
            }
        )

    if has_find_tools:
        from ecom_ops.wp_ops.tools.registry import find_registered_tools

        raw_q = arguments.get("find_tools")
        if not isinstance(raw_q, str) or not raw_q.strip() or len(raw_q) > 200:
            return ToolOutput(error_payload("InvalidToolArguments"))
        matches = find_registered_tools(raw_q.strip(), limit=12)
        return ToolOutput(
            {
                "ok": True,
                "status": "ok",
                "live_calls": False,
                "query": raw_q.strip(),
                "matches": matches,
                "count": len(matches),
                "unlocked_capabilities": _valid_capabilities(
                    *(str(m.get("capability_group") or "") for m in matches if isinstance(m, dict))
                ),
            }
        )

    if has_tool_schema:
        from ecom_ops.wp_ops.tools.registry import get_registered_tool_schema

        raw_name = arguments.get("tool_schema")
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name) > 80:
            return ToolOutput(error_payload("InvalidToolArguments"))
        schema_info = get_registered_tool_schema(raw_name.strip())
        if schema_info is None:
            err = error_payload("UnknownTool")
            err["hint"] = "Använd find_tools='...' eller capability='list' för att hitta giltiga verktygsnamn."
            return ToolOutput(err)
        return ToolOutput(
            {
                "ok": True,
                "status": "ok",
                "live_calls": False,
                **schema_info,
                "unlocked_capabilities": _valid_capabilities(
                    str(schema_info.get("capability_group") or "")
                ),
            }
        )

    if has_skill:
        skill = arguments.get("skill")
        if not isinstance(skill, str) or not skill.strip() or len(skill) > 80:
            return ToolOutput(error_payload("InvalidToolArguments"))
        clean_skill = skill.strip()
        if clean_skill.lower() == "list":
            skills = list_skills()
            return ToolOutput(
                {
                    "ok": True,
                    "status": "ok",
                    "live_calls": False,
                    "skill": "list",
                    "skills": skills,
                    "count": len(skills),
                    "unlocked_capabilities": [],
                }
            )
        loaded = get_skill(clean_skill, max_chars=max_chars)
        if not loaded.get("ok"):
            return ToolOutput(
                {
                    "ok": False,
                    "status": "unknown",
                    "live_calls": False,
                    **loaded,
                }
            )
        return ToolOutput(
            {
                "ok": True,
                "status": "ok",
                "live_calls": False,
                **loaded,
                "unlocked_capabilities": _skill_capabilities(clean_skill),
            }
        )

    topic = arguments.get("topic")
    if not isinstance(topic, str) or not topic.strip() or len(topic) > 80:
        return ToolOutput(error_payload("InvalidToolArguments"))
    playbook = get_playbook(topic)
    if not playbook.get("ok"):
        return ToolOutput(
            {
                "ok": False,
                "status": "unknown",
                "error_class": "UnknownPlaybook",
                "live_calls": False,
                **playbook,
            }
        )
    return ToolOutput(
        {
            "ok": True,
            "status": "ok",
            "live_calls": False,
            **playbook,
            "unlocked_capabilities": _topic_capabilities(topic),
        }
    )


__all__ = [
    "active_live_theme",
    "component_rest_source",
    "handle_code_index",
    "handle_component_context",
    "handle_component_intel",
    "handle_list_component_tree",
    "handle_list_components",
    "handle_playbook",
    "handle_plugin_overview",
    "handle_read_theme_plugin_file",
    "handle_search_component",
    "handle_template_hierarchy",
    "handle_theme_overview",
    "handle_woo_overrides_audit",
    "has_site_rest_credentials",
    "is_parent_theme_on_site",
    "known_parent_slug",
    "load_live_plugin_rows",
    "load_live_theme_rows",
    "open_transport_batch",
    "parse_style_headers",
    "read_installed_index_files",
    "resolve_active_theme",
    "same_configured_host",
    "scan_local_themes",
    "walk_component_tree",
]
