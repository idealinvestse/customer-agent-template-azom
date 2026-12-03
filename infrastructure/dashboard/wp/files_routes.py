"""Stateless theme/plugin file browse, propose, apply, plan, and deploy routes."""

from __future__ import annotations

import base64
import inspect
import logging
from typing import Any
from urllib.parse import urlencode

from flask import Flask, Response, g, redirect, render_template, request, url_for

from auth import _auth_required
from support import _dashboard_context, _flash, _flash_q

from .common import (
    KINDS,
    PLAN_ID_RE,
    can_edit,
    file_admin,
    file_block,
    has_permissions,
    is_denied,
    scrub_posted,
    wp_service,
)

_log = logging.getLogger("azom.dashboard.wp.files")


def _bridge_active() -> bool:
    try:
        from ecom_ops.integrations.wp.bridge_client import bridge_enabled

        return bool(bridge_enabled())
    except Exception as exc:
        _log.debug("bridge_enabled check failed: %s", type(exc).__name__)
        return False


def _scrub_file_text(site_id: str, text: str) -> str:
    from ecom_ops.wp_ops.credentials import redact_secret_text

    return redact_secret_text(scrub_posted(site_id, text))


def _bridge_list_components(svc: Any, site_id: str, kind: str, *, actor: str) -> tuple[Response | None, list[str] | None]:
    if not _bridge_active():
        return None, None
    if kind == "plugin":
        inv = svc.plugin_inventory(site_id, actor=actor, include_updates=False, include_wporg=False)
        if is_denied(inv):
            return Response("Saknar behörighet", 403), None
        if inv.ok:
            slugs = sorted(
                {
                    str(p.get("slug") or "").strip()
                    for p in ((inv.data or {}).get("plugins") or [])
                    if isinstance(p, dict)
                    and str(p.get("slug") or "").strip()
                    and not p.get("is_bridge")
                    and str(p.get("slug") or "").strip().lower() not in {"azom-ops-bridge", "woocommerce"}
                }
            )
            if slugs:
                return None, slugs
    elif kind == "theme":
        fn = getattr(svc, "bridge_theme_architecture", None)
        if callable(fn):
            arch = fn(site_id, actor=actor)
            if is_denied(arch):
                return Response("Saknar behörighet", 403), None
            if getattr(arch, "ok", False):
                data = arch.data or {}
                inner = (
                    data.get("theme_architecture")
                    if isinstance(data.get("theme_architecture"), dict)
                    else (
                        data.get("architecture")
                        if isinstance(data.get("architecture"), dict)
                        else data
                    )
                )
                active = (
                    inner.get("theme")
                    if isinstance(inner.get("theme"), dict)
                    else (
                        inner.get("active_theme")
                        if isinstance(inner.get("active_theme"), dict)
                        else {}
                    )
                )
                slugs: list[str] = []
                for cand in (active.get("stylesheet"), active.get("template"), inner.get("stylesheet")):
                    val = str(cand or "").strip()
                    if val and val not in slugs:
                        slugs.append(val)
                if slugs:
                    return None, slugs
    elif kind == "mu_plugin":
        inv = svc.plugin_inventory(site_id, actor=actor, include_updates=False, include_wporg=False)
        if is_denied(inv):
            return Response("Saknar behörighet", 403), None
        if inv.ok:
            slugs = sorted(
                {
                    str(m.get("file") or m.get("slug") or "").strip()
                    for m in ((inv.data or {}).get("mu_plugins") or [])
                    if isinstance(m, dict) and str(m.get("file") or m.get("slug") or "").strip()
                }
            )
            if slugs:
                return None, slugs
    return None, None


def _bridge_list_files(svc: Any, site_id: str, kind: str, slug: str, *, actor: str) -> tuple[Response | None, list[str] | None]:
    if not _bridge_active():
        return None, None
    fn = getattr(svc, "bridge_files_tree", None)
    if not callable(fn):
        return None, None
    params = inspect.signature(fn).parameters
    kwargs: dict[str, Any] = {"actor": actor}
    if "kind" in params:
        kwargs["kind"] = kind
    if "slug" in params:
        kwargs["slug"] = slug
    if "depth" in params:
        kwargs["depth"] = 3
    if "max_entries" in params:
        kwargs["max_entries"] = 250
    try:
        res = fn(site_id, **kwargs)
    except Exception as exc:
        _log.warning("bridge_files_tree failed for %s: %s", site_id, type(exc).__name__)
        return None, None
    if is_denied(res):
        return Response("Saknar behörighet", 403), None
    if not getattr(res, "ok", False):
        return None, None
    data = res.data or {}
    tree = data.get("tree") if isinstance(data.get("tree"), dict) else data
    raw_entries = tree.get("entries") or tree.get("files") or data.get("entries") or data.get("files") or []
    files: list[str] = []
    for entry in raw_entries:
        if isinstance(entry, str):
            files.append(entry)
        elif isinstance(entry, dict):
            if str(entry.get("kind") or entry.get("type") or "") == "directory":
                continue
            rel = str(entry.get("path") or entry.get("rel") or entry.get("name") or "").strip()
            if rel:
                files.append(rel)
    return None, files


def _bridge_read_file(svc: Any, site_id: str, kind: str, slug: str, relative: str) -> tuple[Response | None, str | None]:
    if not _bridge_active():
        return None, None
    from ecom_ops.rbac import Permission

    if not has_permissions(Permission.WP_OPS_ADMIN):
        return Response("Saknar behörighet", 403), None
    try:
        from ecom_ops.wp_ops.registry import load_sites, site_by_id

        site_obj = site_by_id(load_sites(svc.registry_path, data_dir=svc.data_dir), site_id)
        if site_obj is None:
            return None, None
        client = svc._bridge_client_for_site(site_obj)
        if client is None:
            return None, None
        snap_kind = "theme_file" if kind == "theme" else "plugin_file"
        snap = client.get_snapshot(kind=snap_kind, slug=slug, path=relative)
        if not isinstance(snap, dict) or not snap.get("ok") or not snap.get("exists"):
            return None, None
        raw_bytes = base64.b64decode(str(snap.get("content") or ""))
        if b"\x00" in raw_bytes:
            return None, None
        text = raw_bytes.decode("utf-8", errors="replace")
        return None, _scrub_file_text(site_id, text)
    except Exception as exc:
        _log.warning("bridge get_snapshot failed for %s: %s", site_id, type(exc).__name__)
        return None, None


def _search_files(
    svc: Any, site_id: str, kind: str, slug: str, query: str, *, actor: str
) -> tuple[Response | None, list[dict[str, Any]], str]:
    if _bridge_active():
        fn = getattr(svc, "bridge_files_search", None)
        if callable(fn):
            try:
                res = fn(site_id, kind=kind, slug=slug, query=query, actor=actor)
                if is_denied(res):
                    return Response("Saknar behörighet", 403), [], ""
                if getattr(res, "ok", False):
                    data = res.data or {}
                    search_box = data.get("search") if isinstance(data.get("search"), dict) else data
                    raw_matches = search_box.get("matches") or data.get("matches") or []
                    cleaned: list[dict[str, Any]] = []
                    for m in raw_matches[:50]:
                        if not isinstance(m, dict):
                            continue
                        cleaned.append(
                            {
                                "path": str(m.get("path") or m.get("file") or ""),
                                "line": m.get("line") or m.get("line_number") or 0,
                                "text": _scrub_file_text(site_id, str(m.get("text") or m.get("snippet") or ""))[:200],
                            }
                        )
                    return None, cleaned, "bridge"
            except Exception as exc:
                _log.warning("bridge_files_search failed for %s: %s", site_id, type(exc).__name__)
    sres = svc.search_component(site_id, kind, slug, "", query, actor=actor)
    if is_denied(sres):
        return Response("Saknar behörighet", 403), [], ""
    if not sres.ok:
        return None, [], ""
    raw_matches = (sres.data or {}).get("matches") or []
    cleaned = []
    for m in raw_matches[:50]:
        if not isinstance(m, dict):
            continue
        cleaned.append(
            {
                "path": str(m.get("path") or m.get("file") or ""),
                "line": m.get("line") or m.get("line_number") or 0,
                "text": _scrub_file_text(site_id, str(m.get("text") or m.get("snippet") or ""))[:200],
            }
        )
    return None, cleaned, "sftp" if (sres.data or {}).get("ssh") else "mock"


def _files_location(
    site_id: str,
    kind: str,
    slug: str,
    relative: str,
    *,
    plan: str = "",
    notice: str = "",
    err: str | None = None,
) -> str:
    params = {"kind": kind, "slug": slug, "path": relative}
    if plan:
        params["plan"] = plan
    if notice:
        params["notice"] = notice
    query = urlencode({key: value for key, value in params.items() if value})
    if err is not None:
        query = f"{query}&{_flash_q(err=err)}" if query else _flash_q(err=err)
    base = url_for("wp_files", site_id=site_id)
    return f"{base}?{query}" if query else base


def _render_files(
    site_id: str,
    *,
    kind: str | None = None,
    slug: str | None = None,
    relative: str | None = None,
    draft: str | None = None,
    plan: str = "",
    notice: str = "",
):
    svc = wp_service()
    actor = g.actor["name"]
    shown = svc.show_site(site_id, actor=actor)
    if is_denied(shown):
        return Response("Saknar behörighet", 403)
    if not shown.ok and (shown.data or {}).get("error_class") == "UnknownSite":
        return Response("Okänd webbplats", 404)
    site = (shown.data or {}).get("site")
    selected_kind = kind if kind is not None else (request.args.get("kind") or "")
    selected_slug = slug if slug is not None else (request.args.get("slug") or "")
    selected_path = relative if relative is not None else (request.args.get("path") or "")
    if selected_kind not in KINDS:
        selected_kind = ""
    notice = notice or (request.args.get("notice") or "")
    if notice not in {"proposed", "applied"}:
        notice = ""
    plan = plan or (request.args.get("plan") or "")
    if not PLAN_ID_RE.fullmatch(plan):
        plan = ""
    slugs: list[str] = []
    files: list[str] = []
    content = draft
    file_error = None
    ssh = False
    file_source = ""
    search_query = (request.args.get("q") or "").strip()
    search_matches: list[dict[str, Any]] = []
    search_source = ""
    if selected_kind:
        blocked, bridge_slugs = _bridge_list_components(svc, site_id, selected_kind, actor=actor)
        if not selected_slug:
            if blocked is not None:
                return blocked
            if bridge_slugs is not None:
                slugs = bridge_slugs
                file_source = "bridge"
            else:
                listed = svc.list_components(site_id, selected_kind, actor=actor)
                blocked = file_block(site_id, listed)
                if blocked is not None:
                    return blocked
                if listed.ok:
                    slugs = list((listed.data or {}).get("slugs") or [])
                    ssh = bool((listed.data or {}).get("ssh"))
                    file_source = "sftp" if ssh else "mock"
                else:
                    file_error = listed.message
        elif blocked is None:
            if bridge_slugs is not None:
                slugs = bridge_slugs
                file_source = file_source or "bridge"
            else:
                listed = svc.list_components(site_id, selected_kind, actor=actor)
                if listed.ok:
                    slugs = list((listed.data or {}).get("slugs") or [])
                    ssh = ssh or bool((listed.data or {}).get("ssh"))
                    file_source = file_source or ("sftp" if ssh else "mock")
    if selected_kind and selected_slug:
        blocked, bridge_files = _bridge_list_files(svc, site_id, selected_kind, selected_slug, actor=actor)
        if not selected_path:
            if blocked is not None:
                return blocked
            if bridge_files is not None:
                files = bridge_files
                file_source = "bridge"
            else:
                listed = svc.list_files(site_id, selected_kind, selected_slug, actor=actor)
                blocked = file_block(site_id, listed)
                if blocked is not None:
                    return blocked
                if listed.ok:
                    files = list((listed.data or {}).get("files") or [])
                    ssh = bool((listed.data or {}).get("ssh"))
                    file_source = "sftp" if ssh else "mock"
                else:
                    file_error = listed.message
        elif blocked is None:
            if bridge_files is not None:
                files = bridge_files
                file_source = file_source or "bridge"
            else:
                listed = svc.list_files(site_id, selected_kind, selected_slug, actor=actor)
                if listed.ok:
                    files = list((listed.data or {}).get("files") or [])
                    ssh = ssh or bool((listed.data or {}).get("ssh"))
                    file_source = file_source or ("sftp" if ssh else "mock")
    if selected_kind and selected_slug and selected_path and draft is None:
        blocked, bridge_content = _bridge_read_file(
            svc, site_id, selected_kind, selected_slug, selected_path
        )
        if blocked is not None:
            return blocked
        if bridge_content is not None:
            content = bridge_content
            file_source = "bridge"
        else:
            loaded = svc.read_file(
                site_id,
                selected_kind,
                selected_slug,
                selected_path,
                actor=actor,
                admin_only=True,
            )
            blocked = file_block(site_id, loaded)
            if blocked is not None:
                return blocked
            if loaded.ok:
                content = str((loaded.data or {}).get("content") or "")
                ssh = bool((loaded.data or {}).get("ssh"))
                file_source = "sftp" if ssh else "mock"
            else:
                file_error = loaded.message
    if selected_kind and selected_slug and search_query:
        blocked, search_matches, search_source = _search_files(
            svc, site_id, selected_kind, selected_slug, search_query, actor=actor
        )
        if blocked is not None:
            return blocked
    from ecom_ops.runtime_env import staging_first_required

    is_production_site = bool(site and site.get("environment") == "production")
    return render_template(
        "wp_files.html",
        **_dashboard_context(
            site=site,
            kind=selected_kind,
            slug=selected_slug,
            relative_path=selected_path,
            slugs=slugs,
            files=files,
            content=content,
            plan=plan,
            notice=notice,
            file_error=file_error,
            ssh=ssh,
            file_source=file_source,
            search_query=search_query,
            search_matches=search_matches,
            search_source=search_source,
            can_edit=can_edit(site),
            can_admin=bool(file_admin() and g.actor.get("is_oscar")),
            is_production_site=is_production_site,
            staging_first_required=staging_first_required(),
            error=None if shown.ok else shown.message,
        ),
    )


def _render_file_plan(site_id: str, plan_id: str, *, notice: str = "", error_class: str = ""):
    if not PLAN_ID_RE.fullmatch(plan_id):
        return Response("Okänd plan", 404)
    if not (file_admin() and g.actor.get("is_oscar")):
        return Response("Saknar behörighet", 403)
    svc = wp_service()
    shown = svc.show_site(site_id, actor=g.actor["name"])
    if is_denied(shown):
        return Response("Saknar behörighet", 403)
    if not shown.ok and (shown.data or {}).get("error_class") == "UnknownSite":
        return Response("Okänd webbplats", 404)
    review = svc.review_file_plan(site_id, plan_id, actor=g.actor["name"])
    if not review.ok:
        return Response("Okänd plan", 404)
    plan = dict((review.data or {}).get("plan") or {})
    diff = str((review.data or {}).get("diff") or "")
    return render_template(
        "wp_file_plan.html",
        **_dashboard_context(
            site=(shown.data or {}).get("site"),
            plan=plan,
            diff=diff,
            notice=notice,
            error_class=error_class,
            executed=False,
        ),
    )


def _post_file_deploy(site_id: str):
    if not (file_admin() and g.actor.get("is_oscar")):
        return Response("Saknar behörighet", 403)
    plan_id = request.form.get("plan_id") or ""
    if not PLAN_ID_RE.fullmatch(plan_id):
        return Response("Okänd plan", 404)
    svc = wp_service()
    review = svc.review_file_plan(site_id, plan_id, actor=g.actor["name"])
    if not review.ok:
        return Response("Okänd plan", 404)
    plan = dict((review.data or {}).get("plan") or {})
    before = request.form.get("before_digest") or ""
    after = request.form.get("after_digest") or ""
    environment = request.form.get("environment") or ""
    relative = request.form.get("path") or ""
    if (
        before != str(plan.get("before_digest") or "")
        or after != str(plan.get("after_digest") or "")
        or environment != str(plan.get("environment") or "")
        or relative != str(plan.get("relative_path") or "")
        or environment == ""
    ):
        return _render_file_plan(site_id, plan_id, error_class="DigestMismatch")
    result = svc.deploy_file_production(site_id, plan_id, actor=g.actor["name"])
    error_class = str((result.data or {}).get("error_class") or "BackupNotVerified")
    return _render_file_plan(site_id, plan_id, notice="blocked", error_class=error_class)


def register_files_routes(app: Flask) -> None:
    @app.route("/wp/<site_id>/files")
    @_auth_required
    def wp_files(site_id: str):
        return _render_files(site_id)

    @app.route("/wp/<site_id>/files/propose", methods=["POST"])
    @_auth_required
    def wp_file_propose(site_id: str):
        kind = request.form.get("kind") or ""
        slug = request.form.get("slug") or ""
        relative = request.form.get("path") or ""
        content = request.form.get("content") or ""
        svc = wp_service()
        result = svc.propose_file(
            site_id,
            kind,
            slug,
            relative,
            content,
            actor=g.actor["name"],
        )
        blocked = file_block(site_id, result)
        if blocked is not None:
            return blocked
        if not result.ok:
            _flash(result.message, "error")
            return redirect(_files_location(site_id, kind, slug, relative, err=result.message))
        plan = str(((result.data or {}).get("plan") or {}).get("id") or "")
        if PLAN_ID_RE.fullmatch(plan):
            from ecom_ops.wp_ops.file_plans import FilePayloadStore

            FilePayloadStore(svc.data_dir).write(plan, content, "")
        return _render_files(
            site_id,
            kind=kind,
            slug=slug,
            relative=relative,
            draft=scrub_posted(site_id, content),
            plan=plan if PLAN_ID_RE.fullmatch(plan) else "",
            notice="proposed",
        )

    @app.route("/wp/<site_id>/files/apply", methods=["POST"])
    @_auth_required
    def wp_file_apply(site_id: str):
        kind = request.form.get("kind") or ""
        slug = request.form.get("slug") or ""
        relative = request.form.get("path") or ""
        plan = (request.form.get("plan_id") or "").strip()
        svc = wp_service()
        apply_content = request.form.get("content") or ""
        if PLAN_ID_RE.fullmatch(plan):
            from ecom_ops.wp_ops.file_paths import TransportError
            from ecom_ops.wp_ops.file_plans import FilePayloadStore

            try:
                payload = FilePayloadStore(svc.data_dir).read(plan)
                apply_content = payload["new_text"]
            except TransportError:
                pass
        result = svc.apply_file(
            site_id,
            plan,
            apply_content,
            actor=g.actor["name"],
        )
        blocked = file_block(site_id, result)
        if blocked is not None:
            return blocked
        if result.ok and PLAN_ID_RE.fullmatch(plan):
            from ecom_ops.wp_ops.file_plans import FilePayloadStore

            FilePayloadStore(svc.data_dir).delete(plan)
            return redirect(
                _files_location(site_id, kind, slug, relative, plan=plan, notice="applied")
            )
        _flash(result.message, "error")
        return redirect(_files_location(site_id, kind, slug, relative, err=result.message))

    @app.route("/wp/<site_id>/files/plan/<plan_id>")
    @_auth_required
    def wp_file_plan(site_id: str, plan_id: str):
        return _render_file_plan(site_id, plan_id)

    @app.route("/wp/<site_id>/files/deploy", methods=["POST"])
    @_auth_required
    def wp_file_deploy(site_id: str):
        return _post_file_deploy(site_id)
