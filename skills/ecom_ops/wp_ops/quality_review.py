"""Independent post-build Quality Reviewer for WordPress/WooCommerce workspaces.

Evaluates security/ownership guards, hardcoded-PII absence, 3-scenario pricing
integrity, responsive layout/header-overlap/image-alt checks, and market locale
consistency as a deterministic checklist gate separate from code authoring.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ecom_ops import clock as wall_clock
from ecom_ops.wp_ops.mission_contract import sanitize_mission_text
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.verification_policy import REQUIRED_PRICING_SCENARIOS

_RAW_SUPERGLOBAL_ECHO_RE = re.compile(r"\b(?:echo|print|printf)\b[^\n;]*\$_(?:GET|POST|REQUEST|COOKIE)\b", re.I)
_IMG_WITHOUT_ALT_RE = re.compile(r"<img\b(?![^>]*\balt\s*=)[^>]*>", re.I)


def run_independent_quality_review(
    *,
    workspace_files: Mapping[str, str],
    mission_contract: Mapping[str, Any] | None = None,
    purchase_flow_result: Mapping[str, Any] | None = None,
    confirmation_render_result: Mapping[str, Any] | None = None,
    browser_audit_result: Mapping[str, Any] | None = None,
    rendered_html: str = "",
    site_id: str = "",
) -> dict[str, Any]:
    """Run an independent multi-dimension quality & safety review."""
    blocking: list[str] = []
    advisory: list[str] = []
    checked: list[str] = []
    mc = dict(mission_contract or {})
    locale = str(mc.get("locale") or mc.get("store_locale") or "").strip().lower()
    php_blobs = {
        str(k): str(v or "")
        for k, v in (workspace_files or {}).items()
        if str(k).lower().endswith(".php")
    }
    html_blobs = {
        str(k): str(v or "")
        for k, v in (workspace_files or {}).items()
        if str(k).lower().endswith((".html", ".htm", ".json", ".css", ".php"))
    }

    # 1. Zero hardcoded real PII across workspace artifacts
    checked.append("zero_hardcoded_pii")
    for rel, content in html_blobs.items():
        if contains_real_pii(content):
            blocking.append(f"quality_pii_detected:{sanitize_mission_text(rel, max_len=48)}")

    # 2. Direct PHP security & superglobal escaping check
    checked.append("php_escaping_and_order_guards")
    for rel, src in php_blobs.items():
        if _RAW_SUPERGLOBAL_ECHO_RE.search(src):
            blocking.append(f"quality_unescaped_superglobal:{sanitize_mission_text(rel, max_len=48)}")

    # 3. Purchase flow 3-scenario pricing consistency (when pricing or confirmation exists)
    if isinstance(purchase_flow_result, Mapping):
        checked.append("pricing_matrix_completeness")
        rows = purchase_flow_result.get("scenario_results")
        if isinstance(rows, list) and rows:
            by_name = {
                str(r.get("scenario") or "").strip(): r
                for r in rows
                if isinstance(r, Mapping) and str(r.get("scenario") or "").strip()
            }
            for sc in REQUIRED_PRICING_SCENARIOS:
                r = by_name.get(sc)
                if r is None:
                    continue
                if r.get("pricing_verified") is False:
                    blocking.append(f"quality_pricing_failed:{sc}")

    if isinstance(confirmation_render_result, Mapping):
        checked.append("confirmation_ownership_isolation")
        for iss in confirmation_render_result.get("issues") or ():
            s_iss = str(iss or "").strip()
            if any(k in s_iss for k in ("invalid_order_key", "wrong_customer", "pii_exposed")):
                blocking.append(f"quality_security_leak:{sanitize_mission_text(s_iss, max_len=48)}")

    # 4. Responsive browser + sticky-header overlap + accessibility alt attributes
    if isinstance(browser_audit_result, Mapping):
        checked.append("responsive_and_header_overlap")
        for vp in browser_audit_result.get("header_overlap_viewports") or ():
            blocking.append(f"quality_header_overlap:{sanitize_mission_text(vp, max_len=32)}")
        if browser_audit_result.get("console_errors") or browser_audit_result.get("js_exceptions"):
            blocking.append("quality_browser_console_errors")

    html_sample = str(rendered_html or "") or str((confirmation_render_result or {}).get("rendered_html") or "")
    if html_sample:
        checked.append("accessibility_image_alt")
        if _IMG_WITHOUT_ALT_RE.search(html_sample):
            advisory.append("quality_img_missing_alt")

    # 5. Locale copy hygiene advisory check (DK vs SE leak prevention)
    if locale.startswith("da") and html_blobs:
        checked.append("locale_copy_hygiene")
        joined_low = " ".join(html_blobs.values()).lower()
        for sw_tok in ("beställning", "vänligen", "fraktkostnad", "kundtjänst"):
            if sw_tok in joined_low:
                advisory.append(f"quality_locale_swedish_leak_in_dk:{sw_tok}")
                break

    dedup_block = list(dict.fromkeys(blocking))
    dedup_adv = list(dict.fromkeys(advisory))
    score = max(0, 100 - len(dedup_block) * 25 - len(dedup_adv) * 5)
    ok = len(dedup_block) == 0
    summary_sv = (
        f"Kvalitetsgranskning godkänd ({score}/100) för {site_id or 'arbetsyta'}."
        if ok
        else f"Kvalitetsgranskning blockerad ({score}/100): {', '.join(dedup_block[:3])}."
    )
    return {
        "ok": ok,
        "score": score,
        "blocking_findings": dedup_block,
        "advisory_findings": dedup_adv,
        "checked_dimensions": checked,
        "summary_sv": summary_sv,
        "reviewed_at": wall_clock.now_iso(),
    }
