"""Bounded model decisions for mission roles. No prompts, tools or provider selection."""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable

from ecom_ops.model_router import get_model_router, local_inference
from ecom_ops.model_router.base import ModelRequest, ModelResult, ProfileGuard
from ecom_ops.model_router.errors import (
    ModelAuthError,
    ModelConfigError,
    ModelRateLimitError,
    ModelRouteError,
    ModelSchemaError,
)
from ecom_ops.model_router.profiles import get_profile
from ecom_ops.model_router.router import ROUTE_IDS

_PROFILES = {
    "planner": "research_planner",
    "specialist": "wp_code_deep",
    "coder": "wp_code_deep",
    "reviewer": "wp_code_deep",
    "visual": "wp_code_deep",
    "synthesizer": "research_synthesizer",
}
_CODES = frozenset(
    {
        "auth",
        "config",
        "rate_limit",
        "unavailable",
        "model_not_distinct",
        "invalid_schema",
        "budget_exhausted",
        "timeout",
        "disabled",
    }
)
_MODEL = re.compile(
    r"(?:[a-z0-9][a-z0-9._-]{0,39}/)?([a-z0-9][a-z0-9._-]{0,79})(?::[a-z0-9_-]{1,20})?"
)
_REVISION = re.compile(r"(?:-latest|-20\d\d-?\d\d-?\d\d)+$")


class DriverError(RuntimeError):
    """Only a bounded code may cross the orchestration boundary."""

    def __init__(self, code: str, *, cost_usd: float = 0.0):
        self.code = code if code in _CODES else "unavailable"
        self.cost_usd = cost_usd
        super().__init__(self.code)


def canonical_model(model: str) -> str:
    """Compare model IDs across provider prefixes, routing options and dated snapshots."""
    if not isinstance(model, str):
        return ""
    label = model.strip().lower()
    match = _MODEL.fullmatch(label)
    if (
        not match
        or ".." in label
        or re.search(r"(?:^|/)(?:sk-|xai-|bearer-|token-|secret-)", label)
    ):
        return ""
    name = _REVISION.sub("", match[1])
    if name in {"auto", "automatic", "default", "free", "inherit_env", "latest", "unknown"}:
        return ""
    return name


def _check_live() -> None:
    if (
        os.environ.get("AZOM_USE_MOCK") != "0"
        or os.environ.get("AZOM_MISSIONS_LIVE_ENABLED") != "1"
        or os.environ.get("AZOM_MISSION_MODELS_ENABLED") != "1"
    ):
        raise DriverError("disabled")


def _failure(exc: ModelRouteError) -> str:
    if isinstance(exc, ModelAuthError):
        return "auth"
    if isinstance(exc, ModelRateLimitError):
        return "rate_limit"
    if isinstance(exc, ModelSchemaError):
        return "invalid_schema"
    if isinstance(exc, ModelConfigError):
        return exc.code if exc.code in {"model_not_distinct", "budget_exhausted"} else "config"
    return "timeout" if exc.code == "hard_timeout" else "unavailable"


class _ReservationFailed(Exception):
    """A cancellation or lease failure must never trigger route fallback."""


def complete(
    *,
    role: str,
    messages: list[dict],
    excluded_models: tuple[str, ...],
    timeout_s: float,
    validator: Callable[[str], object],
    before_call: Callable[[], None],
    local_pool: str | None = None,
    local_schema: dict | None = None,
    local_image: bytes | None = None,
    claim_model: Callable[[str], bool] | None = None,
) -> dict:
    """Run one validated decision, reserving each actual attempt under a shared deadline."""

    def check_mode():
        if local_pool is None:
            _check_live()
        elif not local_pool or local_inference.pool_id() != local_pool:
            raise DriverError("disabled")

    if (role == "visual") != (local_image is not None) or (role == "visual" and not local_pool):
        raise DriverError("config")
    check_mode()
    if role not in _PROFILES or not callable(validator) or not callable(before_call):
        raise DriverError("config")
    if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise DriverError("timeout")
    deadline = time.monotonic() + timeout_s
    try:
        profile = get_profile(_PROFILES[role])
    except (KeyError, ValueError, OSError):
        raise DriverError("config") from None
    if not messages or any(
        not isinstance(msg, dict)
        or set(msg) != {"role", "content"}
        or msg["role"] not in ("system", "user", "assistant")
        or not isinstance(msg["content"], str)
        for msg in messages
    ):
        raise DriverError("config")
    if role == "visual" and [m["role"] for m in messages] != ["system", "user"]:
        raise DriverError("config")
    if sum(len(msg["content"]) for msg in messages) > profile.context_budget.max_total_input_chars:
        raise DriverError("config")
    excluded = {canonical_model(model) for model in excluded_models}
    if "" in excluded:
        raise DriverError("model_not_distinct")
    skipped = False
    failures: list[str] = []
    cost = 0.0
    decision = None

    def allows_model(model: str) -> bool:
        nonlocal skipped
        name = canonical_model(model)
        if name in excluded:
            skipped = True
            return False
        # Never opt a text-only mission into implicit provider-side web search.
        return bool(name) and not model.strip().lower().endswith(":online")

    claims = set()

    def claim(chosen: str) -> bool:
        nonlocal skipped
        check_mode()
        name = canonical_model(chosen)
        if name in claims:
            return True
        try:
            if not name or not claim_model(name):
                skipped = True
                return False
        except Exception as exc:
            if cost and hasattr(exc, "cost_usd"):
                exc.cost_usd = cost
            raise _ReservationFailed from exc
        claims.add(name)
        return True

    def reserve() -> None:
        check_mode()
        if time.monotonic() >= deadline:
            raise DriverError("timeout")
        try:
            before_call()
        except Exception as exc:
            # A rejected, billable completion can precede a cancelled fallback.
            # Preserve the caller's stop signal and its accounting contract.
            if cost and hasattr(exc, "cost_usd"):
                exc.cost_usd = cost
            raise _ReservationFailed from exc
        check_mode()
        if time.monotonic() >= deadline:
            raise DriverError("timeout")

    def check_response(chosen: str, result: ModelResult) -> None:
        nonlocal cost
        if not math.isfinite(result.cost_usd) or result.cost_usd < 0:
            raise ModelConfigError("Invalid cost")
        cost += result.cost_usd
        if (
            not allows_model(result.model)
            or canonical_model(result.model) != canonical_model(chosen)
            or (claim_model is not None and canonical_model(result.model) not in claims)
        ):
            raise ModelConfigError("Unexpected model identity", code="model_not_distinct")
        allowed_routes = (
            (local_inference.ROUTE_ID,) if local_pool else (*ROUTE_IDS, "openrouter_api_key")
        )
        if result.route_id not in allowed_routes:
            raise ModelConfigError("Unexpected route")
        if time.monotonic() >= deadline:
            raise DriverError("timeout")

    def validate(text: str) -> bool:
        nonlocal decision
        if not isinstance(text, str) or not text.strip():
            return False
        try:
            decision = validator(text)
        except Exception:
            return False
        return decision is not None and decision is not False

    guard = ProfileGuard(
        deadline=deadline,
        allows_model=allows_model,
        before_call=reserve,
        check_response=check_response,
        on_failure=lambda exc: failures.append(_failure(exc)),
        claim_model=claim if claim_model is not None else None,
    )
    request = ModelRequest(
        messages=[dict(msg) for msg in messages],
        max_output_tokens=48 if role == "visual" else profile.generation.max_output_tokens,
        temperature=profile.generation.temperature,
        timeout=profile.timeouts.idle_s,
        hard_timeout=profile.timeouts.hard_s,
        # Keep role-specific validation, suppress unrelated profile schemas.
        response_format={"type": "json_object", "schema": local_schema}
        if local_pool and local_schema
        else {},
        untrusted_data_isolation=True,
    )
    try:
        result = get_model_router().complete_profile(
            profile.profile_id,
            request,
            validator=validate,
            guard=guard,
            **({"local_pool": local_pool, "agent_role": role} if local_pool else {}),
            **({"local_image": local_image} if local_image is not None else {}),
        )
    except _ReservationFailed as exc:
        raise exc.__cause__ from None
    except DriverError as exc:
        raise DriverError(exc.code, cost_usd=cost) from None
    except ModelRouteError as exc:
        code = _failure(exc)
        if type(exc) is ModelRouteError:
            code = failures[-1] if failures else ("model_not_distinct" if skipped else "config")
        raise DriverError(code, cost_usd=cost) from None
    except Exception:
        raise DriverError("unavailable", cost_usd=cost) from None
    if decision is None or decision is False:
        raise DriverError("invalid_schema", cost_usd=cost)
    return {
        "decision": decision,
        "model": canonical_model(result.model),
        "route": result.route_id,
        "cost_usd": cost,
        "fallback": bool(result.fallback_used),
        "failed_routes": failures,
    }
