"""Google marketing OAuth2 (GA4 + Ads) authorization-code flow."""

from __future__ import annotations

import hmac
import json
import math
import os
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

from ecom_ops.integrations._http_transport import _redact_error_text
from ecom_ops.model_router.store import atomic_write_text
from ecom_ops.security import SecurityError, get_env

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/analytics.readonly "
    "https://www.googleapis.com/auth/adwords"
)
SCOPES_EDIT = SCOPES + " https://www.googleapis.com/auth/analytics.edit"
STATE_TTL_SEC = 600


def _data_dir() -> Path:
    return Path(os.environ.get("AZOM_DATA_DIR", ".azom-data"))


def _is_mock() -> bool:
    return os.environ.get("AZOM_USE_MOCK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def google_marketing_oauth_configured() -> bool:
    return bool(
        get_env("GOOGLE_OAUTH_CLIENT_ID")
        and get_env("GOOGLE_OAUTH_CLIENT_SECRET")
    )


def google_marketing_redirect_uri() -> str:
    explicit = (get_env("GOOGLE_OAUTH_REDIRECT_URI") or "").strip()
    if explicit:
        return explicit
    public_url = (get_env("AZOM_DASHBOARD_PUBLIC_URL") or "").strip()
    if public_url:
        return public_url.rstrip("/") + "/oauth/google/callback"
    return "http://127.0.0.1:8080/oauth/google/callback"


@dataclass(frozen=True)
class GoogleMarketingTokenBundle:
    access_token: str
    refresh_token: str
    expires_at: float | None
    token_type: str
    scope: str
    email: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "token_type": self.token_type,
            "scope": self.scope,
            "email": self.email,
            "updated_at": datetime.now(UTC).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GoogleMarketingTokenBundle:
        raw_exp = data.get("expires_at")
        try:
            expires_at = float(raw_exp) if raw_exp is not None and raw_exp != "" else None
            if expires_at is not None and not math.isfinite(expires_at):
                expires_at = None
        except (TypeError, ValueError):
            expires_at = None
        return cls(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=expires_at,
            token_type=str(data.get("token_type") or "Bearer"),
            scope=str(data.get("scope") or ""),
            email=str(data["email"]) if data.get("email") else None,
        )


class GoogleMarketingOAuthStore:
    def __init__(self, data_dir: Path | None = None) -> None:
        base = data_dir or _data_dir()
        self.oauth_dir = base / "oauth"
        self.token_path = self.oauth_dir / "google_marketing.json"
        self.state_path = self.oauth_dir / "google_marketing_oauth_state.json"

    def has_tokens(self) -> bool:
        bundle = self.load_tokens()
        return bool(bundle and (bundle.refresh_token or bundle.access_token))

    def load_tokens(self) -> GoogleMarketingTokenBundle | None:
        if not self.token_path.is_file():
            return None
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict):
            return None
        return GoogleMarketingTokenBundle.from_dict(data)

    def save_tokens(self, bundle: GoogleMarketingTokenBundle) -> None:
        atomic_write_text(
            self.token_path,
            json.dumps(bundle.to_dict(), indent=2),
            mode=0o600,
        )

    def clear_tokens(self) -> None:
        self.token_path.unlink(missing_ok=True)

    def clear(self) -> None:
        """Clear stored marketing OAuth tokens and any pending CSRF state."""
        self.clear_tokens()
        self.clear_state()

    def create_state(self) -> str:
        state = secrets.token_urlsafe(32)
        payload = {
            "state": state,
            "created_at": time.time(),
            "expires_at": time.time() + STATE_TTL_SEC,
        }
        atomic_write_text(self.state_path, json.dumps(payload), mode=0o600)
        return state

    def validate_state(self, state: str) -> bool:
        """Check state without deleting — mismatch must not wipe pending CSRF."""
        if not state or not self.state_path.is_file():
            return False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return False
        if not isinstance(data, dict):
            return False
        expected = str(data.get("state") or "")
        if not expected or not hmac.compare_digest(expected, str(state)):
            return False
        try:
            expires_at = float(data.get("expires_at") or 0)
        except (TypeError, ValueError):
            return False
        return math.isfinite(expires_at) and time.time() <= expires_at

    def clear_state(self) -> None:
        self.state_path.unlink(missing_ok=True)

    def consume_state(self, state: str) -> bool:
        """Validate then delete only on success (or expired matching state)."""
        if not self.validate_state(state):
            # Drop only if expired *and* state matches (stale legitimate callback)
            if state and self.state_path.is_file():
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    return False
                if isinstance(data, dict):
                    expected = str(data.get("state") or "")
                    try:
                        exp = float(data.get("expires_at") or 0)
                        expired = not math.isfinite(exp) or time.time() > exp
                    except (TypeError, ValueError):
                        expired = False
                    if expected and hmac.compare_digest(expected, str(state)) and expired:
                        self.clear_state()
            return False
        self.clear_state()
        return True


def build_authorize_url(*, include_edit: bool = False) -> tuple[str, str]:
    store = GoogleMarketingOAuthStore()
    state = store.create_state()
    if _is_mock():
        return f"/oauth/google/callback?code=mock&state={state}", state
    params = {
        "client_id": get_env("GOOGLE_OAUTH_CLIENT_ID") or "",
        "redirect_uri": google_marketing_redirect_uri(),
        "response_type": "code",
        "scope": SCOPES_EDIT if include_edit else SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}", state


def exchange_code(code: str) -> GoogleMarketingTokenBundle:
    """Exchange auth code. Mock tokens only when AZOM_USE_MOCK is on."""
    clean_code = str(code or "").strip()
    store = GoogleMarketingOAuthStore()
    if _is_mock():
        if not clean_code:
            raise ValueError("Mock OAuth requires code=mock")
        bundle = GoogleMarketingTokenBundle(
            access_token="mock-access",
            refresh_token="mock-refresh",
            expires_at=time.time() + 3600,
            token_type="Bearer",
            scope=SCOPES,
            email="mock-marketing@azom.se",
        )
        store.save_tokens(bundle)
        return bundle
    if not clean_code or clean_code == "mock":
        raise ValueError("Mock OAuth code rejected when AZOM_USE_MOCK is off")
    client_id = (get_env("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    client_secret = (get_env("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        raise SecurityError("GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET required")
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "code": clean_code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": google_marketing_redirect_uri(),
                "grant_type": "authorization_code",
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise SecurityError(
            _redact_error_text(f"Google marketing OAuth transport error: {exc}")
        ) from exc
    try:
        status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status >= 400:
            raise SecurityError(
                f"Google marketing token exchange failed (HTTP {status})"
            )
        raise_for_status = getattr(resp, "raise_for_status", None)
        if callable(raise_for_status):
            try:
                raise_for_status()
            except requests.RequestException as exc:
                raise SecurityError(
                    _redact_error_text(f"Google marketing token exchange failed: {exc}")
                ) from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise SecurityError("Google marketing token response was not valid JSON") from exc
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()
    if not isinstance(data, dict):
        raise SecurityError("Google marketing token response had unexpected shape")
    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        raise SecurityError("Google marketing token response missing access_token")
    existing = store.load_tokens()
    refresh_token = str(data.get("refresh_token") or "").strip() or (
        existing.refresh_token if existing else ""
    )
    try:
        expires_in = float(data.get("expires_in") or 3600)
        if not math.isfinite(expires_in) or expires_in <= 0:
            expires_in = 3600.0
    except (TypeError, ValueError):
        expires_in = 3600.0
    bundle = GoogleMarketingTokenBundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=time.time() + expires_in,
        token_type=str(data.get("token_type") or "Bearer"),
        scope=str(data.get("scope") or SCOPES),
    )
    store.save_tokens(bundle)
    return bundle
