"""Public /health /live /ready routes."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from flask import Flask, jsonify, request

_log = logging.getLogger("azom.dashboard.http")


def _health_caller_authenticated() -> bool:
    """True for a valid session or Basic Auth caller (shares the login rate limit)."""
    try:
        from auth import (
            _authenticate,
            _rate_limit_retry_after,
            _record_login_failure,
            _session_actor,
        )

        actor, _expired = _session_actor()
        if actor is not None:
            return True
        creds = request.authorization
        if creds is None:
            return False
        ip = request.remote_addr or "unknown"
        if _rate_limit_retry_after(ip) > 0:
            return False
        if _authenticate(creds.username or "", creds.password or "") is None:
            _record_login_failure(ip)
            return False
        return True
    except Exception as exc:
        _log.warning("health auth check failed: %s", type(exc).__name__)
        return False


def _health_details(is_mock: bool) -> dict:
    from ecom_ops.bot.actors import channel_posture
    from ecom_ops.ops_status import health_extras

    extras = health_extras()
    page_token = bool((os.environ.get("MESSENGER_PAGE_ACCESS_TOKEN") or "").strip())
    posture = channel_posture("messenger")
    return {
        "messenger": {
            "configured": bool(
                (os.environ.get("MESSENGER_APP_SECRET") or "").strip()
                and (os.environ.get("MESSENGER_VERIFY_TOKEN") or "").strip()
            ),
            "page_token_present": page_token,
            "send_enabled": page_token,
            "allowlist_set": bool(posture.get("allowlist_set")),
            "actor_map_set": bool(posture.get("actor_map_set")),
            "fail_closed": bool(posture.get("fail_closed")),
            "mutations_enabled": page_token or is_mock,
        },
        "null_send": extras.get("null_send"),
        "budget_ratio": extras.get("budget_ratio"),
        "budget_pacing_warn": extras.get("budget_pacing_warn"),
        "last_poll_errors": extras.get("last_poll_errors"),
        "web_search_status": extras.get("web_search_status"),
    }


def _safe_release_status(*, write_marker: bool = False, started_at: str | None = None) -> dict:
    from ecom_ops.ops_status import release_status, write_service_release_marker

    if write_marker:
        try:
            write_service_release_marker("azom-dashboard", started_at=started_at)
        except Exception as exc:
            _log.warning("Could not write azom-dashboard release marker: %s", type(exc).__name__)
    return release_status()


def register_health_routes(app: Flask) -> None:
    dash_started_at = datetime.now(UTC).isoformat()
    _safe_release_status(write_marker=True, started_at=dash_started_at)

    @app.route("/health")
    def health():
        from ecom_ops import __version__
        from ecom_ops.runtime_env import env_flag

        is_mock = env_flag("AZOM_USE_MOCK", default=True)
        rel = _safe_release_status()
        try:
            from ecom_ops.ops_status import readiness_from_last_poll

            readiness = readiness_from_last_poll()
        except Exception as exc:
            _log.error("readiness_from_last_poll failed: %s", type(exc).__name__)
            return (
                jsonify(
                    {
                        "ok": False,
                        "service": "azom-dashboard",
                        "liveness": True,
                        "error_class": "unavailable",
                        "message": "Beredskapskontrollen är tillfälligt otillgänglig.",
                        **rel,
                    }
                ),
                503,
            )
        payload = {
            "ok": True,
            "service": "azom-dashboard",
            "version": __version__,
            "mode": "mock" if is_mock else "live",
            "liveness": True,
            "readiness": readiness,
            **rel,
        }
        if _health_caller_authenticated():
            payload.update(_health_details(is_mock))
        return jsonify(payload)

    @app.route("/live")
    def liveness():
        rel = _safe_release_status()
        return jsonify({"ok": True, "liveness": True, "release_sha": rel["release_sha"]}), 200

    @app.route("/ready")
    def readiness():
        from ecom_ops.ops_status import (
            probe_cases_database,
            readiness_from_last_poll,
            validate_runtime_configuration,
        )
        from ecom_ops.runtime_env import env_flag

        is_mock = env_flag("AZOM_USE_MOCK", default=True)
        rel = _safe_release_status(write_marker=True, started_at=dash_started_at)
        try:
            rd = readiness_from_last_poll()
        except Exception as exc:
            _log.error("readiness_from_last_poll failed: %s", type(exc).__name__)
            return jsonify({"ok": False, "error_class": "unavailable", **rel}), 503
        try:
            db_probe = probe_cases_database()
        except Exception as exc:
            _log.error("probe_cases_database failed: %s", type(exc).__name__)
            db_probe = {"ok": False, "detail": f"probe_failed:{type(exc).__name__}"}
        try:
            cfg_probe = validate_runtime_configuration()
        except Exception as exc:
            _log.error("validate_runtime_configuration failed: %s", type(exc).__name__)
            cfg_probe = {
                "ok": False,
                "errors": [type(exc).__name__],
                "detail": f"config_probe_failed:{type(exc).__name__}",
            }

        poll_ready = bool(rd.get("ok", False))
        db_ready = bool(db_probe.get("ok", False))
        config_valid = bool(cfg_probe.get("ok", False))
        aligned = bool(rel.get("releases_aligned", False))
        ok = db_ready and config_valid and poll_ready and (is_mock or aligned)
        return (
            jsonify(
                {
                    "ok": ok,
                    "readiness": rd,
                    "database_ready": db_ready,
                    "database_probe": db_probe,
                    "configuration_valid": config_valid,
                    "configuration_probe": cfg_probe,
                    "poll_ready": poll_ready,
                    **rel,
                }
            ),
            (200 if ok else 503),
        )
