"""Unified sanitized Swedish operator status model across Bot, Dashboard & CLI."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.process_env import utc_now_iso
from ecom_ops.rbac import AccessDenied, Permission, resolve_actor
from ecom_ops.wp_ops.config import is_mock_mode
from ecom_ops.wp_ops.credentials import redact_secret_text
from ecom_ops.wp_ops.pii import contains_real_pii, detect_pii_kinds
from ecom_ops.wp_ops.verification_policy import (
    VerificationPolicyService,
    load_trusted_criterion_reviews,
    normalize_sha256,
)

MISSION_STATUS_STATES: tuple[str, ...] = (
    "incomplete",
    "ready_for_staging",
    "staging_verified",
    "approved",
    "deployed",
    "production_verified",
)

_STATE_LABELS_SV: dict[str, str] = {
    "incomplete": "Ej klar",
    "ready_for_staging": "Redo för staging",
    "staging_verified": "Staging verifierad",
    "approved": "Godkänd",
    "deployed": "Driftsatt",
    "production_verified": "Produktionsverifierad",
}

_PROFILE_TITLES_SV: dict[str, str] = {
    "thankyou_page": "Tacksida",
    "checkout": "Kassa",
    "cart": "Varukorg",
    "single_product": "Produktsida",
    "product_catalog": "Produktkatalog",
    "landing_page": "Landningssida",
    "global_theme": "Temaändring",
    "css_only": "CSS-justering",
}


def _clean_text(value: Any, *, max_len: int = 180) -> str:
    txt = str(value or "").replace("\x00", " ")
    txt = redact_secret_text(txt)
    if contains_real_pii(txt):
        kinds = ",".join(sorted(detect_pii_kinds(txt)))
        txt = f"[redacted-pii:{kinds or 'pii'}]"
    txt = " ".join(txt.split()).strip()
    if len(txt) > max_len:
        txt = txt[: max_len - 3].rstrip() + "..."
    return txt


def _actor_flags(actor: str) -> tuple[str, bool, bool]:
    clean = str(actor or "").strip().lower()
    if not clean or clean == "agent":
        return "agent", False, False
    try:
        actor_obj = resolve_actor(clean)
    except (AccessDenied, KeyError, ValueError):
        return clean, False, False
    norm_name = str(getattr(actor_obj, "name", clean) or clean).strip().lower()
    role = str(getattr(actor_obj, "role", "") or "").strip().lower()
    is_human = norm_name != "agent" and role != "operator" and actor_obj.has(Permission.WP_OPS_READ)
    is_oscar = actor_obj.has(Permission.WP_OPS_ADMIN) and actor_obj.has(Permission.CODE_EDIT)
    return norm_name, is_human, is_oscar


def build_mission_status_report_sv(
    *,
    site_id: str,
    plan_id: str,
    plan_row: Mapping[str, Any] | None,
    ws_root: Path | None = None,
    actor: str = "agent",
    pending_reviews_data: Mapping[str, Any] | None = None,
    site_env: str = "production",
    mock_mode: bool | None = None,
) -> dict[str, Any]:
    """Build one read-only, sanitized Swedish status model across Bot, Dashboard & CLI."""
    row = dict(plan_row or {})
    work_sha = normalize_sha256(row.get("work_sha256"))
    plan_status = str(row.get("status") or "").strip().lower()
    mc = row.get("mission_contract") if isinstance(row.get("mission_contract"), Mapping) else {}
    summary_snap = (
        VerificationPolicyService.inspect_workspace_summary(ws_root, work_sha256=work_sha)
        if ws_root is not None and Path(ws_root).is_dir()
        else {
            "profile_id": "global_theme",
            "detected_profiles": [],
            "acceptance_present": False,
            "acceptance_ready": False,
            "acceptance_invalidated": False,
            "acceptance_stale": False,
            "acceptance_evidence_changed": False,
            "criteria_passed": 0,
            "criteria_total": 0,
            "pending_human_review": [],
            "blocking_reasons": [],
            "purchase_flow": {"present": False},
            "browser_audit": {"present": False, "covered_classes": [], "missing_classes": []},
            "visual_regression": {"present": False},
        }
    )

    is_mock = is_mock_mode() if mock_mode is None else bool(mock_mode)
    env_label = "lokal testmiljö (mock)" if is_mock else f"driftmiljö ({site_env})"

    profile_id = str(summary_snap.get("profile_id") or mc.get("surface") or "global_theme")
    feature_label = _PROFILE_TITLES_SV.get(profile_id, "Uppdrag")
    target_label = _clean_text(
        f"{site_id} ({row.get('kind') or 'theme'}: {row.get('slug') or '-'})",
        max_len=90,
    )
    feature_summary = _clean_text(row.get("summary") or mc.get("mission_summary") or f"{feature_label} för {site_id}", max_len=140)
    headline_sv = f"{feature_label} för {site_id} · {env_label}"

    from ecom_ops.wp_ops.review.store import check_staging_approval
    from ecom_ops.wp_ops.staging_promotion import _load_staging_observation

    stg_dep = row.get("staging_deploy") if isinstance(row.get("staging_deploy"), Mapping) else {}
    obs = None
    if ws_root is not None and stg_dep:
        obs, _ = _load_staging_observation(
            ws_root, work_sha256=work_sha,
            staging_change_id=str(stg_dep.get("change_id") or ""),
            staging_site_id=str(stg_dep.get("staging_site_id") or ""),
        )
    stg_app = row.get("staging_approval") if isinstance(row.get("staging_approval"), Mapping) else {}
    prod_prom = row.get("production_promotion") if isinstance(row.get("production_promotion"), Mapping) else {}
    last_post = (
        row.get("last_post_deploy_verification")
        if isinstance(row.get("last_post_deploy_verification"), Mapping)
        else {}
    )
    if last_post.get("target") == "staging" and isinstance(row.get("production_verification"), Mapping):
        last_post = row["production_verification"]
    # A previous staging check or a different production deployment cannot
    # attest to the current production release.
    current_prod_check = bool(
        prod_prom.get("change_id")
        and last_post.get("target") == "production"
        and last_post.get("target_site_id") == prod_prom.get("production_site_id")
        and last_post.get("change_id") == prod_prom.get("change_id")
    )
    post_verdict = str(last_post.get("verdict") or "").lower() if current_prod_check else ""

    trusted_cr = load_trusted_criterion_reviews(
        ws_root,
        work_sha256=work_sha,
        contract_sha256=str(mc.get("contract_sha256") or ""),
        contract_revision=int(mc.get("contract_revision") or 0),
        staging_change_id=str(stg_dep.get("change_id") or ""),
        staging_observation_sha256=str((obs or {}).get("observation_sha256") or ""),
        plan_row=row,
        mission_contract=mc or None,
    )
    rejected_crits = sorted(c for c, r in trusted_cr.items() if r.get("trusted_status") == "rejected")

    pending_rows = [
        dict(r)
        for r in ((pending_reviews_data or {}).get("pending_reviews") or ())
        if isinstance(r, Mapping)
    ]
    actionable_unmet = [
        str(r.get("criterion"))
        for r in pending_rows
        if r.get("actionable_now") and not r.get("ok") and str(r.get("criterion") or "")
    ]
    if not pending_rows:
        # Only fall back to the acceptance-artifact snapshot when no live pending
        # data was supplied; otherwise already-approved criteria must not be
        # resurrected from an older acceptance_verification.json.
        actionable_unmet = list(summary_snap.get("pending_human_review") or ())

    gate_err = (
        VerificationPolicyService.check_promotion_gate(ws_root, work_sha, plan_row=row)
        if ws_root is not None and work_sha and Path(ws_root).is_dir()
        else {"blocking_reasons": ["workspace_unavailable"]}
    )

    obs_ok = bool(isinstance(obs, Mapping) and obs.get("render_verified") is True and obs.get("verdict") == "passed")
    post_prod_unmet = any(
        r.get("earliest_phase") == "post_production" and not r.get("ok")
        for r in pending_rows
    )
    acc_required_for_ready = not (is_mock and os.environ.get("AZOM_WP_SANDBOX", "").strip() == "0")
    acc_ready_now = bool(summary_snap.get("acceptance_ready")) or not acc_required_for_ready

    warning_code = ""
    if plan_status == "deploy_verification_failed":
        state = "deployed"
        warning_code = "deploy_verification_failed"
    elif (plan_status == "deployed" or bool(prod_prom)) and post_verdict == "passed" and not post_prod_unmet and not rejected_crits:
        state = "production_verified"
    elif plan_status == "deployed" or bool(prod_prom):
        state = "deployed"
    elif (
        plan_status == "staging_approved"
        and check_staging_approval(
            row, expected_staging_site_id=str(stg_dep.get("staging_site_id") or ""), work_sha256=work_sha
        ) is None
        and bool(stg_app)
        and normalize_sha256(stg_app.get("work_sha256")) == work_sha
        and obs_ok
        and gate_err is None
        and stg_app.get("staging_observation_sha256") == (obs or {}).get("observation_sha256")
        and not rejected_crits
    ):
        state = "approved"
    elif (plan_status == "staging_deployed" or bool(stg_dep)) and obs_ok and gate_err is None and not rejected_crits:
        state = "staging_verified"
    elif (
        plan_status in {"tests_passed", "staged"}
        and gate_err is None
        and acc_ready_now
        and not rejected_crits
        and not actionable_unmet
    ):
        state = "ready_for_staging"
    else:
        state = "incomplete"

    verified_items: list[str] = []
    missing_items: list[str] = []

    pf = summary_snap.get("purchase_flow") or {}
    if pf.get("present"):
        if pf.get("passed") and pf.get("runtime_verified"):
            verified_items.append(
                f"Alla {int(pf.get('total_count') or 10)} orderscenarier godkändes i PHP-sandlåda"
            )
        else:
            missing_items.append(
                f"Köpflöde ({int(pf.get('passed_count') or 0)}/{int(pf.get('total_count') or 10)} scenarier)"
            )

    ba = summary_snap.get("browser_audit") or {}
    if ba.get("present"):
        cov = list(ba.get("covered_classes") or ())
        mis = list(ba.get("missing_classes") or ())
        sv_map = {"mobile": "Mobil", "tablet": "Surfplatta", "desktop": "Dator"}
        if cov:
            cov_sv = " och ".join(sv_map.get(c, c) for c in cov)
            verified_items.append(f"{cov_sv} är kontrollerade")
        if mis:
            mis_sv = ", ".join(sv_map.get(c, c) for c in mis)
            missing_items.append(f"{mis_sv} återstår")
    elif profile_id not in {"product_catalog"}:
        missing_items.append("Webbläsarkontroll för mobil, surfplatta och dator återstår")

    vr = summary_snap.get("visual_regression") or {}
    if vr.get("present"):
        if vr.get("ok"):
            verified_items.append("Visuell regressionskontroll godkänd")
        else:
            missing_items.append(f"Visuell avvikelse: {vr.get('status') or 'misslyckad'}")

    if obs is not None:
        if obs_ok:
            verified_items.append("Oberoende staging-rendering verifierad")
        else:
            missing_items.append(
                f"Oberoende staging-rendering misslyckades ({', '.join(obs.get('blocking_reasons') or ('drift',))})"
            )

    if rejected_crits:
        missing_items.append(f"Avvisad manuell granskning: {', '.join(rejected_crits)}")
    elif actionable_unmet:
        missing_items.append(f"Väntar på mänsklig granskning: {', '.join(actionable_unmet)}")

    if warning_code == "deploy_verification_failed":
        missing_items.append("Efterkontroll i produktion avvek eller fick timeout — eskalera till Oscar (ingen auto-återställning)")

    if state == "incomplete":
        next_action_sv = "Kör saknade tester eller åtgärda blockerade kriterier i sandlådan"
        auth_reviewer = "Agenten" if not (actionable_unmet or rejected_crits) else "Jonatan eller Oscar"
    elif state == "ready_for_staging":
        next_action_sv = "Deploya till staging-kopian"
        auth_reviewer = "Oscar"
    elif state == "staging_verified":
        next_action_sv = "Mänsklig kontroll och godkännande på staging"
        auth_reviewer = "Jonatan eller Oscar"
    elif state == "approved":
        next_action_sv = "Promovera till produktion"
        auth_reviewer = "Oscar"
    elif state == "deployed":
        next_action_sv = (
            "Eskalera till Oscar för godkänd Change Vault-återställning"
            if warning_code == "deploy_verification_failed"
            else "Kör eller granska efterkontroll i produktion"
        )
        auth_reviewer = "Oscar" if warning_code == "deploy_verification_failed" else "Jonatan eller Oscar"
    else:  # production_verified
        next_action_sv = "Uppdraget verifierat i produktion"
        auth_reviewer = "Ingen åtgärd"

    actor_name, is_human, is_oscar = _actor_flags(actor)
    allowed_actions: list[str] = []
    if actor_name == "agent":
        if state == "incomplete":
            allowed_actions.append("run_sandbox_verification")
    else:
        if is_oscar and state in {"ready_for_staging", "staging_verified"}:
            allowed_actions.append("staging_deploy")
        if is_human and (actionable_unmet or rejected_crits or post_prod_unmet):
            allowed_actions.extend(["criterion_approve", "criterion_reject"])
        if is_human and plan_status == "staging_deployed" and obs_ok and gate_err is None and not rejected_crits and not actionable_unmet:
            allowed_actions.extend(["staging_approve", "staging_reject"])
        if is_oscar and state == "approved":
            allowed_actions.append("promote_prod")
        if is_oscar and state == "deployed":
            allowed_actions.extend(["verify_prod_deploy", "rollback_change_vault"])

    report: dict[str, Any] = {
        "site_id": _clean_text(site_id, max_len=48),
        "plan_id": _clean_text(plan_id, max_len=24),
        "work_sha256": work_sha,
        "state": state,
        "state_label_sv": _STATE_LABELS_SV[state],
        "warning_code": warning_code,
        "is_mock": is_mock,
        "environment_label_sv": env_label,
        "headline_sv": headline_sv,
        "feature_summary_sv": feature_summary,
        "target_summary_sv": target_label,
        "verified_items_sv": [_clean_text(item) for item in verified_items],
        "missing_items_sv": [_clean_text(item) for item in missing_items],
        "next_action_sv": next_action_sv,
        "authorized_reviewer_sv": auth_reviewer,
        "actor": actor_name,
        "allowed_actor_actions": allowed_actions,
        "generated_at": utc_now_iso(),
    }
    report["pages"] = format_status_pages_sv(report, max_chars=900)
    return report


def format_status_pages_sv(report: Mapping[str, Any], *, max_chars: int = 900) -> list[str]:
    """Render bounded, paginated Swedish status blocks suitable for Telegram/Messenger/CLI."""
    cap = max(240, int(max_chars))
    header = f"**{report.get('headline_sv')}**\nStatus: {report.get('state_label_sv')} · Mål: {report.get('target_summary_sv')}"
    body_lines: list[str] = []
    if report.get("feature_summary_sv"):
        body_lines.append(f"Uppdrag: {report['feature_summary_sv']}")
    for item in report.get("verified_items_sv") or ():
        body_lines.append(f"✓ {item}")
    for item in report.get("missing_items_sv") or ():
        body_lines.append(f"• {item}")
    footer = f"Nästa steg: {report.get('next_action_sv')} · Behörig: {report.get('authorized_reviewer_sv')}"
    if report.get("allowed_actor_actions"):
        footer += f" · Åtgärder ({report.get('actor')}): {', '.join(report['allowed_actor_actions'])}"

    pages: list[str] = []
    cur = header
    for line in [*body_lines, footer]:
        cand = f"{cur}\n{line}" if cur else line
        if len(cand) + 18 <= cap:
            cur = cand
        else:
            if cur:
                pages.append(cur)
            cur = f"{report.get('plan_id')} (forts.)\n{line}"[: cap - 18]
    if cur:
        pages.append(cur)
    total = len(pages)
    if total > 1:
        return [f"{p}\nSida {idx}/{total}" for idx, p in enumerate(pages, start=1)]
    return pages


def format_autonomous_mission_progress_sv(
    *,
    plan_id: str,
    site_id: str,
    steps: Sequence[Mapping[str, Any]] = (),
    diagnosis: Mapping[str, Any] | None = None,
    verified_progress_count: int = 0,
    last_known_good_sha: str = "",
    repair_note: str = "",
) -> dict[str, Any]:
    """Build sanitized Swedish autonomous mission checklist & repair summary for Telegram cards."""
    step_list = [dict(s) for s in (steps or ()) if isinstance(s, Mapping)]
    total = len(step_list)
    passed = sum(1 for s in step_list if str(s.get("state") or "") == "passed")
    failed = [str(s.get("step_id") or "") for s in step_list if str(s.get("state") or "") == "failed"]
    blocked = [str(s.get("step_id") or "") for s in step_list if str(s.get("state") or "") == "blocked"]

    diag = dict(diagnosis or {})
    clean_repair = _clean_text(
        repair_note or diag.get("repair_hypothesis") or diag.get("recommended_strategy") or "",
        max_len=140,
    )
    if blocked:
        badge = "blockerad"
    elif failed:
        badge = "självläker"
    elif total > 0 and passed == total:
        badge = "verifierad"
    else:
        badge = "pågår"

    checklist_line = (
        f"Checklista {plan_id} ({site_id}): {passed}/{total} steg klara"
        if total > 0
        else f"Uppdrag {plan_id} ({site_id})"
    )
    if verified_progress_count > 0:
        checklist_line += f" · verifierade framsteg: {int(verified_progress_count)}"
    if last_known_good_sha:
        checklist_line += f" · senast kända godkända: {str(last_known_good_sha)[:8]}"

    summary_sv = checklist_line if not clean_repair else f"{checklist_line}\nNästa åtgärd: {clean_repair}"
    return {
        "plan_id": _clean_text(plan_id, max_len=24),
        "site_id": _clean_text(site_id, max_len=48),
        "passed_steps": passed,
        "total_steps": total,
        "failed_steps": failed[:8],
        "blocked_steps": blocked[:8],
        "verified_progress_count": max(0, int(verified_progress_count or 0)),
        "last_known_good_sha": str(last_known_good_sha or "")[:16],
        "status_badge": badge,
        "repair_note": clean_repair,
        "checklist_summary": _clean_text(checklist_line, max_len=160),
        "summary_sv": _clean_text(summary_sv, max_len=280),
    }


__all__ = [
    "MISSION_STATUS_STATES",
    "build_mission_status_report_sv",
    "format_autonomous_mission_progress_sv",
    "format_status_pages_sv",
]
