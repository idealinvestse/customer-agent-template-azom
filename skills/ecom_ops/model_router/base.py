"""Common model-route contract."""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ecom_ops.model_router.errors import ModelRouteError
from ecom_ops.telemetry import Telemetry

_logger = logging.getLogger(__name__)
MAX_MULTIMODAL_IMAGE_BYTES = 5_242_880


def detect_image_format(data: bytes) -> tuple[str, str] | None:
    """Detect PNG, JPEG, or WEBP strictly from file magic bytes.

    Returns ``(mime_type, file_extension)`` or ``None`` if unsupported.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def validate_image_bytes(data: bytes) -> tuple[str, str]:
    """Strictly validate PNG/JPEG/WEBP structure so truncated/corrupt files never reach providers."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        raise ValueError("Image data is truncated or too small")
    raw = bytes(data)
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        if len(raw) < 33 or raw[12:16] != b"IHDR":
            raise ValueError("Corrupt PNG image missing IHDR header")
        width = int.from_bytes(raw[16:20], "big")
        height = int.from_bytes(raw[20:24], "big")
        if width <= 0 or height <= 0:
            raise ValueError("Corrupt PNG image has non-positive dimensions")
        if b"IEND" not in raw[24:]:
            raise ValueError("Truncated PNG image missing IEND trailer")
        return "image/png", ".png"
    if raw[:3] == b"\xff\xd8\xff":
        tail = raw[-12:].rstrip(b"\x00\r\n\t ")
        if b"\xff\xd9" not in raw[-12:] and not tail.endswith(b"\xff\xd9"):
            raise ValueError("Truncated JPEG image missing EOI marker")
        return "image/jpeg", ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        if len(raw) < 20:
            raise ValueError("Truncated WEBP image")
        return "image/webp", ".webp"
    raise ValueError("Unsupported image format; only PNG, JPEG, and WEBP are allowed")


def validate_image_path(
    image_path: str | Path,
    *,
    max_bytes: int = MAX_MULTIMODAL_IMAGE_BYTES,
) -> tuple[bytes, str, str]:
    """Read and structurally validate a local image file, returning ``(bytes, mime, ext)``."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    raw_path = str(image_path or "").strip()
    if not raw_path or "\x00" in raw_path:
        raise ValueError("Invalid image path")
    path = Path(raw_path)
    try:
        is_invalid_file = path.is_symlink() or not path.is_file()
    except OSError as exc:
        raise ValueError("Unable to access image file") from exc
    if is_invalid_file:
        raise ValueError("Image file does not exist or is not a regular file")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ValueError("Unable to stat image file") from exc
    if size <= 0 or size > max_bytes:
        raise ValueError("Image file is empty or exceeds size limit")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError("Unable to read image file") from exc
    if len(data) <= 0 or len(data) > max_bytes:
        raise ValueError("Image file is empty or exceeds size limit")
    mime, ext = validate_image_bytes(data)
    return data, mime, ext


def sanitize_messages_images(
    messages: list[dict[str, Any]],
    *,
    max_bytes: int = MAX_MULTIMODAL_IMAGE_BYTES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate and strip invalid local image paths / empty image parts before model calls."""
    cleaned: list[dict[str, Any]] = []
    dropped: list[str] = []
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        item = dict(msg)
        raw_images = item.get("images")
        if isinstance(raw_images, (list, tuple)):
            kept_imgs: list[str] = []
            for p in raw_images:
                raw_p = str(p or "").strip()
                if not raw_p:
                    continue
                try:
                    validate_image_path(raw_p, max_bytes=max_bytes)
                    kept_imgs.append(raw_p)
                except (ValueError, OSError):
                    dropped.append(Path(raw_p).name or "invalid_image")
            if kept_imgs:
                item["images"] = kept_imgs
            else:
                item.pop("images", None)
        content = item.get("content")
        if isinstance(content, list):
            new_parts: list[Any] = []
            for part in content:
                if not isinstance(part, dict):
                    new_parts.append(part)
                    continue
                if part.get("type") in {"image_url", "input_image"}:
                    img_v = part.get("image_url")
                    url_s = img_v.get("url", "") if isinstance(img_v, dict) else str(img_v or "")
                    url_s = str(url_s or "").strip()
                    if url_s.startswith("data:") and ";base64," in url_s:
                        try:
                            b64_part = url_s.split(";base64,", 1)[1]
                            raw_b = base64.b64decode(b64_part, validate=True)
                            validate_image_bytes(raw_b)
                            new_parts.append(part)
                        except Exception:
                            dropped.append("inline_image")
                    elif url_s:
                        new_parts.append(part)
                    else:
                        dropped.append("empty_image")
                else:
                    new_parts.append(part)
            item["content"] = new_parts
        cleaned.append(item)
    return cleaned, dropped


def encode_image_data_url(
    image_path: str | Path,
    *,
    max_bytes: int = MAX_MULTIMODAL_IMAGE_BYTES,
) -> str:
    """Read and validate a local image file and return a ``data:<mime>;base64,...`` URI.

    Never includes file bytes or base64 content in raised errors.
    """
    data, mime, _ext = validate_image_path(image_path, max_bytes=max_bytes)
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def request_has_images(messages: list[dict[str, Any]] | None) -> bool:
    """Return True if any message carries local image paths or multimodal image parts."""
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        images = msg.get("images")
        if isinstance(images, (list, tuple)) and any(str(p or "").strip() for p in images):
            return True
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in {"image_url", "input_image"}:
                    return True
    return False


def format_chat_completions_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize messages for OpenAI Chat Completions-compatible providers.

    Plain text messages stay ``{"role": ..., "content": "..."}``. Messages with
    ``images`` (validated local file paths) or multimodal ``content`` lists are
    converted to ``[{"type": "text", ...}, {"type": "image_url", "image_url": {"url": ...}}]``.
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        raw_images = msg.get("images")
        image_list = (
            [str(p).strip() for p in raw_images if isinstance(p, (str, Path)) and str(p).strip()]
            if isinstance(raw_images, (list, tuple))
            else []
        )
        if not image_list and not isinstance(content, list):
            out.append({"role": role, "content": str(content or "")})
            continue

        parts: list[dict[str, Any]] = []
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "")
                if ptype in {"text", "input_text"}:
                    parts.append({"type": "text", "text": str(part.get("text") or "")})
                elif ptype == "image_url":
                    img = part.get("image_url")
                    if isinstance(img, dict) and img.get("url"):
                        parts.append({"type": "image_url", "image_url": {"url": str(img["url"])}})
                    elif isinstance(img, str) and img:
                        parts.append({"type": "image_url", "image_url": {"url": img}})
                elif ptype == "input_image" and part.get("image_url"):
                    parts.append(
                        {"type": "image_url", "image_url": {"url": str(part["image_url"])}}
                    )
        else:
            text_val = str(content or "")
            if text_val or not image_list:
                parts.append({"type": "text", "text": text_val})

        for img_path in image_list:
            data_url = encode_image_data_url(img_path)
            parts.append({"type": "image_url", "image_url": {"url": data_url}})

        out.append({"role": role, "content": parts})
    return out


def native_tools_enabled() -> bool:
    """Return True when native structured tool calling is enabled.

    Honors the Oscar dashboard override in ``feature_flags.json`` (live, mtime-cached)
    before falling back to process env ``AZOM_NATIVE_TOOLS``.
    """
    try:
        from ecom_ops.feature_flags import read_feature_flag_override

        override = read_feature_flag_override("AZOM_NATIVE_TOOLS")
    except Exception:
        override = None
    if override is not None:
        return bool(override)
    return os.environ.get("AZOM_NATIVE_TOOLS", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    """Parse tool-call arguments from a dict or JSON string safely."""
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def normalize_responses_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize tool specs into OpenAI Responses API flat function definitions."""
    out: list[dict[str, Any]] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        entry: dict[str, Any] = {
            "type": "function",
            "name": name,
            "parameters": (
                dict(fn["parameters"])
                if isinstance(fn.get("parameters"), dict)
                else {"type": "object", "properties": {}}
            ),
        }
        desc = fn.get("description")
        if isinstance(desc, str) and desc.strip():
            entry["description"] = desc.strip()
        if "strict" in fn:
            entry["strict"] = bool(fn["strict"])
        out.append(entry)
    return out


def normalize_chat_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize tool specs into OpenAI Chat Completions nested function definitions."""
    out: list[dict[str, Any]] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        fn_obj: dict[str, Any] = {
            "name": name,
            "parameters": (
                dict(fn["parameters"])
                if isinstance(fn.get("parameters"), dict)
                else {"type": "object", "properties": {}}
            ),
        }
        desc = fn.get("description")
        if isinstance(desc, str) and desc.strip():
            fn_obj["description"] = desc.strip()
        if "strict" in fn:
            fn_obj["strict"] = bool(fn["strict"])
        out.append({"type": "function", "function": fn_obj})
    return out


def format_tool_calls_xml(tool_calls: list[dict[str, Any]]) -> str:
    """Format normalized tool calls as ``<tool_call>`` JSON blocks for loop consumers."""
    blocks: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "").strip()
        if not name:
            continue
        args = tc.get("arguments")
        if not isinstance(args, dict):
            args = _parse_tool_arguments(args)
        blocks.append(
            "<tool_call>"
            + json.dumps({"name": name, "arguments": args}, ensure_ascii=False)
            + "</tool_call>"
        )
    return "\n".join(blocks)


def extract_chat_message_tool_calls(message: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Parse ``message.tool_calls`` from an OpenAI Chat Completions choice."""
    if not isinstance(message, dict):
        return []
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        args = _parse_tool_arguments(fn.get("arguments"))
        out.append(
            {
                "id": str(item.get("id") or "").strip(),
                "name": name,
                "arguments": args,
            }
        )
    return out


def tee_chat_completion_sse_tool_calls(
    lines: Iterable[str | bytes],
    out: list[dict[str, Any]],
) -> Iterator[str | bytes]:
    """Yield Chat Completions SSE lines unchanged while collecting any streamed ``tool_calls``."""
    acc: dict[int, dict[str, str]] = {}
    plain_lines: list[str] = []
    saw_data = False
    flushed = False

    def _flush() -> None:
        nonlocal flushed
        if flushed:
            return
        flushed = True
        if acc:
            for slot in sorted(acc):
                entry = acc[slot]
                name = entry["name"].strip()
                if not name:
                    continue
                out.append(
                    {
                        "id": entry["id"].strip(),
                        "name": name,
                        "arguments": _parse_tool_arguments(entry["arguments"]),
                    }
                )
        elif not saw_data and plain_lines and not out:
            try:
                data = json.loads("\n".join(plain_lines))
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                choices = data.get("choices") or []
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    out.extend(extract_chat_message_tool_calls(choices[0].get("message")))

    try:
        for line_value in lines:
            raw = (
                line_value.decode("utf-8", errors="replace")
                if isinstance(line_value, (bytes, bytearray))
                else str(line_value)
            ).strip()
            if raw:
                if not raw.startswith("data:"):
                    plain_lines.append(raw)
                else:
                    saw_data = True
                    payload = raw[5:].strip()
                    if payload == "[DONE]":
                        _flush()
                    else:
                        try:
                            event = json.loads(payload)
                        except json.JSONDecodeError:
                            event = None
                        if isinstance(event, dict):
                            choices = event.get("choices") or []
                            if (
                                isinstance(choices, list)
                                and choices
                                and isinstance(choices[0], dict)
                            ):
                                choice = choices[0]
                                delta = choice.get("delta")
                                if isinstance(delta, dict) and isinstance(
                                    delta.get("tool_calls"), list
                                ):
                                    for pos, tc in enumerate(delta["tool_calls"]):
                                        if not isinstance(tc, dict):
                                            continue
                                        idx = tc.get("index")
                                        slot = (
                                            int(idx)
                                            if isinstance(idx, int)
                                            and not isinstance(idx, bool)
                                            else pos
                                        )
                                        entry = acc.setdefault(
                                            slot, {"id": "", "name": "", "arguments": ""}
                                        )
                                        if tc.get("id"):
                                            entry["id"] = str(tc["id"])
                                        fn = (
                                            tc.get("function")
                                            if isinstance(tc.get("function"), dict)
                                            else {}
                                        )
                                        if fn.get("name"):
                                            entry["name"] += str(fn["name"])
                                        if isinstance(fn.get("arguments"), str):
                                            entry["arguments"] += fn["arguments"]
                                msg = choice.get("message")
                                if (
                                    isinstance(msg, dict)
                                    and isinstance(msg.get("tool_calls"), list)
                                    and not acc
                                ):
                                    out.extend(extract_chat_message_tool_calls(msg))
            yield line_value
        _flush()
    finally:
        _flush()


_SAFE_ERR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_UNKNOWN_MODEL_CODES = frozenset(
    {"model_not_found", "invalid_model", "unsupported_model", "unknown_model"}
)
_UNSUPPORTED_PARAM_NAMES = frozenset(
    {
        "tools",
        "tool_choice",
        "response_format",
        "reasoning",
        "reasoning_effort",
        "temperature",
        "max_tokens",
        "stream_options",
    }
)


def _safe_http_err_token(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text or not _SAFE_ERR_CODE_RE.fullmatch(text):
        return ""
    return text


def classify_http_error_code(response: Any, status: int) -> str:
    """Classify an HTTP >=400 provider response without leaking raw response bodies.

    Parameter/schema/request HTTP 400 errors return ``unsupported_parameter`` or
    ``invalid_request`` (never ``unknown_model``) so they do not trip the 600s
    model-level unknown_model circuit breaker.
    """
    if status == 404:
        return "unknown_model"
    if status != 400:
        return f"http_{status}"
    try:
        body = response.json()
    except (ValueError, AttributeError, TypeError):
        return "invalid_request"
    if not isinstance(body, dict):
        return "invalid_request"
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    err_code = _safe_http_err_token(err.get("code") or err.get("type") or body.get("code"))
    err_param = _safe_http_err_token(err.get("param"))
    err_msg = str(err.get("message") or body.get("message") or "").lower()

    if err_code in _UNKNOWN_MODEL_CODES or err_param == "model":
        return "unknown_model"
    if err_code == "unsupported_parameter" or (
        "unsupported" in err_msg
        and (err_param in _UNSUPPORTED_PARAM_NAMES or "parameter" in err_msg or "tools" in err_msg or "response_format" in err_msg)
    ):
        return "unsupported_parameter"
    if err_code in {"invalid_request_error", "invalid_request", "bad_request", "invalid_parameter", "schema_error"}:
        if "model" in err_msg and any(
            phrase in err_msg
            for phrase in ("unknown model", "model not found", "not a valid model", "invalid model", "no endpoints found")
        ) and not any(tok in err_msg for tok in ("parameter", "schema", "response_format", "tools", "reasoning")):
            return "unknown_model"
        return err_code
    if err_param and err_param != "model":
        return err_code or "invalid_request"
    if any(
        phrase in err_msg
        for phrase in ("unknown model", "model not found", "not a valid model", "invalid model", "no endpoints found")
    ) and not any(tok in err_msg for tok in ("parameter", "schema", "response_format", "tools", "reasoning")):
        return "unknown_model"
    return err_code or "invalid_request"


@dataclass(frozen=True)
class RouteCapabilities:
    supports_temperature: bool = True
    supports_reasoning_effort: bool = False
    supports_json_schema: bool = False
    supports_streaming: bool = True
    supports_vision: bool = False
    cost_kind: str = "estimated"
    subject_to_openrouter_cap: bool = False
    supports_tools: bool = False


@dataclass(frozen=True)
class ModelRequest:
    messages: list[dict[str, Any]]
    model: str | None = None
    max_output_tokens: int = 400
    temperature: float = 0.3
    timeout: int = 45
    site: str = "azom"
    case_id: str | None = None
    actor: str | None = None
    on_text_delta: Callable[[str], None] | None = None
    on_text_reset: Callable[[], None] | None = None
    on_phase_change: Callable[[dict[str, Any]], None] | None = None
    reasoning_effort: str | None = None
    hard_timeout: int | None = None
    profile_id: str | None = None
    slot_id: str | None = None
    response_format: dict[str, Any] | None = None
    provider_params: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    untrusted_data_isolation: bool = False
    # Guarded profile calls pin one model. Any adapter-level retry needs a new reservation.
    profile_guard: ProfileGuard | None = None


def parse_retry_after(headers: Any) -> float | None:
    """Parse a numeric ``Retry-After`` header in seconds, or return None."""
    if not headers:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
        return val if math.isfinite(val) and val >= 0 else None
    except (TypeError, ValueError):
        return None


def emit_phase(request: ModelRequest, info: dict[str, Any]) -> None:
    """Safely notify ``request.on_phase_change`` without ever breaking model execution."""
    callback = request.on_phase_change
    if callback is None:
        return
    try:
        callback(dict(info))
    except Exception as exc:
        _logger.debug("on_phase_change callback failed: %s", type(exc).__name__)


@dataclass(frozen=True)
class ModelResult:
    content: str
    provider: str
    route_id: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    usage_known: bool = False
    raw_usage: dict[str, Any] | None = None
    profile_id: str | None = None
    slot_id: str | None = None
    fallback_used: bool = False
    primary_route: str = ""
    primary_error_class: str = ""
    primary_error_code: str = ""
    attempts_count: int = 1
    latency_ms: int = 0
    ttft_ms: int | None = None
    estimated_external_cost_usd: float = 0.0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ProfileGuard:
    """Per-invocation constraints for a bounded team decision."""

    deadline: float
    allows_model: Callable[[str], bool]
    before_call: Callable[[], None]
    check_response: Callable[[str, ModelResult], None]
    on_failure: Callable[[ModelRouteError], None]
    claim_model: Callable[[str], bool] | None = None


class ModelRoute(Protocol):
    provider: str
    route_id: str
    capabilities: RouteCapabilities

    def is_configured(self) -> bool: ...

    def status(self) -> dict[str, Any]: ...

    def complete(
        self,
        request: ModelRequest,
        *,
        telemetry: Telemetry | None = None,
    ) -> ModelResult: ...
