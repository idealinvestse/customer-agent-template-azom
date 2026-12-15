"""Host capability preflight and deterministic per-job environment fingerprinting.

Detects which isolated verification runtimes are currently available on the host
(PHP CLI, WPCS/PHPCS, cached parent theme, headless Chromium/CDP, local WP sandbox)
without mutating workspaces or exposing sensitive host filesystem paths.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.cdp_browser import find_browser_binary
from ecom_ops.integrations.wp.local_runtime import resolve_local_runtime, runtime_dir_from_env
from ecom_ops.integrations.wp.php_lint import probe_php_version, resolve_php_binary
from ecom_ops.integrations.wp.wpcs_check import resolve_wpcs_runtime
from ecom_ops.wp_ops.review.runner import sandbox_enabled
from ecom_ops.wp_ops.review.theme_cache import resolve_or_cache_parent_theme
from ecom_ops.wp_ops.review.workspace_io import ReviewError


def _fp(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _probe_php_version(php_bin: str) -> str:
    return probe_php_version(php_bin)


def probe_host_capabilities(
    *,
    site: Any = None,
    parent_theme_slug: str = "",
    data_dir: Path | None = None,
    transport: Any = None,
    bridge_client: Any = None,
    runtime_dir: Path | None = None,
    required_jobs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Probe host check capabilities and compute deterministic per-job fingerprints."""
    resolved_rt = Path(runtime_dir) if runtime_dir is not None else runtime_dir_from_env()
    php_bin = resolve_php_binary(runtime_dir=resolved_rt if resolved_rt.exists() else None)
    if not php_bin:
        php_bin = resolve_php_binary()
    php_ver = _probe_php_version(php_bin) if php_bin else ""
    php_cli_cap = {
        "available": bool(php_bin),
        "version": php_ver,
        "source": "runtime_manifest" if php_bin and resolved_rt.exists() else ("path" if php_bin else "none"),
        "reason": "" if php_bin else "php_binary_missing",
    }

    wpcs_raw = resolve_wpcs_runtime(runtime_dir=resolved_rt if resolved_rt.exists() else None)
    wpcs_cap = {
        "available": bool(wpcs_raw.get("available")),
        "source": str(wpcs_raw.get("source") or "none"),
        "phpcs_version": str(wpcs_raw.get("phpcs_version") or ""),
        "wpcs_version": str(wpcs_raw.get("wpcs_version") or ""),
        "standard": str(wpcs_raw.get("standard") or "WordPress"),
        "reason": str(wpcs_raw.get("reason") or ""),
    }

    clean_parent = str(parent_theme_slug or "").strip()
    if clean_parent and data_dir is not None and site is not None:
        pt_raw = resolve_or_cache_parent_theme(
            data_dir,
            site,
            clean_parent,
            transport=transport,
            bridge_client=bridge_client,
            fetch=False,
        )
        parent_cap = {
            "available": bool(pt_raw.get("available")),
            "source": str(pt_raw.get("source") or "none"),
            "slug": clean_parent,
            "sha256": str(pt_raw.get("sha256") or ""),
            "reason": str(pt_raw.get("reason") or ""),
        }
    else:
        parent_cap = {
            "available": not bool(clean_parent),
            "source": "not_required" if not clean_parent else "none",
            "slug": clean_parent,
            "sha256": "",
            "reason": "" if not clean_parent else "parent_theme_copy_unavailable",
        }

    browser_bin = find_browser_binary()
    browser_cap = {
        "available": bool(browser_bin),
        "source": "path_or_env" if browser_bin else "none",
        "reason": "" if browser_bin else "browser_binary_missing",
    }

    sb_enabled = sandbox_enabled()
    sb_available = False
    sb_reason = "sandbox_disabled" if not sb_enabled else ""
    wp_ver = ""
    if sb_enabled:
        try:
            rt_manifest = resolve_local_runtime(resolved_rt)
            sb_available = True
            wp_ver = str(rt_manifest.get("wordpress_version") or "")
        except ReviewError as exc:
            sb_available = False
            sb_reason = exc.error_class or "isolated_wp_sandbox_unavailable"
    sandbox_cap = {
        "enabled": sb_enabled,
        "available": sb_available,
        "wordpress_version": wp_ver,
        "reason": sb_reason,
    }

    per_job_fingerprints = {
        "php_lint": _fp(php_cli_cap),
        "wpcs_php": str(wpcs_raw.get("fingerprint") or _fp(wpcs_cap)),
        "woo_static": _fp({"job": "woo_static", "engine": "internal", "version": 1}),
        "page_draft_validate": _fp({"job": "page_draft_validate", "engine": "internal", "version": 1}),
        "browser_smoke": _fp(
            {
                "sandbox_enabled": sb_enabled,
                "sandbox_available": sb_available,
                "browser_available": browser_cap["available"],
                "parent_available": parent_cap["available"],
                "parent_sha256": parent_cap["sha256"],
            }
        ),
        "egress_probe": _fp({"sandbox_enabled": sb_enabled, "sandbox_available": sb_available}),
        "plugin_check": _fp({"available": False, "reason": "isolated_plugin_check_runtime_unavailable"}),
        "phpunit": _fp({"available": False, "reason": "isolated_phpunit_runtime_unavailable"}),
        "assets_lint": _fp({"available": False, "reason": "isolated_assets_runtime_unavailable"}),
    }
    env_fp = _fp(per_job_fingerprints)

    req_set = {str(j) for j in required_jobs} if required_jobs is not None else None
    missing: list[dict[str, str]] = []

    def _want(job_name: str) -> bool:
        return req_set is None or job_name in req_set

    if _want("php_lint") and not php_cli_cap["available"]:
        missing.append(
            {
                "job": "php_lint",
                "capability": "php_cli",
                "reason": php_cli_cap["reason"] or "php_binary_missing",
                "remediation_sv": "Installera PHP CLI i AZOM_WP_RUNTIME_DIR eller PATH.",
            }
        )
    if _want("wpcs_php") and not wpcs_cap["available"]:
        missing.append(
            {
                "job": "wpcs_php",
                "capability": "wpcs_php",
                "reason": wpcs_cap["reason"] or "isolated_phpcs_runtime_unavailable",
                "remediation_sv": (
                    "Installera PHPCS med WordPress-standarden (WPCS) i AZOM_WP_RUNTIME_DIR/wpcs "
                    "eller på PATH för att köra wpcs_php."
                ),
            }
        )
    if _want("browser_smoke"):
        if not browser_cap["available"]:
            missing.append(
                {
                    "job": "browser_smoke",
                    "capability": "browser_cdp",
                    "reason": "browser_binary_missing",
                    "remediation_sv": "Installera Chromium/Chrome eller ange AZOM_WP_BROWSER_BIN.",
                }
            )
        elif not sb_available and sb_enabled:
            missing.append(
                {
                    "job": "browser_smoke",
                    "capability": "wp_sandbox",
                    "reason": sb_reason or "isolated_wp_sandbox_unavailable",
                    "remediation_sv": "Säkerställ pinned WordPress-sandlåda i AZOM_WP_RUNTIME_DIR.",
                }
            )
        elif clean_parent and not parent_cap["available"]:
            missing.append(
                {
                    "job": "browser_smoke",
                    "capability": "parent_theme_copy",
                    "reason": parent_cap["reason"] or "parent_theme_copy_unavailable",
                    "remediation_sv": (
                        f"Föräldratemat '{clean_parent}' saknas lokalt/i cache och krävs för "
                        "representativ rendering av barntemat."
                    ),
                }
            )

    return {
        "capabilities": {
            "php_cli": php_cli_cap,
            "wpcs_php": wpcs_cap,
            "parent_theme_copy": parent_cap,
            "browser_cdp": browser_cap,
            "wp_sandbox": sandbox_cap,
        },
        "per_job_fingerprints": per_job_fingerprints,
        "environment_fingerprint": env_fp,
        "missing_capabilities": missing,
    }


def probe_host_capabilities_for_wp_plan(
    site_id: str,
    plan_id: str,
    *,
    plans_obj: Any = None,
) -> dict[str, Any]:
    """Probe host capabilities with the same site/theme/workspace context as checks.

    Telegram rechecks must use identical inputs to ``execute_checks`` so an
    unchanged environment yields an identical ``environment_fingerprint``.
    Falls back to a bare probe when the plan cannot be resolved.
    """
    try:
        from ecom_ops.wp_ops.review.workspace_io import workspace_root

        plans = plans_obj
        if plans is None:
            from ecom_ops.wp_ops.review.plans import ReviewPlans

            plans = ReviewPlans()
        site = None
        try:
            resolver = getattr(plans, "_site", None)
            if callable(resolver):
                site, _ = resolver(str(site_id or ""))
        except Exception:
            site = None
        plan: dict[str, Any] | None = None
        try:
            getter = getattr(plans, "get", None)
            if callable(getter):
                row = getter(str(plan_id or ""), site_id=str(site_id or ""))
                if isinstance(row, dict):
                    plan = row
        except Exception:
            plan = None
        data_dir = getattr(plans, "data_dir", None)
        data_dir_path = Path(data_dir) if data_dir is not None else None
        parent_slug = ""
        try:
            if isinstance(plan, dict) and str(plan.get("kind") or "") == "theme":
                root = workspace_root(data_dir_path, str(site_id or ""), str(plan_id or ""))
                is_child = plan.get("theme_relationship") == "child" or (root / "base" / "style.css").is_file()
                if is_child:
                    from ecom_ops.wp_ops.review.check_executor import _resolve_parent_theme

                    parent_slug = str(
                        _resolve_parent_theme(root, str(plan.get("slug") or ""), None) or ""
                    )
        except Exception:
            parent_slug = ""
        transport = None
        try:
            transport_resolver = getattr(plans, "_transport", None)
            if callable(transport_resolver) and site is not None:
                transport = transport_resolver(site)
        except Exception:
            transport = None
        return probe_host_capabilities(
            site=site,
            parent_theme_slug=parent_slug,
            data_dir=data_dir_path,
            transport=transport,
        )
    except Exception:
        return probe_host_capabilities()


__all__ = ["probe_host_capabilities", "probe_host_capabilities_for_wp_plan"]
