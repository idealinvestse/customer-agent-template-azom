"""Isolated PHPCS / WordPress Coding Standards (WPCS) check runner.

Executes ``phpcs --standard=WordPress --report=json`` without shell invocation,
preferring a pinned manifest under ``AZOM_WP_RUNTIME_DIR/wpcs/manifest.json`` and
falling back to a verified ``phpcs`` binary on ``PATH`` with ``WordPress``
standards installed. Fails closed with ``isolated_phpcs_runtime_unavailable`` when
neither runtime is available.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.process_env import probe_subprocess_env
from ecom_ops.integrations.wp.process_env import utc_now_iso as _now
from ecom_ops.integrations.wp_runtime_fetch import resolve_php_from_manifest

_LOG = logging.getLogger(__name__)
_PHPCS_STANDARD = "WordPress"
_PHPCS_STD_TOKEN_RE = re.compile(r"\bWordPress\b")
_PHPCS_VER_RE = re.compile(r"version\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", re.I)
_MAX_FINDINGS = 50


def _is_within(child: Path, parent: Path) -> bool:
    try:
        resolved_child = child.resolve()
        resolved_parent = parent.resolve()
        return resolved_child == resolved_parent or resolved_parent in resolved_child.parents
    except OSError:
        return False


def _default_runtime_dir() -> Path | None:
    raw = str(os.environ.get("AZOM_WP_RUNTIME_DIR") or "").strip()
    if raw:
        return Path(raw)
    try:
        from ecom_ops.integrations.wp.local_runtime import runtime_dir_from_env

        candidate = runtime_dir_from_env()
        if candidate.exists():
            return candidate
    except (OSError, ValueError, RuntimeError) as exc:
        _LOG.debug("wpcs_default_runtime_dir_unavailable (%s)", type(exc).__name__)
    return None


def _hash_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_wpcs_runtime(*, runtime_dir: Path | None = None) -> dict[str, Any]:
    """Resolve an isolated or verified system PHPCS + WPCS runtime."""
    base_dir = Path(runtime_dir) if runtime_dir is not None else _default_runtime_dir()
    if base_dir is not None:
        wpcs_root = base_dir / "wpcs"
        manifest_path = wpcs_root / "manifest.json"
        try:
            if manifest_path.is_file() and not manifest_path.is_symlink():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(manifest, dict):
                    raw_phpcs = str(manifest.get("phpcs_path") or "").strip()
                    standard = str(manifest.get("standard") or _PHPCS_STANDARD).strip() or _PHPCS_STANDARD
                    if raw_phpcs and standard == _PHPCS_STANDARD:
                        phpcs_candidate = Path(raw_phpcs)
                        if not phpcs_candidate.is_absolute():
                            phpcs_candidate = wpcs_root / phpcs_candidate
                        if (
                            phpcs_candidate.is_file()
                            and not phpcs_candidate.is_symlink()
                            and _is_within(phpcs_candidate, base_dir)
                        ):
                            raw_installed = str(manifest.get("installed_paths") or "").strip()
                            installed_str = ""
                            installed_ok = True
                            if raw_installed:
                                inst_parts: list[str] = []
                                for part in raw_installed.split(","):
                                    clean_part = part.strip()
                                    if not clean_part:
                                        continue
                                    p = Path(clean_part)
                                    if not p.is_absolute():
                                        p = wpcs_root / p
                                    if not p.exists() or p.is_symlink() or not _is_within(p, base_dir):
                                        installed_ok = False
                                        break
                                    inst_parts.append(str(p.resolve()))
                                installed_str = ",".join(inst_parts)
                            cmd_prefix: list[str] = []
                            raw_php = str(manifest.get("php_path") or "").strip()
                            php_bin: str | None = None
                            if raw_php:
                                p_php = Path(raw_php)
                                if not p_php.is_absolute():
                                    p_php = base_dir / p_php
                                if p_php.is_file() and not p_php.is_symlink() and _is_within(p_php, base_dir):
                                    php_bin = str(p_php.resolve())
                            if php_bin is None and phpcs_candidate.suffix.lower() in {".phar", ".php"}:
                                from_manifest = resolve_php_from_manifest(base_dir)
                                php_bin = str(from_manifest) if from_manifest else shutil.which("php")
                            if phpcs_candidate.suffix.lower() in {".phar", ".php"}:
                                if php_bin:
                                    cmd_prefix = [php_bin, str(phpcs_candidate.resolve())]
                                else:
                                    installed_ok = False
                            else:
                                cmd_prefix = [str(phpcs_candidate.resolve())]
                            if installed_ok and cmd_prefix:
                                phpcs_ver = str(manifest.get("phpcs_version") or "").strip()[:32]
                                wpcs_ver = str(manifest.get("wpcs_version") or "").strip()[:32]
                                fp_payload = {
                                    "available": True,
                                    "source": "runtime_manifest",
                                    "standard": standard,
                                    "phpcs_version": phpcs_ver,
                                    "wpcs_version": wpcs_ver,
                                    "phpcs_path": str(phpcs_candidate.resolve()),
                                    "installed_paths": installed_str,
                                }
                                return {
                                    "available": True,
                                    "source": "runtime_manifest",
                                    "command_prefix": cmd_prefix,
                                    "installed_paths": installed_str,
                                    "phpcs_version": phpcs_ver,
                                    "wpcs_version": wpcs_ver,
                                    "standard": standard,
                                    "fingerprint": _hash_fingerprint(fp_payload),
                                    "reason": "",
                                }
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    phpcs_bin = shutil.which("phpcs")
    if phpcs_bin:
        env = probe_subprocess_env()
        try:
            ver_run = subprocess.run(
                [phpcs_bin, "--version"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=env,
            )
            std_run = subprocess.run(
                [phpcs_bin, "-i"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=env,
            )
            ver_text = f"{ver_run.stdout or ''}\n{ver_run.stderr or ''}"
            std_text = f"{std_run.stdout or ''}\n{std_run.stderr or ''}"
            if (
                ver_run.returncode == 0
                and std_run.returncode == 0
                and _PHPCS_STD_TOKEN_RE.search(std_text) is not None
            ):
                ver_match = _PHPCS_VER_RE.search(ver_text)
                phpcs_ver = ver_match.group(1) if ver_match else "system"
                fp_payload = {
                    "available": True,
                    "source": "path",
                    "standard": _PHPCS_STANDARD,
                    "phpcs_version": phpcs_ver,
                    "phpcs_bin": str(Path(phpcs_bin).resolve()),
                    "standards": " ".join(std_text.split())[:200],
                }
                return {
                    "available": True,
                    "source": "path",
                    "command_prefix": [phpcs_bin],
                    "installed_paths": "",
                    "phpcs_version": phpcs_ver,
                    "wpcs_version": "installed",
                    "standard": _PHPCS_STANDARD,
                    "fingerprint": _hash_fingerprint(fp_payload),
                    "reason": "",
                }
        except (OSError, subprocess.SubprocessError):
            pass

    return {
        "available": False,
        "source": "none",
        "command_prefix": [],
        "installed_paths": "",
        "phpcs_version": "",
        "wpcs_version": "",
        "standard": _PHPCS_STANDARD,
        "fingerprint": _hash_fingerprint(
            {"available": False, "reason": "isolated_phpcs_runtime_unavailable"}
        ),
        "reason": "isolated_phpcs_runtime_unavailable",
    }


def _safe_rel_path(rel: str) -> str | None:
    clean = str(rel or "").strip().replace("\\", "/")
    if not clean or clean.startswith("/") or "\x00" in clean:
        return None
    parts = clean.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        return None
    if ":" in parts[0]:
        return None
    return "/".join(parts)


def _normalize_reported_file(raw_path: str, root: Path, known_rels: dict[str, str]) -> str:
    norm = str(raw_path or "").replace("\\", "/")
    try:
        cand = Path(raw_path).resolve()
        root_resolved = root.resolve()
        if _is_within(cand, root_resolved):
            return cand.relative_to(root_resolved).as_posix()
    except OSError:
        pass
    for rel in known_rels.values():
        if norm == rel or norm.endswith("/" + rel):
            return rel
    return norm.rsplit("/", 1)[-1] or norm


def run_wpcs_php(
    files: list[tuple[str, str]],
    artifact_dir: Path | None = None,
    *,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    """Run PHPCS with ``WordPress`` coding standard on reviewed ``.php`` files."""
    runtime = resolve_wpcs_runtime(runtime_dir=runtime_dir)
    if not runtime.get("available"):
        return {
            "available": False,
            "reason": str(runtime.get("reason") or "isolated_phpcs_runtime_unavailable"),
        }

    php_entries: list[tuple[str, str]] = []
    for rel, text in files:
        if not str(rel or "").lower().endswith(".php"):
            continue
        safe_rel = _safe_rel_path(rel)
        if safe_rel is not None:
            php_entries.append((safe_rel, str(text or "")))

    started = _now()
    standard = str(runtime.get("standard") or _PHPCS_STANDARD)
    cmd_prefix = list(runtime.get("command_prefix") or [])
    installed_paths = str(runtime.get("installed_paths") or "")
    redacted_cmd = [*cmd_prefix]
    if installed_paths:
        redacted_cmd.extend(["--runtime-set", "installed_paths", "<wpcs>"])
    redacted_cmd.extend([f"--standard={standard}", "--report=json", "--no-colors", "-q", "<reviewed-files>"])

    if not php_entries:
        finished = _now()
        payload = {
            "job": "wpcs_php",
            "standard": standard,
            "phpcs_version": runtime.get("phpcs_version") or "",
            "wpcs_version": runtime.get("wpcs_version") or "",
            "files_checked": 0,
            "error_count": 0,
            "warning_count": 0,
            "findings": [],
            "advisory_warnings": [],
        }
        artifact_path = _write_wpcs_artifact(artifact_dir, payload)
        return {
            "job": "wpcs_php",
            "status": "passed",
            "command": redacted_cmd,
            "started_at": started,
            "finished_at": finished,
            "exit_code": 0,
            "artifact_path": artifact_path,
            "executed": True,
            "simulated": False,
            "findings": [],
            "advisory_warnings": [],
            "error_count": 0,
            "warning_count": 0,
            "phpcs_version": str(runtime.get("phpcs_version") or ""),
            "wpcs_version": str(runtime.get("wpcs_version") or ""),
            "runtime_source": str(runtime.get("source") or ""),
            "summary": "wpcs_php passed: 0 PHP file(s)",
        }

    timed_out = False
    parse_error = ""
    raw_returncode: int | None = None
    error_items: list[dict[str, Any]] = []
    warning_items: list[dict[str, Any]] = []

    try:
        with tempfile.TemporaryDirectory(prefix="azom-wpcs-") as folder:
            root = Path(folder)
            known_rels: dict[str, str] = {}
            rel_targets: list[str] = []
            for safe_rel, content in php_entries:
                target = (root / safe_rel).resolve()
                if not _is_within(target, root):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("utf-8"))
                known_rels[str(target)] = safe_rel
                rel_targets.append(safe_rel)

            exec_cmd = [*cmd_prefix]
            if installed_paths:
                exec_cmd.extend(["--runtime-set", "installed_paths", installed_paths])
            exec_cmd.extend(
                [f"--standard={standard}", "--report=json", "--no-colors", "-q", *rel_targets]
            )
            try:
                proc = subprocess.run(
                    exec_cmd,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    cwd=str(root),
                    env=probe_subprocess_env(),
                )
                raw_returncode = proc.returncode
                stdout_text = str(proc.stdout or "").strip()
                stderr_text = str(proc.stderr or "").strip()
                if not stdout_text:
                    parse_error = stderr_text[:200] or f"phpcs_empty_report_exit_{raw_returncode}"
                    parsed = {}
                else:
                    try:
                        parsed = json.loads(stdout_text)
                    except json.JSONDecodeError:
                        parse_error = (stderr_text or stdout_text or "invalid_phpcs_json")[:200]
                        parsed = {}
                if not parse_error:
                    if not isinstance(parsed, dict):
                        parse_error = "phpcs_report_not_object"
                    elif not isinstance(parsed.get("files"), dict):
                        parse_error = "phpcs_report_files_missing"
                    elif not isinstance(parsed.get("totals"), dict):
                        parse_error = "phpcs_report_totals_missing"
                if not parse_error and isinstance(parsed, dict):
                    totals_raw = parsed.get("totals") or {}
                    try:
                        totals_errors = int(totals_raw.get("errors", 0))
                        totals_warnings = int(totals_raw.get("warnings", 0))
                    except (TypeError, ValueError):
                        parse_error = "phpcs_report_totals_invalid"
                        totals_errors = 0
                        totals_warnings = 0
                else:
                    totals_errors = 0
                    totals_warnings = 0
                if not parse_error and isinstance(parsed, dict) and isinstance(parsed.get("files"), dict):
                    reported_rels: set[str] = set()
                    for file_key, file_info in parsed["files"].items():
                        if not isinstance(file_info, dict):
                            parse_error = "phpcs_report_file_entry_invalid"
                            break
                        if not isinstance(file_info.get("messages", []), list):
                            parse_error = "phpcs_report_file_messages_invalid"
                            break
                        rel_file = _normalize_reported_file(str(file_key), root, known_rels)
                        reported_rels.add(rel_file)
                        for msg in file_info.get("messages") or []:
                            if not isinstance(msg, dict):
                                continue
                            mtype = str(msg.get("type") or "ERROR").upper()
                            item = {
                                "file": rel_file,
                                "line": int(msg.get("line") or 0),
                                "column": int(msg.get("column") or 0),
                                "source": str(msg.get("source") or ""),
                                "message": str(msg.get("message") or "").strip()[:300],
                                "type": mtype,
                            }
                            if mtype == "WARNING":
                                warning_items.append(item)
                            else:
                                error_items.append(item)
                    if not parse_error:
                        expected_rels = set(rel_targets)
                        if expected_rels and not expected_rels.issubset(reported_rels):
                            missing = sorted(expected_rels - reported_rels)[:3]
                            parse_error = f"phpcs_report_files_incomplete:{','.join(missing)}"
                        elif totals_errors != len(error_items):
                            parse_error = (
                                f"phpcs_report_totals_mismatch:errors={totals_errors} "
                                f"items={len(error_items)}"
                            )
                        elif totals_warnings != len(warning_items):
                            parse_error = (
                                f"phpcs_report_totals_mismatch:warnings={totals_warnings} "
                                f"items={len(warning_items)}"
                            )
                        elif raw_returncode == 0 and (totals_errors > 0 or len(error_items) > 0):
                            parse_error = "phpcs_exit_code_inconsistent:exit_0_with_errors"
                        elif raw_returncode in {1, 2} and totals_errors == 0 and len(error_items) == 0 and totals_warnings == 0:
                            parse_error = f"phpcs_exit_code_inconsistent:exit_{raw_returncode}_clean_report"
                        elif raw_returncode not in {0, 1, 2}:
                            parse_error = stderr_text[:200] or f"phpcs_exit_{raw_returncode}"
            except subprocess.TimeoutExpired:
                timed_out = True
    except OSError as exc:
        return {
            "available": False,
            "reason": f"isolated_phpcs_runtime_unavailable ({type(exc).__name__})",
        }

    finished = _now()
    findings: list[str] = [
        f"{item['file']}:{item['line']}:{item['column']} [{item['source'] or 'WordPress'}] {item['message']}"
        for item in error_items[:_MAX_FINDINGS]
    ]
    advisory_warnings: list[str] = [
        f"{item['file']}:{item['line']}:{item['column']} [{item['source'] or 'WordPress'}] {item['message']}"
        for item in warning_items[:_MAX_FINDINGS]
    ]
    if parse_error:
        findings.insert(0, f"phpcs_parse_error: {parse_error}")
    if timed_out:
        findings.insert(0, "wpcs_timeout")

    passed = (
        not timed_out
        and not parse_error
        and raw_returncode in {0, 1, 2}
        and len(error_items) == 0
    )
    row_exit = 0 if passed else (124 if timed_out else (raw_returncode if raw_returncode not in {None, 0} else 1))
    reason = "timeout" if timed_out else ("wpcs_parse_error" if parse_error else ("wpcs_errors" if not passed else ""))

    payload = {
        "job": "wpcs_php",
        "standard": standard,
        "phpcs_version": str(runtime.get("phpcs_version") or ""),
        "wpcs_version": str(runtime.get("wpcs_version") or ""),
        "runtime_source": str(runtime.get("source") or ""),
        "files_checked": len(php_entries),
        "error_count": len(error_items),
        "warning_count": len(warning_items),
        "errors": error_items[:_MAX_FINDINGS],
        "warnings": warning_items[:_MAX_FINDINGS],
        "findings": findings,
        "advisory_warnings": advisory_warnings,
        "raw_exit_code": raw_returncode,
        "started_at": started,
        "finished_at": finished,
    }
    artifact_path = _write_wpcs_artifact(artifact_dir, payload)
    summary = (
        f"wpcs_php passed: {len(php_entries)} PHP file(s), 0 errors, {len(warning_items)} warning(s)"
        if passed
        else (
            "wpcs_php failed: timeout"
            if timed_out
            else f"wpcs_php failed: {len(error_items)} error(s), {len(warning_items)} warning(s)"
        )
    )
    return {
        "job": "wpcs_php",
        "status": "timeout" if timed_out else ("passed" if passed else "failed"),
        "command": redacted_cmd,
        "started_at": started,
        "finished_at": finished,
        "exit_code": row_exit,
        "raw_exit_code": raw_returncode,
        "artifact_path": artifact_path,
        "executed": True,
        "simulated": False,
        "reason": reason,
        "findings": findings,
        "advisory_warnings": advisory_warnings,
        "errors": error_items[:_MAX_FINDINGS],
        "error_count": len(error_items),
        "warning_count": len(warning_items),
        "phpcs_version": str(runtime.get("phpcs_version") or ""),
        "wpcs_version": str(runtime.get("wpcs_version") or ""),
        "runtime_source": str(runtime.get("source") or ""),
        "summary": summary,
    }


def _write_wpcs_artifact(artifact_dir: Path | None, payload: dict[str, Any]) -> str | None:
    if artifact_dir is None:
        return None
    from ecom_ops.wp_ops.store import atomic_write_text

    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_dir / "wpcs_php.json"
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
    return str(path)


__all__ = [
    "resolve_wpcs_runtime",
    "run_wpcs_php",
]
