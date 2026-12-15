"""Demand-driven isolated WooCommerce PHP execution & 6-viewport Chrome CDP runtime.

Hetzner 4 GB RAM safe: bounds concurrent sandboxes with a global semaphore
(default ``1``, cap ``2``), executes PHP strictly on loopback/zero-secret child
environments via ``AZOM_WP_SANDBOX=1``, renders sanitized synthetic HTML on a
temporary ``127.0.0.1`` HTTP server inspected by headless Chrome with
``--host-resolver-rules`` blocking every non-loopback host, and cleans up all
ephemeral runtime state automatically or via ``reset_plan_runtime``.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from ecom_ops.integrations.wp.cdp_browser import (
    PNG_MAGIC,
    SANDBOX_CHROME_FLAGS,
    HeadlessBrowserSession,
    assert_loopback_http_url,
    collect_cdp_diagnostics,
    find_browser_binary,
)
from ecom_ops.integrations.wp.local_runtime import resolve_local_runtime, runtime_dir_from_env
from ecom_ops.integrations.wp.png_composite import _decode_png_rgb, png_dimensions
from ecom_ops.integrations.wp.preview_scripts import (
    resize_and_raf_script,
    responsive_audit_script,
    two_raf_script,
)
from ecom_ops.integrations.wp.process_env import (
    build_php_child_env,
    pick_loopback_port,
    probe_subprocess_env,
    utc_now_iso,
)
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.review.runner import sandbox_enabled
from ecom_ops.wp_ops.review.workspace_io import ReviewError
from ecom_ops.wp_ops.store import atomic_write_text
from ecom_ops.wp_ops.woo_templates import extract_php_code_segments

VISUAL_POLICY_VERSION = "1.0"
_PINNED_RENDER_META_KEYS = ("viewport", "fixture_id", "locale", "font", "renderer")

_LOG = logging.getLogger(__name__)
_HARNESS_PATH = (Path(__file__).resolve().parent / "templates" / "woo_runtime_harness.php").resolve()
_CONCURRENCY_LOCK = threading.Lock()
_SEMAPHORE_CAP: int = 1
_SEMAPHORE: threading.Semaphore = threading.Semaphore(1)

# PHP functions that must never run inside the isolated Woo runtime. Enforced twice:
# statically (``scan_php_sandbox_violations``) and by the PHP engine (``disable_functions``).
_PHP_DISABLED_FUNCTIONS: tuple[str, ...] = (
    "exec",
    "system",
    "passthru",
    "shell_exec",
    "proc_open",
    "popen",
    "pcntl_exec",
    "curl_init",
    "curl_exec",
    "curl_multi_exec",
    "fsockopen",
    "pfsockopen",
    "stream_socket_client",
    "stream_socket_server",
    "stream_socket_pair",
    "socket_create",
    "socket_connect",
    "mail",
    "dl",
    "symlink",
    "link",
    "putenv",
    "pcntl_fork",
    "pcntl_signal",
    "posix_kill",
    "posix_mkfifo",
    "posix_setpgid",
    "posix_setsid",
    "posix_setuid",
    "proc_nice",
    "proc_terminate",
    "proc_close",
    "apache_setenv",
    "dns_get_record",
    "dns_check_record",
    "gethostbyname",
    "gethostbynamel",
    "gethostbyaddr",
    "checkdnsrr",
    "ini_set",
    "ini_alter",
    "ini_restore",
    "ob_end_clean",
    "ob_end_flush",
    "ob_get_flush",
    "show_source",
    "highlight_file",
    "phpinfo",
    "chroot",
    "chdir",
)
_SANDBOX_FORBIDDEN_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_>$:\-])("
    r"exec|system|passthru|shell_exec|proc_[a-z_]+|popen|pcntl_[a-z_]+|posix_[a-z_]+|ffi_[a-z_]+|"
    r"curl_[a-z_]+|fsockopen|pfsockopen|stream_socket_[a-z_]+|socket_[a-z_]+|"
    r"stream_wrapper_register|stream_context_create|move_uploaded_file|"
    r"file_put_contents|fopen|fwrite|fputs|unlink|rename|copy|mkdir|rmdir|chmod|chown|touch|"
    r"tempnam|tmpfile|symlink|link|mail|dl|putenv|eval|create_function|"
    r"ini_set|ini_alter|ini_restore|set_include_path|apache_setenv|getenv|"
    r"dns_[a-z_]+|gethostby[a-z]*|checkdnsrr|ob_end_[a-z_]+|ob_get_flush|readfile|"
    r"assert|parse_ini_file|highlight_file|show_source|php_strip_whitespace|phpinfo|chdir|chroot"
    r")\s*\(",
    re.I,
)
_SANDBOX_SCANNED_SUFFIXES = (".php", ".phtml", ".inc")

RESPONSIVE_VIEWPORTS: tuple[tuple[str, int, int, bool], ...] = (
    ("mobile_small", 360, 740, True),
    ("mobile_normal", 390, 844, True),
    ("mobile_large", 430, 932, True),
    ("tablet", 768, 1024, True),
    ("laptop", 1366, 768, False),
    ("desktop", 1920, 1080, False),
)
_VIEWPORT_LOOKUP: dict[str, tuple[str, int, int, bool]] = {vp[0]: vp for vp in RESPONSIVE_VIEWPORTS}


def _runtime_semaphore() -> threading.Semaphore:
    global _SEMAPHORE_CAP, _SEMAPHORE
    raw = str(os.environ.get("AZOM_WP_RUNTIME_MAX_CONCURRENT") or "1").strip()
    try:
        cap = max(1, min(2, int(raw)))
    except ValueError:
        cap = 1
    with _CONCURRENCY_LOCK:
        if cap != _SEMAPHORE_CAP:
            _SEMAPHORE_CAP = cap
            _SEMAPHORE = threading.Semaphore(cap)
        return _SEMAPHORE


def resolve_php_binary() -> str | None:
    """Resolve an executable PHP CLI binary without raising if absent."""
    try:
        manifest = resolve_local_runtime(runtime_dir_from_env())
        php_path = str(manifest.get("php_path") or "").strip()
        if php_path and Path(php_path).is_file():
            return php_path
    except (OSError, ValueError, KeyError, ReviewError) as exc:
        _LOG.debug("Local PHP runtime manifest unavailable (%s)", type(exc).__name__)
        php_path = ""
    which_php = shutil.which("php")
    if not which_php:
        return None
    try:
        proc = subprocess.run(
            [which_php, "-v"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=probe_subprocess_env(),
        )
        if proc.returncode == 0 and "PHP " in f"{proc.stdout or ''}{proc.stderr or ''}":
            return which_php
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def scan_php_sandbox_violations(workspace_files: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return forbidden-call findings in executable PHP (strings and comments are ignored).

    This is defence in depth: the PHP engine also enforces ``disable_functions`` and
    ``open_basedir``. Any finding blocks execution so untrusted code is never run.
    """
    findings: list[dict[str, Any]] = []
    for rel, content in sorted(workspace_files.items()):
        clean_rel = str(rel or "").replace("\\", "/")
        # Any file carrying PHP code is scanned, regardless of suffix: an
        # included ``assets/x.css`` must not smuggle unscanned PHP past the gate.
        if not clean_rel.lower().endswith(_SANDBOX_SCANNED_SUFFIXES) and "<?php" not in str(content or ""):
            continue
        stripped, in_string = extract_php_code_segments(str(content or ""))
        for match in _SANDBOX_FORBIDDEN_CALL_RE.finditer(stripped):
            pos = match.start(1)
            if pos < len(in_string) and in_string[pos]:
                continue
            findings.append(
                {
                    "rule": "sandbox_forbidden_function",
                    "path": clean_rel,
                    "line": stripped.count("\n", 0, pos) + 1,
                    "symbol": match.group(1).lower(),
                }
            )
        for idx, ch in enumerate(stripped):
            if ch == "`" and not (idx < len(in_string) and in_string[idx]):
                findings.append(
                    {
                        "rule": "sandbox_backtick_shell_operator",
                        "path": clean_rel,
                        "line": stripped.count("\n", 0, idx) + 1,
                        "symbol": "`",
                    }
                )
                break
        if len(findings) >= 40:
            break
    return findings[:40]


def _php_hardening_args(tmp_dir: Path) -> list[str]:
    """PHP CLI flags that jail untrusted workspace code (no ini, no network, no shell)."""
    return [
        "-n",
        "-d",
        "display_errors=0",
        "-d",
        "memory_limit=64M",
        "-d",
        "max_execution_time=10",
        "-d",
        "allow_url_fopen=0",
        "-d",
        "allow_url_include=0",
        "-d",
        f"open_basedir={str(tmp_dir)}",
        "-d",
        f"disable_functions={','.join(_PHP_DISABLED_FUNCTIONS)}",
    ]


def _safe_copy_rel_files(base_dir: Path, files: Mapping[str, str]) -> Path:
    dest_root = base_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        clean_rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
        if not clean_rel or ".." in Path(clean_rel).parts or "\x00" in clean_rel:
            continue
        target = (dest_root / clean_rel).resolve()
        if dest_root not in target.parents or target.is_symlink():
            raise ReviewError("PathRejected")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(str(content or "").encode("utf-8", errors="replace"))
    return dest_root


def execute_woo_php_runtime(
    workspace_files: Mapping[str, str],
    *,
    mode: str,
    component_kind: str = "theme",
    component_slug: str = "azom-child",
    payload: Mapping[str, Any] | None = None,
    runtime_executor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Execute workspace PHP/WooCommerce code inside the isolated runtime harness."""
    started = utc_now_iso()
    full_payload: dict[str, Any] = {
        "mode": str(mode or "inspect"),
        "component_kind": str(component_kind or "theme"),
        "component_slug": str(component_slug or "azom-child"),
    }
    if payload:
        for k, v in payload.items():
            if k != "workspace_dir":
                full_payload[k] = v

    if callable(runtime_executor):
        sem = _runtime_semaphore()
        sem.acquire()
        try:
            res = runtime_executor(
                {
                    "payload": full_payload,
                    "workspace_files": dict(workspace_files),
                }
            )
        finally:
            sem.release()
        out = dict(res) if isinstance(res, Mapping) else {"ok": False, "runtime_executed": False, "reason": "invalid_executor_result"}
        out.setdefault("started_at", started)
        out.setdefault("finished_at", utc_now_iso())
        out.setdefault("evidence_class", "runtime_execution" if out.get("runtime_executed") else "static_precheck")
        return out

    if not sandbox_enabled():
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "unavailable",
            "reason": "sandbox_disabled",
            "evidence_class": "static_precheck",
            "hint": "Isolerad PHP-sandlåda kräver AZOM_WP_SANDBOX=1.",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }

    php_bin = resolve_php_binary()
    if not php_bin or not _HARNESS_PATH.is_file():
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "unavailable",
            "reason": "php_runtime_unavailable",
            "evidence_class": "static_precheck",
            "hint": "PHP CLI-binär saknas i miljön — kan inte exekvera riktig WooCommerce-PHP.",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }

    violations = scan_php_sandbox_violations(workspace_files)
    if violations:
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "refused",
            "reason": "sandbox_policy_violation",
            "violations": violations[:20],
            "evidence_class": "static_precheck",
            "hint": "Arbetsytans PHP anropar funktioner som är förbjudna i sandlådan (shell, nätverk, filskrivning, eval).",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }

    sem = _runtime_semaphore()
    sem.acquire()
    tmp_dir = Path(tempfile.mkdtemp(prefix="azom-woo-rt-")).resolve()
    try:
        harness_copy = tmp_dir / "_azom_harness.php"
        shutil.copyfile(_HARNESS_PATH, harness_copy)
        ws_copy = _safe_copy_rel_files(tmp_dir / "ws", workspace_files)
        full_payload["workspace_dir"] = str(ws_copy)
        azom_result_nonce = secrets.token_hex(16)
        full_payload["_azom_result_nonce"] = azom_result_nonce
        payload_path = tmp_dir / "payload.json"
        payload_path.write_bytes(json.dumps(full_payload, ensure_ascii=False).encode("utf-8"))
        proc = subprocess.run(
            [php_bin, *_php_hardening_args(tmp_dir), str(harness_copy), str(payload_path)],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(3.0, min(60.0, float(timeout_s))),
            env=build_php_child_env(),
            cwd=str(tmp_dir),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "error",
            "reason": f"php_exec_error:{type(exc).__name__}",
            "evidence_class": "static_precheck",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }
    finally:
        sem.release()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    raw_out = (proc.stdout or "").strip()
    # Attested framing: workspace PHP shares global state with the harness, so
    # only stdout carrying the per-run nonce hash may be trusted as a result.
    if raw_out:
        _head, _sep, _body = raw_out.partition("\n")
        _expected_head = "AZOM_RUNTIME_RESULT_V1:" + hashlib.sha256(
            f"{azom_result_nonce}|{_body}".encode()
        ).hexdigest()
        if _sep and _head.strip() == _expected_head:
            raw_out = _body.strip()
        else:
            raw_out = ""
    if proc.returncode != 0 or not raw_out:
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "error",
            "reason": f"php_exit_{proc.returncode}",
            "stderr_excerpt": (proc.stderr or "")[:240],
            "evidence_class": "static_precheck",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "error",
            "reason": "invalid_runtime_json",
            "evidence_class": "static_precheck",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }
    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "runtime_executed": False,
            "availability": "error",
            "reason": "invalid_runtime_payload",
            "evidence_class": "static_precheck",
            "started_at": started,
            "finished_at": utc_now_iso(),
        }
    parsed.setdefault("runtime_executed", True)
    parsed["availability"] = "available"
    parsed["evidence_class"] = "runtime_execution"
    parsed["started_at"] = started
    parsed["finished_at"] = utc_now_iso()
    return parsed


_SANDBOX_FREEZE_CSS = (
    "<style id='azom-sandbox-freeze'>"
    "*{animation-duration:0.001s !important;animation-delay:0s !important;animation-iteration-count:1 !important;"
    "transition-duration:0.001s !important;transition-delay:0s !important;scroll-behavior:auto !important;}"
    "</style>"
    "<script>try{var __azomNow=Date.now();Date.now=function(){return __azomNow;};}catch(e){}</script>"
)


def _wrap_sandbox_html(html_content: str, *, css_text: str = "") -> str:
    body = str(html_content or "")
    css_block = f"<style id='azom-sandbox-css'>\n{css_text}\n</style>" if css_text.strip() else ""
    css_block = css_block + _SANDBOX_FREEZE_CSS
    icon_link = "<link rel='icon' href='data:,'>"
    csp = (
        "<meta http-equiv='Content-Security-Policy' "
        "content=\"default-src 'self' http://127.0.0.1:* data: 'unsafe-inline'; "
        "connect-src 'self' http://127.0.0.1:*; img-src 'self' http://127.0.0.1:* data:;\">"
    )
    if "<html" in body.lower():
        inject = f"<meta name='viewport' content='width=device-width, initial-scale=1'>\n{icon_link}\n{csp}\n{css_block}"
        if "</head>" in body.lower():
            idx = body.lower().index("</head>")
            return body[:idx] + inject + body[idx:]
        return inject + "\n" + body
    return (
        "<!DOCTYPE html><html lang='nb'><head>"
        "<meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"{icon_link}{csp}"
        "<style>html,body{margin:0;padding:0;font-family:system-ui,-apple-system,sans-serif;font-size:16px;background:#fff;color:#111;}"
        "main{padding:16px;box-sizing:border-box;max-width:100%;}</style>"
        f"{css_block}"
        "</head><body>"
        f"{body}"
        "</body></html>"
    )


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args


class _LoopbackHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: object, client_address: object) -> None:
        del request, client_address


def _resolve_requested_viewports(
    viewports: Sequence[str] | None,
) -> list[tuple[str, int, int, bool]]:
    if not viewports:
        return list(RESPONSIVE_VIEWPORTS)
    aliases = {
        "mobile": ("mobile_normal",),
        "desktop": ("desktop",),
        "both": ("desktop", "mobile_normal"),
        "all": tuple(vp[0] for vp in RESPONSIVE_VIEWPORTS),
    }
    chosen: list[tuple[str, int, int, bool]] = []
    seen: set[str] = set()
    for raw in viewports:
        key = str(raw or "").strip().lower()
        if key in aliases:
            for a_name in aliases[key]:
                if a_name not in seen:
                    seen.add(a_name)
                    chosen.append(_VIEWPORT_LOOKUP[a_name])
        elif key in _VIEWPORT_LOOKUP and key not in seen:
            seen.add(key)
            chosen.append(_VIEWPORT_LOOKUP[key])
    return chosen or list(RESPONSIVE_VIEWPORTS)


def run_sandbox_browser_audit(
    html_content: str,
    artifact_dir: Path,
    *,
    label: str = "sandbox",
    viewports: Sequence[str] | None = None,
    interactions: Sequence[dict[str, str]] | None = None,
    css_text: str = "",
    browser_binary: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Render synthetic sandbox HTML in loopback Chrome across responsive viewports."""
    if contains_real_pii(html_content):
        raise ReviewError("RealPiiRefused")

    binary = browser_binary or find_browser_binary()
    if not binary:
        return {
            "ok": False,
            "browser_verified": False,
            "executed": False,
            "availability": "unavailable",
            "reason": "browser_binary_missing",
            "viewports": {},
        }

    vp_list = _resolve_requested_viewports(viewports)
    art_dir = Path(artifact_dir).resolve()
    art_dir.mkdir(parents=True, exist_ok=True)
    started = utc_now_iso()
    sem = _runtime_semaphore()
    sem.acquire()
    serve_dir: Path | None = None
    server: _LoopbackHttpServer | None = None
    thread: threading.Thread | None = None

    viewports_out: dict[str, Any] = {}
    console_errors: list[str] = []
    js_exceptions: list[str] = []
    network_errors: list[dict[str, Any]] = []
    egress_attempts: list[dict[str, str]] = []
    screenshots: list[str] = []
    diag: dict[str, Any] = {"doc_status": None}
    header_overlap_viewports: list[str] = []
    visible_totals_texts: list[str] = []
    browser_self_healed = False
    browser_restart_attempts = 0

    from ecom_ops.integrations.wp.sandbox_self_heal import is_transient_browser_fault

    try:
        serve_dir = Path(tempfile.mkdtemp(prefix="azom-woo-web-")).resolve()
        full_doc = _wrap_sandbox_html(html_content, css_text=css_text)
        (serve_dir / "index.html").write_bytes(full_doc.encode("utf-8"))

        port = pick_loopback_port()
        handler = partial(_QuietHandler, directory=str(serve_dir))
        server = _LoopbackHttpServer(("127.0.0.1", port), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{port}/index.html"
        assert_loopback_http_url(url)

        for attempt in (1, 2):
            viewports_out.clear()
            console_errors.clear()
            js_exceptions.clear()
            network_errors.clear()
            egress_attempts.clear()
            screenshots.clear()
            header_overlap_viewports.clear()
            visible_totals_texts.clear()
            diag = {"doc_status": None}
            try:
                with HeadlessBrowserSession(
                    binary,
                    extra_flags=SANDBOX_CHROME_FLAGS,
                    profile_prefix="azom-woo-audit-",
                    timeout_s=timeout_s,
                    cdp_timeout_s=timeout_s,
                ) as session:
                    cdp = session.cdp
                    cdp.events.clear()
                    cdp.call("Network.setCacheDisabled", {"cacheDisabled": True})
                    nav = cdp.call("Page.navigate", {"url": url})
                    frame_id = str(nav.get("frameId") or "")
                    loaded = cdp.wait_for_event("Page.loadEventFired", timeout_s=min(15.0, timeout_s))
                    cdp.drain_events(duration_s=0.25)

                    diag = collect_cdp_diagnostics(
                        cdp.events,
                        frame_id=frame_id,
                        ignore_blocked_by_client=False,
                        track_egress_source="browser_sandbox",
                        max_msg_len=280,
                        max_url_len=220,
                    )
                    console_errors.extend(diag["console_errors"])
                    js_exceptions.extend(diag["js_exceptions"])
                    network_errors.extend(diag["network_errors"])
                    egress_attempts.extend(diag["egress_attempts"])

                    for vp_name, width, height, is_mobile in vp_list:
                        cdp.events.clear()
                        cdp.call(
                            "Emulation.setDeviceMetricsOverride",
                            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": is_mobile},
                        )
                        cdp.eval_json(resize_and_raf_script())
                        audit_raw = cdp.eval_json(
                            responsive_audit_script(
                                interactions=interactions if vp_name == vp_list[0][0] else None,
                                expected_width=width,
                            )
                        )
                        cdp.eval_json(two_raf_script())

                        shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                        png_bytes = base64.b64decode(str(shot.get("data") or ""))
                        shot_name = f"{label}-{vp_name}.png"
                        shot_path = art_dir / shot_name
                        shot_path.write_bytes(png_bytes)
                        dims = png_dimensions(png_bytes)

                        vp_diag = collect_cdp_diagnostics(
                            cdp.events,
                            frame_id=frame_id,
                            ignore_blocked_by_client=False,
                            track_egress_source=f"browser_{vp_name}",
                            max_msg_len=280,
                            max_url_len=220,
                        )
                        console_errors.extend(vp_diag["console_errors"])
                        js_exceptions.extend(vp_diag["js_exceptions"])
                        network_errors.extend(vp_diag["network_errors"])
                        egress_attempts.extend(vp_diag["egress_attempts"])

                        hdr_ov = (
                            dict(audit_raw.get("header_overlap"))
                            if isinstance(audit_raw.get("header_overlap"), Mapping)
                            else {"detected": False}
                        )
                        if hdr_ov.get("detected"):
                            header_overlap_viewports.append(vp_name)
                        for vt in audit_raw.get("visible_totals_texts") or ():
                            s_vt = str(vt or "").strip()
                            if s_vt and s_vt not in visible_totals_texts:
                                visible_totals_texts.append(s_vt)

                        layout_ok = bool(audit_raw.get("ok")) and not bool(hdr_ov.get("detected"))
                        vp_ok = (
                            loaded
                            and (diag["doc_status"] == 200)
                            and (dims == (width, height))
                            and layout_ok
                            and not console_errors
                            and not js_exceptions
                            and not network_errors
                        )
                        screenshots.append(str(shot_path))
                        viewports_out[vp_name] = {
                            "ok": vp_ok,
                            "width": width,
                            "height": height,
                            "mobile": is_mobile,
                            "horizontal_overflow": bool(audit_raw.get("horizontal_overflow")),
                            "overflow_selectors": list(audit_raw.get("overflow_selectors") or []),
                            "overlapping_elements": list(audit_raw.get("overlapping_elements") or []),
                            "header_overlap": hdr_ov,
                            "visible_totals_texts": list(audit_raw.get("visible_totals_texts") or [])[:6],
                            "small_buttons": list(audit_raw.get("small_buttons") or []),
                            "body_font_size_px": audit_raw.get("body_font_size_px"),
                            "readability_ok": bool(audit_raw.get("readability_ok", True)),
                            "broken_or_oversized_images": list(audit_raw.get("broken_or_oversized_images") or []),
                            "interaction_results": list(audit_raw.get("interaction_results") or []),
                            "controls": list(audit_raw.get("controls") or []),
                            "client_width": audit_raw.get("expected_width") or width,
                            "scroll_width": audit_raw.get("scroll_width") or width,
                            "screenshot_path": str(shot_path),
                            "screenshot_sha256": hashlib.sha256(png_bytes).hexdigest(),
                            "screenshot_dimensions": list(dims) if dims else None,
                        }
                if attempt == 2:
                    browser_self_healed = True
                break
            except Exception as exc:
                if attempt == 1 and is_transient_browser_fault(exc):
                    browser_restart_attempts = 1
                    continue
                raise
    finally:
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=2.0)
            if serve_dir is not None:
                shutil.rmtree(serve_dir, ignore_errors=True)
        finally:
            sem.release()

    all_ok = bool(viewports_out) and all(v.get("ok") is True for v in viewports_out.values()) and not header_overlap_viewports
    result = {
        "ok": all_ok,
        "browser_verified": True,
        "executed": True,
        "availability": "available",
        "doc_status": diag["doc_status"] if viewports_out else None,
        "viewports": viewports_out,
        "header_overlap_viewports": list(dict.fromkeys(header_overlap_viewports)),
        "visible_totals_texts": visible_totals_texts[:8],
        "browser_self_healed": browser_self_healed,
        "browser_restart_attempts": browser_restart_attempts,
        "screenshots": screenshots,
        "console_errors": list(dict.fromkeys(console_errors)),
        "js_exceptions": list(dict.fromkeys(js_exceptions)),
        "network_errors": network_errors[:12],
        "egress_attempts": egress_attempts[:12],
        "started_at": started,
        "finished_at": utc_now_iso(),
    }
    atomic_write_text(
        art_dir / f"{label}-browser-audit.json",
        json.dumps(result, ensure_ascii=False, indent=2),
    )
    return result


def _rect_from_bbox(raw_bbox: Any, bw: int, bh: int) -> tuple[int, int, int, int] | None:
    if not isinstance(raw_bbox, Mapping):
        return None
    vals: list[int] = []
    for k in ("x", "y", "width", "height"):
        v = raw_bbox.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        vals.append(int(v))
    x, y, w, h = vals
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > bw or y + h > bh:
        return None
    return (x, y, x + w, y + h)


def _is_blank_rgb(rgb: bytes) -> bool:
    if len(rgb) < 6:
        return True
    first = rgb[:3]
    return rgb == first * (len(rgb) // 3)


def _check_render_metadata_pin(render_metadata: Mapping[str, Any] | None) -> str:
    if not isinstance(render_metadata, Mapping):
        return ""
    base = render_metadata.get("baseline")
    cand = render_metadata.get("candidate")
    if not isinstance(base, Mapping) or not isinstance(cand, Mapping):
        return "render_metadata_incomplete"
    for side_lbl, side in (("baseline", base), ("candidate", cand)):
        if side.get("clock_frozen") is False:
            return f"unfrozen_clock:{side_lbl}"
        if side.get("animations_frozen") is False:
            return f"unfrozen_animations:{side_lbl}"
    for key in _PINNED_RENDER_META_KEYS:
        bv = str(base.get(key) or "").strip().lower()
        cv = str(cand.get(key) or "").strip().lower()
        if bv and cv and bv != cv:
            return f"pin_mismatch:{key}"
    return ""


def _evaluate_controls_and_overflow(
    *,
    required_visible_controls: Sequence[Mapping[str, Any]] | None,
    viewport_metrics: Mapping[str, Any] | None,
    check_mobile_overflow: bool,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    control_results: list[dict[str, Any]] = []
    hidden_controls: list[str] = []
    missing_selectors: list[str] = []
    measured_by_sel: dict[str, Mapping[str, Any]] = {}
    overflow_vps: list[str] = []

    if isinstance(viewport_metrics, Mapping):
        for vp_name, vp_row in viewport_metrics.items():
            if not isinstance(vp_row, Mapping):
                continue
            if check_mobile_overflow:
                sw = vp_row.get("scroll_width")
                cw = vp_row.get("client_width")
                numeric_ov = (
                    isinstance(sw, (int, float))
                    and isinstance(cw, (int, float))
                    and not isinstance(sw, bool)
                    and not isinstance(cw, bool)
                    and cw > 0
                    and sw > cw
                )
                if vp_row.get("horizontal_overflow") is True or numeric_ov or vp_row.get("ok") is False:
                    overflow_vps.append(str(vp_name))
            for mc in vp_row.get("controls") or ():
                if not isinstance(mc, Mapping):
                    continue
                selectors: list[str] = []
                if str(mc.get("selector") or "").strip():
                    selectors.append(str(mc["selector"]).strip())
                for alias in mc.get("selectors") or ():
                    if str(alias or "").strip():
                        selectors.append(str(alias).strip())
                for one_sel in selectors:
                    measured_by_sel[one_sel] = mc

    for raw_ctrl in list(required_visible_controls or ()):
        if not isinstance(raw_ctrl, Mapping):
            missing_selectors.append("")
            continue
        sel = str(raw_ctrl.get("selector") or "").strip()
        if not sel:
            missing_selectors.append("")
            continue
        # Fail closed: only browser-measured control data may satisfy visibility.
        # Caller-supplied ``visible``/``width`` claims in the requirement itself
        # are never treated as measurements.
        measured = measured_by_sel.get(sel)
        if measured is None:
            hidden_controls.append(sel)
            control_results.append(
                {
                    "selector": sel,
                    "region": str(raw_ctrl.get("region") or ""),
                    "visible": False,
                    "aligned": False,
                    "interactive": False,
                    "measured": False,
                    "ok": False,
                }
            )
            continue
        vis = measured.get("visible") is True
        aligned = measured.get("aligned") is True
        interactive = measured.get("interactive") is True
        w_val = measured.get("width")
        h_val = measured.get("height")
        nonzero_box = (
            isinstance(w_val, (int, float))
            and not isinstance(w_val, bool)
            and w_val > 0
            and isinstance(h_val, (int, float))
            and not isinstance(h_val, bool)
            and h_val > 0
        )
        ctrl_ok = bool(vis and aligned and interactive and nonzero_box)
        if not ctrl_ok:
            hidden_controls.append(sel)
        control_results.append(
            {
                "selector": sel,
                "region": str(raw_ctrl.get("region") or ""),
                "visible": vis,
                "aligned": aligned,
                "interactive": interactive,
                "measured": True,
                "ok": ctrl_ok,
            }
        )
    return control_results, hidden_controls, missing_selectors, sorted(dict.fromkeys(overflow_vps))


def compare_png_visual_regression(
    baseline_path: Path,
    candidate_path: Path,
    *,
    allowed_dir: Path | None = None,
    max_diff_ratio: float = 0.01,
    channel_tolerance: int = 12,
    allowed_regions: Sequence[Mapping[str, Any]] | None = None,
    protected_regions: Sequence[Mapping[str, Any]] | None = None,
    required_visible_controls: Sequence[Mapping[str, Any]] | None = None,
    render_metadata: Mapping[str, Any] | None = None,
    viewport_metrics: Mapping[str, Any] | None = None,
    reject_blank: bool | None = None,
    check_mobile_overflow: bool = True,
) -> dict[str, Any]:
    """Compare two PNG files with intent/region masks, protected regions & DOM/overflow checks."""
    b_path = Path(baseline_path)
    c_path = Path(candidate_path)
    if b_path.is_symlink() or c_path.is_symlink():
        raise ReviewError("PathRejected")
    b_res = b_path.resolve()
    c_res = c_path.resolve()
    if allowed_dir is not None:
        base_root = Path(allowed_dir).resolve()
        if base_root not in b_res.parents or base_root not in c_res.parents:
            raise ReviewError("PathRejected")
    if not b_res.is_file() or not c_res.is_file():
        return {
            "ok": False,
            "verified": False,
            "status": "unverified",
            "reason": "screenshot_missing",
            "policy_version": VISUAL_POLICY_VERSION,
        }
    if b_res == c_res:
        return {
            "ok": False,
            "verified": False,
            "status": "unverified",
            "reason": "same_file_comparison_refused",
            "policy_version": VISUAL_POLICY_VERSION,
        }
    raw_b = b_res.read_bytes()
    raw_c = c_res.read_bytes()
    if not raw_b.startswith(PNG_MAGIC) or not raw_c.startswith(PNG_MAGIC):
        return {
            "ok": False,
            "verified": False,
            "status": "unverified",
            "reason": "invalid_png",
            "policy_version": VISUAL_POLICY_VERSION,
        }
    dec_b = _decode_png_rgb(raw_b)
    dec_c = _decode_png_rgb(raw_c)
    if dec_b is None or dec_c is None:
        return {
            "ok": False,
            "verified": False,
            "status": "unverified",
            "reason": "png_decode_failed",
            "policy_version": VISUAL_POLICY_VERSION,
        }
    bw, bh, brgb = dec_b
    cw, ch, crgb = dec_c
    if (bw, bh) != (cw, ch):
        return {
            "ok": False,
            "verified": True,
            "dimensions_match": False,
            "baseline_dimensions": [bw, bh],
            "candidate_dimensions": [cw, ch],
            "diff_ratio": 1.0,
            "layout_shift_detected": True,
            "diff_bbox": {"min_x": 0, "min_y": 0, "max_x": max(bw, cw) - 1, "max_y": max(bh, ch) - 1, "width": max(bw, cw), "height": max(bh, ch), "area_pct": 100.0},
            "status": "dimension_mismatch",
            "policy_version": VISUAL_POLICY_VERSION,
        }

    meta_err = _check_render_metadata_pin(render_metadata)
    if meta_err:
        return {
            "ok": False,
            "verified": True,
            "dimensions_match": True,
            "dimensions": [bw, bh],
            "status": "metadata_pin_mismatch",
            "reason": meta_err,
            "policy_version": VISUAL_POLICY_VERSION,
        }

    intent_mode = bool(
        allowed_regions is not None
        or protected_regions is not None
        or required_visible_controls is not None
        or render_metadata is not None
    )
    # Server policy: intent-aware comparisons always reject blank captures;
    # a caller-supplied ``reject_blank=False`` can never disable this.
    use_reject_blank = True if intent_mode else bool(reject_blank)
    if bw < 2 or bh < 2 or (use_reject_blank and (_is_blank_rgb(brgb) or _is_blank_rgb(crgb))):
        return {
            "ok": False,
            "verified": True,
            "dimensions_match": True,
            "dimensions": [bw, bh],
            "status": "blank_screenshot_rejected",
            "reason": "blank_screenshot_rejected",
            "policy_version": VISUAL_POLICY_VERSION,
        }

    total_pixels = bw * bh
    allowed_specs: list[tuple[str, str, tuple[int, int, int, int]]] = []
    for idx, reg in enumerate(list(allowed_regions or ())):
        if not isinstance(reg, Mapping) or not str(reg.get("selector") or "").strip():
            return {
                "ok": False,
                "verified": True,
                "status": "missing_selector_rejected",
                "reason": "missing_selector_rejected",
                "policy_version": VISUAL_POLICY_VERSION,
            }
        rect = _rect_from_bbox(reg.get("bbox"), bw, bh)
        if rect is None:
            return {
                "ok": False,
                "verified": True,
                "status": "invalid_region_bbox",
                "reason": "invalid_region_bbox",
                "policy_version": VISUAL_POLICY_VERSION,
            }
        allowed_specs.append((str(reg.get("name") or f"allowed_{idx}"), str(reg["selector"]).strip(), rect))

    protected_specs: list[tuple[str, str, tuple[int, int, int, int], float]] = []
    for reg in protected_regions or ():
        if not isinstance(reg, Mapping):
            return {
                "ok": False,
                "verified": True,
                "status": "invalid_region_bbox",
                "reason": "invalid_region_bbox",
                "policy_version": VISUAL_POLICY_VERSION,
            }
        rname = str(reg.get("name") or reg.get("selector") or "").strip()
        if not rname:
            return {
                "ok": False,
                "verified": True,
                "status": "missing_selector_rejected",
                "reason": "missing_selector_rejected",
                "policy_version": VISUAL_POLICY_VERSION,
            }
        rect = _rect_from_bbox(reg.get("bbox"), bw, bh)
        if rect is None:
            return {
                "ok": False,
                "verified": True,
                "status": "invalid_region_bbox",
                "reason": "invalid_region_bbox",
                "policy_version": VISUAL_POLICY_VERSION,
            }
        p_thr = float(reg.get("max_diff_ratio", 0.005))
        protected_specs.append((rname, str(reg.get("selector") or rname).strip(), rect, max(0.0, p_thr)))

    ctrl_results, hidden_ctrls, missing_ctrl_sels, overflow_vps = _evaluate_controls_and_overflow(
        required_visible_controls=required_visible_controls,
        viewport_metrics=viewport_metrics,
        check_mobile_overflow=check_mobile_overflow,
    )
    if missing_ctrl_sels:
        return {
            "ok": False,
            "verified": True,
            "status": "missing_selector_rejected",
            "reason": "missing_selector_rejected",
            "policy_version": VISUAL_POLICY_VERSION,
        }

    changed_pixels = 0
    allowed_total = 0
    allowed_changed = 0
    outside_total = 0
    outside_changed = 0
    prot_totals = [0] * len(protected_specs)
    prot_changed = [0] * len(protected_specs)
    min_x, min_y = bw, bh
    max_x, max_y = -1, -1
    tol = max(0, int(channel_tolerance))
    allowed_rects = [sp[2] for sp in allowed_specs]

    for p_idx, i in enumerate(range(0, len(brgb), 3)):
        px = p_idx % bw
        py = p_idx // bw
        is_changed = (
            abs(brgb[i] - crgb[i]) + abs(brgb[i + 1] - crgb[i + 1]) + abs(brgb[i + 2] - crgb[i + 2])
            > tol
        )
        in_allowed = any(x0 <= px < x1 and y0 <= py < y1 for (x0, y0, x1, y1) in allowed_rects)
        if in_allowed:
            allowed_total += 1
            if is_changed:
                allowed_changed += 1
        else:
            outside_total += 1
            if is_changed:
                outside_changed += 1
        for pidx, (_rn, _rs, (x0, y0, x1, y1), _pthr) in enumerate(protected_specs):
            if x0 <= px < x1 and y0 <= py < y1:
                prot_totals[pidx] += 1
                if is_changed:
                    prot_changed[pidx] += 1
        if is_changed:
            changed_pixels += 1
            if px < min_x:
                min_x = px
            if px > max_x:
                max_x = px
            if py < min_y:
                min_y = py
            if py > max_y:
                max_y = py

    if allowed_specs and (allowed_total / max(1, total_pixels)) >= 0.90:
        return {
            "ok": False,
            "verified": True,
            "dimensions_match": True,
            "dimensions": [bw, bh],
            "allowed_area_ratio": round(allowed_total / max(1, total_pixels), 4),
            "status": "full_page_mask_rejected",
            "reason": "full_page_mask_rejected",
            "policy_version": VISUAL_POLICY_VERSION,
        }

    # Server-side policy cap: callers can never raise the diff threshold.
    max_diff_ratio = min(max(0.0, float(max_diff_ratio)), 0.05)
    diff_ratio = round(changed_pixels / max(1, total_pixels), 6)
    outside_diff_ratio = (
        round(outside_changed / max(1, outside_total), 6)
        if allowed_specs
        else diff_ratio
    )
    allowed_diff_ratio = round(allowed_changed / max(1, allowed_total), 6) if allowed_total else 0.0
    threshold = max(0.0, float(max_diff_ratio))
    outside_within = outside_diff_ratio <= threshold

    prot_summaries: list[dict[str, Any]] = []
    prot_failures: list[str] = []
    for pidx, (rn, rs, _rect, pthr) in enumerate(protected_specs):
        pratio = round(prot_changed[pidx] / max(1, prot_totals[pidx]), 6)
        p_ok = pratio <= pthr
        if not p_ok:
            prot_failures.append(rn)
        prot_summaries.append(
            {
                "name": rn,
                "selector": rs,
                "total_pixels": prot_totals[pidx],
                "changed_pixels": prot_changed[pidx],
                "diff_ratio": pratio,
                "max_diff_ratio": pthr,
                "ok": p_ok,
            }
        )

    diff_bbox: dict[str, Any] | None = None
    if changed_pixels > 0 and max_x >= min_x and max_y >= min_y:
        box_w = (max_x - min_x) + 1
        box_h = (max_y - min_y) + 1
        diff_bbox = {
            "min_x": min_x,
            "min_y": min_y,
            "max_x": max_x,
            "max_y": max_y,
            "width": box_w,
            "height": box_h,
            "area_pct": round((box_w * box_h * 100.0) / max(1, total_pixels), 2),
        }

    failure_reasons: list[str] = []
    if prot_failures:
        failure_reasons.append(f"protected_region_drift:{','.join(prot_failures)}")
    if hidden_ctrls:
        failure_reasons.append(f"hidden_required_control:{','.join(hidden_ctrls)}")
    if overflow_vps:
        failure_reasons.append(f"mobile_overflow_detected:{','.join(overflow_vps)}")
    if not outside_within:
        failure_reasons.append("outside_allowed_diff_exceeded" if allowed_specs else "regression_detected")

    all_ok = not failure_reasons
    if prot_failures:
        status = "protected_region_drift"
    elif hidden_ctrls:
        status = "hidden_required_control"
    elif overflow_vps:
        status = "mobile_overflow_detected"
    elif not outside_within:
        status = "regression_detected"
    elif changed_pixels == 0:
        status = "identical"
    elif allowed_specs and allowed_changed > 0:
        status = "intended_change_verified"
    else:
        status = "within_threshold"

    return {
        "ok": all_ok,
        "verified": True,
        "dimensions_match": True,
        "dimensions": [bw, bh],
        "total_pixels": total_pixels,
        "changed_pixels": changed_pixels,
        "diff_ratio": diff_ratio,
        "outside_allowed_diff_ratio": outside_diff_ratio,
        "allowed_region_diff_ratio": allowed_diff_ratio,
        "max_diff_ratio": threshold,
        "diff_bbox": diff_bbox,
        "layout_shift_detected": False,
        "protected_drift_detected": bool(prot_failures),
        "protected_regions": prot_summaries,
        "control_visibility_results": ctrl_results,
        "hidden_required_controls": hidden_ctrls,
        "mobile_overflow_detected": bool(overflow_vps),
        "overflow_viewports": overflow_vps,
        "failure_reasons": failure_reasons,
        "policy_version": VISUAL_POLICY_VERSION,
        "baseline_sha256": hashlib.sha256(raw_b).hexdigest(),
        "candidate_sha256": hashlib.sha256(raw_c).hexdigest(),
        "status": status,
    }


def compare_multi_viewport_visual_regression(
    screenshots_dir: Path,
    *,
    baseline_label: str = "before",
    candidate_label: str = "after",
    viewports: Sequence[str] | None = None,
    max_diff_ratio: float = 0.01,
    channel_tolerance: int = 12,
    allowed_regions: Sequence[Mapping[str, Any]] | None = None,
    protected_regions: Sequence[Mapping[str, Any]] | None = None,
    required_visible_controls: Sequence[Mapping[str, Any]] | None = None,
    render_metadata: Mapping[str, Any] | None = None,
    viewport_metrics: Mapping[str, Any] | None = None,
    reject_blank: bool | None = None,
    check_mobile_overflow: bool = True,
) -> dict[str, Any]:
    """Compare PNG screenshots across multiple responsive viewports for two labeled runs."""
    art_dir = Path(screenshots_dir).resolve()
    vp_list = _resolve_requested_viewports(viewports)
    vp_results: dict[str, Any] = {}
    failed_vps: list[str] = []
    missing_vps: list[str] = []
    worst_ratio = 0.0
    protected_drift = False
    hidden_controls_all: list[str] = []
    overflow_vps_all: list[str] = []
    failure_reasons_all: list[str] = []

    # Reference dims (widest viewport) used to scale pixel bboxes per viewport.
    _ref_dims: tuple[int, int] | None = None
    for _vp_name, _w, _h, _mob in vp_list:
        for _lbl in (baseline_label, candidate_label):
            _p = art_dir / f"{_lbl}-{_vp_name}.png"
            if _p.is_file() and not _p.is_symlink():
                try:
                    _dims = png_dimensions(_p.read_bytes()[:64])
                except OSError:
                    _dims = None
                if _dims and (_ref_dims is None or _dims[0] > _ref_dims[0]):
                    _ref_dims = _dims

    def _scaled_regions(regions: Any, cur_dims: tuple[int, int] | None) -> Any:
        if not regions or _ref_dims is None or cur_dims is None or cur_dims == _ref_dims:
            return regions
        sx = cur_dims[0] / max(1, _ref_dims[0])
        sy = cur_dims[1] / max(1, _ref_dims[1])
        out: list[dict[str, Any]] = []
        for reg in regions:
            if not isinstance(reg, Mapping) or not isinstance(reg.get("bbox"), Mapping):
                out.append(reg)
                continue
            bb = reg["bbox"]
            vals = [bb.get(k) for k in ("x", "y", "width", "height")]
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                out.append(reg)
                continue
            x, y, w, h = vals
            if x + w <= cur_dims[0] and y + h <= cur_dims[1]:
                out.append(reg)
                continue
            copy = dict(reg)
            copy["bbox"] = {
                "x": max(0, int(round(float(x) * sx))),
                "y": max(0, int(round(float(y) * sy))),
                "width": max(1, int(round(float(w) * sx))),
                "height": max(1, int(round(float(h) * sy))),
            }
            out.append(copy)
        return out

    for vp_name, _w, _h, _mob in vp_list:
        b_path = art_dir / f"{baseline_label}-{vp_name}.png"
        c_path = art_dir / f"{candidate_label}-{vp_name}.png"
        _cur_dims: tuple[int, int] | None = None
        for _p in (c_path, b_path):
            if _p.is_file() and not _p.is_symlink():
                try:
                    _cur_dims = png_dimensions(_p.read_bytes()[:64])
                except OSError:
                    _cur_dims = None
                if _cur_dims:
                    break
        vp_metric_slice = (
            {vp_name: viewport_metrics[vp_name]}
            if isinstance(viewport_metrics, Mapping) and isinstance(viewport_metrics.get(vp_name), Mapping)
            else None
        )
        cmp_vp = compare_png_visual_regression(
            b_path,
            c_path,
            allowed_dir=art_dir,
            max_diff_ratio=max_diff_ratio,
            channel_tolerance=channel_tolerance,
            allowed_regions=_scaled_regions(allowed_regions, _cur_dims),
            protected_regions=_scaled_regions(protected_regions, _cur_dims),
            required_visible_controls=required_visible_controls,
            render_metadata=render_metadata,
            viewport_metrics=vp_metric_slice,
            reject_blank=reject_blank,
            check_mobile_overflow=check_mobile_overflow,
        )
        vp_results[vp_name] = cmp_vp
        if not cmp_vp.get("verified"):
            missing_vps.append(vp_name)
        elif not cmp_vp.get("ok"):
            failed_vps.append(vp_name)
        if cmp_vp.get("protected_drift_detected"):
            protected_drift = True
        for hc in cmp_vp.get("hidden_required_controls") or ():
            if hc not in hidden_controls_all:
                hidden_controls_all.append(hc)
        for ov in cmp_vp.get("overflow_viewports") or ():
            if ov not in overflow_vps_all:
                overflow_vps_all.append(ov)
        for fr in cmp_vp.get("failure_reasons") or ():
            if fr not in failure_reasons_all:
                failure_reasons_all.append(fr)
        ratio = float(cmp_vp.get("outside_allowed_diff_ratio", cmp_vp.get("diff_ratio")) or 0.0)
        if ratio > worst_ratio:
            worst_ratio = ratio

    verified_any = any(bool(v.get("verified")) for v in vp_results.values())
    all_verified = bool(vp_results) and not missing_vps
    all_ok = all_verified and not failed_vps
    first_fail_status = next(
        (str(vp_results[vp].get("status") or "") for vp in failed_vps if vp_results[vp].get("status")),
        "regression_detected",
    )
    _any_changed = any(
        int(v.get("changed_pixels") or 0) > 0 for v in vp_results.values() if isinstance(v, Mapping)
    )
    status = (
        "unverified"
        if not all_verified
        else (
            first_fail_status
            if failed_vps
            else (
                "intended_change_verified"
                if allowed_regions and _any_changed
                else ("within_threshold" if worst_ratio > 0 else "identical")
            )
        )
    )
    return {
        "ok": all_ok,
        "passed": all_ok,
        "verified": verified_any and all_verified,
        "mode": "multi_viewport",
        "baseline_label": baseline_label,
        "candidate_label": candidate_label,
        "worst_diff_ratio": round(worst_ratio, 6),
        "max_diff_ratio": max(0.0, float(max_diff_ratio)),
        "protected_drift_detected": protected_drift,
        "hidden_required_controls": hidden_controls_all,
        "mobile_overflow_detected": bool(overflow_vps_all),
        "overflow_viewports": overflow_vps_all,
        "failure_reasons": failure_reasons_all,
        "policy_version": VISUAL_POLICY_VERSION,
        "viewports": vp_results,
        "failed_viewports": failed_vps,
        "missing_viewports": missing_vps,
        "status": status,
    }


def reset_plan_runtime(ws_root: Path, *, clear_artifacts: bool = False) -> dict[str, Any]:
    """Clean temporary runtime files inside one review workspace (preserving base/work)."""
    root = Path(ws_root).resolve()
    art_dir = root / "artifacts"
    removed: list[str] = []
    patterns = (
        "acceptance_verification.json",
        "runtime_*.json",
        "stage_evidence_*.json",
        "*-browser-audit.json",
        "browser-console*.json",
    )
    if art_dir.is_dir() and not art_dir.is_symlink():
        if clear_artifacts:
            for child in list(art_dir.iterdir()):
                if child.is_symlink():
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                    removed.append(child.name)
                elif child.is_file():
                    child.unlink(missing_ok=True)
                    removed.append(child.name)
        else:
            for pat in patterns:
                for p in list(art_dir.glob(pat)):
                    if p.is_file() and not p.is_symlink():
                        p.unlink(missing_ok=True)
                        removed.append(p.name)
    rt_dir = root / "runtime"
    if rt_dir.is_dir() and not rt_dir.is_symlink():
        shutil.rmtree(rt_dir, ignore_errors=True)
        removed.append("runtime/")
    # Bump (never delete) evidence generations: deleting the counter would let a
    # concurrent writer's snapshot generation collide again (ABA race).
    gen_path = root / ".evidence_generation.json"
    if gen_path.is_file() and not gen_path.is_symlink():
        try:
            gen_doc = json.loads(gen_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            gen_doc = {}
        if isinstance(gen_doc, dict) and gen_doc:
            bumped = {
                str(k): int(v) + 1
                for k, v in gen_doc.items()
                if isinstance(v, int) and not isinstance(v, bool)
            }
            if bumped:
                try:
                    atomic_write_text(gen_path, json.dumps(bumped, indent=2))
                    removed.append(".evidence_generation.json(bumped)")
                except OSError:
                    pass
    return {"ok": True, "removed": sorted(set(removed)), "state": "reset"}


def all_viewport_names(viewports: Iterable[tuple[str, int, int, bool]] = RESPONSIVE_VIEWPORTS) -> tuple[str, ...]:
    return tuple(vp[0] for vp in viewports)


__all__ = [
    "RESPONSIVE_VIEWPORTS",
    "VISUAL_POLICY_VERSION",
    "all_viewport_names",
    "compare_multi_viewport_visual_regression",
    "compare_png_visual_regression",
    "execute_woo_php_runtime",
    "reset_plan_runtime",
    "resolve_php_binary",
    "run_sandbox_browser_audit",
    "scan_php_sandbox_violations",
]
