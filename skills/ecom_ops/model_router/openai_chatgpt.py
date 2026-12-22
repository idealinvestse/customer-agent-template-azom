"""ChatGPT OAuth route. Azom owns and rotates the refresh token.

Uses OpenAI Sign in with ChatGPT (authorization code + PKCE) and the
Responses API. Endpoint URLs come from the environment. Do not reuse Gmail,
Google Marketing, or Codex CLI client credentials.

Direct id_token signature checks are not done here. The token is stored and
never logged. Reconnect if refresh fails with invalid_grant.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import requests

from ecom_ops.model_router import circuit_breaker
from ecom_ops.model_router.base import (
    ModelRequest,
    ModelResult,
    RouteCapabilities,
    _parse_tool_arguments,
    encode_image_data_url,
    format_tool_calls_xml,
    normalize_responses_tools,
)
from ecom_ops.model_router.base import emit_phase as _emit_phase
from ecom_ops.model_router.errors import (
    ModelAuthError,
    ModelConfigError,
    ModelRateLimitError,
    ModelRouteError,
    ModelUnavailableError,
)
from ecom_ops.model_router.profiles import bump_config_epoch
from ecom_ops.model_router.store import ModelSession, ModelSessionStore, atomic_write_text
from ecom_ops.telemetry import Telemetry, default_telemetry

_logger = logging.getLogger(__name__)

RESPONSES_URL = "https://api.openai.com/v1/responses"
MODELS_URL = "https://api.openai.com/v1/models"
DEFAULT_OPENAI_MODEL = "gpt-5.2"
_EFFORTS = frozenset({"minimal", "low", "medium", "high"})
_RATE_LIMIT_ERROR_CODES = frozenset(
    {"rate_limit_exceeded", "insufficient_quota", "usage_limit_reached", "plan_limit_exceeded"}
)
_UNKNOWN_MODEL_ERROR_CODES = frozenset(
    {"model_not_found", "invalid_model", "unsupported_model", "model_not_supported", "not_found"}
)
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
DEFAULT_SCOPE = (
    "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
)
DEFAULT_RESOURCE = "https://api.openai.com/v1"
DEFAULT_AGENT_NAME = "Azom"
DEFAULT_AUTHORIZATION_URL = "https://auth.openai.com/api/accounts/authorize"
DEFAULT_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
_REQUIRED_ENV = (
    "OPENAI_SIWC_CLIENT_ID",
    "OPENAI_SIWC_REDIRECT_URI",
    "OPENAI_SIWC_AUTHORIZATION_URL",
    "OPENAI_SIWC_TOKEN_URL",
    "OPENAI_SIWC_HOST_ID",
)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _explicit_siwc_set() -> bool:
    """True when the operator set any SIWC endpoint. Partial config does not use defaults."""
    return any(_env(name) for name in _REQUIRED_ENV)


_UUID_URN_RE = re.compile(
    r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_JWK_THUMBPRINT_URN_RE = re.compile(
    r"^urn:ietf:params:oauth:jwk-thumbprint:[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]{8,200}$"
)
_DID_KEY_RE = re.compile(r"^did:key:[A-Za-z0-9._~-]{8,200}$")


def _is_valid_host_id_uri(value: str) -> bool:
    """Validate OpenAI SIWC ``ext_agent_host_id`` URI formats."""
    candidate = (value or "").strip()
    if not candidate or len(candidate) > 256 or any(ch.isspace() for ch in candidate):
        return False
    return bool(
        _UUID_URN_RE.fullmatch(candidate)
        or _JWK_THUMBPRINT_URN_RE.fullmatch(candidate)
        or _DID_KEY_RE.fullmatch(candidate)
    )


def _default_host_id(*, create: bool = False) -> str:
    path = Path(os.environ.get("AZOM_DATA_DIR", ".azom-data")) / "openai_siwc_host_id"
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8").strip()
            if _is_valid_host_id_uri(existing):
                return existing
    except OSError as exc:
        _logger.debug("Unable to read openai_siwc_host_id: %s", type(exc).__name__)
    if not create:
        return ""
    generated = f"urn:uuid:{uuid.uuid4()}"
    try:
        atomic_write_text(path, generated + "\n", mode=0o600)
    except OSError:
        return generated
    return generated


def _siwc(name: str, *, create_host_id: bool = False) -> str:
    """SIWC setting. Env wins. Documented defaults apply only when none of the five are set."""
    explicit = _env(name)
    if explicit:
        return explicit
    if _explicit_siwc_set():
        return ""
    if name == "OPENAI_SIWC_CLIENT_ID":
        return DYNAMIC_CLIENT_ID
    if name == "OPENAI_SIWC_AUTHORIZATION_URL":
        return DEFAULT_AUTHORIZATION_URL
    if name == "OPENAI_SIWC_TOKEN_URL":
        return DEFAULT_TOKEN_URL
    if name == "OPENAI_SIWC_REDIRECT_URI":
        port = _env("DASHBOARD_PORT") or "8080"
        if not port.isdigit():
            port = "8080"
        return f"http://127.0.0.1:{port}/oauth/openai/callback"
    if name == "OPENAI_SIWC_HOST_ID":
        return _default_host_id(create=create_host_id)
    return ""


def _scope() -> str:
    return _env("OPENAI_SIWC_SCOPE") or DEFAULT_SCOPE


def _resource() -> str:
    return _env("OPENAI_SIWC_RESOURCE") or DEFAULT_RESOURCE


def _agent_name() -> str:
    return _env("OPENAI_SIWC_AGENT_NAME") or DEFAULT_AGENT_NAME


def _usage_ints(usage: dict[str, Any]) -> tuple[int, int, int]:
    prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    return prompt_tokens, completion_tokens, total_tokens


def _completed_output_text(response_obj: dict[str, Any]) -> str:
    """Text from a completed Responses object when deltas were not sent."""
    direct = response_obj.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    chunks: list[str] = []
    output = response_obj.get("output")
    if not isinstance(output, list):
        return ""
    for item in output:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            chunks.append(content)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
    return "".join(chunks).strip()


def _prefer_output_text(delta_text: str, done_text: str, completed_text: str) -> str:
    """Use the streamed deltas, or a later full-text event when deltas are absent."""
    delta = (delta_text or "").strip()
    for candidate in (done_text, completed_text):
        full = (candidate or "").strip()
        if not full:
            continue
        if not delta or full.startswith(delta):
            return full
    return delta


def _responses_message_content(msg: dict[str, Any]) -> str | list[dict[str, Any]]:
    """Build plain-string or OpenAI Responses multimodal content list for one message."""
    content = msg.get("content")
    raw_images = msg.get("images")
    image_list = (
        [str(p).strip() for p in raw_images if isinstance(p, (str, Path)) and str(p).strip()]
        if isinstance(raw_images, (list, tuple))
        else []
    )
    if not image_list and not isinstance(content, list):
        return str(content or "")

    parts: list[dict[str, Any]] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "")
            if ptype in {"text", "input_text"}:
                parts.append({"type": "input_text", "text": str(part.get("text") or "")})
            elif ptype == "input_image" and part.get("image_url"):
                parts.append({"type": "input_image", "image_url": str(part["image_url"])})
            elif ptype == "image_url":
                img = part.get("image_url")
                if isinstance(img, dict) and img.get("url"):
                    parts.append({"type": "input_image", "image_url": str(img["url"])})
                elif isinstance(img, str) and img:
                    parts.append({"type": "input_image", "image_url": img})
    else:
        text_val = str(content or "")
        if text_val or not image_list:
            parts.append({"type": "input_text", "text": text_val})

    for img_path in image_list:
        try:
            data_url = encode_image_data_url(img_path)
        except ValueError as exc:
            raise ModelConfigError(
                "Invalid image attachment for Responses API",
                code="invalid_image",
            ) from exc
        parts.append({"type": "input_image", "image_url": data_url})
    return parts


def build_responses_payload(request: ModelRequest, model: str) -> dict[str, Any]:
    """Responses API body. No temperature and no max_tokens.

    Only the leading contiguous ``system`` block is hoisted into top-level
    ``instructions`` so prompt-cache prefixes remain static across multi-turn
    tool loops. Any mid-conversation ``system`` messages stay ordered inside
    ``input`` as ``developer`` items.
    """
    leading_system: list[str] = []
    idx = 0
    while idx < len(request.messages):
        msg = request.messages[idx]
        if msg.get("role") != "system":
            break
        content = msg.get("content")
        if content:
            leading_system.append(str(content))
        idx += 1

    developer_prefix: list[str] = []
    conversation: list[dict[str, Any]] = []
    for msg in request.messages[idx:]:
        role = msg.get("role") or "user"
        content = msg.get("content") or ""
        if role == "developer" and not conversation and not msg.get("images") and not isinstance(content, list):
            if content:
                developer_prefix.append(str(content))
            continue
        if role == "system":
            conversation.append({"role": "developer", "content": _responses_message_content(msg)})
        else:
            conversation.append({"role": str(role), "content": _responses_message_content(msg)})

    input_items: list[dict[str, Any]] = []
    if developer_prefix:
        input_items.append({"role": "developer", "content": "\n\n".join(developer_prefix)})
    input_items.extend(conversation)

    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "stream": True,
        "store": False,
        "max_output_tokens": request.max_output_tokens,
    }
    if leading_system:
        payload["instructions"] = "\n\n".join(leading_system)
    effort = (request.reasoning_effort or "").strip().lower()
    if effort in _EFFORTS:
        payload["reasoning"] = {"effort": effort}
    if isinstance(request.response_format, dict) and request.response_format:
        fmt = dict(request.response_format)
        # Responses API uses text.format with flat name/schema if json_schema wrapper passed.
        if fmt.get("type") == "json_schema" and isinstance(fmt.get("json_schema"), dict):
            js = fmt["json_schema"]
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": js.get("name") or "response",
                    "schema": js.get("schema") or {},
                    "strict": bool(js.get("strict", True)),
                }
            }
        else:
            payload["text"] = {"format": fmt}
    if request.tools:
        norm_tools = normalize_responses_tools(request.tools)
        if norm_tools:
            payload["tools"] = norm_tools
            if request.tool_choice is not None:
                payload["tool_choice"] = request.tool_choice
    return payload


def _safe_error_code(raw: Any) -> str:
    val = str(raw or "").strip()
    return val if _SAFE_CODE_RE.fullmatch(val) else ""


def _parse_earliest_refresh_at(raw: Any, *, now: float) -> float:
    """Parse ``earliest_refresh_at`` from OpenAI token responses.

    OpenAI returns a 10-digit Unix timestamp in seconds. Small positive numbers
    are still treated as relative offsets for backwards compatibility with
    synthetic test fixtures.
    """
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return 0.0
        if "T" in text or "-" in text:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt.timestamp()
            except ValueError:
                return 0.0
        raw = text
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if val <= 0:
        return 0.0
    if val >= 1_000_000_000_000:
        return val / 1000.0
    if val >= 1_000_000_000:
        return val
    return now + val


def _format_expires_iso(expires_at: float) -> str:
    if expires_at <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(expires_at), tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError):
        return ""


def _extract_response_error_meta(response: requests.Response) -> tuple[str, str]:
    """Return ``(safe_code, safe_param)`` without retaining raw provider text."""
    try:
        body = response.json()
    except ValueError:
        return "", ""
    if not isinstance(body, dict):
        return "", ""
    err = body.get("error")
    if isinstance(err, dict):
        code = _safe_error_code(err.get("code") or err.get("type"))
        param = _safe_error_code(err.get("param"))
        return code, param
    return _safe_error_code(body.get("code")), ""


def is_loopback_redirect_uri(uri: str) -> bool:
    """Return True when ``uri`` targets a local loopback hostname."""
    text = (uri or "").strip()
    if not text:
        return False
    try:
        host = (urlparse(text).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def extract_authorization_code(callback_url: str) -> str:
    """Pull an OAuth code from a callback URL. Do not log the URL."""
    match = re.search(r"(?:^|[?&])code=([^&#]+)", callback_url or "")
    if not match:
        raise ModelAuthError("OAuth callback did not contain an authorization code")
    return unquote(match.group(1))


class OpenAIChatGPTOAuthRoute:
    provider = "openai"
    route_id = "chatgpt_oauth"
    capabilities = RouteCapabilities(
        supports_temperature=False,
        supports_reasoning_effort=True,
        supports_json_schema=True,
        supports_streaming=True,
        supports_vision=True,
        cost_kind="subscription",
        subject_to_openrouter_cap=False,
        supports_tools=True,
    )

    def __init__(self, account_id: str = "default") -> None:
        self.account_id = account_id
        self.store = ModelSessionStore(self.provider, account_id)

    def _state_store(self) -> ModelSessionStore:
        return ModelSessionStore(f"{self.provider}_state", self.account_id)

    def siwc_endpoints_ready(self) -> bool:
        """True when Oscar can start the SIWC connect flow (explicit 5 vars or empty defaults)."""
        if _explicit_siwc_set():
            return all(bool(_env(name)) for name in _REQUIRED_ENV)
        return True

    def is_configured(self) -> bool:
        return self.siwc_endpoints_ready()

    def is_callable(self) -> bool:
        """True when SIWC endpoints are ready AND an active session exists."""
        if not self.siwc_endpoints_ready():
            return False
        session = self.store.load()
        return bool(
            session is not None
            and not session.needs_reauth
            and (session.access_token or session.refresh_token)
        )

    def status(self) -> dict[str, Any]:
        session = self.store.load()
        pending = self._state_store().load()
        has_pending = bool(
            pending is not None
            and pending.status == "pending_authorization"
            and time.time() < pending.expires_at
        )
        host_id = _siwc("OPENAI_SIWC_HOST_ID", create_host_id=False)
        redirect_uri = _siwc("OPENAI_SIWC_REDIRECT_URI")
        base = {
            "provider": self.provider,
            "route_id": self.route_id,
            "configured": self.is_configured(),
            "siwc_ready": self.siwc_endpoints_ready(),
            "connected": False,
            "refresh_owner": "azom",
            "app_owned_refresh": True,
            "needs_reauth": False,
            "generation": 0,
            "expires_at": 0.0,
            "expires_at_iso": "",
            "redirect_uri": redirect_uri,
            "redirect_is_loopback": is_loopback_redirect_uri(redirect_uri),
            "has_pending_auth": has_pending,
            "has_saved_session": False,
            "model": _env("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL,
            "cost_kind": "subscription",
            "plan_usage": False,
            "id_token_verified": False,
            "ext_agent_host_id": host_id,
        }
        if not session:
            return base
        view = session.public_view()
        base.update(view)
        base["configured"] = self.is_configured()
        base["siwc_ready"] = self.siwc_endpoints_ready()
        base["connected"] = (
            not session.needs_reauth and bool(session.access_token) and session.status == "connected"
        )
        base["refresh_owner"] = "azom"
        base["app_owned_refresh"] = True
        base["route_id"] = self.route_id
        base["model"] = _env("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
        base["cost_kind"] = "subscription"
        base["plan_usage"] = "chatgpt.tokens.use.direct" in session.scopes
        base["id_token_verified"] = False
        base["expires_at_iso"] = _format_expires_iso(session.expires_at)
        base["redirect_uri"] = redirect_uri
        base["redirect_is_loopback"] = is_loopback_redirect_uri(redirect_uri)
        base["has_pending_auth"] = has_pending
        base["has_saved_session"] = True
        return base

    def _authorize_client_id(self, *, force_fresh: bool = False) -> tuple[str, bool]:
        """Return the authorize client id and whether this is first registration.

        ``dynamic_agent_client`` is only the registration entrypoint. A saved
        issued client id is reused and must not be replaced by the sentinel,
        unless ``force_fresh`` explicitly requests a fresh registration.
        """
        if not force_fresh:
            existing = self.store.load()
            saved = (existing.client_id if existing else "").strip()
            if saved and saved != DYNAMIC_CLIENT_ID:
                return saved, False
        configured = _siwc("OPENAI_SIWC_CLIENT_ID")
        return configured, configured == DYNAMIC_CLIENT_ID

    def start_authorization(
        self,
        *,
        redirect_uri: str | None = None,
        force_fresh_registration: bool = False,
    ) -> tuple[str, str]:
        """Return ``(authorize_url, state)``. State is stored until exchange."""
        if not self.siwc_endpoints_ready():
            raise ModelConfigError("ChatGPT OAuth configuration is incomplete")

        effective_redirect = (redirect_uri or _siwc("OPENAI_SIWC_REDIRECT_URI")).strip()
        if not effective_redirect:
            raise ModelConfigError("ChatGPT OAuth redirect URI is missing")

        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        nonce = secrets.token_urlsafe(24)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        client_id, initial_registration = self._authorize_client_id(
            force_fresh=force_fresh_registration
        )
        host_id = _siwc("OPENAI_SIWC_HOST_ID", create_host_id=True)
        scope = _scope()
        self._state_store().save(
            ModelSession(
                provider=f"{self.provider}_state",
                account_id=self.account_id,
                client_id=client_id,
                ext_agent_host_id=host_id,
                redirect_uri=effective_redirect,
                code_verifier=verifier,
                oauth_state=state,
                nonce=nonce,
                expires_at=time.time() + 600,
                status="pending_authorization",
                scopes=scope.split(),
            )
        )
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": effective_redirect,
            "scope": scope,
            "resource": _resource(),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "ext_agent_host_id": host_id,
        }
        if initial_registration:
            params["agent_name_hint"] = _agent_name()
        return f"{_siwc('OPENAI_SIWC_AUTHORIZATION_URL')}?{urlencode(params)}", state

    def exchange_callback_url(self, callback_url: str) -> ModelSession:
        """Complete PKCE exchange from a pasted callback URL or query string."""
        raw = (callback_url or "").strip().strip("\"'<>").strip()
        if not raw:
            raise ModelAuthError(
                "ChatGPT OAuth callback missing code or state",
                code="missing_callback_params",
            )
        if raw.startswith("?"):
            query_str = raw[1:].split("#", 1)[0]
        elif (
            "://" not in raw
            and "?" not in raw
            and not raw.startswith("/")
            and any(token in raw for token in ("code=", "error=", "state="))
        ):
            query_str = raw.split("#", 1)[0]
        else:
            query_str = urlparse(raw).query
        params = parse_qs(query_str, keep_blank_values=False)
        err_vals = params.get("error") or []
        if err_vals:
            safe_err = _safe_error_code(err_vals[0]) or "oauth_error"
            raise ModelAuthError("ChatGPT OAuth callback returned an error", code=safe_err)
        code = str((params.get("code") or [""])[0]).strip()
        state = str((params.get("state") or [""])[0]).strip()
        issued_client_id = str((params.get("client_id") or [""])[0]).strip()
        if not code or not state:
            raise ModelAuthError(
                "ChatGPT OAuth callback missing code or state",
                code="missing_callback_params",
            )
        return self.exchange_authorization_code(
            code=code,
            state=state,
            issued_client_id=issued_client_id or None,
        )

    def exchange_authorization_code(
        self,
        *,
        code: str,
        state: str,
        issued_client_id: str | None = None,
    ) -> ModelSession:
        state_store = self._state_store()
        pending = state_store.load()
        if not pending or pending.status != "pending_authorization":
            raise ModelAuthError("Invalid or expired ChatGPT OAuth state")
        if not state or not pending.oauth_state:
            raise ModelAuthError("Invalid or expired ChatGPT OAuth state")
        if not hmac.compare_digest(pending.oauth_state, state):
            raise ModelAuthError("Invalid or expired ChatGPT OAuth state")
        if not pending.code_verifier or time.time() >= pending.expires_at:
            state_store.clear()
            raise ModelAuthError("ChatGPT OAuth state expired", code="state_expired")

        callback_client = (issued_client_id or "").strip()
        requested = pending.client_id.strip()
        if requested == DYNAMIC_CLIENT_ID:
            if not callback_client or callback_client == DYNAMIC_CLIENT_ID:
                raise ModelAuthError(
                    "ChatGPT OAuth registration did not return an issued client id",
                    code="incomplete_registration",
                )
            client_id = callback_client
        elif callback_client and (
            len(callback_client) != len(requested)
            or not hmac.compare_digest(callback_client, requested)
        ):
            raise ModelAuthError(
                "ChatGPT OAuth callback client id did not match the pending registration",
                code="client_mismatch",
            )
        else:
            client_id = requested or _siwc("OPENAI_SIWC_CLIENT_ID")

        effective_redirect = pending.redirect_uri or _siwc("OPENAI_SIWC_REDIRECT_URI")
        data = self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": effective_redirect,
                "code_verifier": pending.code_verifier,
                "resource": _resource(),
            }
        )
        state_store.clear()
        try:
            with self.store.lock():
                existing = self.store.load()
                next_gen = (existing.generation + 1) if existing and existing.generation >= 1 else 1
                session = self._session_from_token_response(
                    data,
                    generation=next_gen,
                    previous=existing,
                    client_id=client_id,
                    host_id=pending.ext_agent_host_id or _siwc("OPENAI_SIWC_HOST_ID"),
                    redirect_uri=effective_redirect,
                )
                if not session.access_token or not session.refresh_token:
                    raise ModelAuthError("ChatGPT OAuth response missing required tokens")
                try:
                    self.store.save(session)
                except OSError as exc:
                    raise ModelAuthError(
                        "ChatGPT OAuth session could not be saved",
                        code="persist_failed",
                    ) from exc
        except TimeoutError as exc:
            raise ModelUnavailableError(
                "ChatGPT OAuth session lock timed out",
                code="lock_timeout",
            ) from exc
        circuit_breaker.reset_breaker("route:chatgpt_oauth")
        bump_config_epoch()
        return session

    def disconnect(self) -> None:
        self.store.clear()
        self._state_store().clear()
        circuit_breaker.reset_breaker("route:chatgpt_oauth")
        bump_config_epoch()

    def _session_from_token_response(
        self,
        data: dict[str, Any],
        *,
        generation: int,
        previous: ModelSession | None,
        client_id: str = "",
        host_id: str = "",
        redirect_uri: str = "",
    ) -> ModelSession:
        refresh = str(data.get("refresh_token") or "")
        if not refresh and previous is not None:
            refresh = previous.refresh_token
        scopes_raw = data.get("scope")
        if isinstance(scopes_raw, str) and scopes_raw.strip():
            scopes = scopes_raw.split()
        elif previous is not None:
            scopes = list(previous.scopes)
        else:
            scopes = []
        now = time.time()
        earliest_at = _parse_earliest_refresh_at(data.get("earliest_refresh_at"), now=now)
        try:
            expires_in = float(data.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        if not math.isfinite(expires_in) or expires_in < 0:
            expires_in = 0.0
        return ModelSession(
            provider=self.provider,
            account_id=self.account_id,
            client_id=(
                client_id
                or (previous.client_id if previous else "")
                or _siwc("OPENAI_SIWC_CLIENT_ID")
            ),
            ext_agent_host_id=(
                host_id
                or (previous.ext_agent_host_id if previous else "")
                or _siwc("OPENAI_SIWC_HOST_ID")
            ),
            redirect_uri=(
                redirect_uri
                or (previous.redirect_uri if previous else "")
                or _siwc("OPENAI_SIWC_REDIRECT_URI")
            ),
            access_token=str(data.get("access_token") or ""),
            refresh_token=refresh,
            id_token=str(data.get("id_token") or (previous.id_token if previous else "")),
            expires_at=now + expires_in,
            earliest_refresh_at=earliest_at,
            generation=generation,
            status="connected",
            needs_reauth=False,
            scopes=scopes,
        )

    def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        try:
            response = requests.post(
                _siwc("OPENAI_SIWC_TOKEN_URL"),
                data=form,
                timeout=30,
                headers={"Accept": "application/json"},
            )
        except requests.RequestException as exc:
            raise ModelUnavailableError(
                "ChatGPT OAuth token endpoint unreachable",
                code="token_endpoint_unavailable",
            ) from exc

        if response.status_code == 429:
            raise ModelRateLimitError("ChatGPT OAuth token endpoint rate limited")
        if response.status_code >= 500:
            raise ModelUnavailableError(
                f"ChatGPT OAuth token endpoint unavailable ({response.status_code})",
                code="token_endpoint_unavailable",
            )
        code = ""
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    code = _safe_error_code(err.get("code") or err.get("type"))
                else:
                    code = _safe_error_code(err)
            raise ModelAuthError(
                f"ChatGPT OAuth token request rejected ({response.status_code})",
                code=code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ModelAuthError("ChatGPT OAuth token response was not JSON") from exc
        if not isinstance(data, dict):
            raise ModelAuthError("ChatGPT OAuth token response was invalid")
        return data

    def _mark_needs_reauth(self, current: ModelSession) -> None:
        current.needs_reauth = True
        current.status = "needs_reauth"
        try:
            self.store.save(current)
        except OSError as exc:
            raise ModelAuthError(
                "ChatGPT OAuth session could not be marked for reconnect",
                code="persist_failed",
            ) from exc

    def _refresh_session(self, *, rejected_generation: int | None = None) -> ModelSession:
        """Refresh under the process lock.

        When ``rejected_generation`` is set, a still-unexpired token from that
        generation was rejected (HTTP 401). Refresh it once. If another
        process already stored a newer generation, use that instead.
        """
        try:
            with self.store.lock():
                current = self.store.load()
                if not current:
                    raise ModelAuthError("No ChatGPT OAuth session to refresh")
                if current.needs_reauth:
                    raise ModelAuthError("ChatGPT OAuth needs reconnect", code="needs_reauth")
                if rejected_generation is None:
                    if self.store.is_access_token_fresh(current):
                        return current
                elif (
                    current.generation > rejected_generation
                    and self.store.is_access_token_fresh(current)
                ):
                    return current
                if not current.refresh_token:
                    raise ModelAuthError("ChatGPT OAuth session has no refresh token")
                if not self.store.can_refresh_now(current):
                    raise ModelAuthError("ChatGPT OAuth refresh is not currently allowed")

                started_generation = current.generation
                try:
                    data = self._token_request(
                        {
                            "grant_type": "refresh_token",
                            "client_id": current.client_id or _siwc("OPENAI_SIWC_CLIENT_ID"),
                            "refresh_token": current.refresh_token,
                            "resource": _resource(),
                            "ext_agent_host_id": current.ext_agent_host_id or _siwc("OPENAI_SIWC_HOST_ID"),
                        }
                    )
                except ModelAuthError as exc:
                    if exc.code != "invalid_grant":
                        raise
                    latest = self.store.load()
                    if (
                        latest is not None
                        and latest.generation > started_generation
                        and self.store.is_access_token_fresh(latest)
                        and not latest.needs_reauth
                    ):
                        return latest
                    self._mark_needs_reauth(current)
                    raise

                refreshed = self._session_from_token_response(
                    data,
                    generation=started_generation + 1,
                    previous=current,
                )
                if not refreshed.access_token:
                    raise ModelAuthError("ChatGPT OAuth refresh response missing access token")
                try:
                    self.store.save(refreshed)
                except PermissionError as exc:
                    # Transient Windows file-lock contention during os.replace:
                    # never discard the rotated token by marking needs_reauth.
                    raise ModelUnavailableError(
                        "ChatGPT OAuth session temporarily locked during save",
                        code="persist_locked",
                    ) from exc
                except OSError as exc:
                    self._mark_needs_reauth(current)
                    raise ModelAuthError(
                        "ChatGPT OAuth refresh could not be persisted; reconnect required",
                        code="persist_failed",
                    ) from exc
                return refreshed
        except (TimeoutError, OSError) as exc:
            raise ModelUnavailableError(
                "ChatGPT OAuth session lock timed out",
                code="lock_timeout",
            ) from exc

    def _ensure_access_token_with_generation(self) -> tuple[str, int]:
        session = self.store.load()
        if not session:
            raise ModelAuthError("ChatGPT OAuth is not connected")
        if session.needs_reauth:
            raise ModelAuthError("ChatGPT OAuth needs reconnect", code="needs_reauth")
        if self.store.is_access_token_fresh(session):
            return session.access_token, session.generation
        if (
            session.access_token
            and time.time() < session.expires_at
            and not self.store.can_refresh_now(session)
        ):
            return session.access_token, session.generation
        refreshed = self._refresh_session()
        return refreshed.access_token, refreshed.generation

    def _ensure_access_token(self) -> str:
        token, _generation = self._ensure_access_token_with_generation()
        return token

    def list_models(self) -> list[dict[str, str]]:
        """List models visible to the connected ChatGPT account."""
        if not self.siwc_endpoints_ready():
            raise ModelConfigError("ChatGPT OAuth configuration is incomplete")
        token, rejected_gen = self._ensure_access_token_with_generation()

        def _fetch(tok: str) -> requests.Response:
            try:
                return requests.get(
                    MODELS_URL,
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Accept": "application/json",
                    },
                    timeout=20,
                )
            except requests.RequestException as exc:
                raise ModelUnavailableError("ChatGPT models endpoint unreachable") from exc

        response = _fetch(token)
        if response.status_code == 401:
            response.close()
            refreshed = self._refresh_session(rejected_generation=rejected_gen)
            response = _fetch(refreshed.access_token)
            if response.status_code == 401:
                response.close()
                raise ModelAuthError("ChatGPT models endpoint rejected token")
        if response.status_code == 403:
            response.close()
            raise ModelAuthError("ChatGPT models authorization denied", code="forbidden")
        if response.status_code == 429:
            response.close()
            raise ModelRateLimitError("ChatGPT models rate limit reached")
        if response.status_code >= 400:
            status = response.status_code
            response.close()
            raise ModelUnavailableError(f"ChatGPT models request rejected ({status})")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ModelUnavailableError("ChatGPT models response was not JSON") from exc
        finally:
            response.close()
        data = payload.get("data")
        if not isinstance(data, list):
            data = payload.get("models")
        if not isinstance(data, list):
            return []
        has_visibility = any(isinstance(it, dict) and "visibility" in it for it in data)
        out: list[dict[str, str]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or item.get("slug") or "").strip()
            if not model_id:
                continue
            if has_visibility and str(item.get("visibility") or "").strip() != "list":
                continue
            label = str(item.get("name") or item.get("display_name") or item.get("title") or model_id).strip()
            out.append({"id": model_id, "name": label})
        return out

    def _post_responses(
        self,
        access_token: str,
        payload: dict[str, Any],
        timeout: int,
    ) -> requests.Response:
        try:
            return requests.post(
                RESPONSES_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                json=payload,
                stream=True,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise ModelUnavailableError("ChatGPT Responses endpoint unreachable") from exc

    def _read_sse(
        self,
        response: requests.Response,
        on_text_delta=None,
        *,
        on_first_delta=None,
        hard_deadline: float | None = None,
        tool_calls_out: list[dict[str, Any]] | None = None,
        served_model_out: list[str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        parts: list[str] = []
        done_text = ""
        completed_text = ""
        usage: dict[str, Any] = {}
        saw_delta = False
        pending_calls: dict[str, dict[str, Any]] = {}
        index_to_key: dict[int, str] = {}
        completed_calls: list[dict[str, Any]] = []

        def _fc_slot(
            event_obj: dict[str, Any],
            item_obj: dict[str, Any] | None = None,
        ) -> str:
            out_idx = event_obj.get("output_index")
            has_idx = isinstance(out_idx, int) and not isinstance(out_idx, bool)
            if isinstance(item_obj, dict):
                raw_id = item_obj.get("id") or item_obj.get("call_id")
                if raw_id:
                    slot = str(raw_id)
                    if has_idx:
                        index_to_key[int(out_idx)] = slot
                    return slot
                if has_idx:
                    return index_to_key.setdefault(int(out_idx), f"idx:{int(out_idx)}")
                return str(len(pending_calls))
            raw_ev_id = event_obj.get("item_id") or event_obj.get("call_id")
            if raw_ev_id:
                slot = str(raw_ev_id)
                if has_idx:
                    index_to_key.setdefault(int(out_idx), slot)
                return slot
            if has_idx:
                return index_to_key.setdefault(int(out_idx), f"idx:{int(out_idx)}")
            return ""

        try:
            for raw_line in response.iter_lines(decode_unicode=True):
                if hard_deadline is not None and time.monotonic() > hard_deadline:
                    raise ModelUnavailableError("ChatGPT stream hard timeout", code="hard_timeout")
                if raw_line is None:
                    continue
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line)
                )
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if served_model_out is not None and event_type in ("response.created", "response.completed"):
                    info = event.get("response")
                    if isinstance(info, dict) and "model" in info:
                        served_model_out.append(info["model"])
                if event_type == "response.output_text.delta":
                    delta = event.get("delta")
                    if isinstance(delta, str):
                        if not saw_delta:
                            saw_delta = True
                            if on_first_delta:
                                try:
                                    on_first_delta()
                                except ModelRouteError:
                                    raise
                                except Exception as exc:
                                    _logger.debug("on_first_delta callback failed: %s", type(exc).__name__)
                        parts.append(delta)
                        if on_text_delta:
                            try:
                                on_text_delta(delta)
                            except ModelRouteError:
                                raise
                            except Exception as exc:
                                _logger.debug("on_text_delta callback failed: %s", type(exc).__name__)
                elif event_type == "response.output_text.done":
                    text = event.get("text")
                    if isinstance(text, str):
                        done_text = text
                elif event_type == "response.output_item.added":
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        key = _fc_slot(event, item)
                        pending_calls[key] = {
                            "id": str(item.get("call_id") or item.get("id") or "").strip(),
                            "name": str(item.get("name") or "").strip(),
                            "arguments": str(item.get("arguments") or ""),
                        }
                elif event_type == "response.function_call_arguments.delta":
                    key = _fc_slot(event)
                    if key:
                        entry = pending_calls.setdefault(
                            key,
                            {"id": str(event.get("call_id") or key), "name": "", "arguments": ""},
                        )
                        delta = event.get("delta")
                        if isinstance(delta, str):
                            entry["arguments"] += delta
                elif event_type == "response.function_call_arguments.done":
                    key = _fc_slot(event)
                    if key:
                        entry = pending_calls.setdefault(
                            key,
                            {"id": str(event.get("call_id") or key), "name": "", "arguments": ""},
                        )
                        if event.get("name"):
                            entry["name"] = str(event["name"]).strip()
                        if isinstance(event.get("arguments"), str) and event["arguments"]:
                            entry["arguments"] = event["arguments"]
                elif event_type == "response.output_item.done":
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        key = _fc_slot(event, item)
                        prev_entry = pending_calls.get(key) or {}
                        item_call_id = str(item.get("call_id") or item.get("id") or "").strip()
                        item_name = str(item.get("name") or "").strip()
                        item_args = item.get("arguments")
                        merged_args = (
                            item_args
                            if item_args not in (None, "")
                            else prev_entry.get("arguments", "")
                        )
                        pending_calls[key] = {
                            "id": item_call_id or str(prev_entry.get("id") or "").strip(),
                            "name": item_name or str(prev_entry.get("name") or "").strip(),
                            "arguments": merged_args,
                        }
                elif event_type == "response.completed":
                    response_obj = event.get("response") or {}
                    if isinstance(response_obj, dict):
                        if isinstance(response_obj.get("usage"), dict):
                            usage = response_obj["usage"]
                        completed_text = _completed_output_text(response_obj)
                        output_items = response_obj.get("output")
                        if isinstance(output_items, list):
                            parsed_from_output: list[dict[str, Any]] = []
                            for item in output_items:
                                if not isinstance(item, dict) or item.get("type") != "function_call":
                                    continue
                                name = str(item.get("name") or "").strip()
                                if not name:
                                    continue
                                parsed_from_output.append(
                                    {
                                        "id": str(item.get("call_id") or item.get("id") or "").strip(),
                                        "name": name,
                                        "arguments": _parse_tool_arguments(item.get("arguments")),
                                    }
                                )
                            if parsed_from_output:
                                completed_calls = parsed_from_output
                elif event_type in {"error", "response.failed"}:
                    resp_obj = event.get("response") if isinstance(event.get("response"), dict) else {}
                    err_obj = event.get("error") if isinstance(event.get("error"), dict) else resp_obj.get("error")
                    safe_code = ""
                    safe_param = ""
                    if isinstance(err_obj, dict):
                        safe_code = _safe_error_code(err_obj.get("code") or err_obj.get("type"))
                        safe_param = _safe_error_code(err_obj.get("param"))
                    if safe_code in _RATE_LIMIT_ERROR_CODES:
                        raise ModelRateLimitError(
                            "ChatGPT Responses rate limit reached",
                            code=safe_code,
                        )
                    if safe_code in _UNKNOWN_MODEL_ERROR_CODES or safe_param == "model":
                        raise ModelUnavailableError(
                            "ChatGPT Responses model unavailable",
                            code="unknown_model",
                        )
                    raise ModelUnavailableError(
                        "ChatGPT Responses stream failed",
                        code=safe_code or "response_failed",
                    )
        except (ModelRouteError, ModelRateLimitError, ModelUnavailableError):
            raise
        except requests.RequestException as exc:
            raise ModelUnavailableError("ChatGPT stream interrupted", code="stream_error") from exc
        finally:
            response.close()
        if tool_calls_out is not None:
            if completed_calls:
                tool_calls_out.extend(completed_calls)
            else:
                for entry in pending_calls.values():
                    name = str(entry.get("name") or "").strip()
                    if not name:
                        continue
                    tool_calls_out.append(
                        {
                            "id": str(entry.get("id") or "").strip(),
                            "name": name,
                            "arguments": _parse_tool_arguments(entry.get("arguments")),
                        }
                    )
        return _prefer_output_text("".join(parts), done_text, completed_text), usage

    def complete(
        self,
        request: ModelRequest,
        *,
        telemetry: Telemetry | None = None,
    ) -> ModelResult:
        tel = telemetry or default_telemetry
        if not self.siwc_endpoints_ready():
            raise ModelConfigError("ChatGPT OAuth configuration is incomplete")
        model = request.model or _env("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
        payload = build_responses_payload(request, model)
        _emit_phase(
            request,
            {"phase": "waiting", "route_id": self.route_id, "model": model},
        )
        hard_deadline = (
            time.monotonic() + float(request.hard_timeout)
            if request.hard_timeout and request.hard_timeout > 0
            else None
        )

        def _post(*, replay: bool = False) -> requests.Response:
            timeout = request.timeout
            if request.profile_guard is not None:
                if replay:
                    request.profile_guard.before_call()
                deadline = request.profile_guard.deadline
                remaining = min(deadline, hard_deadline or deadline) - time.monotonic()
                if remaining <= 0:
                    raise ModelUnavailableError("ChatGPT request deadline reached", code="hard_timeout")
                timeout = min(timeout, remaining)
            return self._post_responses(access_token, payload, timeout)

        access_token, rejected_generation = self._ensure_access_token_with_generation()
        response = _post()
        try:
            if response.status_code == 401:
                response.close()
                _emit_phase(
                    request,
                    {"phase": "oauth_refresh", "route_id": self.route_id},
                )
                refreshed = self._refresh_session(rejected_generation=rejected_generation)
                access_token = refreshed.access_token
                response = _post(replay=True)
                if response.status_code == 401:
                    response.close()
                    raise ModelAuthError("ChatGPT Responses rejected the refreshed token")
            for _ in range(2):
                if response.status_code != 400:
                    break
                err_code, err_param = _extract_response_error_meta(response)
                if err_code in _UNKNOWN_MODEL_ERROR_CODES or err_param == "model":
                    break
                drop_keys: tuple[str, ...] = ()
                if "tools" in payload and (
                    err_param in {"tools", "tool_choice"}
                    or "tools" in err_param
                    or (err_code == "unsupported_parameter" and err_param != "reasoning")
                ):
                    drop_keys = ("tools", "tool_choice")
                elif "reasoning" in payload and (
                    err_param == "reasoning"
                    or "reasoning" in err_param
                    or err_code == "unsupported_parameter"
                ):
                    drop_keys = ("reasoning",)
                if not drop_keys:
                    break
                response.close()
                payload = {k: v for k, v in payload.items() if k not in drop_keys}
                response = _post(replay=True)
            if response.status_code == 429:
                err_code, _ = _extract_response_error_meta(response)
                retry_raw = getattr(response, "headers", {}).get("Retry-After") if getattr(response, "headers", None) else None
                retry_after = None
                if retry_raw is not None:
                    try:
                        parsed_ra = float(str(retry_raw).strip())
                        if math.isfinite(parsed_ra) and parsed_ra >= 0:
                            retry_after = parsed_ra
                    except (TypeError, ValueError):
                        retry_after = None
                response.close()
                raise ModelRateLimitError(
                    "ChatGPT Responses rate limit reached",
                    code=err_code or "rate_limited",
                    retry_after=retry_after,
                )
            if response.status_code == 403:
                response.close()
                raise ModelAuthError("ChatGPT Responses authorization denied", code="forbidden")
            if response.status_code >= 400:
                status = response.status_code
                err_code, err_param = _extract_response_error_meta(response)
                response.close()
                if status == 404 or err_code in _UNKNOWN_MODEL_ERROR_CODES or err_param == "model":
                    code = "unknown_model"
                else:
                    code = err_code or f"http_{status}"
                raise ModelUnavailableError(f"ChatGPT Responses request rejected ({status})", code=code)
        except Exception:
            response.close()
            raise

        on_first_delta = (
            (
                lambda: _emit_phase(
                    request,
                    {"phase": "streaming", "route_id": self.route_id, "model": model},
                )
            )
            if request.on_phase_change is not None
            else None
        )
        tool_calls: list[dict[str, Any]] = []
        served: list[str] = [model] if request.profile_guard is None else [""]
        content, usage = self._read_sse(
            response,
            request.on_text_delta,
            on_first_delta=on_first_delta,
            hard_deadline=hard_deadline,
            tool_calls_out=tool_calls,
            served_model_out=served if request.profile_guard is not None else None,
        )
        if not content and not tool_calls:
            raise ModelUnavailableError("ChatGPT Responses returned no content")
        if not content and tool_calls:
            content = format_tool_calls_xml(tool_calls)
        prompt_tokens, completion_tokens, total_tokens = _usage_ints(usage)
        tel.record(
            action="model_chatgpt_oauth",
            site=request.site,
            units=total_tokens or 1,
            unit_type="tokens" if usage else "api_calls",
            cost_usd=0.0,
            case_id=request.case_id,
            actor=request.actor,
            meta={
                "provider": self.provider,
                "route_id": self.route_id,
                "model": model,
                "usage_known": bool(usage),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "cost_kind": "subscription",
                "refresh_owner": "azom",
            },
        )
        return ModelResult(
            content=content,
            provider=self.provider,
            route_id=self.route_id,
            model=served[-1],
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=0.0,
            usage_known=bool(usage),
            raw_usage=dict(usage) if usage else None,
            tool_calls=tool_calls,
        )
