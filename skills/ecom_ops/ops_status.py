"""Ops readiness markers (last case poll, stale thresholds)."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_WIN_RETRY_DELAYS = (0.02, 0.04, 0.06, 0.08)
_RELEASE_SHA_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _data_dir() -> Path:
    base = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))
    base.mkdir(parents=True, exist_ok=True)
    return base


def last_case_poll_path() -> Path:
    return _data_dir() / "last_case_poll.json"


def write_last_case_poll(
    *,
    ok: bool,
    errors: int = 0,
    created: int = 0,
    polled_at: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    path = last_case_poll_path()
    if path.is_symlink():
        raise OSError(f"Refusing symlinked last_case_poll.json target: {path}")
    payload: dict[str, Any] = {
        "ok": bool(ok),
        "errors": int(errors),
        "created": int(created),
        "polled_at": polled_at
        or datetime.now(UTC).isoformat(),
    }
    if extra:
        payload.update(extra)
    encoded = json.dumps(payload, ensure_ascii=False)
    from ecom_ops.model_router.store import atomic_write_text

    atomic_write_text(path, encoded)
    return path


def read_last_case_poll() -> dict[str, Any] | None:
    path = last_case_poll_path()
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


MAIL_POLL_STUCK_RUNBOOK = "docs/runbooks/mail-poll-stuck.md"


def readiness_brief_actions(readiness: dict[str, Any]) -> list[str]:
    """Build prioritized daily-brief proposed_actions from readiness slice."""
    actions: list[str] = []
    if readiness.get("partial"):
        actions.append(
            "Poll delvis misslyckad — vissa mailboxes failade. "
            f"Se runbook: {MAIL_POLL_STUCK_RUNBOOK}"
        )
    elif readiness.get("stale") and not readiness.get("ok"):
        actions.append(
            "Cases poll stale or missing — check azom-cases-poll.timer"
        )
    return actions


def poll_stale_threshold_sec() -> int:
    raw = os.environ.get("AZOM_POLL_STALE_SEC", "").strip()
    if raw.isascii() and raw.isdigit():
        return max(60, int(raw))
    # Default: 15 minutes (timer is 5 min)
    return 900


def readiness_from_last_poll() -> dict[str, Any]:
    """Build readiness slice for /health."""
    mock = os.environ.get("AZOM_USE_MOCK", "").lower() in {"1", "true", "yes"}
    marker = read_last_case_poll()
    threshold = poll_stale_threshold_sec()
    if marker is None:
        # In mock/dev, missing poll is not a hard failure
        return {
            "ok": mock,
            "stale": not mock,
            "last_poll_at": None,
            "last_poll_age_sec": None,
            "last_poll_ok": None,
            "threshold_sec": threshold,
            "detail": "no poll marker yet",
        }

    polled_at = str(marker.get("polled_at") or "")
    age: float | None = None
    try:
        raw = polled_at.replace("Z", "+00:00")
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        age = max(0.0, (datetime.now(UTC) - ts).total_seconds())
    except (ValueError, TypeError):
        age = None

    last_ok = bool(marker.get("ok", False))
    try:
        errors = int(marker.get("errors") or 0)
    except (TypeError, ValueError):
        errors = 0
    partial = bool(marker.get("partial")) or (last_ok and errors > 0)
    stale = age is None or age > threshold
    ready = last_ok and not stale and not partial
    detail = None
    if partial and not stale:
        detail = f"partial poll failure ({errors} mailbox error(s))"
    elif (not last_ok) and errors > 0:
        detail = f"last poll failed ({errors} error(s))"
    elif (not last_ok) and errors == 0 and marker.get("detail"):
        detail = str(marker.get("detail"))
    elif stale:
        detail = "poll stale or missing"
    elif not last_ok:
        detail = "last poll failed"
    return {
        "ok": ready,
        "stale": stale,
        "partial": partial,
        "last_poll_at": polled_at or None,
        "last_poll_age_sec": None if age is None else round(age, 1),
        "last_poll_ok": last_ok,
        "threshold_sec": threshold,
        "errors": marker.get("errors"),
        "created": marker.get("created"),
        "detail": detail,
        "failures": marker.get("failures"),
    }


def web_search_readiness() -> dict[str, Any]:
    """Build non-secret readiness and provider status for web search & research."""
    from ecom_ops.integrations.search.router import LIVE_ROUTE_IDS, get_search_router
    from ecom_ops.research.config import (
        effective_route_order,
        is_mock_mode,
        kill_switch_active,
        load_research_config,
        research_enabled,
        web_fetch_enabled,
        web_search_enabled,
    )

    mock_mode = is_mock_mode()
    cfg = load_research_config()
    search_kill = kill_switch_active("search")
    research_kill = kill_switch_active("research")
    search_en = web_search_enabled()
    fetch_en = web_fetch_enabled()
    research_en = research_enabled()

    router = get_search_router()
    routes = router.routes()
    providers: dict[str, dict[str, bool]] = {}
    for rid in LIVE_ROUTE_IDS:
        configured = bool((routes.get(rid) or {}).get("configured"))
        if rid == "searxng":
            route_enabled = configured
        else:
            p_cfg = cfg.providers.get(rid)
            route_enabled = not (isinstance(p_cfg, dict) and p_cfg.get("enabled") is False)
        providers[rid] = {
            "configured": configured,
            "enabled": route_enabled,
        }

    any_configured = any(p["configured"] and p["enabled"] for p in providers.values())
    if mock_mode:
        status = "mock"
        ready = True
    elif search_kill:
        status = "kill_switch"
        ready = False
    elif not search_en:
        status = "disabled"
        ready = False
    elif any_configured:
        status = "ready"
        ready = True
    else:
        status = "unconfigured"
        ready = False

    return {
        "ready": ready,
        "status": status,
        "mock_mode": mock_mode,
        "enabled": search_en,
        "fetch_enabled": fetch_en,
        "research_enabled": research_en,
        "kill_switch_search": search_kill,
        "kill_switch_research": research_kill,
        "any_configured": any_configured,
        "route_order": list(effective_route_order(cfg)),
        "providers": providers,
    }


def health_extras() -> dict[str, Any]:
    """Additive /health fields: null-send, budget ratio, last poll errors, web search status."""
    from ecom_ops.budget import budget_status
    from ecom_ops.runtime_profile import null_send_label

    readiness = readiness_from_last_poll()
    budget = budget_status()
    ws = web_search_readiness()
    return {
        "null_send": null_send_label(),
        "budget_ratio": budget.get("used_ratio"),
        "budget_pacing_warn": bool(budget.get("pacing_warn")),
        "last_poll_errors": int(readiness.get("errors") or 0),
        "web_search_status": ws.get("status"),
    }


def _data_dir_ready_check(base: Path) -> tuple[bool, str]:
    import tempfile

    if base.is_symlink():
        return False, "data_dir_symlink"
    if base.exists() and not base.is_dir():
        return False, "data_dir_not_dir"
    try:
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=base, prefix=".ready-probe-", delete=True):
            pass
    except OSError as exc:
        return False, f"data_dir_not_writable:{type(exc).__name__}"
    return True, "ok"


def probe_cases_database(data_dir: Path | None = None) -> dict[str, Any]:
    """Verify AZOM_DATA_DIR writability and cases.db SQLite integrity, schema, and R/W access."""
    import sqlite3

    base = Path(data_dir) if data_dir is not None else _data_dir()
    dir_ok, dir_detail = _data_dir_ready_check(base)
    if not dir_ok:
        return {"ok": False, "initialized": False, "detail": dir_detail}

    db = base / "cases.db"
    if db.is_symlink():
        return {"ok": False, "initialized": True, "detail": "cases_db_symlink"}
    if not db.exists():
        return {"ok": True, "initialized": False, "detail": "cases_db_not_initialized"}
    if not db.is_file():
        return {"ok": False, "initialized": True, "detail": "cases_db_not_file"}

    conn = None
    try:
        conn = sqlite3.connect(str(db), timeout=2.0)
        conn.execute("PRAGMA busy_timeout = 2000;")
        row = conn.execute("PRAGMA quick_check(1)").fetchone()
        if not row or str(row[0]).lower() != "ok":
            return {
                "ok": False,
                "initialized": True,
                "detail": f"cases_db_corrupt:{row[0] if row else 'empty'}",
            }
        conn.execute("SELECT COUNT(*) FROM cases").fetchone()
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    except (sqlite3.Error, OSError) as exc:
        return {
            "ok": False,
            "initialized": True,
            "detail": f"cases_db_error:{type(exc).__name__}",
        }
    finally:
        if conn is not None:
            conn.close()
    return {"ok": True, "initialized": True, "detail": "ok"}


_OPTIONAL_RUNTIME_YAMLS = (
    "research.yaml",
    "wp_sites.yaml",
    "shop_intel.yaml",
    "seo.yaml",
    "model_profiles.yaml",
    "prompts.yaml",
    "messenger.yaml",
)


def validate_runtime_configuration(data_dir: Path | None = None) -> dict[str, Any]:
    """Validate core and optional YAML configs plus AZOM_DATA_DIR integrity."""
    import math

    import yaml

    from ecom_ops.cases.mailboxes import load_mailboxes
    from ecom_ops.config import _config_dir, load_app_config
    from ecom_ops.security import SecurityError

    errors: list[str] = []
    base = Path(data_dir) if data_dir is not None else _data_dir()
    if base.is_symlink():
        errors.append("data_dir_symlink")
    elif base.exists() and not base.is_dir():
        errors.append("data_dir_not_dir")

    cfg_dir = _config_dir()
    if not cfg_dir.is_dir():
        errors.append("config_dir_missing")
    else:
        try:
            app_cfg = load_app_config()
            if (
                not math.isfinite(app_cfg.limits.openrouter_cap)
                or app_cfg.limits.openrouter_cap < 0
            ):
                errors.append("app_config:invalid_openrouter_cap")
        except (FileNotFoundError, OSError, ValueError, SecurityError, yaml.YAMLError) as exc:
            errors.append(f"app_config:{type(exc).__name__}")

        try:
            load_mailboxes()
        except (OSError, ValueError, SecurityError, yaml.YAMLError) as exc:
            errors.append(f"mailboxes_config:{type(exc).__name__}")

        for fname in _OPTIONAL_RUNTIME_YAMLS:
            path = cfg_dir / fname
            if not path.exists() and not path.is_symlink():
                continue
            if path.is_symlink() or not path.is_file():
                errors.append(f"{fname}:invalid_file")
                continue
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                if loaded is not None and not isinstance(loaded, dict):
                    errors.append(f"{fname}:expected_mapping")
            except (OSError, UnicodeError, yaml.YAMLError) as exc:
                errors.append(f"{fname}:{type(exc).__name__}")

    return {
        "ok": not errors,
        "errors": errors,
        "detail": "ok" if not errors else "; ".join(errors),
    }


_RELEASE_MARKER_MAX_AGE_SEC = 300.0


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _parse_iso_dt(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _pid_is_alive(pid: Any) -> bool:
    """Best-effort local OS liveness check for a recorded service PID."""
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def current_release_sha(repo_root: Path | None = None) -> str:
    """Resolve the active deployment release identifier from env, ``RELEASE_SHA``, or layout."""
    env_sha = str(os.environ.get("AZOM_RELEASE_SHA") or "").strip()
    if env_sha and _RELEASE_SHA_RE.fullmatch(env_sha):
        return env_sha
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    marker = root / "RELEASE_SHA"
    try:
        if marker.is_file() and not marker.is_symlink():
            val = marker.read_text(encoding="utf-8").strip()
            if val and _RELEASE_SHA_RE.fullmatch(val):
                return val
    except OSError:
        pass
    if root.parent.name == "releases" and _RELEASE_SHA_RE.fullmatch(root.name):
        return root.name
    return "unknown"


def _service_release_marker_path(service: str) -> Path:
    clean = str(service or "").strip().lower()
    if not _SAFE_SERVICE_RE.fullmatch(clean):
        raise ValueError(f"Invalid service name for release marker: {service!r}")
    return _data_dir() / f"service_release_{clean}.json"


def write_service_release_marker(
    service: str,
    *,
    release_sha: str | None = None,
    repo_root: Path | None = None,
    pid: int | None = None,
    started_at: str | None = None,
    heartbeat_at: str | None = None,
) -> Path:
    """Record the running release SHA, PID, boot time, and heartbeat for a systemd service."""
    path = _service_release_marker_path(service)
    if path.is_symlink():
        raise OSError(f"Refusing symlinked release marker target: {path}")
    sha = str(release_sha or "").strip()
    if not sha or not _RELEASE_SHA_RE.fullmatch(sha):
        sha = current_release_sha(repo_root=repo_root)
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    now_iso = datetime.now(UTC).isoformat()
    pid_val = int(pid) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else os.getpid()
    started_val = str(started_at or "").strip() or now_iso
    heartbeat_val = str(heartbeat_at or "").strip() or now_iso
    payload = {
        "service": str(service).strip().lower(),
        "release_sha": sha,
        "pid": pid_val,
        "started_at": started_val,
        "heartbeat_at": heartbeat_val,
        "working_dir": str(root),
    }
    from ecom_ops.model_router.store import atomic_write_text

    atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
    return path


def read_service_release_marker(service: str) -> dict[str, Any] | None:
    """Read the last recorded release marker for ``service``, or ``None`` if absent/invalid."""
    try:
        path = _service_release_marker_path(service)
    except ValueError:
        return None
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _inspect_release_marker(
    marker: dict[str, Any] | None,
    *,
    now: datetime,
    max_age_sec: float,
) -> tuple[str | None, str | None, str | None, int | None, bool]:
    if not isinstance(marker, dict):
        return None, None, None, None, False
    raw_sha = str(marker.get("release_sha") or "").strip()
    sha = raw_sha if raw_sha and _RELEASE_SHA_RE.fullmatch(raw_sha) else None
    started_at = str(marker.get("started_at") or "").strip() or None
    heartbeat_at = str(marker.get("heartbeat_at") or started_at or "").strip() or None
    raw_pid = marker.get("pid")
    pid_val: int | None = None
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
        pid_val = raw_pid
    elif isinstance(raw_pid, str) and raw_pid.strip().isdigit():
        cand = int(raw_pid.strip())
        if cand > 0:
            pid_val = cand
    alive = False
    if pid_val is not None and _pid_is_alive(pid_val):
        ts = _parse_iso_dt(heartbeat_at)
        if ts is not None:
            age = (now - ts).total_seconds()
            alive = -60.0 <= age <= max_age_sec
    return sha, started_at, heartbeat_at, pid_val, alive


def release_status(
    *,
    repo_root: Path | None = None,
    require_telegram: bool | None = None,
    max_heartbeat_age_sec: float | None = None,
) -> dict[str, Any]:
    """Return active dashboard/bot release identifiers and fail-closed cross-service alignment."""
    from ecom_ops.runtime_env import env_flag

    telegram_disabled = env_flag("AZOM_TELEGRAM_BOT_DISABLED", default=False)
    effective_require_telegram = (not telegram_disabled) if require_telegram is None else bool(require_telegram)

    raw_max_age = os.environ.get("AZOM_RELEASE_MARKER_MAX_AGE_SEC", "")
    if max_heartbeat_age_sec is not None:
        max_age = max(1.0, float(max_heartbeat_age_sec))
    else:
        try:
            parsed_age = float(raw_max_age) if raw_max_age.strip() else _RELEASE_MARKER_MAX_AGE_SEC
            max_age = max(1.0, parsed_age)
        except ValueError:
            max_age = _RELEASE_MARKER_MAX_AGE_SEC

    now = datetime.now(UTC)
    code_sha = current_release_sha(repo_root=repo_root)
    dash_marker = read_service_release_marker("azom-dashboard")
    bot_marker = read_service_release_marker("azom-bot")
    dash_marker_sha, dash_started_at, dash_heartbeat_at, _dpid, dash_alive = _inspect_release_marker(
        dash_marker, now=now, max_age_sec=max_age
    )
    bot_sha, bot_started_at, bot_heartbeat_at, _bpid, bot_alive = _inspect_release_marker(
        bot_marker, now=now, max_age_sec=max_age
    )

    dash_sha = code_sha
    if dash_sha == "unknown" and dash_marker_sha:
        dash_sha = dash_marker_sha

    if dash_sha == "unknown":
        aligned = False
        reason = "unknown_release_sha"
    elif dash_marker_sha is not None and code_sha != "unknown" and dash_marker_sha != code_sha:
        aligned = False
        reason = "dashboard_release_mismatch"
    elif effective_require_telegram and (bot_sha is None or bot_sha == "unknown"):
        aligned = False
        reason = "telegram_release_missing"
    elif effective_require_telegram and bot_sha is not None and bot_sha != dash_sha:
        aligned = False
        reason = "release_sha_mismatch"
    elif (not effective_require_telegram) and (not telegram_disabled) and bot_sha is not None and bot_sha != dash_sha:
        aligned = False
        reason = "release_sha_mismatch"
    elif effective_require_telegram and not bot_alive:
        aligned = False
        reason = "telegram_not_active"
    elif dash_marker is not None and not dash_alive:
        aligned = False
        reason = "dashboard_not_active"
    else:
        aligned = True
        reason = "ok"

    effective_dash = dash_marker_sha if (dash_marker_sha and code_sha != "unknown" and dash_marker_sha != code_sha) else dash_sha
    return {
        "release_sha": dash_sha,
        "dashboard_release": effective_dash,
        "dashboard_started_at": dash_started_at,
        "dashboard_heartbeat_at": dash_heartbeat_at,
        "dashboard_alive": bool(dash_alive),
        "telegram_release": bot_sha,
        "telegram_started_at": bot_started_at,
        "telegram_heartbeat_at": bot_heartbeat_at,
        "telegram_alive": bool(bot_alive),
        "telegram_disabled": telegram_disabled,
        "expected_services": (
            ["azom-dashboard"] if telegram_disabled else ["azom-dashboard", "azom-bot"]
        ),
        "releases_aligned": bool(aligned),
        "alignment_reason": reason,
    }
