"""Opt-in local agent inference for synthetic agent jobs. Linux Unix sockets only.

No general HTTP client, TCP address, inherited credentials, provider fallback,
remote model download or server startup. The operator owns each local server.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import re
import socket
import stat
import struct
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from .base import ModelRequest, ModelResult, ProfileGuard
from .errors import (
    ModelAuthError,
    ModelConfigError,
    ModelRateLimitError,
    ModelRouteError,
    ModelSchemaError,
    ModelUnavailableError,
)

ROUTE_ID = "local_llama"
_TEXT_ROLES = ("planner", "specialist", "coder", "reviewer", "synthesizer")
_ROLES = (*_TEXT_ROLES, "visual")
_MAX_RESPONSE = 256 * 1024
_UNAVAILABLE = "Local model unavailable"


def _pool():
    raw = os.environ.get("AZOM_AGENT_LOCAL_MODELS", "")
    if (
        sys.platform != "linux"
        or os.environ.get("AZOM_USE_MOCK") != "1"
        or not 1 <= len(raw) <= 4096
    ):
        return []
    try:
        pool = json.loads(raw)
        if not isinstance(pool, list) or not 1 <= len(pool) <= 4:
            return []
        names, sockets = set(), set()
        for item in pool:
            if not isinstance(item, dict) or set(item) - {"id", "socket", "roles"}:
                return []
            name = item["id"]
            path = item["socket"]
            roles = item.setdefault("roles", list(_TEXT_ROLES))
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,78}", name)
                or name in names
                or name.startswith(("sk-", "xai-", "token-", "secret-", "bearer-"))
                or not isinstance(path, str)
                or not re.fullmatch(r"/[A-Za-z0-9_./-]{1,101}\.sock", path)
                or path.startswith("//")
                or str(Path(path)) != path
                or ".." in Path(path).parts
                or path in sockets
                or not isinstance(roles, list)
                or not roles
                or any(role not in _ROLES for role in roles)
                or len(roles) != len(set(roles))
                or ("visual" in roles and roles != ["visual"])
            ):
                return []
            names.add(name)
            sockets.add(path)
        return pool
    except (ValueError, KeyError, TypeError, RecursionError):
        return []


def visual_enabled() -> bool:
    """Image access is a separate opt-in, never inherited by default text routes."""
    return any(item["roles"] == ["visual"] for item in _pool())


def independent_reviewer(expected_pool, authors, canonical):
    """Leave a reviewer outside all first-wave editor choices, even after fallback."""
    if not expected_pool or expected_pool != pool_id():
        return None
    pool = _pool()
    editors = {canonical(m["id"]) for m in pool if "coder" in m["roles"]} - {""}
    reviewers = [canonical(m["id"]) for m in pool if "reviewer" in m["roles"]]
    # Prefer dedicated reviewers. With an all-purpose pool, preserve editor order.
    return next(
        (
            name
            for name in sorted(reversed(reviewers), key=lambda x: x in editors)
            if name and len(editors - {name}) >= authors
        ),
        None,
    )


def pool_id() -> str | None:
    """Pin a job to an operator configuration without persisting private paths."""
    pool = _pool()
    return hashlib.sha256(json.dumps(pool, sort_keys=True).encode()).hexdigest() if pool else None


def _connect(path, timeout):
    target = Path(path)
    for parent in target.parents:
        meta = parent.lstat()
        if (
            not stat.S_ISDIR(meta.st_mode)
            or meta.st_uid not in (0, os.geteuid())
            or (meta.st_mode & 0o022 and not (meta.st_uid == 0 and meta.st_mode & stat.S_ISVTX))
        ):
            raise ModelConfigError("Untrusted local model directory")
    info = target.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid not in (0, os.geteuid())
        or info.st_mode & 0o022
        or info.st_nlink != 1
    ):
        raise ModelConfigError("Untrusted local model socket")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != info.st_uid or not os.path.samestat(info, target.lstat()):
            raise ModelConfigError("Untrusted local model peer")
        return sock
    except BaseException:
        sock.close()
        raise


def _call(path, endpoint, payload, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModelUnavailableError(_UNAVAILABLE, code="hard_timeout")
    try:
        with _connect(path, remaining) as sock:
            # A slow partial body must not extend the overall inference deadline.
            def expire():
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = threading.Timer(remaining, expire)
            timer.daemon = True
            timer.start()
            try:
                method = "GET" if payload is None else "POST"
                body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
                headers = (
                    f"{method} {endpoint} HTTP/1.1\r\nHost: localhost\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                    "Accept: application/json\r\nConnection: close\r\n\r\n"
                )
                sock.sendall(headers.encode("ascii") + body)
                with http.client.HTTPResponse(sock) as response:
                    response.begin()
                    if response.status in (401, 403):
                        raise ModelAuthError("Local model access denied")
                    if response.status == 429:
                        raise ModelRateLimitError("Local model busy")
                    if (
                        response.status != 200
                        or response.headers.get_content_type() != "application/json"
                    ):
                        raise ModelUnavailableError(_UNAVAILABLE)
                    data = response.read(_MAX_RESPONSE + 1)
                    if len(data) > _MAX_RESPONSE or time.monotonic() >= deadline:
                        raise ModelUnavailableError(_UNAVAILABLE)
                    return json.loads(data.decode("utf-8"))
            finally:
                timer.cancel()
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        code = "hard_timeout" if time.monotonic() >= deadline else "unavailable"
        raise ModelUnavailableError(_UNAVAILABLE, code=code) from None


def _visual_messages(messages, png):
    """Only embed a freshly encoded browser viewport. No paths, URLs or PNG metadata."""
    if (
        not isinstance(png, bytes)
        or not 0 < len(png) <= 4 * 1024 * 1024
        or [m.get("role") for m in messages] != ["system", "user"]
    ):
        raise ModelConfigError("Invalid local screenshot")
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png), formats=["PNG"]) as source:
            if source.size not in ((1280, 800), (390, 844)) or source.is_animated:
                raise ValueError
            view = source.convert("RGB")
        view.info.clear()
        view.thumbnail((768, 768), Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        view.save(encoded, format="PNG")
    except Exception:
        raise ModelConfigError("Invalid local screenshot") from None
    data = base64.b64encode(encoded.getvalue()).decode("ascii")
    media = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}
    return [
        messages[0],
        {"role": "user", "content": [media, {"type": "text", "text": messages[1]["content"]}]},
    ]


def _infer(item, request: ModelRequest, guard: ProfileGuard, image=None):
    path, model = item["socket"], item["id"]
    # A configured alias alone is insufficient. Verify the advertised model
    # before sending source, then verify the identity on the completion too.
    identity = _call(path, "/v1/models", None, guard.deadline)
    try:
        if [m["id"] for m in identity["data"]] != [model]:
            raise ModelConfigError("Unexpected local model", code="model_not_distinct")
    except (TypeError, KeyError):
        raise ModelUnavailableError(_UNAVAILABLE) from None
    messages = request.messages
    if image is not None:
        properties = _call(path, "/props", None, guard.deadline)
        modes = properties.get("modalities") if isinstance(properties, dict) else None
        if not isinstance(modes, dict) or modes.get("vision") is not True:
            raise ModelConfigError("Local image support unavailable")
        messages = _visual_messages(messages, image)
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": min(request.max_output_tokens, 4096),
        "temperature": 0.0,
        "stream": False,
        "response_format": request.response_format or {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    guard.before_call()
    response = _call(path, "/v1/chat/completions", payload, guard.deadline)
    try:
        if response["model"] != model:
            raise ModelConfigError("Unexpected local model", code="model_not_distinct")
        (choice,) = response["choices"]
        message = choice["message"]
        if (
            choice["finish_reason"] != "stop"
            or message.get("tool_calls")
            or message.get("function_call")
            or message.get("role") != "assistant"
            or not isinstance(message["content"], str)
        ):
            raise ModelSchemaError("Invalid local decision")
        return ModelResult(
            content=message["content"], provider="local", route_id=ROUTE_ID, model=model
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ModelSchemaError("Invalid local completion") from None


def complete(request, *, role, expected_pool, guard, validator, image=None):
    if (
        not expected_pool
        or expected_pool != pool_id()
        or role not in _ROLES
        or (role == "visual") != (image is not None)
        or not request.messages
        or any(
            not isinstance(m, dict)
            or set(m) != {"role", "content"}
            or not isinstance(m["content"], str)
            for m in request.messages
        )
        or not isinstance(guard, ProfileGuard)
        or not callable(validator)
        or request.tools
    ):
        raise ModelConfigError("Local inference unavailable")
    last = None
    attempts = 0
    eligible = [item for item in _pool() if role in item["roles"]]
    if not eligible:
        raise ModelConfigError("No local model configured for the requested role")
    for item in eligible:
        if not guard.allows_model(item["id"]):
            continue
        if expected_pool != pool_id():
            raise ModelConfigError("Local model configuration changed")
        if guard.claim_model is not None and not guard.claim_model(item["id"]):
            continue
        attempts += 1
        try:
            result = _infer(item, request, guard, image)
            guard.check_response(item["id"], result)
            if not validator(result.content):
                raise ModelSchemaError("Invalid local decision")
            return replace(result, attempts_count=attempts, fallback_used=attempts > 1)
        except ModelRouteError as exc:
            guard.on_failure(exc)
            last = exc
    if last:
        raise last
    raise ModelConfigError("No eligible independent local model", code="model_not_distinct")
