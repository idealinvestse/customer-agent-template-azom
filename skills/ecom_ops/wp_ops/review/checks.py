"""Named WordPress review checks with honest process evidence.

Only PHP syntax lint runs locally, through the fixed ``php -l`` command (which
parses but does not execute the reviewed PHP). Other executable checks require
the isolated runtime that is not wired yet and stay unavailable.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ecom_ops import clock as wall_clock
from ecom_ops.integrations.wp_review_process import run_php_lint
from ecom_ops.wp_ops.file_policy import is_safe_pure_css_file
from ecom_ops.wp_ops.pii import detect_pii_kinds
from ecom_ops.wp_ops.review.risk import ORDER_RISK_RE

_ORDER = ORDER_RISK_RE
_PAGE_DRAFT_ONLY_FILES = frozenset({"page_draft.json", "preview_overlay.json"})
_PAGE_DRAFT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,79}$")
_PAGE_DRAFT_UNSAFE_HTML_RE = re.compile(
    r"(?i)<\?|<script\b|<iframe\b|<object\b|<embed\b|javascript\s*:|vbscript\s*:|\bon[a-z0-9_-]+\s*="
)
JOBS = (
    "php_lint",
    "wpcs_php",
    "plugin_check",
    "phpunit",
    "assets_lint",
    "woo_static",
    "browser_smoke",
    "egress_probe",
    "page_draft_validate",
)
_UNAVAILABLE = {
    "wpcs_php": "isolated_phpcs_runtime_unavailable",
    "plugin_check": "isolated_plugin_check_runtime_unavailable",
    "phpunit": "isolated_phpunit_runtime_unavailable",
    "assets_lint": "isolated_assets_runtime_unavailable",
    "browser_smoke": "wordpress_browser_runtime_unavailable",
    "egress_probe": "isolated_egress_runtime_unavailable",
}
PROFILE = "wp-review-catalog"
PROFILE_VERSION = "1"
_POLICY = frozenset({"required", "optional", "not_applicable"})


def _php(files: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(rel, text) for rel, text in files if rel.lower().endswith(".php")]


def _has_tests(files: list[tuple[str, str]]) -> bool:
    for rel, _text in files:
        name = rel.rsplit("/", 1)[-1]
        if "/tests/" in f"/{rel}" or rel.startswith("tests/") or name.endswith("Test.php"):
            return True
    return False


def is_page_draft_only(files: list[tuple[str, str]]) -> bool:
    """Return True when ``files`` contains ``page_draft.json`` and no theme/plugin code edits."""
    if not files:
        return False
    norm_rels = [str(rel or "").strip().replace("\\", "/") for rel, _text in files]
    return "page_draft.json" in norm_rels and all(rel in _PAGE_DRAFT_ONLY_FILES for rel in norm_rels)


def requirements(kind: str, files: list[tuple[str, str]], risk: str) -> dict[str, str]:
    if is_page_draft_only(files):
        return {
            "php_lint": "not_applicable",
            "wpcs_php": "not_applicable",
            "plugin_check": "not_applicable",
            "phpunit": "not_applicable",
            "assets_lint": "not_applicable",
            "woo_static": "not_applicable",
            "browser_smoke": "not_applicable",
            "egress_probe": "not_applicable",
            "page_draft_validate": "required",
        }
    has_php = bool(_php(files))
    visual = kind == "theme" and any(rel.endswith((".css", ".php", ".js", ".html")) for rel, _text in files)
    if kind == "plugin":
        orderish = risk == "high" or any(
            ORDER_RISK_RE.search(rel) or ORDER_RISK_RE.search(text) for rel, text in files
        )
    else:
        # Themes do not carry WooCommerce plugin headers; trigger woo_static when
        # theme PHP touches legacy shop_order CPT or overrides thankyou/order-confirmation.
        has_thankyou_tpl = any(
            rel.lower().replace("\\", "/").endswith(
                ("woocommerce/checkout/thankyou.php", "templates/order-confirmation.html")
            )
            for rel, _text in files
        )
        orderish = any("shop_order" in text for _rel, text in _php(files)) or has_thankyou_tpl
    has_lock = any(rel.endswith("package-lock.json") for rel, _text in files)
    return {
        "php_lint": "required" if has_php else "not_applicable",
        "wpcs_php": "optional" if has_php else "not_applicable",
        "plugin_check": "optional" if kind == "plugin" else "not_applicable",
        "phpunit": "required" if _has_tests(files) else "not_applicable",
        "assets_lint": "optional" if has_lock else "not_applicable",
        "woo_static": "required" if orderish else "not_applicable",
        "browser_smoke": "optional" if visual else "not_applicable",
        "egress_probe": "optional",
        "page_draft_validate": "not_applicable",
    }


def _now() -> str:
    return wall_clock.now_iso()


def _row(job: str, status: str, **extra: object) -> dict:
    body: dict = {
        "job": job,
        "status": status,
        "summary": f"{job} {status}",
        "command": None,
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "artifact_path": None,
        "executed": False,
        "simulated": False,
    }
    body.update(extra)
    return body


def _unavailable(job: str, reason: str, **extra: object) -> dict:
    return _row(
        job,
        "unavailable",
        availability="unavailable",
        reason=reason,
        summary=f"{job} unavailable: {reason}",
        **extra,
    )


def _artifact(artifact_dir: Path | None, job: str, payload: dict) -> str | None:
    if artifact_dir is None:
        return None
    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_dir / f"{job}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def _php_lint(files: list[tuple[str, str]], artifact_dir: Path | None) -> dict:
    return run_php_lint(_php(files), artifact_dir)


def _wpcs_php(
    files: list[tuple[str, str]],
    artifact_dir: Path | None,
    *,
    runtime_dir: Path | None = None,
) -> dict:
    from ecom_ops.integrations.wp.wpcs_check import run_wpcs_php

    outcome = run_wpcs_php(files, artifact_dir, runtime_dir=runtime_dir)
    if outcome.get("available") is False:
        return _unavailable(
            "wpcs_php",
            str(outcome.get("reason") or _UNAVAILABLE["wpcs_php"]),
        )
    return outcome


def _woo_static(
    files: list[tuple[str, str]],
    artifact_dir: Path | None,
    *,
    kind: str = "plugin",
) -> dict:
    from ecom_ops.wp_ops.woo_templates import audit_overrides

    started = _now()
    joined = "\n".join(text for _rel, text in files)
    findings: list[str] = []
    if kind == "plugin":
        if "WC tested up to" not in joined:
            findings.append("wc_tested_up_to")
        if "declare_compatibility" not in joined or "custom_order_tables" not in joined:
            findings.append("hpos_declaration")
    if "shop_order" in joined:
        findings.append("shop_order")
    ov_audit = audit_overrides(files)
    if ov_audit.get("missing_thankyou_hooks"):
        findings.append("missing_woocommerce_thankyou_hook")
    for ov_item in ov_audit.get("items") or []:
        if not isinstance(ov_item, dict):
            continue
        if "missing_thankyou_order_id_arg" in (ov_item.get("hook_warnings") or []):
            findings.append("missing_thankyou_order_id_arg")
    for rel, content in files:
        norm_rel = str(rel or "").strip().replace("\\", "/").lower()
        if norm_rel == "templates/order-confirmation.html" or norm_rel.endswith(
            "/templates/order-confirmation.html"
        ):
            if re.search(r"<\?(?:php|=)?|<script\b|<iframe\b|\bon[a-z]+\s*=", content, re.I):
                findings.append("unsafe_block_template_markup")
            if "woocommerce/order-confirmation-" not in content:
                findings.append("missing_order_confirmation_blocks")
    findings = list(dict.fromkeys(findings))
    status = "failed" if findings else "passed"
    row = _row(
        "woo_static",
        status,
        command="internal:woo_static",
        started_at=started,
        finished_at=_now(),
        exit_code=1 if findings else 0,
        executed=True,
        simulated=False,
        declaration_is_not_proof=True,
        evidence_class="static_precheck",
        runtime_proof=False,
        findings=findings,
        summary=f"Woo static pre-check: {len(findings)} finding(s); not runtime verification",
    )
    row["artifact_path"] = _artifact(artifact_dir, "woo_static", {"job": "woo_static", "findings": findings})
    return row


def _page_draft_validate(files: list[tuple[str, str]], artifact_dir: Path | None) -> dict:
    started = _now()
    findings: list[str] = []
    raw_draft = next(
        (text for rel, text in files if str(rel or "").strip().replace("\\", "/") == "page_draft.json"),
        "",
    )
    if not raw_draft:
        findings.append("page_draft_missing")
        draft_obj: dict | None = None
    elif len(raw_draft.encode("utf-8")) > 65536:
        findings.append("page_draft_too_large")
        draft_obj = None
    else:
        try:
            parsed = json.loads(raw_draft)
            draft_obj = parsed if isinstance(parsed, dict) else None
            if draft_obj is None:
                findings.append("page_draft_not_object")
        except json.JSONDecodeError:
            findings.append("page_draft_invalid_json")
            draft_obj = None

    if draft_obj is not None:
        slug = str(draft_obj.get("slug") or "").strip().strip("/").lower()
        if not slug or _PAGE_DRAFT_SLUG_RE.fullmatch(slug) is None:
            findings.append("invalid_slug")
        title = str(draft_obj.get("title") or "").strip()
        if not title or len(title) > 200:
            findings.append("invalid_title")
        body_html = str(draft_obj.get("body_html") or "")
        if not body_html.strip():
            findings.append("empty_body_html")
        elif _PAGE_DRAFT_UNSAFE_HTML_RE.search(body_html):
            findings.append("unsafe_body_html")
        page_css = str(draft_obj.get("page_css") or "")
        if page_css.strip() and not is_safe_pure_css_file("page-draft.css", page_css):
            findings.append("unsafe_page_css")
        pii_kinds = detect_pii_kinds(draft_obj)
        if pii_kinds:
            findings.extend(f"pii_detected:{k}" for k in pii_kinds)
        shell_path = str(draft_obj.get("shell_path") or "/").strip() or "/"
        from ecom_ops.integrations.wp.http_guard import validate_preview_path
        from ecom_ops.wp_ops.review.workspace_io import ReviewError

        try:
            validate_preview_path(shell_path)
        except ReviewError:
            findings.append("invalid_shell_path")

    status = "failed" if findings else "passed"
    row = _row(
        "page_draft_validate",
        status,
        command="internal:page_draft_validate",
        started_at=started,
        finished_at=_now(),
        exit_code=1 if findings else 0,
        executed=True,
        simulated=False,
        findings=findings,
        summary=(
            "page_draft_validate passed: JSON, HTML, CSS, shell_path, zero-PII verified"
            if not findings
            else f"page_draft_validate failed: {len(findings)} finding(s)"
        ),
    )
    row["artifact_path"] = _artifact(
        artifact_dir,
        "page_draft_validate",
        {"job": "page_draft_validate", "findings": findings},
    )
    return row


def run_job(
    job: str,
    kind: str,
    files: list[tuple[str, str]],
    risk: str,
    *,
    artifact_dir: Path | None = None,
    runtime_dir: Path | None = None,
) -> dict:
    """Return process evidence. No unavailable or simulated check can pass."""
    if job not in JOBS:
        return _unavailable(job, "unknown_job")
    level = requirements(kind, files, risk)[job]
    if level == "not_applicable":
        return _row(job, "not_applicable", summary=f"{job} not applicable", reason="no_matching_files")
    if job == "php_lint":
        return _php_lint(files, artifact_dir)
    if job == "wpcs_php":
        return _wpcs_php(files, artifact_dir, runtime_dir=runtime_dir)
    if job == "woo_static":
        return _woo_static(files, artifact_dir, kind=kind)
    if job == "page_draft_validate":
        return _page_draft_validate(files, artifact_dir)
    return _unavailable(job, _UNAVAILABLE.get(job, "runtime_unavailable"))


def run_catalog(
    kind: str,
    files: list[tuple[str, str]],
    risk: str,
    *,
    artifact_dir: Path | None = None,
) -> list[dict]:
    return [run_job(job, kind, files, risk, artifact_dir=artifact_dir) for job in JOBS]


def _passed_row(row: object) -> bool:
    if not isinstance(row, dict) or row.get("status") != "passed":
        return False
    if row.get("executed") is not True or row.get("simulated") is not False or row.get("exit_code") != 0:
        return False
    if not isinstance(row.get("command"), (str, list)) or not row.get("started_at") or not row.get("finished_at"):
        return False
    if row.get("job") == "woo_static":
        if row.get("evidence_class") != "static_precheck" or row.get("runtime_proof") is not False:
            return False
    return True


def suite_status(kind: str, files: list[tuple[str, str]], risk: str, results: list[dict]) -> str:
    """Required jobs need real process evidence. Policy comes from ``requirements``."""
    needed = requirements(kind, files, risk)
    rows = [row for row in results if isinstance(row, dict)]
    jobs = [row.get("job") for row in rows]
    duplicate = len(jobs) != len(set(jobs))
    by_job = {row.get("job"): row for row in rows}
    failed = any(
        row.get("status") == "failed"
        and needed.get(row.get("job")) in {"required", "optional"}
        for row in rows
    )
    incomplete = duplicate
    for job, level in needed.items():
        row = by_job.get(job)
        if level == "not_applicable":
            if isinstance(row, dict) and row.get("status") == "passed":
                incomplete = True
            continue
        if level != "required":
            continue
        if not _passed_row(row):
            incomplete = True
    if failed:
        return "tests_failed"
    if incomplete:
        return "checks_incomplete"
    return "tests_passed"


def stamp_run(
    results: list[dict],
    *,
    run_id: str,
    site_id: str,
    plan_id: str,
    base_sha256: str,
    work_sha256: str,
    policy: dict[str, str],
    profile: str,
    profile_version: str,
) -> list[dict]:
    """Copy check rows and bind them to one snapshot. Source text stays out."""
    stamped: list[dict] = []
    for row in results:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        job = str(item.get("job") or "")
        item["run_id"] = run_id
        item["site_id"] = site_id
        item["plan_id"] = plan_id
        item["base_sha256"] = base_sha256
        item["work_sha256"] = work_sha256
        item["policy"] = policy.get(job, "not_applicable")
        item["profile"] = profile
        item["profile_version"] = profile_version
        if job == "woo_static":
            item["evidence_class"] = "static_precheck"
            item["runtime_proof"] = False
        stamped.append(item)
    return stamped


def bind_artifacts(artifact_dir: Path | None, results: list[dict], binding: dict) -> None:
    """Add the run id to JSON artifacts that this run already wrote."""
    if artifact_dir is None:
        return
    root = artifact_dir.resolve()
    extra = {
        key: binding.get(key)
        for key in (
            "run_id",
            "site_id",
            "plan_id",
            "base_sha256",
            "work_sha256",
            "profile",
            "profile_version",
        )
    }
    for row in results:
        raw = row.get("artifact_path")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            path = Path(raw).resolve()
        except OSError:
            continue
        if path.parent != root or not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if not isinstance(payload, dict):
            continue
        payload["evidence"] = extra
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def run_is_publishable(
    kind: str,
    files: list[tuple[str, str]],
    risk: str,
    results: list[dict],
    binding: dict,
) -> bool:
    """True only when the server policy and this snapshot's rows still agree."""
    if suite_status(kind, files, risk, results) != "tests_passed":
        return False
    if not isinstance(binding, dict) or binding.get("published") is not True:
        return False
    run_id = binding.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return False
    if binding.get("profile") != PROFILE or binding.get("profile_version") != PROFILE_VERSION:
        return False
    needed = requirements(kind, files, risk)
    if binding.get("policy") != needed:
        return False
    by_job = {row.get("job"): row for row in results if isinstance(row, dict)}
    for job, level in needed.items():
        if level != "required":
            continue
        row = by_job.get(job)
        if not isinstance(row, dict) or row.get("run_id") != run_id or row.get("policy") != level:
            return False
        for key in ("site_id", "plan_id", "base_sha256", "work_sha256", "profile", "profile_version"):
            if row.get(key) != binding.get(key):
                return False
    return True


def public_policy(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    policy: dict[str, str] = {}
    for key, value in raw.items():
        if key in JOBS and value in _POLICY:
            policy[str(key)] = str(value)
    return policy


__all__ = [
    "JOBS",
    "PROFILE",
    "PROFILE_VERSION",
    "_ORDER",
    "bind_artifacts",
    "public_policy",
    "requirements",
    "run_catalog",
    "run_is_publishable",
    "run_job",
    "stamp_run",
    "suite_status",
]
