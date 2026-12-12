"""Change history, per-change snapshot verification, rollback, and Bridge ops routes."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import Flask, Response, g, jsonify, redirect, render_template, request, url_for

from auth import _auth_required
from support import _dashboard_context, _flash, _flash_q, _fmt_dt, _safe_exc_text

from .common import (
    CHANGE_ID_RE,
    SITE_ID_RE,
    can_drill,
    can_read_wp,
    can_restore,
    can_save_ssh,
    file_admin,
    file_block,
    is_denied,
    wp_service,
)

_log = logging.getLogger("azom.dashboard.wp.changes")

BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_SEMVER_PREFIX_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")
_REQUIRES_WP_RE = re.compile(r"^\s*\*\s*Requires at least:\s*([^\s]+)", re.MULTILINE)
_REQUIRES_PHP_RE = re.compile(r"^\s*\*\s*Requires PHP:\s*([^\s]+)", re.MULTILINE)
_BRIDGE_PKG_CACHE: dict[str, Any] = {"sig": None, "info": None}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _repo_bin_dir() -> Path:
    return _repo_root() / "bin"


def _bridge_plugin_dir() -> Path:
    return _repo_root() / "wordpress-plugin" / "azom-ops-bridge"


def _read_plugin_headers() -> tuple[str, str]:
    main_php = _bridge_plugin_dir() / "azom-ops-bridge.php"
    if not main_php.is_file():
        return "6.4", "8.1"
    try:
        text = main_php.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _log.debug("Failed reading bridge plugin headers: %s", type(exc).__name__)
        return "6.4", "8.1"
    wp_m = _REQUIRES_WP_RE.search(text)
    php_m = _REQUIRES_PHP_RE.search(text)
    return (
        wp_m.group(1).strip() if wp_m else "6.4",
        php_m.group(1).strip() if php_m else "8.1",
    )


def _bridge_source_mtime_sig() -> tuple[tuple[str, int, int], ...] | None:
    builder_path = _repo_bin_dir() / "build-wp-bridge-plugin.py"
    plugin_dir = _bridge_plugin_dir()
    if not builder_path.is_file() or not plugin_dir.is_dir():
        return None
    entries: list[tuple[str, int, int]] = []
    try:
        st = builder_path.stat()
        entries.append(("bin/build-wp-bridge-plugin.py", st.st_mtime_ns, st.st_size))
        for path in sorted(plugin_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.name.startswith("."):
                continue
            pst = path.stat()
            entries.append((path.relative_to(plugin_dir).as_posix(), pst.st_mtime_ns, pst.st_size))
    except OSError:
        return None
    return tuple(entries)


def _load_bridge_builder() -> Any | None:
    builder_path = _repo_bin_dir() / "build-wp-bridge-plugin.py"
    if not builder_path.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_wp_bridge_plugin", builder_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_DEFAULT_LOAD_BRIDGE_BUILDER = _load_bridge_builder


def bridge_package_info() -> dict[str, Any]:
    """Return metadata for the packaged ``azom-ops-bridge`` plugin ZIP (cached by source mtime)."""
    fallback_ver = expected_bridge_version()
    req_wp, req_php = _read_plugin_headers()
    use_cache = _load_bridge_builder is _DEFAULT_LOAD_BRIDGE_BUILDER
    sig = _bridge_source_mtime_sig() if use_cache else None
    if use_cache and sig is not None and _BRIDGE_PKG_CACHE.get("sig") == sig:
        cached = _BRIDGE_PKG_CACHE.get("info")
        if isinstance(cached, dict):
            return dict(cached)

    unavailable = {
        "available": False,
        "version": fallback_ver,
        "schema_version": 2,
        "filename": "azom-ops-bridge.zip",
        "versioned_filename": f"azom-ops-bridge-{fallback_ver}.zip",
        "bytes": 0,
        "size_kb": 0.0,
        "sha256": "",
        "manifest_sha256": "",
        "php_files": 0,
        "file_count": 0,
        "requires_wp": req_wp,
        "requires_php": req_php,
    }
    mod = _load_bridge_builder()
    if mod is None:
        return unavailable

    raw_bytes: bytes | None = None
    report: dict[str, Any] | None = None
    try:
        pkg_meta_fn = getattr(mod, "package_metadata", None)
        if callable(pkg_meta_fn):
            candidate = pkg_meta_fn()
            if isinstance(candidate, dict):
                report = dict(candidate)
        if report is None:
            raw_bytes, built = mod.build_plugin_zip_bytes()
            report = dict(built) if isinstance(built, dict) else {}
    except Exception as exc:
        _log.warning("bridge_package_info build failed: %s", type(exc).__name__)
        return unavailable

    ver = str(report.get("version") or fallback_ver).strip() or fallback_ver
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "", ver) or "2.1.0"
    num_bytes = int(report.get("bytes") or (len(raw_bytes) if raw_bytes is not None else 0))
    size_kb = (
        float(report["size_kb"])
        if report.get("size_kb") is not None
        else round(num_bytes / 1024, 1)
    )
    files_list = report.get("files") if isinstance(report.get("files"), list) else []
    file_count = (
        int(report["file_count"])
        if report.get("file_count") is not None
        else len(files_list)
    )
    sha256 = str(report.get("sha256") or "")
    if not sha256 and raw_bytes is not None:
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
    available = bool(report.get("available", report.get("ok", num_bytes > 0)))
    info = {
        "available": available,
        "version": safe_ver,
        "schema_version": int(report.get("schema_version") or 2),
        "filename": str(report.get("filename") or "azom-ops-bridge.zip"),
        "versioned_filename": str(
            report.get("versioned_filename") or f"azom-ops-bridge-{safe_ver}.zip"
        ),
        "bytes": num_bytes,
        "size_kb": size_kb,
        "sha256": sha256,
        "manifest_sha256": str(report.get("manifest_sha256") or ""),
        "php_files": int(report.get("php_files") or 0),
        "file_count": file_count,
        "requires_wp": str(report.get("requires_wp") or req_wp),
        "requires_php": str(report.get("requires_php") or req_php),
    }
    if use_cache and sig is not None:
        _BRIDGE_PKG_CACHE["sig"] = sig
        _BRIDGE_PKG_CACHE["info"] = info
    return dict(info)


def _build_zip_download_response(versioned: bool = False) -> Response:
    mod = _load_bridge_builder()
    if mod is None:
        return Response("Pluginpaket saknas i denna installation.", 503)
    try:
        raw, meta = mod.build_plugin_zip_bytes()
    except Exception as exc:
        _log.warning("build_plugin_zip_bytes failed: %s", type(exc).__name__)
        return Response("Kunde inte bygga pluginpaket.", 503)
    meta_dict = meta if isinstance(meta, dict) else {}
    raw_ver = str(meta_dict.get("version") or expected_bridge_version()).strip()
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "", raw_ver) or "2.1.0"
    sha256 = str(meta_dict.get("sha256") or "") or hashlib.sha256(raw).hexdigest()
    filename = f"azom-ops-bridge-{safe_ver}.zip" if versioned else "azom-ops-bridge.zip"
    return Response(
        raw,
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(raw)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Azom-Bridge-Version": safe_ver,
            "X-Azom-Bridge-SHA256": sha256,
            "ETag": f'"{sha256}"',
        },
    )


def expected_bridge_version() -> str:
    """Return packaged ``azom-ops-bridge`` version from ``bin/build-wp-bridge-plugin.py``."""
    try:
        mod = _load_bridge_builder()
        fn = getattr(mod, "expected_bridge_version", None) if mod is not None else None
        if callable(fn):
            ver = str(fn() or "").strip()
            if ver and ver != "0.0.0":
                return ver
    except Exception as exc:
        _log.debug("expected_bridge_version builder fallback: %s", type(exc).__name__)
    main_php = (
        Path(__file__).resolve().parents[3]
        / "wordpress-plugin"
        / "azom-ops-bridge"
        / "azom-ops-bridge.php"
    )
    if main_php.is_file():
        match = re.search(
            r"define\s*\(\s*['\"]AZOM_OPS_BRIDGE_VERSION['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
            main_php.read_text(encoding="utf-8"),
        )
        if match:
            return match.group(1).strip()
    return "2.1.0"


def _parse_version_tuple(version: Any) -> tuple[int, ...] | None:
    text = str(version or "").strip()
    if not text:
        return None
    match = _SEMVER_PREFIX_RE.match(text)
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def bridge_version_drifted(live_version: Any, expected_version: Any) -> bool:
    """Return True when a known live/cached Bridge version is strictly older than expected."""
    live = _parse_version_tuple(live_version)
    expected = _parse_version_tuple(expected_version)
    if live is None or expected is None:
        return False
    width = max(len(live), len(expected))
    return live + (0,) * (width - len(live)) < expected + (0,) * (width - len(expected))


def _load_cached_site_payload(data_dir: Path, filename: str, key: str, site_id: str) -> dict[str, Any]:
    from ecom_ops.wp_ops.config import is_mock_mode

    path = data_dir / filename
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        row = raw.get(site_id) if isinstance(raw, dict) else None
        if not isinstance(row, dict):
            return {}
        if "mock_mode" in row and key in row and isinstance(row.get(key), dict):
            if bool(row.get("mock_mode")) != bool(is_mock_mode()):
                return {}
            return dict(row[key])
        return row if key == "health" else {}
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        _log.warning("Failed loading cached site payload %s: %s", filename, type(exc).__name__)
        return {}


def _save_cached_site_payload(
    data_dir: Path, filename: str, key: str, site_id: str, payload: dict[str, Any]
) -> None:
    from ecom_ops.wp_ops.config import is_mock_mode
    from ecom_ops.wp_ops.locks import advisory_file_lock
    from ecom_ops.wp_ops.ssh_settings import atomic_write_text

    path = data_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with advisory_file_lock(path.with_suffix(".json.lock"), mode=0o600):
        existing: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                _log.warning("Resetting corrupt cache %s: %s", filename, type(exc).__name__)
                existing = {}
        existing[site_id] = {
            "mock_mode": bool(is_mock_mode()),
            "checked_at": datetime.now(UTC).isoformat(),
            key: payload,
        }
        atomic_write_text(path, json.dumps(existing, indent=2, ensure_ascii=False))


def _load_cached_bridge_health(data_dir: Path, site_id: str) -> dict[str, Any]:
    return _load_cached_site_payload(data_dir, "wp_bridge_health.json", "health", site_id)


def _save_cached_bridge_health(data_dir: Path, site_id: str, health: dict[str, Any]) -> None:
    _save_cached_site_payload(data_dir, "wp_bridge_health.json", "health", site_id, health)


def _load_cached_bridge_diagnostics(data_dir: Path, site_id: str) -> dict[str, Any]:
    return _load_cached_site_payload(
        data_dir, "wp_bridge_diagnostics.json", "diagnostics", site_id
    )


def _save_cached_bridge_diagnostics(
    data_dir: Path, site_id: str, diagnostics: dict[str, Any]
) -> None:
    _save_cached_site_payload(
        data_dir, "wp_bridge_diagnostics.json", "diagnostics", site_id, diagnostics
    )


def _load_cached_bridge_canary(data_dir: Path, site_id: str) -> dict[str, Any]:
    return _load_cached_site_payload(data_dir, "wp_bridge_canary.json", "canary", site_id)


def _save_cached_bridge_canary(data_dir: Path, site_id: str, canary: dict[str, Any]) -> None:
    _save_cached_site_payload(data_dir, "wp_bridge_canary.json", "canary", site_id, canary)


def _bridge_version_context(
    bridge_health: dict[str, Any], *, live_version_override: str = ""
) -> dict[str, Any]:
    expected = expected_bridge_version()
    live_ver = str(
        live_version_override or (bridge_health or {}).get("bridge_version") or ""
    ).strip()
    return {
        "expected_bridge_version": expected,
        "bridge_version": live_ver,
        "bridge_version_drift": bridge_version_drifted(live_ver, expected),
        "vault_in_uploads": bool((bridge_health or {}).get("vault_in_uploads")),
    }


def _safe_next_url(site_id: str, raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text or any(ch in text for ch in ("\r", "\n", "\\")):
        return None
    if not text.startswith("/") or text.startswith("//"):
        return None
    allowed_prefixes = (f"/wp/{site_id}",)
    if not any(text == p or text.startswith((f"{p}/", f"{p}?")) for p in allowed_prefixes):
        return None
    return text


def _site_fe_plans(svc: Any, site_id: str) -> list[dict[str, Any]]:
    try:
        state = svc.store.load()
    except Exception as exc:
        _log.warning("Failed loading file_edits state for %s: %s", site_id, type(exc).__name__)
        return []
    rows = [
        row
        for row in (state.get("file_edits") or [])
        if isinstance(row, dict) and row.get("site_id") == site_id
    ]
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows[:20]


def _posture_summary(site_id: str, svc: Any, actor: str) -> dict[str, Any]:
    from ecom_ops.integrations.wp.bridge_client import bridge_enabled, bridge_secret_env_name
    from ecom_ops.integrations.wp.sftp_deploy_transport import deploy_ssh_enabled
    from ecom_ops.runtime_env import env_flag
    from ecom_ops.wp_ops.config import is_mock_mode, ssh_files_enabled
    from ecom_ops.wp_ops.deploy_orchestrator import live_deploy_enabled
    from ecom_ops.wp_ops.registry import load_sites, site_by_id
    from ecom_ops.wp_ops.ssh_settings import describe_deploy_ssh

    bridge_secret_present = False
    deploy_ssh: dict[str, Any] = {}
    try:
        site = site_by_id(load_sites(svc.registry_path, data_dir=svc.data_dir), site_id)
    except Exception as exc:
        _log.warning("Posture site lookup failed for %s: %s", site_id, type(exc).__name__)
        site = None
    if site is not None:
        import os

        env_name = bridge_secret_env_name(site.id)
        bridge_secret_present = len(os.environ.get(env_name, "").strip()) >= 32
        deploy_ssh = describe_deploy_ssh(site, svc.data_dir, include_paths=file_admin())
    return {
        "mock_mode": is_mock_mode(),
        "read_ssh_enabled": ssh_files_enabled(),
        "deploy_ssh_enabled": deploy_ssh_enabled(),
        "bridge_enabled": bridge_enabled(),
        "bridge_secret_present": bridge_secret_present,
        "live_deploy_enabled": live_deploy_enabled(),
        "restore_enabled": env_flag("AZOM_WP_RESTORE_ENABLED"),
        "kill_switch_active": env_flag("AZOM_WP_DEPLOY_KILL"),
        "deploy_ssh": deploy_ssh,
        "actor": actor,
    }


def _redirect_changes(
    site_id: str, *, ok: bool, message: str, batch_id: str | None = None
):
    _flash(message, "ok" if ok else "error")
    frag = _flash_q(message) if ok else _flash_q(err=message)
    base = url_for("wp_changes", site_id=site_id)
    if batch_id:
        return redirect(f"{base}?batch_id={batch_id}&{frag}")
    return redirect(f"{base}?{frag}")


def _redirect_change_detail(site_id: str, change_id: str, *, ok: bool, message: str):
    _flash(message, "ok" if ok else "error")
    frag = _flash_q(message) if ok else _flash_q(err=message)
    return redirect(url_for("wp_change_detail", site_id=site_id, change_id=change_id) + f"?{frag}")


def _list_changes_with_batch(
    svc: Any,
    site_id: str,
    *,
    actor: str,
    category: str | None,
    status: str | None,
    batch_id: str | None,
    limit: int = 50,
) -> tuple[Any, list[dict[str, Any]]]:
    params = inspect.signature(svc.list_changes).parameters
    if batch_id and "batch_id" in params:
        listed = svc.list_changes(
            site_id,
            actor=actor,
            category=category,
            status=status,
            batch_id=batch_id,
            limit=limit,
        )
        return listed, list((listed.data or {}).get("changes") or [])

    listed = svc.list_changes(
        site_id,
        actor=actor,
        category=category,
        status=status,
        limit=200 if batch_id else limit,
    )
    if is_denied(listed):
        return listed, []

    if not batch_id:
        return listed, list((listed.data or {}).get("changes") or [])

    try:
        from ecom_ops.wp_ops.change_ledger import ChangeLedger

        ledger = ChangeLedger(data_dir=svc.data_dir)
        l_params = inspect.signature(ledger.list_changes).parameters
        if "batch_id" in l_params:
            rows = ledger.list_changes(
                site_id,
                category=category,
                status=status,
                batch_id=batch_id,
                limit=limit,
            )
            return listed, list(rows)
    except Exception as exc:
        _log.warning("ChangeLedger batch lookup failed for %s: %s", site_id, type(exc).__name__)

    raw_rows = list((listed.data or {}).get("changes") or [])
    filtered = [
        r
        for r in raw_rows
        if isinstance(r, dict)
        and (
            str(r.get("batch_id") or "") == batch_id
            or str((r.get("metadata") or {}).get("batch_id") or "") == batch_id
        )
    ]
    return listed, filtered[:limit]


def _preview_batch_rollback_safe(
    data_dir: Path,
    site_id: str,
    batch_id: str,
    *,
    actor: str,
    fallback_changes: list[dict[str, Any]],
) -> dict[str, Any]:
    try:
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        rsvc = ChangeRollbackService(data_dir=data_dir)
        fn = getattr(rsvc, "preview_batch_rollback", None)
        if callable(fn):
            res = fn(site_id, batch_id, actor=actor)
            if isinstance(res, dict):
                return res
    except Exception as exc:
        _log.warning("preview_batch_rollback failed for %s/%s: %s", site_id, batch_id, type(exc).__name__)
    rollbackable = [
        c
        for c in fallback_changes
        if c.get("snapshot_verified")
        and c.get("status") != "rolled_back"
        and not c.get("rolled_back_by")
    ]
    return {
        "ok": True,
        "site_id": site_id,
        "batch_id": batch_id,
        "total_changes": len(fallback_changes),
        "rollbackable_count": len(rollbackable),
        "can_rollback": bool(rollbackable),
    }


def _redirect_next_or_changes(site_id: str, *, ok: bool, message: str):
    next_url = _safe_next_url(site_id, request.form.get("next_url"))
    if next_url:
        _flash(message, "ok" if ok else "error")
        frag = _flash_q(message) if ok else _flash_q(err=message)
        sep = "&" if "?" in next_url else "?"
        return redirect(f"{next_url}{sep}{frag}")
    return _redirect_changes(site_id, ok=ok, message=message)


def _unwrap_diag_result(res: Any, *, key: str | None = None) -> dict[str, Any]:
    if res is None:
        return {"ok": False, "error": "Ej tillgänglig i denna version."}
    if isinstance(res, dict):
        return dict(res)
    data = dict(getattr(res, "data", None) or {})
    if not getattr(res, "ok", False):
        return {
            "ok": False,
            "error": str(getattr(res, "message", "") or "Diagnostik misslyckades."),
            "error_class": data.get("error_class") or "",
        }
    if key and isinstance(data.get(key), dict):
        payload = dict(data[key])
        payload.setdefault("ok", True)
        return payload
    data.setdefault("ok", True)
    return data


def _collect_bridge_diagnostics(svc: Any, site_id: str, *, actor: str) -> tuple[Response | None, dict[str, Any]]:
    sections: dict[str, Any] = {}
    calls: list[tuple[str, str, str | None]] = [
        ("woo_config", "bridge_woo_config", "woo_config"),
        ("woo_diagnostics", "bridge_woo_diagnostics", "woo_diagnostics"),
        ("performance", "bridge_performance_diagnostics", "performance"),
        ("cron", "bridge_cron_status", "cron"),
        ("security_audit", "bridge_security_audit", "security_audit"),
        ("log_summary", "bridge_log_summary", "log_summary"),
        ("seo_diagnostics", "bridge_seo_diagnostics", "seo_diagnostics"),
    ]
    for section_key, method_name, inner_key in calls:
        fn = getattr(svc, method_name, None)
        if callable(fn):
            res = fn(site_id, actor=actor)
            if is_denied(res):
                return Response("Saknar behörighet", 403), {}
            if not getattr(res, "ok", True) and (getattr(res, "data", None) or {}).get("error_class") == "UnknownSite":
                return Response("Okänd webbplats", 404), {}
            sections[section_key] = _unwrap_diag_result(res, key=inner_key)
            continue

        # Fallback for seo_diagnostics if not yet wrapped on WpOpsService
        if section_key == "seo_diagnostics":
            try:
                from ecom_ops.wp_ops.registry import load_sites, site_by_id

                site = site_by_id(load_sites(svc.registry_path, data_dir=svc.data_dir), site_id)
                client = svc._bridge_client_for_site(site) if site is not None else None
                seo_fn = getattr(client, "seo_diagnostics", None) if client is not None else None
                if callable(seo_fn):
                    raw_seo = seo_fn()
                    sections[section_key] = (
                        dict(raw_seo) if isinstance(raw_seo, dict) else {"ok": True, "data": raw_seo}
                    )
                    continue
            except Exception as exc:
                sections[section_key] = {"ok": False, "error": _safe_exc_text(exc, limit=160)}
                continue
        sections[section_key] = {"ok": False, "error": f"{method_name} saknas."}
    return None, sections


def _render_wp_changes_page(
    svc: Any,
    site_id: str,
    *,
    site: Any,
    actor: str,
    bridge_diagnostics: dict[str, Any] | None = None,
):
    category = (request.args.get("category") or "").strip() or None
    status = (request.args.get("status") or "").strip() or None
    raw_batch = (request.args.get("batch_id") or "").strip()
    batch_id = raw_batch if (raw_batch and BATCH_ID_RE.fullmatch(raw_batch)) else None
    listed, changes = _list_changes_with_batch(
        svc,
        site_id,
        actor=actor,
        category=category,
        status=status,
        batch_id=batch_id,
        limit=50,
    )
    if is_denied(listed):
        return Response("Saknar behörighet", 403)
    for row in changes:
        row["created_at_fmt"] = _fmt_dt(row.get("created_at"))
    batch_preview = (
        _preview_batch_rollback_safe(
            svc.data_dir,
            site_id,
            batch_id,
            actor=actor,
            fallback_changes=changes,
        )
        if batch_id
        else {}
    )
    fe_plans = _site_fe_plans(svc, site_id)
    for fp in fe_plans:
        fp["created_at_fmt"] = _fmt_dt(fp.get("created_at"))
    is_oscar_admin = bool(can_restore() and g.actor.get("is_oscar"))
    posture = _posture_summary(site_id, svc, actor)
    bridge_health = _load_cached_bridge_health(svc.data_dir, site_id)
    version_ctx = _bridge_version_context(bridge_health)
    diagnostics = (
        bridge_diagnostics
        if bridge_diagnostics is not None
        else _load_cached_bridge_diagnostics(svc.data_dir, site_id)
    )
    bridge_canary = _load_cached_bridge_canary(svc.data_dir, site_id)
    bridge_capabilities: dict[str, Any] = {}
    cap_fn = getattr(svc, "bridge_capabilities", None)
    if callable(cap_fn):
        try:
            cap_res = cap_fn(site_id, actor=actor)
            if getattr(cap_res, "ok", False) and isinstance(getattr(cap_res, "data", None), dict):
                bridge_capabilities = dict(cap_res.data.get("capabilities") or cap_res.data or {})
        except Exception as exc:
            _log.warning("bridge_capabilities failed for %s: %s", site_id, type(exc).__name__)
            bridge_capabilities = {}
    bridge_jobs: list[dict[str, Any]] = []
    jobs_fn = getattr(svc, "bridge_job_list", None)
    if callable(jobs_fn):
        try:
            jobs_res = jobs_fn(site_id, actor=actor)
            if getattr(jobs_res, "ok", False) and isinstance(getattr(jobs_res, "data", None), dict):
                raw_jobs = jobs_res.data.get("jobs")
                if isinstance(raw_jobs, dict):
                    raw_jobs = raw_jobs.get("jobs")
                if isinstance(raw_jobs, list):
                    bridge_jobs = [dict(j) for j in raw_jobs[:10] if isinstance(j, dict)]
        except Exception as exc:
            _log.warning("bridge_job_list failed for %s: %s", site_id, type(exc).__name__)
            bridge_jobs = []
    default_canary_csv = ", ".join(list((site or {}).get("canary_paths") or []) or ["/"])
    return render_template(
        "wp_changes.html",
        **_dashboard_context(
            site=site,
            changes=changes,
            fe_plans=fe_plans,
            filter_category=category or "",
            filter_status=status or "",
            filter_batch_id=batch_id or "",
            batch_preview=batch_preview,
            posture=posture,
            bridge_health=bridge_health,
            bridge_diagnostics=diagnostics,
            bridge_canary=bridge_canary,
            bridge_capabilities=bridge_capabilities,
            bridge_jobs=bridge_jobs,
            default_canary_csv=default_canary_csv,
            bridge_pkg=bridge_package_info(),
            **version_ctx,
            can_read=can_read_wp(),
            can_restore=is_oscar_admin,
            can_operate=can_drill(),
            can_admin=file_admin() and bool(g.actor.get("is_oscar")),
        ),
    )


def register_changes_routes(app: Flask) -> None:
    @app.context_processor
    def _inject_wp_site_bridge_context() -> dict[str, Any]:
        if request.endpoint != "wp_site_detail":
            return {}
        site_id = str((request.view_args or {}).get("site_id") or "")
        if not SITE_ID_RE.fullmatch(site_id) or not getattr(g, "actor", None):
            return {}
        try:
            svc = wp_service()
            bridge_health = _load_cached_bridge_health(svc.data_dir, site_id)
            bridge_canary = _load_cached_bridge_canary(svc.data_dir, site_id)
            return {
                "bridge_health": bridge_health,
                "bridge_canary": bridge_canary,
                "bridge_pkg": bridge_package_info(),
                **_bridge_version_context(bridge_health),
                "can_read_wp": can_read_wp(),
                "can_admin": file_admin() and bool(g.actor.get("is_oscar")),
            }
        except Exception as exc:
            _log.warning("WP site bridge context injection failed for %s: %s", site_id, type(exc).__name__)
            return {}

    @app.route("/wp/<site_id>/changes")
    @_auth_required
    def wp_changes(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        svc = wp_service()
        actor = g.actor["name"]
        shown = svc.show_site(site_id, actor=actor)
        blocked = file_block(site_id, shown)
        if blocked is not None:
            return blocked
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        site = (shown.data or {}).get("site")
        return _render_wp_changes_page(svc, site_id, site=site, actor=actor)

    @app.route("/wp/<site_id>/changes/batch/<batch_id>/rollback", methods=["POST"])
    @_auth_required
    def wp_changes_batch_rollback(site_id: str, batch_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not BATCH_ID_RE.fullmatch(str(batch_id or "")):
            return Response("Okänd batch", 404)
        if not (can_restore() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        confirm_batch_id = (request.form.get("confirm_batch_id") or batch_id).strip()
        allow_drift_override = (request.form.get("allow_drift_override") or "") in {"1", "true", "on"}
        from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

        rsvc = ChangeRollbackService(data_dir=wp_service().data_dir)
        fn = getattr(rsvc, "execute_batch_rollback", None)
        if not callable(fn):
            return _redirect_changes(
                site_id,
                ok=False,
                message="Batch-återställning är inte tillgänglig i denna version.",
                batch_id=batch_id,
            )
        batch_kw: dict[str, Any] = {
            "actor": g.actor["name"],
            "confirm_batch_id": confirm_batch_id,
        }
        if allow_drift_override:
            batch_kw["allow_drift_override"] = True
        res = fn(
            site_id,
            batch_id,
            **batch_kw,
        )
        if isinstance(res, dict):
            if res.get("error_class") == "AccessDenied":
                return Response("Saknar behörighet", 403)
            ok = bool(res.get("ok"))
            rolled = res.get("rolled_back_count")
            msg = str(
                res.get("message")
                or (
                    f"Batch {batch_id} återställd ({rolled} ändringar)."
                    if ok and rolled is not None
                    else (f"Batch {batch_id} återställd." if ok else "Batch-återställning misslyckades.")
                )
            )
            return _redirect_changes(site_id, ok=ok, message=msg, batch_id=batch_id)
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        return _redirect_changes(
            site_id,
            ok=bool(getattr(res, "ok", False)),
            message=str(getattr(res, "message", "") or "Batch-återställning klar."),
            batch_id=batch_id,
        )

    @app.route("/wp/<site_id>/changes/<change_id>")
    @_auth_required
    def wp_change_detail(site_id: str, change_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not CHANGE_ID_RE.fullmatch(str(change_id or "")):
            return Response("Okänd ändring", 404)
        svc = wp_service()
        actor = g.actor["name"]
        shown = svc.show_site(site_id, actor=actor)
        blocked = file_block(site_id, shown)
        if blocked is not None:
            return blocked
        site = (shown.data or {}).get("site")
        preview = svc.preview_change_rollback(site_id, change_id, actor=actor)
        if not preview.get("ok"):
            err = preview.get("error_class")
            if err == "AccessDenied":
                return Response("Saknar behörighet", 403)
            return Response("Okänd ändring", 404)
        change = dict(preview["change"])
        change["created_at_fmt"] = _fmt_dt(change.get("created_at"))
        meta = change.get("metadata") if isinstance(change.get("metadata"), dict) else {}
        needs_reconcile = bool(
            change.get("status")
            in {
                "prepared",
                "write_outcome_unknown",
                "verification_pending",
                "verification_failed",
                "rollback_verification_failed",
                "rollback_outcome_unknown",
                "rollback_unverified",
            }
            or meta.get("reconciliation_pending")
            or meta.get("rollback_status")
            in {"rollback_verification_failed", "rollback_outcome_unknown", "rollback_unverified"}
        )
        inspect_info: dict[str, Any] | None = None
        if needs_reconcile:
            try:
                inspect_info = svc.inspect_write_outcome(site_id, change_id, actor=actor)
            except Exception:
                inspect_info = None
        return render_template(
            "wp_change_detail.html",
            **_dashboard_context(
                site=site,
                change=change,
                preview=preview,
                inspect_info=inspect_info,
                needs_reconcile=needs_reconcile,
                can_restore=bool(can_restore() and g.actor.get("is_oscar")),
                can_reconcile=bool(can_save_ssh() and g.actor.get("is_oscar")),
                can_see_diff=bool(preview.get("can_see_diff")),
            ),
        )

    @app.route("/wp/<site_id>/changes/<change_id>/verify", methods=["POST"])
    @_auth_required
    def wp_change_verify(site_id: str, change_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not CHANGE_ID_RE.fullmatch(str(change_id or "")):
            return Response("Okänd ändring", 404)
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        from ecom_ops.wp_ops.change_ledger import ChangeLedger

        res = ChangeLedger(data_dir=wp_service().data_dir).verify_snapshot(site_id, change_id)
        if res.get("verified"):
            return _redirect_change_detail(site_id, change_id, ok=True, message="Snapshot SHA-256 verifierat.")
        return _redirect_change_detail(
            site_id,
            change_id,
            ok=False,
            message=f"Snapshot-verifiering misslyckades ({res.get('error_class') or 'fel'}).",
        )

    @app.route("/wp/<site_id>/changes/<change_id>/rollback", methods=["POST"])
    @_auth_required
    def wp_change_rollback(site_id: str, change_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not CHANGE_ID_RE.fullmatch(str(change_id or "")):
            return Response("Okänd ändring", 404)
        if not (can_restore() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        expected_before = (request.form.get("expected_before_sha256") or "").strip()
        dry_run = (request.form.get("dry_run") or "") in {"1", "true", "on"}
        allow_drift_override = (request.form.get("allow_drift_override") or "") in {"1", "true", "on"}
        rb_kw: dict[str, Any] = {
            "actor": g.actor["name"],
            "expected_before_sha256": expected_before,
            "dry_run": dry_run,
        }
        if allow_drift_override:
            rb_kw["allow_drift_override"] = True
        res = wp_service().execute_change_rollback(
            site_id,
            change_id,
            **rb_kw,
        )
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        return _redirect_change_detail(site_id, change_id, ok=res.ok, message=res.message)

    @app.route("/wp/<site_id>/changes/<change_id>/reconcile", methods=["POST"])
    @_auth_required
    def wp_change_reconcile(site_id: str, change_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not CHANGE_ID_RE.fullmatch(str(change_id or "")):
            return Response("Okänd ändring", 404)
        if not (can_save_ssh() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        manual_resolution = (request.form.get("manual_resolution") or "").strip()
        if manual_resolution and not can_restore():
            return Response("Saknar behörighet", 403)
        res = wp_service().reconcile_write_outcome(
            site_id,
            change_id,
            actor=g.actor["name"],
            manual_resolution=manual_resolution,
        )
        if isinstance(res, dict) and res.get("error_class") == "AccessDenied":
            return Response("Saknar behörighet", 403)
        ok = bool(res.get("ok")) if isinstance(res, dict) else False
        msg = str((res or {}).get("message") or ("Avstämning slutförd." if ok else "Avstämning misslyckades."))
        return _redirect_change_detail(site_id, change_id, ok=ok, message=msg)

    @app.route("/wp/<site_id>/bridge/health", methods=["POST"])
    @_auth_required
    def wp_bridge_health(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        svc = wp_service()
        res = svc.bridge_health(site_id, actor=g.actor["name"])
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        if (res.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        if res.ok:
            health = (res.data or {}).get("health") or {}
            _save_cached_bridge_health(svc.data_dir, site_id, health)
        return _redirect_next_or_changes(site_id, ok=res.ok, message=res.message)

    @app.route("/wp/<site_id>/bridge/diagnostics")
    @_auth_required
    def wp_bridge_diagnostics(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        svc = wp_service()
        actor = g.actor["name"]
        shown = svc.show_site(site_id, actor=actor)
        blocked = file_block(site_id, shown)
        if blocked is not None:
            return blocked
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        err_resp, diagnostics = _collect_bridge_diagnostics(svc, site_id, actor=actor)
        if err_resp is not None:
            return err_resp
        _save_cached_bridge_diagnostics(svc.data_dir, site_id, diagnostics)
        wants_json = (
            request.args.get("format") == "json"
            or (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html)
        )
        if wants_json:
            resp = jsonify({"ok": True, "site_id": site_id, "diagnostics": diagnostics})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        site = (shown.data or {}).get("site")
        return _render_wp_changes_page(
            svc,
            site_id,
            site=site,
            actor=actor,
            bridge_diagnostics=diagnostics,
        )

    @app.route("/wp/<site_id>/bridge/canary", methods=["POST"])
    @_auth_required
    def wp_bridge_canary(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not (can_read_wp() or can_drill()):
            return Response("Saknar behörighet", 403)
        svc = wp_service()
        raw_paths = (request.form.get("canary_paths") or "").strip()
        canary_paths = [
            p.strip()
            for p in raw_paths.split(",")
            if p.strip().startswith("/") and len(p.strip()) <= 120 and not any(c.isspace() for c in p.strip())
        ][:6]
        fn = getattr(svc, "bridge_canary_probe", None)
        if not callable(fn):
            return _redirect_next_or_changes(
                site_id,
                ok=False,
                message="Bridge canary probe är inte tillgänglig.",
            )
        kwargs: dict[str, Any] = {"actor": g.actor["name"]}
        if canary_paths and "canary_paths" in inspect.signature(fn).parameters:
            kwargs["canary_paths"] = canary_paths
        res = fn(site_id, **kwargs)
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        if (res.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        if res.ok:
            raw_data = dict(res.data or {})
            canary_payload = (
                dict(raw_data["canary"])
                if isinstance(raw_data.get("canary"), dict)
                else raw_data
            )
            _save_cached_bridge_canary(svc.data_dir, site_id, canary_payload)
        wants_json = request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html
        if wants_json:
            resp = jsonify({"ok": bool(res.ok), "message": res.message, **(dict(res.data or {}))})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        return _redirect_next_or_changes(site_id, ok=res.ok, message=res.message)

    @app.route("/wp/<site_id>/bridge/gc", methods=["POST"])
    @_auth_required
    def wp_bridge_gc(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        svc = wp_service()
        fn = getattr(svc, "bridge_vault_gc", None)
        if not callable(fn):
            return _redirect_next_or_changes(
                site_id,
                ok=False,
                message="Bridge Vault GC är inte tillgänglig.",
            )
        kwargs: dict[str, Any] = {"actor": g.actor["name"]}
        params = inspect.signature(fn).parameters
        for form_key, param_name in (("max_snapshots", "max_snapshots"), ("max_backup_bytes", "max_backup_bytes")):
            raw_val = (request.form.get(form_key) or "").strip()
            if raw_val and param_name in params:
                try:
                    kwargs[param_name] = max(0, int(raw_val))
                except ValueError:
                    pass
        res = fn(site_id, **kwargs)
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        if (res.data or {}).get("error_class") == "UnknownSite":
            return Response("Okänd webbplats", 404)
        return _redirect_next_or_changes(site_id, ok=res.ok, message=res.message)

    @app.route("/wp/<site_id>/bridge/jobs/<job_id>")
    @_auth_required
    def wp_bridge_job_status(site_id: str, job_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")) or not JOB_ID_RE.fullmatch(str(job_id or "")):
            return Response("Okänt jobb", 404)
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        svc = wp_service()
        fn = getattr(svc, "bridge_job_get", None)
        if not callable(fn):
            resp = jsonify({"ok": False, "error": "bridge_job_get saknas"})
            resp.status_code = 501
            resp.headers["Cache-Control"] = "no-store"
            return resp
        res = fn(site_id, job_id, actor=g.actor["name"])
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        data = dict(res.data or {})
        err_cls = str(data.get("error_class") or "")
        msg_lower = str(res.message or "").lower()
        if err_cls in {"UnknownSite", "JobNotFound", "NotFound"} or (
            not res.ok and ("not_found" in msg_lower or "404" in msg_lower or "unknown job" in msg_lower)
        ):
            resp = jsonify({"ok": False, "error": res.message, **data})
            resp.status_code = 404
            resp.headers["Cache-Control"] = "no-store"
            return resp
        resp = jsonify({"ok": bool(res.ok), "message": res.message, **data})
        resp.status_code = 200 if res.ok else 400
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/wp/<site_id>/bridge/cache-flush", methods=["POST"])
    @_auth_required
    def wp_bridge_cache_flush(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        scope = (request.form.get("scope") or "all").strip().lower() or "all"
        if scope not in {"all", "urls", "post_ids"}:
            scope = "all"
        raw_targets = (request.form.get("targets") or "").strip()
        targets: list[Any] | None = None
        if scope == "post_ids" and raw_targets:
            targets = [int(tok.strip()) for tok in raw_targets.split(",") if tok.strip().isdigit()][:20]
        elif scope == "urls" and raw_targets:
            targets = [tok.strip() for tok in raw_targets.split(",") if tok.strip()][:20]
        res = wp_service().bridge_cache_flush(
            site_id,
            scope=scope,
            targets=targets,
            actor=g.actor["name"],
        )
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        return _redirect_changes(site_id, ok=res.ok, message=res.message)

    @app.route("/wp/<site_id>/bridge/maintenance", methods=["POST"])
    @_auth_required
    def wp_bridge_maintenance(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        enabled = (request.form.get("enabled") or "") in {"1", "true", "on"}
        try:
            duration = int(request.form.get("duration_seconds") or 300)
        except ValueError:
            duration = 300
        res = wp_service().bridge_maintenance(
            site_id,
            enabled=enabled,
            duration_seconds=duration,
            actor=g.actor["name"],
        )
        if is_denied(res):
            return Response("Saknar behörighet", 403)
        return _redirect_changes(site_id, ok=res.ok, message=res.message)

    @app.route("/wp/bridge/download-zip")
    @_auth_required
    def wp_bridge_download_zip_global():
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        versioned = (request.args.get("versioned") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        return _build_zip_download_response(versioned=versioned)

    @app.route("/wp/bridge/package-info")
    @_auth_required
    def wp_bridge_package_info():
        if not can_read_wp():
            return Response("Saknar behörighet", 403)
        info = bridge_package_info()
        resp = jsonify({"ok": bool(info.get("available")), **info})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/wp/<site_id>/bridge/download-zip")
    @_auth_required
    def wp_bridge_download_zip(site_id: str):
        if not SITE_ID_RE.fullmatch(str(site_id or "")):
            return Response("Okänd webbplats", 404)
        if not (file_admin() and g.actor.get("is_oscar")):
            return Response("Saknar behörighet", 403)
        versioned = (request.args.get("versioned") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        return _build_zip_download_response(versioned=versioned)


__all__ = [
    "bridge_package_info",
    "bridge_version_drifted",
    "expected_bridge_version",
    "register_changes_routes",
]
