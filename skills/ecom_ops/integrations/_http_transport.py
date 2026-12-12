"""Shared HTTP transport protocol and retryable requests adapter for WooCommerce and WordPress."""

from __future__ import annotations

import math
import os
import random
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import requests

from ecom_ops.security import SecurityError

_SECRET_TEXT_PATTERNS = (
    re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@"),
    re.compile(r"(?i)((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)((?:consumer_key|consumer_secret|password|token|secret|api_key)\s*[=:]\s*)[^\s&;,\"']+"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\b(?:sk|ck|cs|pk)_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\b[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){5}\b"),
)
_IDEMPOTENT_VERBS = frozenset({"GET", "HEAD", "OPTIONS"})
_NON_SECRET_ENV_KEYS = frozenset({"WOO_BASE_URL", "WP_BASE_URL", "WP_USERNAME", "WORDPRESS_USERNAME", "AZOM_USE_MOCK"})


def _redact_error_text(text: str) -> str:
    cleaned = str(text or "")
    cleaned = _SECRET_TEXT_PATTERNS[0].sub(r"\1***@", cleaned)
    cleaned = _SECRET_TEXT_PATTERNS[1].sub(r"\1***", cleaned)
    cleaned = _SECRET_TEXT_PATTERNS[2].sub(r"\1***", cleaned)
    for pat in _SECRET_TEXT_PATTERNS[3:]:
        cleaned = pat.sub("***", cleaned)
    for key, val in os.environ.items():
        if key in _NON_SECRET_ENV_KEYS or key.startswith(("WOO_BASE_URL_", "WP_BASE_URL_", "WP_USERNAME_")):
            continue
        if (
            key.startswith(("WOO_", "WP_SECRET_", "WP_BRIDGE_SECRET_", "WP_APP_PASSWORD"))
            or any(m in key for m in ("SECRET", "PASSWORD", "TOKEN", "API_KEY"))
        ):
            s = str(val or "").strip()
            if len(s) >= 6 and s in cleaned:
                cleaned = cleaned.replace(s, "***")
    return cleaned


class HttpTransportError(SecurityError):
    """Structured HTTP/transport failure preserving status, retryability, and certainty without body leaks."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        error_class: str = "HttpTransportError",
        retryable: bool = False,
        outcome: str = "unknown",
        definitive_rejection: bool = False,
        operation: str = "",
    ) -> None:
        super().__init__(message)
        self.service = str(service or "HTTP")
        self.method = str(method or "").upper()
        self.http_status = int(http_status) if http_status is not None else None
        self.error_class = str(error_class or type(self).__name__)
        self.retryable = bool(retryable)
        self.outcome = str(outcome or "unknown")
        self.definitive_rejection = bool(definitive_rejection)
        self.operation = str(operation or "")

    @property
    def status_code(self) -> int | None:
        return self.http_status

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "operation": self.operation,
            "method": self.method,
            "http_status": self.http_status,
            "error_class": self.error_class,
            "retryable": self.retryable,
            "outcome": self.outcome,
        }


class TransportTimeout(HttpTransportError):
    """Timeout waiting on network/response — remote write outcome may be unknown."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        retryable: bool = False,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="TransportTimeout",
            retryable=retryable,
            outcome="unknown",
            definitive_rejection=False,
            operation=operation,
        )


class TransportUnavailable(HttpTransportError):
    """Network/5xx upstream unavailability — remote write outcome is uncertain."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        retryable: bool = False,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="TransportUnavailable",
            retryable=retryable,
            outcome="unknown",
            definitive_rejection=False,
            operation=operation,
        )


class RemoteValidationError(HttpTransportError):
    """Definitive HTTP 4xx validation/target rejection before remote state mutation."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="RemoteValidationError",
            retryable=False,
            outcome="rejected",
            definitive_rejection=True,
            operation=operation,
        )


class RemotePermissionDenied(HttpTransportError):
    """Definitive HTTP 401/403 authentication or authorization rejection."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="RemotePermissionDenied",
            retryable=False,
            outcome="rejected",
            definitive_rejection=True,
            operation=operation,
        )


class RemoteRateLimited(HttpTransportError):
    """HTTP 429 rate-limit response."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = 429,
        retryable: bool = True,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="RemoteRateLimited",
            retryable=retryable,
            outcome="unknown",
            definitive_rejection=False,
            operation=operation,
        )


class RemoteWriteOutcomeUnknown(HttpTransportError):
    """Ambiguous HTTP response (e.g. non-JSON body or 3xx/408) needing reconciliation."""

    def __init__(
        self,
        message: str,
        *,
        service: str = "HTTP",
        method: str = "",
        http_status: int | None = None,
        retryable: bool = False,
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            service=service,
            method=method,
            http_status=http_status,
            error_class="RemoteWriteOutcomeUnknown",
            retryable=retryable,
            outcome="unknown",
            definitive_rejection=False,
            operation=operation,
        )


class LocalValidationError(SecurityError):
    """Local pre-flight validation rejection raised before any network write is sent."""

    def __init__(self, message: str, *, operation: str = "") -> None:
        super().__init__(message)
        self.error_class = "LocalValidationError"
        self.outcome = "not_applied"
        self.definitive_rejection = True
        self.http_status = None
        self.retryable = False
        self.operation = str(operation or "")


def classify_http_status_error(
    *,
    service_name: str,
    method: str,
    status_code: int,
    after_retries: int | None = None,
    operation: str = "",
) -> HttpTransportError:
    """Classify an HTTP error status without including remote response body text."""
    svc = str(service_name or "HTTP")
    verb = str(method or "GET").upper()
    code = int(status_code)
    suffix = f" after {int(after_retries)} retries" if after_retries is not None else ""
    msg = f"{svc} API error {code}{suffix}"
    if code in {401, 403}:
        return RemotePermissionDenied(msg, service=svc, method=verb, http_status=code, operation=operation)
    if code in {400, 404, 405, 409, 410, 412, 413, 415, 422}:
        return RemoteValidationError(msg, service=svc, method=verb, http_status=code, operation=operation)
    if code == 429:
        return RemoteRateLimited(msg, service=svc, method=verb, http_status=code, retryable=True, operation=operation)
    if code >= 500:
        return TransportUnavailable(
            msg,
            service=svc,
            method=verb,
            http_status=code,
            retryable=(verb in _IDEMPOTENT_VERBS),
            operation=operation,
        )
    return RemoteWriteOutcomeUnknown(
        msg,
        service=svc,
        method=verb,
        http_status=code,
        retryable=False,
        operation=operation,
    )


def _transport_exception(
    *,
    service_name: str,
    method: str,
    exc: Exception,
    idempotent: bool,
) -> HttpTransportError:
    """Classify a low-level requests exception without exposing URLs, tokens, or remote text."""
    svc = str(service_name or "HTTP")
    verb = str(method or "GET").upper()
    exc_cls = type(exc).__name__
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return TransportTimeout(
            f"{svc} transport error (timeout: {exc_cls}) on {verb}",
            service=svc,
            method=verb,
            http_status=None,
            retryable=idempotent,
        )
    return TransportUnavailable(
        f"{svc} transport error ({exc_cls}) on {verb}",
        service=svc,
        method=verb,
        http_status=None,
        retryable=idempotent,
    )


class HttpTransport(Protocol):
    requires_auth: bool

    def request(
        self,
        method: str,
        url: str,
        *,
        auth: tuple[str, str] | None = None,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30,
    ) -> Any: ...


class RequestsTransport:
    """Live HTTP transport with session reuse + retry/backoff for 429/5xx.

    Honors ``Retry-After`` and ``RateLimit-Retry-After`` headers when present.
    Retries are bounded (default 3) with exponential backoff.
    """

    requires_auth: bool = True

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        default_timeout: float = 30.0,
        service_name: str = "WooCommerce",
        max_retry_after: float = 30.0,
    ) -> None:
        if session is None:
            session = requests.Session()
            session.trust_env = False
        self.session = session
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.default_timeout = float(default_timeout)
        self.service_name = str(service_name or "HTTP")
        self.max_retry_after = max(0.0, float(max_retry_after))

    def request(
        self,
        method: str,
        url: str,
        *,
        auth: tuple[str, str] | None = None,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30,
    ) -> Any:
        verb = str(method or "GET").strip().upper()
        eff_timeout = self.default_timeout if timeout is None else float(timeout)
        if not math.isfinite(eff_timeout) or eff_timeout <= 0:
            raise ValueError("HTTP request timeout must be positive and finite")
        idempotent = verb in _IDEMPOTENT_VERBS
        last_exc: Exception | None = None
        resp: Any = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(
                    verb,
                    url,
                    auth=auth,
                    json=json,
                    params=params,
                    timeout=eff_timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                last_exc = exc
                # Never auto-retry non-idempotent verbs on network/read timeouts.
                if not idempotent or attempt >= self.max_retries:
                    raise _transport_exception(
                        service_name=self.service_name,
                        method=verb,
                        exc=exc,
                        idempotent=idempotent,
                    ) from exc
                self._sleep_backoff(attempt)
                continue

            if idempotent:
                retry_statuses: frozenset[int] = frozenset({429, 500, 502, 503, 504})
            elif verb == "POST":
                retry_statuses = frozenset({429})
            else:
                retry_statuses = frozenset()
            if resp.status_code in retry_statuses:
                if attempt >= self.max_retries:
                    break
                retry_after = self._retry_after(resp)
                close = getattr(resp, "close", None)
                if callable(close):
                    close()
                wait = (
                    retry_after
                    if retry_after is not None
                    else self._sleep_backoff(attempt, return_wait=True)
                )
                time.sleep(wait)
                continue

            try:
                if resp.status_code >= 300:
                    raise classify_http_status_error(
                        service_name=self.service_name,
                        method=verb,
                        status_code=int(resp.status_code),
                    )
                if resp.status_code == 204 or not resp.content:
                    return {}
                try:
                    return resp.json()
                except ValueError as exc:
                    raise RemoteWriteOutcomeUnknown(
                        f"{self.service_name} API returned non-JSON body (HTTP {resp.status_code})",
                        service=self.service_name,
                        method=verb,
                        http_status=int(resp.status_code),
                        retryable=False,
                    ) from exc
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    close()

        if last_exc is not None:
            raise _transport_exception(
                service_name=self.service_name,
                method=verb,
                exc=last_exc,
                idempotent=idempotent,
            ) from last_exc
        try:
            raise classify_http_status_error(
                service_name=self.service_name,
                method=verb,
                status_code=int(resp.status_code),
                after_retries=self.max_retries,
            )
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

    def _retry_after(self, resp: requests.Response) -> float | None:
        """Return seconds to wait from Retry-After / RateLimit-Retry-After.

        Supports both delta-seconds (RFC 7231 §7.1.3) and HTTP-date format,
        capped at ``self.max_retry_after``.
        """
        for header in ("Retry-After", "RateLimit-Retry-After"):
            val = resp.headers.get(header)
            if not val:
                continue
            try:
                sec = float(val)
                if math.isfinite(sec):
                    return min(self.max_retry_after, max(0.0, sec))
            except ValueError:
                pass
            try:
                dt = parsedate_to_datetime(val)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    now = datetime.now(UTC)
                    wait = (dt - now).total_seconds()
                    if math.isfinite(wait):
                        return min(self.max_retry_after, max(0.0, wait))
            except (TypeError, ValueError):
                pass
        return None

    def _sleep_backoff(self, attempt: int, *, return_wait: bool = False) -> float | None:
        base = self.backoff_base * (2**attempt)
        wait = base * (0.75 + 0.5 * random.random()) if base > 0 else 0.0
        if not return_wait:
            time.sleep(wait)
            return None
        return wait


__all__ = [
    "HttpTransport",
    "HttpTransportError",
    "LocalValidationError",
    "RemotePermissionDenied",
    "RemoteRateLimited",
    "RemoteValidationError",
    "RemoteWriteOutcomeUnknown",
    "RequestsTransport",
    "TransportTimeout",
    "TransportUnavailable",
    "classify_http_status_error",
]
