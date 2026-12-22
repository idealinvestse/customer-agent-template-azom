"""Flask dashboard factory — route modules live beside this file."""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from flask import (
    Flask,
    Response,
    abort,
    g,
    make_response,
    render_template,
    request,
    send_from_directory,
)

_ROOT = Path(__file__).resolve().parents[2]
_DASH_DIR = Path(__file__).resolve().parent
if str(_ROOT / "skills") not in sys.path:
    sys.path.insert(0, str(_ROOT / "skills"))
if str(_DASH_DIR) not in sys.path:
    sys.path.insert(0, str(_DASH_DIR))

from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402

from auth import (  # noqa: E402, F401
    _authenticate,
    _configure_secret_key,
    _ensure_csrf_token,
    init_auth,
    register_auth_routes,
)
from cases_routes import register_cases_routes  # noqa: E402
from core_routes import register_core_routes  # noqa: E402
from google_oauth_routes import register_google_oauth_routes  # noqa: E402
from health_routes import register_health_routes  # noqa: E402
from marketing_routes import register_marketing_routes  # noqa: E402
from mission_routes import register_mission_routes  # noqa: E402
from oauth_routes import register_oauth_routes  # noqa: E402
from oscar_routes import register_oscar_routes  # noqa: E402
from research_routes import register_research_routes  # noqa: E402
from seo_routes import register_seo_routes  # noqa: E402
from session_routes import register_session_routes  # noqa: E402
from settings_store import apply_env_overlays  # noqa: E402
from shop_intel_routes import register_shop_intel_routes  # noqa: E402
from support import _fmt_dt  # noqa: E402
from webhooks import register_webhook_routes, resume_messenger_workers  # noqa: E402
from wp_routes import register_wp_routes  # noqa: E402


def _fmt_usd(value: Any) -> str:
    """Format USD cost consistently with tabular precision."""
    if value is None or value == "" or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    if num == 0:
        return "$0.00"
    if abs(num) < 0.01:
        return f"${num:.4f}"
    return f"${num:.2f}"


def _fmt_json(value: Any) -> str:
    """Pretty-print dict/list for collapsible inspection."""
    if value is None or value == "" or value == {} or value == []:
        return ""
    try:
        return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return str(value)


def _fmt_sv_bool(value: Any) -> str:
    """Format boolean in Swedish."""
    if value is None:
        return "—"
    return "Ja" if bool(value) else "Nej"


def _url_quote(value: Any) -> str:
    """Percent-encode a query parameter value."""
    return quote(str(value or ""), safe="")


def _case_age(iso: str | None) -> str:
    """Human age from ISO timestamp for case queue."""
    if not iso:
        return ""
    try:
        raw = str(iso).replace("Z", "+00:00")
        created = datetime.fromisoformat(raw)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        delta = datetime.now(UTC) - created
        secs = max(0, int(delta.total_seconds()))
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m"
        if secs < 86400:
            return f"{secs // 3600}h"
        return f"{secs // 86400}d"
    except Exception:
        return ""


_SV_CATEGORY_LABELS = {
    "order_status": "Orderstatus",
    "shipping": "Frakt & leverans",
    "return": "Retur",
    "warranty": "Garanti & reklamation",
    "billing": "Fakturering",
    "technical": "Teknisk support",
    "product": "Produktfråga",
    "general": "Allmänt",
    "other": "Övrigt",
}

_SV_PRIORITY_LABELS = {
    "urgent": "Brådskande",
    "critical": "Kritisk",
    "high": "Hög",
    "medium": "Medel",
    "normal": "Normal",
    "low": "Låg",
}

_SV_SEVERITY_LABELS = {
    "critical": "Kritisk",
    "high": "Hög",
    "error": "Fel",
    "warn": "Varning",
    "warning": "Varning",
    "medium": "Medel",
    "low": "Låg",
    "info": "Info",
}

_SV_ORDER_STATUS_LABELS = {
    "pending": "Väntar på betalning",
    "processing": "Behandlas",
    "on-hold": "Pausad",
    "completed": "Slutförd",
    "cancelled": "Avbruten",
    "refunded": "Återbetald",
    "failed": "Misslyckad",
    "shipped": "Skickad",
}

_SV_RESEARCH_STATUS_LABELS = {
    "queued": "Köad",
    "running": "Pågår",
    "planning": "Planerar",
    "searching": "Söker",
    "fetching": "Hämtar",
    "evaluating": "Utvärderar",
    "synthesizing": "Sammanfattar",
    "completed": "Klar",
    "partial": "Delvis klar",
    "cancelled": "Avbruten",
    "failed": "Misslyckad",
}

_SV_EVIDENCE_LABELS = {
    "grounded": "Verifierad",
    "partial": "Delvis styrkt",
    "ungrounded": "Ostyrkt",
    "insufficient": "Otillräcklig",
    "conflicting": "Motstridig",
}


def _sv_label(mapping: dict[str, str], value: Any, fallback: str = "—") -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    return mapping.get(raw.lower(), raw)


def _sv_category(value: Any) -> str:
    return _sv_label(_SV_CATEGORY_LABELS, value)


def _sv_priority(value: Any) -> str:
    return _sv_label(_SV_PRIORITY_LABELS, value, fallback="Normal")


def _sv_severity(value: Any) -> str:
    return _sv_label(_SV_SEVERITY_LABELS, value)


def _sv_order_status(value: Any) -> str:
    return _sv_label(_SV_ORDER_STATUS_LABELS, value)


def _sv_research_status(value: Any) -> str:
    return _sv_label(_SV_RESEARCH_STATUS_LABELS, value)


def _sv_evidence_status(value: Any) -> str:
    return _sv_label(_SV_EVIDENCE_LABELS, value)


def create_app() -> Flask:
    apply_env_overlays()
    application = Flask(__name__)
    try:
        trusted_proxies = max(0, int(os.environ.get("TRUSTED_PROXY_COUNT", "0") or 0))
    except ValueError:
        trusted_proxies = 0
    if trusted_proxies > 0:
        application.wsgi_app = ProxyFix(
            application.wsgi_app,
            x_for=trusted_proxies,
            x_proto=trusted_proxies,
            x_host=trusted_proxies,
            x_port=trusted_proxies,
            x_prefix=trusted_proxies,
        )
    helpers = {
        "case_age": _case_age,
        "fmt_dt": _fmt_dt,
        "fmt_usd": _fmt_usd,
        "fmt_json": _fmt_json,
        "fmt_sv_bool": _fmt_sv_bool,
        "url_quote": _url_quote,
        "sv_category": _sv_category,
        "sv_priority": _sv_priority,
        "sv_severity": _sv_severity,
        "sv_order_status": _sv_order_status,
        "sv_research_status": _sv_research_status,
        "sv_evidence_status": _sv_evidence_status,
    }
    application.jinja_env.globals.update(helpers)
    application.jinja_env.filters.update(helpers)

    from ecom_ops.runtime_env import env_flag

    live = not env_flag("AZOM_USE_MOCK", default=True)
    cookie_raw = os.environ.get("DASHBOARD_COOKIE_SECURE", "").strip().lower()
    if cookie_raw in {"1", "true", "yes", "on"}:
        cookie_secure = True
    elif cookie_raw in {"0", "false", "no", "off"}:
        cookie_secure = False
    else:
        cookie_secure = live
    # Flask pre-seeds MAX_CONTENT_LENGTH=None, so setdefault never applied the limit.
    if application.config.get("MAX_CONTENT_LENGTH") is None:
        application.config["MAX_CONTENT_LENGTH"] = _resolve_max_body_bytes()
    application.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cookie_secure,
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    )
    init_auth(application)
    register_auth_routes(application)
    register_health_routes(application)
    register_webhook_routes(application)
    register_core_routes(application)
    register_cases_routes(application)
    register_oscar_routes(application)
    register_marketing_routes(application)
    register_mission_routes(application)
    register_session_routes(application)
    register_wp_routes(application)
    register_oauth_routes(application)
    register_google_oauth_routes(application)
    register_research_routes(application)
    register_seo_routes(application)
    register_shop_intel_routes(application)

    @application.context_processor
    def _inject_csrf() -> dict[str, str]:
        try:
            if getattr(g, "actor", None):
                return {"csrf_token": _ensure_csrf_token()}
        except Exception as exc:
            logging.getLogger("azom.dashboard.http").warning(
                "CSRF context injection failed: %s", type(exc).__name__
            )
        return {"csrf_token": ""}

    @application.context_processor
    def _inject_null_send_banner() -> dict[str, bool]:
        try:
            from ecom_ops.runtime_profile import null_send_active

            return {"null_send_active": bool(null_send_active())}
        except Exception as exc:
            logging.getLogger("azom.dashboard.http").warning(
                "null_send_active check failed: %s", type(exc).__name__
            )
            return {"null_send_active": False}

    @application.route("/favicon.ico")
    def favicon():
        static_dir = _DASH_DIR / "static"
        svg = static_dir / "favicon.svg"
        if svg.is_file():
            return send_from_directory(str(static_dir), "favicon.svg", mimetype="image/svg+xml")
        return Response("", 204)

    def _render_http_error(status: int, title: str, message: str):
        rid = getattr(g, "request_id", "")
        if rid:
            message = f"{message} (Referens: {rid})"
        if (
            getattr(g, "actor", None)
            and not request.is_json
            and request.accept_mimetypes.best != "application/json"
        ):
            try:
                from support import _dashboard_context

                return (
                    render_template(
                        "error.html",
                        **_dashboard_context(
                            status_code=status,
                            code=status,
                            title=title,
                            message=message,
                            description=message,
                            back_url="/",
                            error_code=status,
                            error_title=title,
                            error_message=message,
                        ),
                    ),
                    status,
                )
            except Exception as exc:
                logging.getLogger("azom.dashboard.http").warning(
                    "Error template render failed (%d): %s", status, type(exc).__name__
                )
        return Response(message, status, mimetype="text/plain")

    @application.errorhandler(403)
    def _handle_403(_exc):
        return _render_http_error(
            403,
            "Åtkomst nekad",
            "Du saknar behörighet för den här sidan.",
        )

    @application.errorhandler(404)
    def _handle_404(_exc):
        return _render_http_error(
            404,
            "Sidan hittades inte",
            "Sidan eller resursen du sökte finns inte.",
        )

    _swedish_errors = {
        400: (
            "Ogiltig begäran",
            "Begäran kunde inte tolkas. Kontrollera uppgifterna och försök igen.",
        ),
        405: ("Metoden tillåts inte", "Den här sidan stöder inte den begärda metoden."),
        408: ("Begäran tog för lång tid", "Begäran avbröts på grund av tidsgräns. Försök igen."),
        413: (
            "Förfrågan för stor",
            "Det du skickade är för stort. Minska storleken och försök igen.",
        ),
        429: (
            "För många förfrågningar",
            "Du har gjort för många förfrågningar. Vänta en stund och försök igen.",
        ),
        503: (
            "Tjänsten är otillgänglig",
            "Tjänsten är tillfälligt otillgänglig. Försök igen om en stund.",
        ),
    }

    def _make_swedish_handler(status: int):
        title, message = _swedish_errors[status]

        def _handler(exc):
            # Never log request bodies/headers; only method, path (no query), class.
            logging.getLogger("azom.dashboard.http").warning(
                "HTTP %d on %s %s ref=%s: %s",
                status,
                request.method,
                request.path,
                getattr(g, "request_id", "-"),
                type(exc).__name__,
            )
            resp = make_response(_render_http_error(status, title, message))
            retry = getattr(exc, "retry_after", None)
            if status == 429 and retry:
                resp.headers["Retry-After"] = str(int(retry))
            return resp

        _handler.__name__ = f"_handle_{status}"
        return _handler

    for _status in _swedish_errors:
        application.register_error_handler(_status, _make_swedish_handler(_status))

    @application.errorhandler(500)
    def _handle_500(exc):
        log = logging.getLogger("azom.dashboard.http")
        log.error(
            "Unhandled 500 on %s %s ref=%s: %s",
            request.method,
            request.path,
            getattr(g, "request_id", "-"),
            type(exc).__name__,
        )
        original = getattr(exc, "original_exception", None)
        if original is not None:
            # Traceback goes to the log file only, never to the response.
            log.debug("Traceback ref=%s", getattr(g, "request_id", "-"), exc_info=original)
        return _render_http_error(
            500,
            "Ett oväntat fel uppstod",
            "Servern kunde inte slutföra begäran. Försök igen eller kontrollera driftloggarna.",
        )

    @application.before_request
    def _track_request_start() -> None:
        g._req_started_mono = time.monotonic()
        g.request_id = uuid.uuid4().hex[:8]
        limit = application.config.get("MAX_CONTENT_LENGTH")
        if limit and (request.content_length or 0) > limit:
            abort(413)

    @application.after_request
    def _security_headers(resp):
        started = getattr(g, "_req_started_mono", None)
        if started is not None:
            dur_ms = int((time.monotonic() - started) * 1000)
            status_code = int(getattr(resp, "status_code", 200) or 200)
            http_log = logging.getLogger("azom.dashboard.http")
            if status_code >= 500:
                http_log.error(
                    "%s %s -> %d (%dms)", request.method, request.path, status_code, dur_ms
                )
            elif status_code >= 400:
                http_log.warning(
                    "%s %s -> %d (%dms)", request.method, request.path, status_code, dur_ms
                )
            elif os.environ.get("AZOM_DASHBOARD_ACCESS_LOG", "").strip() == "1":
                http_log.info(
                    "%s %s -> %d (%dms)", request.method, request.path, status_code, dur_ms
                )
        rid = getattr(g, "request_id", "")
        if rid:
            resp.headers.setdefault("X-Request-ID", rid)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        proto_hdr = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if request.is_secure or proto_hdr == "https":
            resp.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "object-src 'none'; "
            "frame-ancestors 'none'",
        )
        return resp

    return application


def _resolve_int_env(name: str, default: int, lo: int, hi: int, raw: str | None = None) -> int:
    """Parse an int env var; invalid/empty -> default, otherwise clamped to [lo, hi]."""
    text = (os.environ.get(name) if raw is None else raw) or ""
    try:
        parsed = int(str(text).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _resolve_max_body_bytes(raw: str | None = None) -> int:
    return _resolve_int_env(
        "DASHBOARD_MAX_BODY_BYTES", 2 * 1024 * 1024, 64 * 1024, 16 * 1024 * 1024, raw
    )


def _resolve_waitress_options(environ: dict[str, str] | None = None) -> dict[str, int]:
    """Waitress limits from env; invalid values fall back to safe defaults, others are clamped."""
    env = os.environ if environ is None else environ

    def _get(name: str, default: int, lo: int, hi: int) -> int:
        return _resolve_int_env(name, default, lo, hi, raw=env.get(name, ""))

    return {
        "channel_timeout": _get("DASHBOARD_CHANNEL_TIMEOUT", 60, 10, 600),
        "connection_limit": _get("DASHBOARD_CONNECTION_LIMIT", 100, 10, 1000),
        "max_request_body_size": _get(
            "DASHBOARD_MAX_BODY_BYTES", 2 * 1024 * 1024, 64 * 1024, 16 * 1024 * 1024
        ),
        "max_request_header_size": _get(
            "DASHBOARD_MAX_HEADER_BYTES", 64 * 1024, 8 * 1024, 256 * 1024
        ),
        "cleanup_interval": _get("DASHBOARD_CLEANUP_INTERVAL", 30, 5, 300),
    }


def _install_sigterm_handler() -> None:
    """Turn SIGTERM into a controlled shutdown (waitress closes sockets on SystemExit)."""
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        return

    def _on_sigterm(_signum, _frame):
        logging.getLogger("azom.dashboard.http").info("SIGTERM mottagen; stänger ned kontrollerat.")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_sigterm)


def _resolve_dashboard_threads(raw: str | None = None) -> int:
    text = (os.environ.get("DASHBOARD_THREADS") if raw is None else raw) or ""
    try:
        parsed = int(str(text).strip())
    except (TypeError, ValueError):
        return 12
    return max(4, min(32, parsed))


app = create_app()


def main() -> None:
    from ecom_ops.runtime_env import env_flag

    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    port = int(os.environ.get("DASHBOARD_PORT", "8080"))
    threads = _resolve_dashboard_threads()
    try:
        from waitress import serve
    except ImportError:
        if not env_flag("AZOM_USE_MOCK", default=True):
            logging.getLogger("azom.dashboard.http").error(
                "waitress saknas i live-läge; Flask-utvecklingsservern används inte."
            )
            print(
                "FEL: Pakettet 'waitress' saknas. Live-läge (AZOM_USE_MOCK=0) kräver "
                "waitress. Installera med: pip install waitress",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        app.run(host=host, port=port, debug=False)
        return
    _install_sigterm_handler()
    from ecom_ops.bot.messenger_queue import shutdown_messenger_workers
    from ecom_ops.orchestration.worker import shutdown_workers, start_workers

    try:
        start_workers()
        resume_messenger_workers()
        serve(app, host=host, port=port, threads=threads, **_resolve_waitress_options())
    finally:
        shutdown_workers()
        shutdown_messenger_workers()


if __name__ == "__main__":
    main()
