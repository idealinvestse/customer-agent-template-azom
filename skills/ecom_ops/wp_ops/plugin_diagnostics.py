"""WordPress plugin diagnostics mixin: inventory, MU-plugins, drop-ins & WP.org enrichment."""

from __future__ import annotations

import importlib
import logging
import sys
from typing import Any

from ecom_ops.rbac import Permission
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.file_paths import PathRejected
from ecom_ops.wp_ops.models import Site, WpOpsResult, fail_result, ok_result
from ecom_ops.wp_ops.plugin_policy import (
    classify_update_risk,
    is_bridge_plugin,
    is_critical_plugin,
    normalize_plugin_slug,
)
from ecom_ops.wp_ops.wporg_intel import fetch_component_intel

logger = logging.getLogger(__name__)

_ORIG_IS_MOCK_MODE = is_mock_mode
_ORIG_REDACT_SECRET_TEXT = redact_secret_text
_ORIG_FETCH_COMPONENT_INTEL = fetch_component_intel
_ORIG_CLASSIFY_UPDATE_RISK = classify_update_risk
_ORIG_IS_BRIDGE_PLUGIN = is_bridge_plugin
_ORIG_IS_CRITICAL_PLUGIN = is_critical_plugin
_ORIG_NORMALIZE_PLUGIN_SLUG = normalize_plugin_slug
_ORIG_FAIL_RESULT = fail_result
_ORIG_OK_RESULT = ok_result


def _ps_mod() -> Any:
    mod = sys.modules.get("ecom_ops.wp_ops.plugin_service")
    if mod is None:
        mod = importlib.import_module("ecom_ops.wp_ops.plugin_service")
    return mod


def _ps_attr(name: str, local_val: Any, orig_val: Any) -> Any:
    """Resolve a monkeypatchable symbol, honoring patches on ``plugin_service``."""
    ps = sys.modules.get("ecom_ops.wp_ops.plugin_service")
    if ps is not None and hasattr(ps, name):
        ps_val = getattr(ps, name)
        if ps_val is not orig_val:
            return ps_val
    return local_val


class PluginDiagnosticsMixin:
    """Mixin providing plugin inventory, MU-plugin/drop-in inspection, and diagnostics."""

    def plugin_inventory(
        self: Any,
        site_id: str,
        *,
        actor: str,
        include_updates: bool = True,
        include_wporg: bool = False,
    ) -> WpOpsResult:
        """Fetch full plugin, MU-plugin, and drop-in inventory from Bridge."""
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _norm_slug = _ps_attr("normalize_plugin_slug", normalize_plugin_slug, _ORIG_NORMALIZE_PLUGIN_SLUG)
        _is_bridge = _ps_attr("is_bridge_plugin", is_bridge_plugin, _ORIG_IS_BRIDGE_PLUGIN)
        _is_critical = _ps_attr("is_critical_plugin", is_critical_plugin, _ORIG_IS_CRITICAL_PLUGIN)
        _classify_risk = _ps_attr("classify_update_risk", classify_update_risk, _ORIG_CLASSIFY_UPDATE_RISK)
        _fetch_intel = _ps_attr("fetch_component_intel", fetch_component_intel, _ORIG_FETCH_COMPONENT_INTEL)

        _actor, denied = self._require(
            actor, Permission.WP_OPS_READ, action="wp_plugin_inventory", target_id=site_id
        )
        if denied is not None:
            return denied
        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)
        client, bridge_err = self._bridge_client(site)
        if bridge_err is not None or client is None:
            return bridge_err or _fail("BridgeUnconfigured", "Bridge ej konfigurerad.", executed=False)
        try:
            raw = client.plugin_inventory(include_updates=include_updates)
        except Exception as exc:
            return _fail(
                "BridgeError",
                f"Kunde inte läsa plugin-inventering: {str(exc)[:160]}",
                site_id=site.id,
                executed=False,
                live_calls=bool(getattr(client, "is_live", False)),
            )

        plugins: list[dict[str, Any]] = []
        updates_count = 0
        critical_updates = 0
        active_count = 0
        autoupdate_count = 0
        for row in list(raw.get("plugins") or []):
            if not isinstance(row, dict):
                continue
            item = dict(row)
            slug = _norm_slug(str(item.get("slug") or item.get("plugin_file") or ""))
            item["slug"] = slug
            item["is_bridge"] = bool(item.get("is_bridge")) or _is_bridge(slug)
            item["is_critical"] = bool(item.get("is_critical")) or _is_critical(slug)
            if item.get("active"):
                active_count += 1
            if item.get("auto_update"):
                autoupdate_count += 1
            if item.get("update_available") and item.get("new_version"):
                updates_count += 1
                if item["is_critical"]:
                    critical_updates += 1
                item["risk_class"] = _classify_risk(
                    str(item.get("version") or ""),
                    str(item.get("new_version") or ""),
                    security_advisory=bool(item.get("security_advisory")),
                )
            else:
                item["risk_class"] = "none"
            if include_wporg and slug and not item["is_bridge"] and len(plugins) < 50:
                try:
                    item["wporg"] = _fetch_intel(
                        "plugin", slug, installed_version=str(item.get("version") or "")
                    )
                except ValueError:
                    item["wporg"] = None
            plugins.append(item)

        mu_plugins = [dict(r) for r in list(raw.get("mu_plugins") or []) if isinstance(r, dict)]
        dropins = [
            {**dict(r), "read_only": True}
            for r in list(raw.get("dropins") or [])
            if isinstance(r, dict)
        ]

        return _ok(
            f"Plugin-inventering hämtad ({len(plugins)} plugins, {updates_count} uppdateringar).",
            site_id=site.id,
            plugins=plugins,
            mu_plugins=mu_plugins,
            dropins=dropins,
            constants=dict(raw.get("constants") or {}),
            autoupdate_filters=list(raw.get("autoupdate_filters") or []),
            wp_version=str(raw.get("wp_version") or site.wordpress_version or ""),
            php_version=str(raw.get("php_version") or site.php_version or ""),
            summary={
                "total": len(plugins),
                "active": active_count,
                "updates_available": updates_count,
                "critical_updates": critical_updates,
                "auto_update_enabled": autoupdate_count,
                "mu_plugins": len(mu_plugins),
                "dropins": len(dropins),
            },
            executed=False,
            live_calls=bool(getattr(client, "is_live", False)),
        )

    def mu_plugins_and_dropins(self: Any, site_id: str, *, actor: str) -> WpOpsResult:
        """Inspect must-use plugins and read-only WordPress drop-ins."""
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        inv = self.plugin_inventory(site_id, actor=actor, include_updates=False, include_wporg=False)
        if not inv.ok:
            return inv
        mu_plugins = list((inv.data or {}).get("mu_plugins") or [])
        dropins = list((inv.data or {}).get("dropins") or [])
        return _ok(
            f"MU-plugins ({len(mu_plugins)}) och drop-ins ({len(dropins)}, skrivskyddade).",
            site_id=(inv.data or {}).get("site_id", site_id),
            mu_plugins=mu_plugins,
            dropins=dropins,
            mu_count=len(mu_plugins),
            dropin_count=len(dropins),
            dropins_read_only=True,
            executed=False,
            live_calls=bool((inv.data or {}).get("live_calls", False)),
        )

    def plugin_diagnostics(
        self: Any,
        site_id: str,
        *,
        actor: str,
        hooks: list[str] | None = None,
        log_lines: int = 80,
    ) -> WpOpsResult:
        """Inspect paused plugins, hook maps, backups, and debug.log tail (WSOD fallback aware)."""
        _fail = _ps_attr("fail_result", fail_result, _ORIG_FAIL_RESULT)
        _ok = _ps_attr("ok_result", ok_result, _ORIG_OK_RESULT)
        _mock_mode = _ps_attr("is_mock_mode", is_mock_mode, _ORIG_IS_MOCK_MODE)
        _redact = _ps_attr("redact_secret_text", redact_secret_text, _ORIG_REDACT_SECRET_TEXT)

        actor_obj, denied = self._require(
            actor, Permission.WP_OPS_READ, action="wp_plugin_diagnostics", target_id=site_id
        )
        if denied is not None or actor_obj is None:
            return denied or _fail("AccessDenied", "Saknar behörighet.", executed=False)
        is_admin = bool(actor_obj.has(Permission.WP_OPS_ADMIN))

        site, err = self._resolve_site(site_id)
        if err is not None or site is None:
            return err or _fail("UnknownSite", "Okänd webbplats.", executed=False)

        line_cap = min(max(int(log_lines or 80), 1), 200)
        bridge_data: dict[str, Any] | None = None
        bridge_error = ""
        live_calls = False

        client, _bridge_err = self._bridge_client(site)
        if client is not None:
            try:
                bridge_data = client.plugin_diagnostics(hooks=hooks, log_lines=line_cap)
                live_calls = bool(getattr(client, "is_live", False))
            except Exception as exc:
                bridge_error = str(exc)[:160]

        quarantined: dict[str, Any] = {"plugins": [], "mu_plugins": []}
        sftp_log_tail: list[str] = []
        source = "bridge"

        if bridge_data is None:
            source = "sftp_fallback"
            dt = self._deploy_transport(site)
            if dt is not None and is_admin:
                try:
                    tail_res = dt.read_debug_log_tail(max_lines=line_cap)
                    sftp_log_tail = list(tail_res.get("lines") or [])
                    live_calls = live_calls or (not _mock_mode())
                except Exception as exc:
                    logger.debug("SFTP debug log tail read failed for %s: %s", site.id, exc)
                try:
                    q_res = dt.list_quarantined()
                    quarantined = {
                        "plugins": list(q_res.get("plugins") or []),
                        "mu_plugins": list(q_res.get("mu_plugins") or []),
                    }
                except Exception as exc:
                    logger.debug("SFTP quarantined plugin listing failed for %s: %s", site.id, exc)
            elif _mock_mode():
                quarantined = self._mock_list_quarantined(site)
                sftp_log_tail = self._mock_read_debug_log(site, max_lines=line_cap) if is_admin else []
            else:
                return _fail(
                    "DiagnosticsUnavailable",
                    f"Bridge-diagnostik misslyckades ({bridge_error or 'ej konfigurerad'}) och SFTP-fallback saknas.",
                    site_id=site.id,
                    executed=False,
                    live_calls=live_calls,
                )
        else:
            if _mock_mode():
                quarantined = self._mock_list_quarantined(site)
            elif is_admin:
                dt = self._deploy_transport(site)
                if dt is not None:
                    try:
                        q_res = dt.list_quarantined()
                        quarantined = {
                            "plugins": list(q_res.get("plugins") or []),
                            "mu_plugins": list(q_res.get("mu_plugins") or []),
                        }
                    except Exception as exc:
                        logger.debug("Fallback quarantined plugin listing failed for %s: %s", site.id, exc)

        raw_log = list((bridge_data or {}).get("debug_log_tail") or sftp_log_tail)
        scrubbed_log = [_redact(str(line))[:400] for line in raw_log[:line_cap]]
        paused: list[dict[str, Any]] = []
        for item in list((bridge_data or {}).get("paused_plugins") or []):
            if not isinstance(item, dict):
                continue
            row = dict(item)
            plugin_file = str(row.get("plugin_file") or row.get("plugin") or "")
            if plugin_file:
                row.setdefault("plugin_file", plugin_file)
            err_msg = _redact(
                str(row.get("error_message") or row.get("error") or row.get("message") or "")
            )[:400]
            if err_msg:
                row["error_message"] = err_msg
                row.setdefault("error", err_msg)
            paused.append(row)
        hook_map = dict((bridge_data or {}).get("hook_map") or {})
        available_backups: list[dict[str, Any]] = []
        for bk in list((bridge_data or {}).get("available_backups") or []):
            if not isinstance(bk, dict):
                continue
            row = dict(bk)
            ts = str(row.get("modified_gmt") or row.get("created_at") or "")
            if ts:
                row.setdefault("modified_gmt", ts)
                row.setdefault("created_at", ts)
            raw_b = row.get("bytes") if type(row.get("bytes")) is int else row.get("size_bytes")
            size_b = raw_b if type(raw_b) is int else 0
            row.setdefault("bytes", size_b)
            row.setdefault("size_bytes", size_b)
            available_backups.append(row)
        bridge_health = dict((bridge_data or {}).get("bridge_health") or {})

        if not is_admin:
            return _ok(
                "Diagnostiksammanfattning (rå debug.log dold för icke-admin).",
                site_id=site.id,
                source=source,
                paused_plugins=paused,
                debug_log_tail=[],
                debug_log_redacted=True,
                debug_log_line_count=len(scrubbed_log),
                hook_counts={str(k): len(v) if isinstance(v, list) else 0 for k, v in hook_map.items()},
                available_backup_count=len(available_backups),
                bridge_health=bridge_health,
                quarantined=quarantined,
                bridge_error=bridge_error,
                executed=False,
                live_calls=live_calls,
            )

        return _ok(
            "Plugin-diagnostik hämtad.",
            site_id=site.id,
            source=source,
            paused_plugins=paused,
            debug_log_tail=scrubbed_log,
            debug_log_redacted=False,
            debug_log_line_count=len(scrubbed_log),
            hook_map=hook_map,
            available_backups=available_backups,
            bridge_health=bridge_health,
            quarantined=quarantined,
            bridge_error=bridge_error,
            executed=False,
            live_calls=live_calls,
        )

    def _mock_list_quarantined(self: Any, site: Site) -> dict[str, list[dict[str, str]]]:
        ps = _ps_mod()
        q_marker = ps._QUARANTINE_MARKER
        q_name_re = ps._QUARANTINE_NAME_RE
        tree = self._mock_local_tree(site)
        out: dict[str, list[dict[str, str]]] = {"plugins": [], "mu_plugins": []}
        for folder, key in (("plugins", "plugins"), ("mu-plugins", "mu_plugins")):
            try:
                parent = tree._local_checked(f"{tree.remote_root}/wp-content/{folder}")
            except PathRejected:
                continue
            if not parent.is_dir():
                continue
            for entry in sorted(parent.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or q_name_re.fullmatch(entry.name) is None:
                    continue
                orig, _, qid = entry.name.partition(q_marker)
                out[key].append(
                    {
                        "target": orig,
                        "quarantine_name": entry.name,
                        "quarantine_id": qid,
                        "kind": "plugin" if folder == "plugins" else "mu_plugin",
                    }
                )
        return out

    def _mock_read_debug_log(self: Any, site: Site, *, max_lines: int = 80) -> list[str]:
        _redact = _ps_attr("redact_secret_text", redact_secret_text, _ORIG_REDACT_SECRET_TEXT)
        tree = self._mock_local_tree(site)
        try:
            log_path = tree._local_checked(f"{tree.remote_root}/wp-content/debug.log")
        except PathRejected:
            return []
        if not log_path.is_file() or log_path.is_symlink():
            return []
        raw = log_path.read_bytes()[-16384:]
        text = raw.decode("utf-8", errors="replace")
        return [_redact(line)[:400] for line in text.splitlines()[-max_lines:]]


__all__ = ["PluginDiagnosticsMixin"]
