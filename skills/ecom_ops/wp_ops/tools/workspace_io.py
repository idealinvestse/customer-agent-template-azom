"""Shared editor-site authorization and workspace JSON upsert helpers for WP agent tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.models import Site, WpOpsResult
from ecom_ops.wp_ops.review_workspace import ReviewError, workspace_root


def authorize_editor_site(
    service: Any,
    site_id: str,
    actor: str,
    *,
    write: bool = False,
    extra_permission: Permission | None = None,
    action: str = "wp_ops_file_edit",
) -> tuple[Any, Site | None, WpOpsResult | None]:
    """Resolve ``FileEditor`` + ``Site`` and enforce optional extra RBAC permission."""
    editor = service._file_editor()
    site_obj, denied = editor._site(site_id, actor, write=write)
    if denied is not None:
        return editor, None, denied
    if extra_permission is not None and site_obj is not None:
        extra_denied = editor.need(actor, extra_permission, site=site_obj, action=action)
        if extra_denied is not None:
            return editor, None, extra_denied
    return editor, site_obj, None


def read_workspace_json(
    ops: Any,
    data_dir: Path,
    site_id: str,
    plan_id: str,
    filename: str,
    *,
    actor: str,
) -> tuple[bool, str, dict[str, Any], WpOpsResult | None]:
    """Read an optional JSON file in ``work/<filename>`` via ``ReviewPlans``.

    Returns ``(exists, raw_text, parsed_dict, error_result)``. A missing file
    returns ``(False, "", {}, None)``; any other error returns ``error_result``.
    """
    read_res = ops.workspace_read_file(site_id, plan_id, filename, actor=actor)
    if not read_res.ok:
        err_cls = (read_res.data or {}).get("error_class")
        if err_cls == "FileMissing":
            return False, "", {}, None
        return False, "", {}, read_res
    existing_raw = ""
    existing_data: dict[str, Any] = {}
    try:
        ws_file = workspace_root(data_dir, site_id, plan_id) / "work" / filename
        existing_raw = ws_file.read_text(encoding="utf-8")
        parsed = json.loads(existing_raw)
        if isinstance(parsed, dict):
            existing_data = parsed
    except (ReviewError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        existing_data = {}
    return True, existing_raw, existing_data, None


def upsert_workspace_json(
    ops: Any,
    data_dir: Path,
    site_id: str,
    plan_id: str,
    filename: str,
    new_json: str,
    *,
    actor: str,
    existing_state: tuple[bool, str] | None = None,
) -> WpOpsResult:
    """Create, patch, or refresh ``work/<filename>`` with ``new_json``."""
    if existing_state is None:
        file_exists, existing_raw, _parsed, read_err = read_workspace_json(
            ops, data_dir, site_id, plan_id, filename, actor=actor
        )
        if read_err is not None:
            return read_err
    else:
        file_exists, existing_raw = existing_state

    if file_exists:
        if new_json == existing_raw:
            return ops.refresh(site_id, plan_id, actor=actor)
        return ops.patch_file(site_id, plan_id, filename, existing_raw, new_json, actor=actor)
    return ops.create_file(site_id, plan_id, filename, new_json, actor=actor)


def safe_sandbox_preview_url(site_id: str, plan_id: str) -> str | None:
    try:
        from ecom_ops.bot import dashboard_links

        fn = getattr(dashboard_links, "sandbox_preview_url", None)
        if callable(fn):
            val = fn(site_id, plan_id)
            return str(val) if isinstance(val, str) and val else None
    except Exception:
        return None
    return None


def resolve_sandbox_preview_meta(
    data_dir: Path,
    site_id: str,
    plan_id: str,
    pdata: dict[str, Any],
) -> tuple[str | None, str | None, bool]:
    preview_html_ready = bool(pdata.get("preview_html_ready"))
    if not preview_html_ready:
        try:
            phtml = workspace_root(data_dir, site_id, plan_id) / "artifacts" / "preview.html"
            if phtml.is_file() and not phtml.is_symlink():
                preview_html_ready = True
        except ReviewError:
            pass
    raw_preview_path = pdata.get("preview_path")
    preview_path = (
        raw_preview_path
        if isinstance(raw_preview_path, str) and raw_preview_path.startswith("/wp/")
        else (f"/wp/{site_id}/reviews/{plan_id}/preview" if preview_html_ready else None)
    )
    raw_preview_url = pdata.get("preview_url")
    preview_url = (
        raw_preview_url
        if isinstance(raw_preview_url, str) and raw_preview_url
        else (
            safe_sandbox_preview_url(site_id, plan_id)
            if (preview_html_ready or preview_path is not None)
            else None
        )
    )
    return preview_path, preview_url, preview_html_ready


def staging_push_readiness(
    service: Any,
    site_obj: Site | None,
    *,
    site_lookup: Any = None,
) -> dict[str, Any]:
    """Return zero-network staging push readiness truth for ``site_obj``."""
    from ecom_ops.integrations.wp.bridge_client import (
        bridge_client_for_site,
        bridge_enabled,
        bridge_secret_env_name,
    )
    from ecom_ops.runtime_env import staging_deploy_enabled
    from ecom_ops.wp_ops.config import is_mock_mode
    from ecom_ops.wp_ops.registry import load_sites, site_by_id

    if site_obj is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": staging_deploy_enabled(),
            "staging_mirror_state": "unknown",
            "staging_site_id": "",
            "staging_url": "",
            "missing_reason": "unknown_site",
        }
    mock_mode = is_mock_mode()
    env = str(getattr(site_obj, "environment", "") or "").strip().lower()
    stg_obj: Site | None = None
    if env == "staging":
        stg_obj = site_obj
    elif env == "production" and getattr(site_obj, "staging_site_id", ""):
        stg_id_ref = str(site_obj.staging_site_id)
        if callable(site_lookup):
            try:
                cand = site_lookup(stg_id_ref)
                if cand is not None and str(getattr(cand, "environment", "") or "").strip().lower() == "staging":
                    stg_obj = cand
            except Exception:
                stg_obj = None
        if stg_obj is None:
            try:
                sites = load_sites(
                    getattr(service, "registry_path", None),
                    data_dir=getattr(service, "data_dir", None),
                )
                cand = site_by_id(sites, stg_id_ref)
                if cand is not None and str(cand.environment or "").strip().lower() == "staging":
                    stg_obj = cand
            except Exception:
                stg_obj = None

    stg_id = stg_obj.id if stg_obj is not None else ""
    stg_url = str(stg_obj.canonical_url or "") if stg_obj is not None else ""
    deploy_flag = True if mock_mode else staging_deploy_enabled()

    if mock_mode:
        paired = stg_obj is not None
        return {
            "staging_ready": paired,
            "staging_deploy_enabled": True,
            "staging_mirror_state": "mock" if paired else "unpaired",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "" if paired else "unpaired",
        }

    if stg_obj is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unpaired",
            "staging_site_id": "",
            "staging_url": "",
            "missing_reason": "unpaired",
        }

    if not bridge_enabled():
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unprovisioned",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "bridge_disabled",
        }

    stg_bc = bridge_client_for_site(stg_obj)
    if stg_bc is None:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": deploy_flag,
            "staging_mirror_state": "unprovisioned",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": f"missing_staging_bridge_secret:{bridge_secret_env_name(stg_obj.id)}",
        }

    if not deploy_flag:
        return {
            "staging_ready": False,
            "staging_deploy_enabled": False,
            "staging_mirror_state": "configured",
            "staging_site_id": stg_id,
            "staging_url": stg_url,
            "missing_reason": "staging_deploy_disabled",
        }

    return {
        "staging_ready": True,
        "staging_deploy_enabled": True,
        "staging_mirror_state": "configured",
        "staging_site_id": stg_id,
        "staging_url": stg_url,
        "missing_reason": "",
    }


__all__ = [
    "authorize_editor_site",
    "read_workspace_json",
    "resolve_sandbox_preview_meta",
    "safe_sandbox_preview_url",
    "staging_push_readiness",
    "upsert_workspace_json",
]
