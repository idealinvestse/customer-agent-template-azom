"""Unified structured Verdict Contract for WordPress/WooCommerce verification & repair loops.

Separates process execution status (``execution_status``), check verdict
(``check_passed``), delivery gate readiness (``delivery_approved``), and canonical
root-cause metadata so planner, loop controller, and UI agree on why a step
passed, failed, or blocked.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

FAILURE_CLASSES = frozenset(
    {
        "none",
        "syntax_error",
        "php_runtime_error",
        "static_check_failed",
        "render_mismatch",
        "totals_mismatch",
        "image_missing",
        "ownership_leak",
        "renderer_unresolved",
        "environment_missing",
        "tool_argument_error",
        "image_corrupt",
        "timeout",
        "stale_revision",
        "repair_cap_reached",
        "policy_conflict",
        "human_gate_required",
    }
)

NEXT_ALLOWED_ACTIONS = frozenset(
    {
        "continue",
        "fix_code",
        "fix_arguments",
        "regenerate_image",
        "reconcile_timeout",
        "rollback_and_retry",
        "recheck_environment",
        "show_diagnosis",
        "await_human_approval",
        "ready_for_staging",
        "stop_blocked",
    }
)

_EXECUTION_STATUSES = frozenset({"passed", "failed", "unavailable", "stale", "timeout", "incomplete"})


def _normalize_failure_class(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if low in FAILURE_CLASSES:
        return low
    if "syntax" in low or "parse_error" in low or "php_lint" in low:
        return "syntax_error"
    if any(k in low for k in ("undefined method", "call to undefined", "fatal", "throwable", "php_runtime", "php_error")):
        return "php_runtime_error"
    if any(k in low for k in ("wpcs", "static", "hpos", "missing_woocommerce_thankyou_hook", "unsafe")):
        return "static_check_failed"
    if any(k in low for k in ("total", "price", "currency", "subtotal", "tax", "shipping", "discount")):
        return "totals_mismatch"
    if "image" in low and ("corrupt" in low or "invalid" in low or "truncat" in low):
        return "image_corrupt"
    if "image" in low or "img" in low:
        return "image_missing"
    if any(k in low for k in ("leak", "order_key", "customer_id", "wrong_customer", "ownership", "pii")):
        return "ownership_leak"
    if "renderer" in low:
        return "renderer_unresolved"
    if any(k in low for k in ("unavailable", "missing_capabil", "wpcs_runtime", "browser_binary", "parent_theme")):
        return "environment_missing"
    if any(k in low for k in ("invalidtoolarguments", "argument", "invalidfiletarget", "invalidplanid")):
        return "tool_argument_error"
    if "timeout" in low or "timed_out" in low:
        return "timeout"
    if "stale" in low or "revision" in low or "drift" in low:
        return "stale_revision"
    if "repair_cap" in low:
        return "repair_cap_reached"
    if "conflict" in low or "page_draft" in low:
        return "policy_conflict"
    if "human" in low or "approval" in low or "signoff" in low:
        return "human_gate_required"
    if any(
        k in low
        for k in (
            "missing_template",
            "render",
            "empty_output",
            "early_empty_return",
            "overflow",
            "visual",
            "noop",
            "section",
            "fixed_width",
            "width",
            "responsive",
            "layout",
            "css",
            "viewport",
            "mobile",
        )
    ):
        return "render_mismatch"
    return "none" if not low else "render_mismatch"


def normalize_php_error_root_cause(err_or_msg: Any) -> str:
    """Distill a PHP error record/message into a granular, deterministic root-cause token."""
    file_hint = ""
    if isinstance(err_or_msg, Mapping):
        raw_msg = str(err_or_msg.get("message") or err_or_msg.get("error") or err_or_msg.get("exception_class") or "").strip()
        raw_file = str(err_or_msg.get("file") or "").strip()
        if raw_file:
            file_hint = raw_file.replace("\\", "/").rsplit("/", 1)[-1].lower()
    else:
        raw_msg = str(err_or_msg or "").strip()
    if not raw_msg:
        return "php_runtime_error"

    low = raw_msg.lower()
    m_method = re.search(r"call to undefined method\s+([A-Za-z0-9_\\]+)::([A-Za-z0-9_]+)", raw_msg, re.I)
    if m_method:
        cls_name = m_method.group(1).split("\\")[-1].lower()
        meth_name = m_method.group(2).lower()
        return f"undefined_method:{cls_name}:{meth_name}"[:80]

    m_fn = re.search(r"call to undefined function\s+([A-Za-z0-9_\\]+)", raw_msg, re.I)
    if m_fn:
        fn_name = m_fn.group(1).split("\\")[-1].lower()
        return f"undefined_function:{fn_name}"[:80]

    m_cls = re.search(r"class\s+[\"']?([A-Za-z0-9_\\]+)[\"']?\s+not found", raw_msg, re.I)
    if m_cls:
        cls_name = m_cls.group(1).split("\\")[-1].lower()
        return f"undefined_class:{cls_name}"[:80]

    m_file = re.search(r"(?:failed opening required|failed to open stream)[^'\"]*['\"]([^'\"]+)['\"]", raw_msg, re.I)
    if m_file:
        bname = m_file.group(1).replace("\\", "/").rsplit("/", 1)[-1].lower()
        return f"missing_file:{bname}"[:80]
    if "no such file or directory" in low and file_hint:
        return f"missing_file:{file_hint}"[:80]

    if "syntax error" in low or "parseerror" in low or "parse error" in low:
        return f"syntax_error:{file_hint}"[:80] if file_hint else "syntax_error"

    if "typeerror" in low or "must be of type" in low:
        m_arg = re.search(r"argument\s+#?\d+\s*\(\$([A-Za-z0-9_]+)\)", raw_msg, re.I)
        if m_arg:
            return f"type_error:{m_arg.group(1).lower()}"[:80]
        return f"type_error:{file_hint}"[:80] if file_hint else "type_error"

    # Strip volatile line numbers/paths/synth order IDs before hashing unknown PHP errors
    norm = re.sub(r"[A-Za-z]:\\[^\s'\"]+|/[^\s'\"]+", "<path>", low)
    norm = re.sub(r"\bline\s+\d+|\b\d{4,}\b", "#", norm)
    norm = " ".join(norm.split())
    slug = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")[:28] or "error"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:6]
    return f"php_error:{slug}_{digest}"[:80]


def build_tool_verdict(
    *,
    execution_status: str,
    check_passed: bool | None,
    delivery_approved: bool = False,
    failure_class: str = "none",
    root_cause: str = "",
    affected_component: str = "",
    test_case: str = "",
    evidence_refs: Sequence[str] = (),
    next_allowed_action: str = "continue",
) -> dict[str, Any]:
    """Build a canonical structured verdict sub-object."""
    est = str(execution_status or "passed").strip().lower()
    if est not in _EXECUTION_STATUSES:
        est = "failed"
    fc = _normalize_failure_class(failure_class) if failure_class else "none"
    act = str(next_allowed_action or "continue").strip().lower()
    if act not in NEXT_ALLOWED_ACTIONS:
        act = "continue"
    refs = [str(r).strip()[:120] for r in (evidence_refs or ()) if str(r or "").strip()][:8]
    return {
        "execution_status": est,
        "check_passed": check_passed if check_passed is None else bool(check_passed),
        "delivery_approved": bool(delivery_approved),
        "failure_class": fc,
        "root_cause": str(root_cause or "").strip()[:160],
        "affected_component": str(affected_component or "").strip()[:120],
        "test_case": str(test_case or "").strip()[:80],
        "evidence_refs": refs,
        "next_allowed_action": act,
    }


def extract_tool_verdict(tool_name: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Extract or synthesize a structured verdict from a tool output dict."""
    if not isinstance(data, Mapping):
        return build_tool_verdict(
            execution_status="failed",
            check_passed=False,
            failure_class="tool_argument_error",
            next_allowed_action="fix_arguments",
        )
    existing = data.get("verdict")
    if isinstance(existing, Mapping) and str(existing.get("execution_status") or "").strip().lower() in _EXECUTION_STATUSES:
        return build_tool_verdict(
            execution_status=str(existing.get("execution_status")),
            check_passed=existing.get("check_passed"),
            delivery_approved=bool(existing.get("delivery_approved")),
            failure_class=str(existing.get("failure_class") or "none"),
            root_cause=str(existing.get("root_cause") or ""),
            affected_component=str(existing.get("affected_component") or ""),
            test_case=str(existing.get("test_case") or ""),
            evidence_refs=existing.get("evidence_refs") or (),
            next_allowed_action=str(existing.get("next_allowed_action") or "continue"),
        )

    clean_tool = str(tool_name or "").strip().lower()
    raw_exec = str(data.get("execution_status") or "").strip().lower()
    avail = str(data.get("availability") or "").strip().lower()
    err_cls = str(data.get("error_class") or data.get("error") or "").strip()
    reason = str(data.get("reason") or "").strip()
    root_cause = str(data.get("root_cause") or "").strip()
    explicit_fc = str(data.get("failure_class") or "").strip()
    issues = [str(x).strip() for x in (data.get("issues") or data.get("mismatches") or ()) if str(x).strip()]
    php_errors = [str(x).strip() for x in (data.get("php_errors") or ()) if str(x).strip()]
    failed_scens = [str(x).strip() for x in (data.get("failed_scenarios") or ()) if str(x).strip()]
    missing_caps = [
        str(m.get("reason") or m.get("job") or "")
        for m in (data.get("missing_capabilities") or ())
        if isinstance(m, Mapping)
    ]

    refs: list[str] = []
    for key in ("artifact_path", "artifact", "path"):
        val = str(data.get(key) or "").strip()
        if val:
            refs.append(val)

    if raw_exec == "timeout" or "timeout" in err_cls.lower() or reason == "timeout":
        return build_tool_verdict(
            execution_status="timeout",
            check_passed=False,
            failure_class="timeout",
            root_cause=root_cause or err_cls or "timeout",
            evidence_refs=refs,
            next_allowed_action="reconcile_timeout",
        )
    if raw_exec == "unavailable" or avail == "unavailable":
        rc = root_cause or reason or (missing_caps[0] if missing_caps else "runtime_unavailable")
        return build_tool_verdict(
            execution_status="unavailable",
            check_passed=False,
            failure_class="environment_missing",
            root_cause=rc,
            test_case=failed_scens[0] if failed_scens else "",
            evidence_refs=refs,
            next_allowed_action="recheck_environment",
        )
    if raw_exec == "stale" or err_cls in {"RevisionStale", "StalePlan", "RevisionChanged"}:
        return build_tool_verdict(
            execution_status="stale",
            check_passed=False,
            failure_class="stale_revision",
            root_cause=root_cause or err_cls or reason,
            evidence_refs=refs,
            next_allowed_action="continue",
        )

    if data.get("ok") is not True:
        raw_php_first = (data.get("php_errors") or [None])[0]
        php_norm = normalize_php_error_root_cause(raw_php_first) if raw_php_first else ""
        fc = _normalize_failure_class(explicit_fc or err_cls or reason or php_norm or (php_errors[0] if php_errors else ""))
        next_act = "fix_arguments" if fc == "tool_argument_error" else ("regenerate_image" if fc == "image_corrupt" else "fix_code")
        return build_tool_verdict(
            execution_status="failed",
            check_passed=False,
            failure_class=fc,
            root_cause=root_cause or err_cls or reason or php_norm or "failed",
            test_case=failed_scens[0] if failed_scens else "",
            evidence_refs=refs,
            next_allowed_action=next_act,
        )

    status = str(data.get("status") or "").strip().lower()
    if status == "checks_incomplete":
        unavail = [str(x) for x in (data.get("unavailable_jobs") or ()) if str(x).strip()]
        nrr = [str(x) for x in (data.get("non_retryable_reasons") or ()) if str(x).strip()]
        return build_tool_verdict(
            execution_status="incomplete",
            check_passed=False,
            failure_class="environment_missing" if (unavail or nrr) else "static_check_failed",
            root_cause=nrr[0] if nrr else (unavail[0] if unavail else "checks_incomplete"),
            affected_component=unavail[0] if unavail else "",
            evidence_refs=refs,
            next_allowed_action="recheck_environment" if (unavail or nrr) else "fix_code",
        )
    if status == "tests_failed":
        findings = [str(x) for x in (data.get("findings") or ()) if str(x).strip()]
        fc = _normalize_failure_class(explicit_fc or (findings[0] if findings else "static_check_failed"))
        return build_tool_verdict(
            execution_status="failed",
            check_passed=False,
            failure_class=fc,
            root_cause=root_cause or (findings[0] if findings else "tests_failed"),
            evidence_refs=refs,
            next_allowed_action="fix_code",
        )

    if data.get("passed") is False or bool(php_errors) or data.get("render_verified") is False:
        raw_php_first = (data.get("php_errors") or [None])[0]
        php_norm = normalize_php_error_root_cause(raw_php_first) if raw_php_first else ""
        first_issue = issues[0] if issues else ""
        resolved_rc = root_cause or (
            php_norm if (php_norm and (not first_issue or first_issue == "php_runtime_error")) else (first_issue or php_norm or reason)
        )
        cause_src = (
            explicit_fc
            or resolved_rc
            or reason
            or (php_errors[0] if php_errors else "")
        )
        fc = _normalize_failure_class(cause_src or "render_mismatch")
        return build_tool_verdict(
            execution_status="failed",
            check_passed=False,
            failure_class=fc,
            root_cause=resolved_rc or (php_errors[0] if php_errors else reason),
            test_case=failed_scens[0] if failed_scens else "",
            evidence_refs=refs,
            next_allowed_action="fix_code",
        )

    if clean_tool in {"wp_verify_acceptance_criteria", "wp_verify_mission_completion"}:
        ready = data.get("ready_for_staging") is True
        blocks = [str(x) for x in (data.get("blocking_reasons") or ()) if str(x).strip()]
        return build_tool_verdict(
            execution_status="passed" if ready else "failed",
            check_passed=ready,
            delivery_approved=ready,
            failure_class=_normalize_failure_class(blocks[0]) if (not ready and blocks) else ("none" if ready else "policy_conflict"),
            root_cause="" if ready else (blocks[0] if blocks else "not_ready_for_staging"),
            evidence_refs=refs,
            next_allowed_action="ready_for_staging" if ready else "fix_code",
        )

    if clean_tool == "wp_preview_page" and data.get("preview_rendered_changes") is False:
        return build_tool_verdict(
            execution_status="failed",
            check_passed=False,
            failure_class="render_mismatch",
            root_cause=str(data.get("preview_noop_reason") or "preview_noop"),
            evidence_refs=refs,
            next_allowed_action="fix_code",
        )

    return build_tool_verdict(
        execution_status="passed",
        check_passed=True,
        delivery_approved=bool(data.get("ready_for_staging")) if "ready_for_staging" in data else False,
        failure_class="none",
        root_cause="",
        evidence_refs=refs,
        next_allowed_action="continue",
    )


__all__ = [
    "FAILURE_CLASSES",
    "NEXT_ALLOWED_ACTIONS",
    "build_tool_verdict",
    "extract_tool_verdict",
]
