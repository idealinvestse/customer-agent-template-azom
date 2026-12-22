"""Shared Dynamic Agent Loop Controller for bounded, progress-aware tool loops.

This module intentionally uses only the Python standard library (plus optional PyYAML
for loading ``config/loop_controller.yaml``) and has zero imports from ``ecom_ops.bot``
or ``ecom_ops.wp_ops`` so every tool-loop layer (WP file, WP drift, fast-read, and
non-WP read/web loops) can share one consistent budget, recovery, and anti-loop engine.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
from collections import deque
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

try:
    import yaml  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - stdlib-only fallback
    yaml = None

PHASE_ORDER: tuple[str, ...] = ("discovery", "workspace_open", "authoring", "verification")
_PHASE_RANK: dict[str, int] = {phase: idx for idx, phase in enumerate(PHASE_ORDER)}

CORE_RECOVERY_ERROR_CLASSES: frozenset[str] = frozenset(
    {
        "SiteRequired",
        "InvalidToolArguments",
        "InvalidSearch",
        "FileMissing",
        "InvalidPreviewPath",
        "LivePreviewDisabled",
        "ShopIntelLiveDisabled",
    }
)
SOFT_RECOVERY_ERROR_CLASSES: frozenset[str] = frozenset(
    {
        "InvalidFileTarget",
        "InvalidFocusTarget",
        "InvalidTarget",
        "InvalidToolRequest",
        "ComponentNotFound",
        "ProductNotFound",
        "UnknownPlan",
    }
)
TRANSIENT_READ_ERROR_CLASSES: frozenset[str] = frozenset(
    {
        "SshFailed",
        "UpstreamTimeout",
        "TimeoutError",
        "ConnectionError",
        "RateLimited",
    }
)

DEFAULT_WORKSPACE_OPEN_TOOLS: frozenset[str] = frozenset(
    {
        "wp_open_review_workspace",
        "wp_workspace_fork",
    }
)
DEFAULT_AUTHORING_TOOLS: frozenset[str] = frozenset(
    {
        "wp_workspace_patch_file",
        "wp_workspace_create_file",
        "wp_workspace_apply_changes",
        "wp_workspace_bulk_replace",
        "wp_workspace_page_draft",
        "wp_workspace_product_edit",
        "wp_workspace_theme_json",
        "wp_workspace_scaffold",
        "wp_workspace_copy_woo_template",
        "wp_propose_file_diff",
        "wp_propose_new_file",
    }
)
DEFAULT_VERIFICATION_TOOLS: frozenset[str] = frozenset(
    {
        "wp_preview_page",
        "wp_workspace_run_checks",
        "wp_workspace_static_checks",
        "wp_validate_plan",
        "wc_test_purchase_flow",
        "wc_test_cart_flow",
        "wc_test_checkout_flow",
        "wc_test_product_interactions",
        "wc_runtime_test_product",
        "wc_runtime_render_confirmation",
        "wp_browser_interact",
        "wp_browser_console",
        "wp_visual_regression",
        "wp_verify_change_scope",
        "wp_verify_deploy_coverage",
        "wp_verify_acceptance_criteria",
        "wp_verify_mission_completion",
    }
)
DEFAULT_CHUNKED_READ_TOOLS: frozenset[str] = frozenset(
    {
        "wp_read_theme_plugin_file",
        "wp_workspace_read_file",
    }
)

_TRIGGER_TO_DIM: dict[str, str] = {
    "calls": "calls",
    "call_budget": "calls",
    "reads": "reads",
    "read_calls": "reads",
    "searches": "searches",
    "web_searches": "web_searches",
    "web_calls": "web_searches",
    "web_fetches": "web_fetches",
    "fetches": "web_fetches",
    "web_seconds": "web_seconds",
    "tool_seconds": "tool_seconds",
    "seconds": "tool_seconds",
    "wall_seconds": "wall_seconds",
    "total_bytes": "total_bytes",
}

_MILESTONE_LABELS_SV: dict[str, str] = {
    "workspace_opened": "arbetsyta öppnad",
    "multi_step_discovery": "flerstegs-inspektion",
    "authored_needs_verify": "ändring sparad, verifiering kvar",
    "multi_variant_in_progress": "flera varianter pågår",
    "sustained_progress": "fortsatt unikt framsteg",
}

DEFAULT_TOOL_TIMEOUTS_SECONDS: dict[str, float] = {
    "default": 20.0,
    "wp_preview_page": 45.0,
    "wp_workspace_run_checks": 45.0,
    "wp_inspect_element": 25.0,
    "wp_fetch_page_html": 15.0,
    "web_search": 15.0,
    "web_fetch_extract": 15.0,
}


@dataclass(frozen=True)
class LoopProfileConfig:
    """Base soft caps, extension increments, and hard safety ceilings for one loop profile."""

    name: str
    base_calls: int
    ext_calls: int
    hard_calls: int
    max_extensions: int
    base_reads: int | None = None
    ext_reads: int = 0
    hard_reads: int | None = None
    base_searches: int | None = None
    ext_searches: int = 0
    hard_searches: int | None = None
    base_web_searches: int | None = None
    ext_web_searches: int = 0
    hard_web_searches: int | None = None
    base_web_fetches: int | None = None
    ext_web_fetches: int = 0
    hard_web_fetches: int | None = None
    base_web_seconds: float | None = None
    ext_web_seconds: float = 0.0
    hard_web_seconds: float | None = None
    base_tool_seconds: float | None = None
    ext_tool_seconds: float = 0.0
    hard_tool_seconds: float | None = None
    base_wall_seconds: float | None = None
    ext_wall_seconds: float = 0.0
    hard_wall_seconds: float | None = None
    base_total_bytes: int | None = None
    ext_total_bytes: int = 0
    hard_total_bytes: int | None = None
    base_recovery_retries: int = 2
    ext_recovery_retries: int = 1
    hard_recovery_retries: int = 3
    max_total_attempts: int = 16
    max_chunk_continuations_per_file: int = 4
    max_chunk_continuations_per_turn: int = 6
    semantic_stall_threshold: int = 3
    non_recoverable_repeat_threshold: int = 2

    @property
    def base_read_calls(self) -> int | None:
        return self.base_reads

    @property
    def hard_read_calls(self) -> int | None:
        return self.hard_reads

    @property
    def base_web_calls(self) -> int | None:
        return self.base_web_searches

    @property
    def hard_web_calls(self) -> int | None:
        return self.hard_web_searches

    @property
    def base_fetches(self) -> int | None:
        return self.base_web_fetches

    @property
    def hard_fetches(self) -> int | None:
        return self.hard_web_fetches


DEFAULT_LOOP_PROFILES: dict[str, LoopProfileConfig] = {
    "wp_file": LoopProfileConfig(
        name="wp_file",
        base_calls=16,
        ext_calls=6,
        hard_calls=88,
        max_extensions=12,
        base_reads=10,
        ext_reads=4,
        hard_reads=58,
        base_searches=5,
        ext_searches=2,
        hard_searches=29,
        base_web_searches=3,
        ext_web_searches=1,
        hard_web_searches=12,
        base_web_fetches=2,
        ext_web_fetches=1,
        hard_web_fetches=10,
        base_web_seconds=18.0,
        ext_web_seconds=6.0,
        hard_web_seconds=72.0,
        base_tool_seconds=60.0,
        ext_tool_seconds=20.0,
        hard_tool_seconds=300.0,
        base_wall_seconds=240.0,
        ext_wall_seconds=60.0,
        hard_wall_seconds=720.0,
        base_total_bytes=81_920,
        ext_total_bytes=40_960,
        hard_total_bytes=573_440,
        base_recovery_retries=4,
        ext_recovery_retries=2,
        hard_recovery_retries=12,
        max_total_attempts=112,
        max_chunk_continuations_per_file=10,
        max_chunk_continuations_per_turn=24,
    ),
    "wp_file_pre_clarify": LoopProfileConfig(
        name="wp_file_pre_clarify",
        base_calls=8,
        ext_calls=2,
        hard_calls=18,
        max_extensions=5,
        base_reads=6,
        ext_reads=2,
        hard_reads=16,
        base_searches=4,
        ext_searches=1,
        hard_searches=9,
        base_web_searches=2,
        ext_web_searches=1,
        hard_web_searches=5,
        base_web_fetches=1,
        ext_web_fetches=1,
        hard_web_fetches=4,
        base_web_seconds=12.0,
        ext_web_seconds=4.0,
        hard_web_seconds=28.0,
        base_tool_seconds=35.0,
        ext_tool_seconds=10.0,
        hard_tool_seconds=85.0,
        base_wall_seconds=120.0,
        ext_wall_seconds=30.0,
        hard_wall_seconds=270.0,
        base_total_bytes=65_536,
        ext_total_bytes=16_384,
        hard_total_bytes=147_456,
        base_recovery_retries=2,
        ext_recovery_retries=1,
        hard_recovery_retries=6,
        max_total_attempts=26,
        max_chunk_continuations_per_file=8,
        max_chunk_continuations_per_turn=12,
    ),
    "wp_drift": LoopProfileConfig(
        name="wp_drift",
        base_calls=3,
        ext_calls=2,
        hard_calls=15,
        max_extensions=6,
        base_tool_seconds=30.0,
        ext_tool_seconds=10.0,
        hard_tool_seconds=90.0,
        base_wall_seconds=90.0,
        ext_wall_seconds=30.0,
        hard_wall_seconds=270.0,
        base_total_bytes=10_240,
        ext_total_bytes=5_120,
        hard_total_bytes=40_960,
        base_recovery_retries=2,
        ext_recovery_retries=1,
        hard_recovery_retries=6,
        max_total_attempts=24,
    ),
    "fast_read": LoopProfileConfig(
        name="fast_read",
        base_calls=5,
        ext_calls=3,
        hard_calls=23,
        max_extensions=6,
        base_wall_seconds=90.0,
        ext_wall_seconds=30.0,
        hard_wall_seconds=270.0,
        base_recovery_retries=2,
        ext_recovery_retries=1,
        hard_recovery_retries=6,
        max_total_attempts=32,
    ),
    "non_wp_read": LoopProfileConfig(
        name="non_wp_read",
        base_calls=8,
        ext_calls=3,
        hard_calls=26,
        max_extensions=6,
        base_reads=5,
        ext_reads=2,
        hard_reads=17,
        base_web_searches=3,
        ext_web_searches=1,
        hard_web_searches=9,
        base_web_fetches=2,
        ext_web_fetches=1,
        hard_web_fetches=8,
        base_wall_seconds=25.0,
        ext_wall_seconds=10.0,
        hard_wall_seconds=85.0,
        base_recovery_retries=2,
        ext_recovery_retries=1,
        hard_recovery_retries=6,
        max_total_attempts=36,
    ),
}

_PROFILE_ALIASES: dict[str, str] = {
    "pre_clarify": "wp_file_pre_clarify",
    "file": "wp_file",
    "drift": "wp_drift",
}
_BUNDLED_CONFIG = Path(__file__).resolve().parents[2] / "config" / "loop_controller.yaml"


def _default_config_path() -> Path:
    cfg_dir = os.environ.get("AZOM_CONFIG_DIR", "").strip()
    if cfg_dir:
        return Path(cfg_dir) / "loop_controller.yaml"
    return _BUNDLED_CONFIG


@lru_cache(maxsize=4)
def _parse_config(source: str) -> Mapping[str, Any]:
    """Share parsing across workers and lookups without caching stale paths or mtimes."""
    loaded = yaml.safe_load(source)
    return loaded if isinstance(loaded, Mapping) else {}


def _controller_config(config_path: str | Path | None) -> Mapping[str, Any]:
    path = Path(config_path) if config_path is not None else _default_config_path()
    if yaml is None:
        return {}
    try:
        return _parse_config(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        _log.warning("Failed to load loop configuration from %s: %s", path, type(exc).__name__)
        return {}


def _opt_int(raw: Mapping[str, Any], key: str, default: int | None) -> int | None:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if parsed >= 0 else default


def _opt_float(raw: Mapping[str, Any], key: str, default: float | None) -> float | None:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if math.isfinite(parsed) and parsed >= 0.0 else default


def _merge_profile(base: LoopProfileConfig, raw: Mapping[str, Any]) -> LoopProfileConfig:
    """Parse only known budget fields. A smaller hard limit must bound the soft default."""
    values: dict[str, Any] = {}
    for field in fields(base):
        key = field.name
        if key == "name":
            continue
        parse = _opt_float if key.endswith("_seconds") else _opt_int
        values[key] = parse(raw, key, getattr(base, key))

    for key, ceiling in values.items():
        if key.startswith("hard_") and ceiling is not None:
            soft_key = "base_" + key.removeprefix("hard_")
            soft = values[soft_key]
            values[soft_key] = min(soft, ceiling) if soft is not None else ceiling
    return replace(base, **values)


def load_loop_profiles(config_path: str | Path | None = None) -> dict[str, LoopProfileConfig]:
    """Load loop profiles from ``config/loop_controller.yaml``, falling back to compiled defaults."""
    profiles = dict(DEFAULT_LOOP_PROFILES)
    raw_profiles = _controller_config(config_path).get("profiles")
    if not isinstance(raw_profiles, dict):
        return profiles
    for name, raw in raw_profiles.items():
        if not isinstance(name, str) or not isinstance(raw, Mapping):
            continue
        base = profiles.get(name)
        if base is None:
            base = LoopProfileConfig(
                name=name,
                base_calls=max(1, _opt_int(raw, "base_calls", 5) or 5),
                ext_calls=_opt_int(raw, "ext_calls", 2) or 0,
                hard_calls=max(1, _opt_int(raw, "hard_calls", 10) or 10),
                max_extensions=_opt_int(raw, "max_extensions", 1) or 0,
            )
        profiles[name] = _merge_profile(base, raw)
    return profiles


def get_loop_profile(name: str, config_path: str | Path | None = None) -> LoopProfileConfig:
    """Resolve one named loop profile (with alias support and ``wp_file`` fallback)."""
    resolved = _PROFILE_ALIASES.get(str(name or "").strip().lower(), str(name or "").strip().lower())
    profiles = load_loop_profiles(config_path)
    return profiles.get(resolved) or profiles["wp_file"]


def load_tool_timeouts(config_path: str | Path | None = None) -> dict[str, float]:
    """Load per-tool timeout seconds from ``config/loop_controller.yaml`` with safe defaults."""
    timeouts = dict(DEFAULT_TOOL_TIMEOUTS_SECONDS)
    raw_timeouts = _controller_config(config_path).get("tool_timeouts_seconds")
    if not isinstance(raw_timeouts, Mapping):
        return timeouts
    for key, raw_val in raw_timeouts.items():
        if not isinstance(key, str) or not key.strip() or isinstance(raw_val, bool):
            continue
        try:
            parsed = float(raw_val)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(parsed) and parsed > 0.0:
            timeouts[key.strip()] = parsed
    return timeouts


def get_tool_timeout(tool_name: str, config_path: str | Path | None = None) -> float:
    """Resolve configured timeout in seconds for ``tool_name`` (falling back to ``default``)."""
    timeouts = load_tool_timeouts(config_path)
    clean_name = str(tool_name or "").strip()
    if clean_name in timeouts:
        return timeouts[clean_name]
    return timeouts.get("default", DEFAULT_TOOL_TIMEOUTS_SECONDS["default"])


@dataclass(frozen=True)
class BudgetExtension:
    """Record of one progress-earned dynamic budget extension."""

    index: int
    trigger: str
    reason: str
    phase: str
    old_max_calls: int
    new_max_calls: int
    old_max_reads: int | None = None
    new_max_reads: int | None = None
    old_max_searches: int | None = None
    new_max_searches: int | None = None
    old_max_tool_seconds: float | None = None
    new_max_tool_seconds: float | None = None
    old_max_wall_seconds: float | None = None
    new_max_wall_seconds: float | None = None
    old_max_total_bytes: int | None = None
    new_max_total_bytes: int | None = None
    old_max_recovery_retries: int = 0
    new_max_recovery_retries: int = 0

    @property
    def label_sv(self) -> str:
        return _MILESTONE_LABELS_SV.get(self.reason, self.reason)


@dataclass(frozen=True)
class CallDecision:
    """Structured controller verdict after observing a tool call."""

    allow_continue: bool = True
    breaker_reason: str | None = None
    strategy_hint: str = ""
    counted_as_recovery: bool = False
    counted_as_progress: bool = False
    is_continuation_chunk: bool = False
    is_duplicate: bool = False
    phase_advanced: bool = False
    is_transient_retry: bool = False
    non_retryable_blocker: str | None = None


def _detect_non_retryable_check_blocker(
    tool_name: str,
    payload: Mapping[str, Any],
) -> str | None:
    """Detect when ``wp_workspace_run_checks`` failed solely due to host runtime unavailability."""
    if tool_name != "wp_workspace_run_checks":
        return None
    status = str(payload.get("status") or "").strip().lower()
    if status != "checks_incomplete":
        return None
    retryable = payload.get("retryable")
    raw_reasons = payload.get("non_retryable_reasons")
    reasons = [
        str(r).strip()
        for r in (raw_reasons if isinstance(raw_reasons, (list, tuple)) else ())
        if isinstance(r, str) and r.strip()
    ]
    raw_unavail = payload.get("unavailable_jobs")
    unavail_jobs = [
        str(j).strip()
        for j in (raw_unavail if isinstance(raw_unavail, (list, tuple)) else ())
        if isinstance(j, str) and j.strip()
    ]
    # Also inspect raw checks list/dict when caller didn't pre-populate unavailable_jobs.
    if not unavail_jobs:
        checks_raw = payload.get("checks")
        failed_jobs: list[str] = []
        if isinstance(checks_raw, list):
            for row in checks_raw:
                if not isinstance(row, Mapping):
                    continue
                st = str(row.get("status") or "").strip().lower()
                jname = str(row.get("job") or row.get("name") or "").strip()
                if st == "unavailable" and jname:
                    unavail_jobs.append(jname)
                elif st == "failed" and jname:
                    failed_jobs.append(jname)
            if failed_jobs and retryable is not False:
                return None
        elif isinstance(checks_raw, Mapping):
            for jname, row in checks_raw.items():
                st = (
                    str(row.get("status") or "").strip().lower()
                    if isinstance(row, Mapping)
                    else str(row or "").strip().lower()
                )
                if st == "unavailable":
                    unavail_jobs.append(str(jname))
                elif st == "failed":
                    failed_jobs.append(str(jname))
            if failed_jobs and retryable is not False:
                return None
    if retryable is False or reasons or unavail_jobs:
        detail = ", ".join((unavail_jobs or reasons)[:4])
        return f"host_check_unavailable:{detail}" if detail else "host_check_unavailable"
    return None


LoopAdvice = CallDecision


def _canonical_args(arguments: Mapping[str, Any] | None) -> str:
    if not isinstance(arguments, Mapping):
        return "{}"
    try:
        return json.dumps(dict(arguments), sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return "{}"


def _fingerprint(arguments: Mapping[str, Any]) -> str:
    """Bound retained state and avoid keeping raw queries, paths and customer identifiers."""
    encoded = _canonical_args(arguments).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(encoded).hexdigest()


def _progress_key(
    arguments: Mapping[str, Any], payload: Mapping[str, Any], revision: str | None,
) -> str:
    # Preserve page/cursor, selectors, filters and full paths. Varying presentation or
    # retry knobs alone must not earn new progress on the same target.
    target = {
        key: value for key, value in arguments.items()
        if key not in {"force", "limit", "per_page", "max_bytes", "byte_limit"}
    }
    for key in ("plan_id", "path"):
        if payload.get(key):
            target[key] = payload[key]
    return _fingerprint({"target": target, "revision": revision})


_MISSION_TOOLS = frozenset({"wp_verify_acceptance_criteria", "wp_verify_mission_completion"})


def verification_failed(tool: str, payload: Mapping[str, Any]) -> bool:
    """Read the verdict separately from a successful transport, including legacy tools."""
    if "ok" in payload and payload["ok"] is not True:
        return True
    verdict = payload.get("verdict")
    if verdict is not None and not isinstance(verdict, Mapping):
        return True
    for result in (payload, verdict or {}):
        if "execution_status" in result and result["execution_status"] != "passed":
            return True
        if "check_passed" in result and result["check_passed"] is not True:
            return True
        if tool in _MISSION_TOOLS and "delivery_approved" in result and result["delivery_approved"] is not True:
            return True
    if tool in _MISSION_TOOLS and payload.get("ready_for_staging") is not True:
        return True
    if str(payload.get("status") or "").lower() in {
        "tests_failed", "checks_incomplete", "failed", "unavailable", "stale", "timeout", "incomplete",
    }:
        return True
    if tool == "wp_preview_page" and payload.get("design_reference_only") is True:
        return True
    if tool == "wp_workspace_run_checks":
        checks = payload.get("checks")
        if isinstance(checks, list) and any(
            isinstance(row, Mapping)
            and row.get("policy") == "required"
            and row.get("status") in {"failed", "unavailable", "stale", "timeout", "incomplete"}
            for row in checks
        ):
            return True
    if tool in {"wp_browser_interact", "wp_browser_console"}:
        count = payload.get("console_error_count", 0)
        if payload.get("console_errors") or str(count) != "0":
            return True
    return bool(payload.get("php_errors")) or any(
        payload.get(key) is not None and payload[key] is not True for key in (
            "passed", "visual_ok", "scope_ok", "all_deployed", "browser_verified",
            "render_verified", "preview_rendered_changes",
        )
    )


def _file_identity_key(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    *,
    site_id: str | None = None,
) -> str | None:
    if tool_name not in DEFAULT_CHUNKED_READ_TOOLS or not isinstance(arguments, Mapping):
        return None
    raw_path = arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    sid = str(arguments.get("site_id") or site_id or "").strip().lower()
    if tool_name == "wp_workspace_read_file":
        pid = str(arguments.get("plan_id") or "").strip().lower()
        return f"{sid}|workspace|{pid}|{raw_path.strip()}"
    kind = str(arguments.get("kind") or "").strip().lower()
    slug = str(arguments.get("slug") or "").strip().lower()
    return f"{sid}|{kind}|{slug}|{raw_path.strip()}"


def _chunk_cursor(data: Mapping[str, Any], *, next_chunk: bool = False) -> tuple[str, int] | None:
    offset = data.get("next_offset" if next_chunk else "offset")
    line = data.get("next_line" if next_chunk else "start_line")
    if line is not None and offset is not None:
        return None
    if type(offset) is int and offset > 0:
        return "offset", offset
    if type(line) is int and line > 1:
        return "start_line", line
    return None


def _bump_int(
    current: int | None,
    delta: int,
    ceiling: int | None,
    *,
    locked: bool,
) -> int | None:
    if current is None or locked or delta <= 0:
        return current
    if ceiling is None:
        return current + delta
    return min(ceiling, current + delta)


def _bump_float(
    current: float | None,
    delta: float,
    ceiling: float | None,
    *,
    locked: bool,
) -> float | None:
    if current is None or locked or delta <= 0.0:
        return current
    if ceiling is None:
        return current + delta
    return min(ceiling, current + delta)


_SEMANTIC_SIGNAL_HINTS: dict[str, str] = {
    "overlay_noop": (
        "Strategiskifte (overlay_noop): Förhandsvisningen visade inga synliga ändringar "
        "(t.ex. PHP körs inte i statisk overlay). Lägg visuell CSS/HTML i style.css eller "
        "använd preview_shim i wp_preview_page och verifiera igen."
    ),
    "css_zero_matches": (
        "Strategiskifte (css_zero_matches): Injekterade CSS-selektorer matchade 0 element "
        "i sidans DOM. Kör wp_inspect_element för att hämta faktiska selektorer innan nästa patch."
    ),
    "visual_health_warning": (
        "Strategiskifte (visual_health_warning): Förhandsvisningens visual_health flaggade "
        "layout- eller kontrastfel. Justera CSS för desktop och mobil och kör wp_preview_page igen."
    ),
}


def _semantic_hint_for(kind: str, detail: str = "") -> str:
    base = _SEMANTIC_SIGNAL_HINTS.get(
        kind,
        f"Strategiskifte ({kind}): Upprepat semantiskt fel — ändra angreppssätt före nästa försök.",
    )
    clean_detail = " ".join(str(detail or "").split())[:120]
    if clean_detail and clean_detail.lower() not in base.lower():
        return f"{base} Detalj: {clean_detail}"
    return base


class DynamicLoopController:
    """Progress-driven dynamic budget, recovery, and anti-loop controller."""

    def __init__(
        self,
        profile: str | LoopProfileConfig = "wp_file",
        *,
        override_locks: AbstractSet[str] = frozenset(),
        base_calls: int | None = None,
        base_reads: int | None = None,
        base_searches: int | None = None,
        base_web_searches: int | None = None,
        base_web_fetches: int | None = None,
        base_web_seconds: float | None = None,
        base_tool_seconds: float | None = None,
        base_wall_seconds: float | None = None,
        base_total_bytes: int | None = None,
        base_recovery_retries: int | None = None,
        max_total_attempts: int | None = None,
        max_extensions: int | None = None,
        read_only_tools: AbstractSet[str] | None = None,
        workspace_open_tools: AbstractSet[str] | None = None,
        authoring_tools: AbstractSet[str] | None = None,
        verification_tools: AbstractSet[str] | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        cfg = profile if isinstance(profile, LoopProfileConfig) else get_loop_profile(profile, config_path)
        self.profile: LoopProfileConfig = cfg
        self.profile_name: str = cfg.name
        self.override_locks: set[str] = {str(dim).strip().lower() for dim in override_locks if str(dim).strip()}

        def limits(dimension: str, override: int | float | None) -> tuple[Any, Any]:
            soft = getattr(cfg, "base_" + dimension)
            hard = getattr(cfg, "hard_" + dimension)
            if override is not None:
                soft = float(override) if dimension.endswith("_seconds") else int(override)
            if soft is None:
                soft = hard
            if soft is not None:
                if isinstance(soft, float) and not math.isfinite(soft):
                    raise ValueError(f"Non-finite {dimension} budget")
                soft = max(0, min(soft, hard) if hard is not None else soft)
            if hard is None or dimension in self.override_locks:
                hard = soft
            return soft, hard

        self.effective_max_calls, self.hard_max_calls = limits("calls", base_calls)
        self.effective_max_reads, self.hard_max_reads = limits("reads", base_reads)
        self.effective_max_searches, self.hard_max_searches = limits("searches", base_searches)
        self.effective_max_web_searches, self.hard_max_web_searches = limits("web_searches", base_web_searches)
        self.effective_max_web_fetches, self.hard_max_web_fetches = limits("web_fetches", base_web_fetches)
        self.effective_max_web_seconds, self.hard_max_web_seconds = limits("web_seconds", base_web_seconds)
        self.effective_max_tool_seconds, self.hard_max_tool_seconds = limits("tool_seconds", base_tool_seconds)
        self.effective_max_wall_seconds, self.hard_max_wall_seconds = limits("wall_seconds", base_wall_seconds)
        self.effective_max_total_bytes, self.hard_max_total_bytes = limits("total_bytes", base_total_bytes)
        self.effective_max_recovery_retries, self.hard_max_recovery_retries = limits(
            "recovery_retries", base_recovery_retries
        )

        self.max_extensions = cfg.max_extensions
        if max_extensions is not None:
            self.max_extensions = min(self.max_extensions, max(0, int(max_extensions)))
        self.max_total_attempts = cfg.max_total_attempts
        if max_total_attempts is not None:
            self.max_total_attempts = min(self.max_total_attempts, max(0, int(max_total_attempts)))
        elif "calls" in self.override_locks:
            self.max_total_attempts = min(
                self.max_total_attempts, self.hard_max_calls + self.hard_max_recovery_retries + 6
            )

        self._read_only_tools: frozenset[str] = (
            frozenset(read_only_tools) if read_only_tools is not None else frozenset()
        )
        self._workspace_open_tools: frozenset[str] = (
            frozenset(workspace_open_tools) if workspace_open_tools is not None else DEFAULT_WORKSPACE_OPEN_TOOLS
        )
        self._authoring_tools: frozenset[str] = (
            frozenset(authoring_tools) if authoring_tools is not None else DEFAULT_AUTHORING_TOOLS
        )
        self._verification_tools: frozenset[str] = (
            frozenset(verification_tools) if verification_tools is not None else DEFAULT_VERIFICATION_TOOLS
        )

        # Runtime state
        self.phase: str = "discovery"
        self.extensions_used: int = 0
        self.extension_events: list[BudgetExtension] = []
        self.earned_milestones: set[str] = set()
        self.unique_progress_keys: set[str] = set()
        self.distinct_successful_tools: set[str] = set()
        self.distinct_successful_tools_before_authoring: int = 0
        self.progress_since_last_extension: int = 0
        self.progress_since_time_extension: int = 0
        self.total_attempts: int = 0
        self.recovery_retries_used: int = 0
        self.workspace_opened: bool = False
        self.workspace_mutated: bool = False
        self.verification_completed: bool = False
        self.opened_plans: set[str] = set()
        self.mutated_plans: set[str] = set()
        self.verified_plans: set[str] = set()
        self.mission_required_plans: set[str] = set()
        self.mission_verified_plans: set[str] = set()
        self.authored_milestone_plans: set[str] = set()
        self.failure_signature_repairs: dict[tuple[str | None, str, str], int] = {}
        self._plan_revisions: dict[str, str] = {}

        self.call_fingerprints: dict[tuple[str, str], int] = {}
        self.cached_hit_counts: dict[tuple[str, str], int] = {}
        self.error_signatures: dict[tuple[str, str, str], int] = {}
        self.recent_window: deque[tuple[str, str, bool, bool]] = deque(maxlen=12)
        self.calls_since_last_progress: int = 0
        self.duplicate_count = 0
        self._repeated_reads = 0
        self.cache_hits = 0
        self.verification_failures = 0
        self.consecutive_fail_or_empty: int = 0
        self._only_site_required_failures: bool = True
        self.breaker_tripped: str | None = None
        self.breaker_detail: str | None = None
        self.non_retryable_blocker: str | None = None
        self.blocked_check_keys: set[str] = set()

        self._next_chunks: dict[str, tuple[str, int]] = {}
        self.chunked_read_continuations: dict[str, int] = {}
        self.total_chunk_continuations: int = 0
        self.attempted_mutations: set[tuple[str, str | None, str]] = set()
        self.semantic_signals: dict[str, int] = {}
        self.semantic_stall_history: list[str] = []
        self._lock = threading.RLock()

    @property
    def unverified_plans(self) -> set[str]:
        """Return workspace plan IDs that were mutated and not yet verified since their last mutation."""
        with self._lock:
            return set(self.mutated_plans - self.verified_plans)

    @property
    def unmet_mission_plans(self) -> set[str]:
        """Return mission-bound workspace plan IDs lacking a current ready_for_staging verdict."""
        with self._lock:
            return set(self.mission_required_plans - self.mission_verified_plans)

    def require_mission_verdict(self, plan_id: str) -> None:
        """Mark ``plan_id`` as requiring an explicit mission/acceptance verdict before completion."""
        clean = str(plan_id or "").strip().lower()
        if clean:
            with self._lock:
                self.mission_required_plans.add(clean)

    # Convenience aliases for non_wp_read / fast_read callers
    @property
    def effective_max_read_calls(self) -> int | None:
        return self.effective_max_reads

    @property
    def effective_max_web_calls(self) -> int | None:
        return self.effective_max_web_searches

    @property
    def effective_max_fetches(self) -> int | None:
        return self.effective_max_web_fetches

    def allow_mutation(self, tool: str, site: str | None, arguments: Mapping[str, Any]) -> bool:
        """Reserve a mutating tool call before dispatch so failed mutations are never silently replayed."""
        with self._lock:
            args = dict(arguments)
            target = args.pop("site_id", None) or site
            if target is not None and not isinstance(target, str):
                return True
            key = (tool, target.strip().lower() if target else None, _fingerprint(args))
            if key in self.attempted_mutations:
                return False
            self.attempted_mutations.add(key)
            return True

    def is_continuation_read(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
        *,
        site_id: str | None = None,
    ) -> bool:
        """Return True if ``(tool_name, arguments)`` is an eligible sequential chunk read of a truncated file."""
        with self._lock:
            if not arguments or (cursor := _chunk_cursor(arguments)) is None:
                return False
            fkey = _file_identity_key(tool_name, arguments, site_id=site_id)
            if fkey is None or self._next_chunks.get(fkey) != cursor:
                return False
            per_file = self.chunked_read_continuations.get(fkey, 0)
            if per_file >= self.profile.max_chunk_continuations_per_file:
                return False
            return self.total_chunk_continuations < self.profile.max_chunk_continuations_per_turn

    @property
    def truncated_files(self) -> set[str]:
        """Files with an outstanding continuation cursor."""
        with self._lock:
            return set(self._next_chunks)

    def check_hard_ceilings(
        self,
        *,
        calls: int = 0,
        wall_elapsed_s: float = 0.0,
        tool_elapsed_s: float = 0.0,
    ) -> str | None:
        """Unconditional hard-ceiling check; returns stop reason token or None."""
        with self._lock:
            if self.breaker_tripped is not None:
                return self.breaker_tripped
            if self.total_attempts >= self.max_total_attempts:
                return "hard_ceiling"
            if calls >= self.hard_max_calls:
                return "call_budget"
            if not math.isfinite(wall_elapsed_s) or not math.isfinite(tool_elapsed_s):
                return "time_budget"
            if self.hard_max_wall_seconds is not None and wall_elapsed_s >= self.hard_max_wall_seconds:
                return "time_budget"
            if self.hard_max_tool_seconds is not None and tool_elapsed_s >= self.hard_max_tool_seconds:
                return "time_budget"
            return None

    def _advance_phase(self, target_phase: str) -> bool:
        if _PHASE_RANK.get(target_phase, -1) <= _PHASE_RANK.get(self.phase, -1):
            return False
        self.phase = target_phase
        if (
            "recovery_retries" not in self.override_locks
            and self.profile.ext_recovery_retries > 0
            and self.effective_max_recovery_retries < self.hard_max_recovery_retries
        ):
            self.effective_max_recovery_retries = min(
                self.hard_max_recovery_retries,
                self.effective_max_recovery_retries + self.profile.ext_recovery_retries,
            )
        return True

    def _can_recover_error(
        self,
        tool_name: str,
        canonical_args: str,
        error_class: str | None,
        *,
        is_read_only: bool,
        using_preview_bonus: bool,
    ) -> tuple[bool, bool]:
        if using_preview_bonus or not error_class or self.breaker_tripped is not None:
            return False, False
        if self.recovery_retries_used >= self.effective_max_recovery_retries:
            return False, False

        sig = (tool_name, canonical_args, error_class)
        prev_count = self.error_signatures.get(sig, 0)

        # Legacy SiteRequired bootstrap compatibility: allows repeated SiteRequired up to recovery cap.
        if error_class == "SiteRequired":
            return True, False

        if error_class in CORE_RECOVERY_ERROR_CLASSES or error_class in SOFT_RECOVERY_ERROR_CLASSES:
            return prev_count == 0, False

        if error_class in TRANSIENT_READ_ERROR_CLASSES and is_read_only:
            return prev_count == 0, True

        return False, False

    def _detect_oscillation(self) -> tuple[int, str]:
        """Return ``(cycle_count, pattern_desc)`` for trailing failing/empty 2-tool A-B oscillation."""
        if len(self.recent_window) < 4:
            return 0, ""
        tail = list(self.recent_window)
        # Check trailing 5 entries for entering cycle 3: A, B, A, B, A (all failing/empty, A != B)
        if len(tail) >= 5:
            w5 = tail[-5:]
            if all((not ok or empty) for _, _, ok, empty in w5):
                keys5 = [(t, tgt) for t, tgt, _, _ in w5]
                if (
                    keys5[0] != keys5[1]
                    and keys5[0] == keys5[2] == keys5[4]
                    and keys5[1] == keys5[3]
                ):
                    return 3, f"{keys5[0][0]} ↔ {keys5[1][0]}"
        # Check trailing 4 entries for cycle 2: A, B, A, B (all failing/empty, A != B)
        w4 = tail[-4:]
        if all((not ok or empty) for _, _, ok, empty in w4):
            keys4 = [(t, tgt) for t, tgt, _, _ in w4]
            if keys4[0] != keys4[1] and keys4[0] == keys4[2] and keys4[1] == keys4[3]:
                return 2, f"{keys4[0][0]} ↔ {keys4[1][0]}"
        return 0, ""

    def record_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        ok: bool,
        error_class: str | None = None,
        is_empty: bool = False,
        data: Mapping[str, Any] | None = None,
        site_id: str | None = None,
        is_read_only: bool | None = None,
        is_mutating: bool = False,
        using_preview_bonus: bool = False,
        wall_elapsed_s: float = 0.0,
        tool_elapsed_s: float = 0.0,
        record_attempt: bool = True,
        is_cache_hit: bool = False,
    ) -> CallDecision:
        """Observe one completed tool invocation and return recovery/progress/breaker guidance."""
        with self._lock:
            return self._record_call_locked(
                tool_name,
                arguments,
                ok=ok,
                error_class=error_class,
                is_empty=is_empty,
                data=data,
                site_id=site_id,
                is_read_only=is_read_only,
                is_mutating=is_mutating,
                using_preview_bonus=using_preview_bonus,
                wall_elapsed_s=wall_elapsed_s,
                tool_elapsed_s=tool_elapsed_s,
                record_attempt=record_attempt,
                is_cache_hit=is_cache_hit,
            )

    def _record_call_locked(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        ok: bool,
        error_class: str | None = None,
        is_empty: bool = False,
        data: Mapping[str, Any] | None = None,
        site_id: str | None = None,
        is_read_only: bool | None = None,
        is_mutating: bool = False,
        using_preview_bonus: bool = False,
        wall_elapsed_s: float = 0.0,
        tool_elapsed_s: float = 0.0,
        record_attempt: bool = True,
        is_cache_hit: bool = False,
    ) -> CallDecision:
        if record_attempt:
            self.total_attempts += 1

        args = dict(arguments) if isinstance(arguments, Mapping) else {}
        payload = data if isinstance(data, Mapping) else {}
        site = args.get("site_id") or payload.get("site_id") or site_id
        if isinstance(site, str) and site.strip():
            args["site_id"] = site.strip().lower()
        canon = _fingerprint(args)
        is_verification = tool_name in self._verification_tools or tool_name in _MISSION_TOOLS
        # A fork can return a new plan ID. A verification must answer for the requested plan.
        raw_plan = payload.get("plan_id") or args.get("plan_id")
        if is_verification and args.get("plan_id"):
            raw_plan = args["plan_id"]
        clean_plan = raw_plan.strip().lower() if isinstance(raw_plan, str) and raw_plan.strip() else None
        previous_revision = self._plan_revisions.get(clean_plan) if clean_plan else None
        work_sha = str(payload.get("work_sha256") or "").strip().lower()
        if not re.fullmatch(r"[a-f0-9]{64}", work_sha):
            work_sha = ""
        detected_blocker = _detect_non_retryable_check_blocker(tool_name, payload) if ok else None

        resolved_read_only = not is_mutating and (
            bool(is_read_only)
            if is_read_only is not None
            else tool_name in self._read_only_tools
        )

        # Track chunked read continuation before recording new truncation state
        fkey = _file_identity_key(tool_name, args, site_id=site_id)
        is_continuation = False
        fresh_chunk = ok and not is_cache_hit and fkey is not None
        if fresh_chunk and self.is_continuation_read(tool_name, args, site_id=site_id):
            is_continuation = True
            self.chunked_read_continuations[fkey] = self.chunked_read_continuations.get(fkey, 0) + 1
            self.total_chunk_continuations += 1

        if fresh_chunk:
            self._next_chunks.pop(fkey, None)
            cursor = _chunk_cursor(payload, next_chunk=True)
            if cursor and payload.get("truncated") is not False:
                # Only a strictly forward cursor issued by this file's last response qualifies.
                current = args.get(cursor[0], 0)
                if type(current) is int and cursor[1] > current:
                    self._next_chunks[fkey] = cursor

        fp = (tool_name, canon)
        fp_count = self.call_fingerprints.get(fp, 0) + 1
        self.call_fingerprints[fp] = fp_count

        counted_as_recovery = False
        is_transient_retry = False
        strategy_hint = ""
        phase_advanced = False

        if not ok:
            # A per-call timeout can also be the turn's last millisecond.
            # Charge that attempt normally when no recovery can run.
            if self.check_hard_ceilings(
                wall_elapsed_s=wall_elapsed_s, tool_elapsed_s=tool_elapsed_s
            ) is None:
                counted_as_recovery, is_transient_retry = self._can_recover_error(
                    tool_name,
                    canon,
                    error_class,
                    is_read_only=resolved_read_only,
                    using_preview_bonus=using_preview_bonus,
                )
            if counted_as_recovery:
                self.recovery_retries_used += 1
            err_token = str(error_class or "ToolFailed")
            if err_token != "SiteRequired":
                self._only_site_required_failures = False
            sig = (tool_name, canon, err_token)
            sig_count = self.error_signatures.get(sig, 0) + 1
            self.error_signatures[sig] = sig_count
            if sig_count == 2 and err_token != "SiteRequired":
                strategy_hint = (
                    f"Strategiskifte: {tool_name} misslyckades igen med samma argument ({err_token}). "
                    "Upprepa inte samma anrop — ändra argumenten eller byt verktyg."
                )
            elif is_transient_retry:
                strategy_hint = (
                    f"Tillfälligt läsfel ({err_token}) i {tool_name}. "
                    "Du kan göra ett nytt försök eller använda alternativ inspektion."
                )
        else:
            # Phase transitions and per-plan lifecycle tracking on successful calls
            is_dry_run = payload.get("dry_run") is True or args.get("dry_run") is True
            if tool_name in self._workspace_open_tools:
                self.workspace_opened = True
                if clean_plan:
                    self.opened_plans.add(clean_plan)
                phase_advanced = self._advance_phase("workspace_open") or phase_advanced
            elif (is_mutating or tool_name in self._authoring_tools) and not is_dry_run:
                if not self.workspace_mutated:
                    self.distinct_successful_tools_before_authoring = len(
                        self.distinct_successful_tools - {tool_name}
                    )
                self.workspace_mutated = True
                if clean_plan:
                    self.opened_plans.add(clean_plan)
                    self.mutated_plans.add(clean_plan)
                    self._plan_revisions[clean_plan] = f"sha:{work_sha}" if work_sha else canon
                    for key in list(self._next_chunks):
                        if f"|workspace|{clean_plan}|" in key:
                            del self._next_chunks[key]
                    was_verified = clean_plan in self.verified_plans
                    self.verified_plans.discard(clean_plan)
                    self.mission_verified_plans.discard(clean_plan)
                    if was_verified:
                        self.authored_milestone_plans.discard(clean_plan)
                self.verification_completed = False
                phase_advanced = self._advance_phase("authoring") or phase_advanced
            elif is_verification:
                result_plan = str(payload.get("plan_id") or "").strip().lower()
                stale = bool(result_plan and result_plan != clean_plan) or bool(
                    work_sha and previous_revision and previous_revision.startswith("sha:")
                    and previous_revision != f"sha:{work_sha}"
                )
                if detected_blocker or is_empty or is_dry_run or stale or verification_failed(tool_name, payload):
                    ok = False
                    error_class = error_class or "VerificationFailed"
                    if stale:
                        strategy_hint = "Kontrollen gäller en annan arbetsyta eller version. Kontrollera aktuell arbetsyta igen."
                    elif not detected_blocker:
                        # Keep provider text out of system hints and isolate repair caps by plan.
                        verdict = payload.get("verdict")
                        cause = verdict.get("failure_class") if isinstance(verdict, Mapping) else None
                        reason = cause or payload.get("reason") or payload.get("blocking_reasons") or payload.get("status")
                        fail_sig = (clean_plan, tool_name, _fingerprint({"cause": reason}))
                        rep_count = self.failure_signature_repairs.get(fail_sig, 0) + 1
                        self.failure_signature_repairs[fail_sig] = rep_count
                        if rep_count > 2 and self.breaker_tripped is None:
                            self.breaker_tripped = "repair_cap_reached"
                            self.breaker_detail = f"Två reparationsförsök för samma fel i {tool_name} har misslyckats."
                            strategy_hint = "Rapportera vad som blockerar verifieringen och vad som återstår."
                        else:
                            strategy_hint = (
                                f"Verifieringen i {tool_name} underkändes. "
                                "Kör wp_runtime_diagnose, korrigera orsaken och verifiera igen."
                            )
                else:
                    if clean_plan:
                        self.verified_plans.add(clean_plan)
                        if tool_name in _MISSION_TOOLS:
                            self.mission_verified_plans.add(clean_plan)
                    self.verification_completed = not self.unverified_plans
                    phase_advanced = self._advance_phase("verification")

        if is_verification and not ok:
            self.verification_failures += 1
            if clean_plan:
                self.verified_plans.discard(clean_plan)
                self.mission_verified_plans.discard(clean_plan)
            self.verification_completed = False

        revision = self._plan_revisions.get(clean_plan) if clean_plan else None
        target_key = _progress_key(args, payload, revision)

        # Progress and stagnation tracking
        progress_key = f"{tool_name}|{target_key}"
        counted_as_progress = False
        is_duplicate = False
        if detected_blocker:
            self.non_retryable_blocker = detected_blocker
            work_sha = str(payload.get("work_sha256") or "").strip().lower()[:16]
            chk_key = f"{progress_key}|{work_sha}"
            already_blocked = chk_key in self.blocked_check_keys
            self.blocked_check_keys.add(chk_key)
            if not strategy_hint:
                strategy_hint = (
                    "Icke-återförsökningsbar värdspärr (checks_incomplete): obligatoriska host-kontroller "
                    "saknas på servern. Kör inte om wp_workspace_run_checks på oförändrad arbetsyta — "
                    "sammanfatta nuläget och vad som saknas på servern."
                )
            if already_blocked:
                is_duplicate = True
                self.calls_since_last_progress += 1
                self.consecutive_fail_or_empty += 1
            else:
                self.calls_since_last_progress += 1

        if is_cache_hit:
            self.cache_hits += 1
            self.cached_hit_counts[fp] = self.cached_hit_counts.get(fp, 0) + 1
        elif ok:
            self.cached_hit_counts.pop(fp, None)

        if ok and not is_empty and not detected_blocker:
            self._only_site_required_failures = False
            self.consecutive_fail_or_empty = 0
            if progress_key not in self.unique_progress_keys:
                self.unique_progress_keys.add(progress_key)
                self.distinct_successful_tools.add(tool_name)
                self.progress_since_last_extension += 1
                self.progress_since_time_extension += 1
                self.calls_since_last_progress = 0
                counted_as_progress = True
            else:
                is_duplicate = True
                self.calls_since_last_progress += 1
                if fp_count == 2:
                    strategy_hint = (
                        f"Redan hämtat: {tool_name} kördes redan med samma argument i denna vända. "
                        "Använd redan hämtad data istället för att upprepa samma anrop."
                    )
        elif not detected_blocker:
            self.calls_since_last_progress += 1
            self.consecutive_fail_or_empty += 1
            if ok and is_empty:
                self._only_site_required_failures = False

        if is_duplicate:
            self.duplicate_count += 1
        if counted_as_progress:
            self._repeated_reads = 0
        # Verification may be polled while a mission waits for evidence. Its own
        # repair cap and hard budgets apply, without granting fresh progress.
        elif is_duplicate and resolved_read_only and not is_cache_hit and not is_verification:
            self._repeated_reads += 1

        # A successful A-B-A-B replay can stall just as surely as a cycle of empty results.
        self.recent_window.append((tool_name, target_key, ok, is_empty or is_duplicate))

        # Anti-loop / oscillation / stagnation circuit breakers
        # Skip legacy pure SiteRequired bootstrap (0 successful tools + only SiteRequired failures)
        # so legacy SiteRequired recovery tests run to their exact base call cap.
        legacy_site_required_bootstrap = (
            not self.distinct_successful_tools
            and self._only_site_required_failures
            and (not ok and error_class == "SiteRequired")
        )

        if self.breaker_tripped is None and not legacy_site_required_bootstrap:
            if self._repeated_reads >= 3:
                self.breaker_tripped = "anti_loop"
                self.breaker_detail = "Tre upprepade läsningar utan nya resultat"
            elif self._repeated_reads == 2 and not strategy_hint:
                strategy_hint = "Byt mål eller metod. De senaste läsningarna har inte gett nya resultat."

            if not ok:
                err_token = str(error_class or "ToolFailed")
                sig_count = self.error_signatures.get((tool_name, canon, err_token), 0)
                is_recoverable_err = (
                    err_token in CORE_RECOVERY_ERROR_CLASSES
                    or err_token in SOFT_RECOVERY_ERROR_CLASSES
                    or (err_token in TRANSIENT_READ_ERROR_CLASSES and resolved_read_only)
                )
                repeat_limit = (
                    3
                    if is_recoverable_err
                    else max(2, int(self.profile.non_recoverable_repeat_threshold or 2))
                )
                if sig_count >= repeat_limit:
                    self.breaker_tripped = "anti_loop"
                    self.breaker_detail = f"Upprepat misslyckat anrop: {tool_name} ({err_token}) x{sig_count}"

            if self.breaker_tripped is None:
                osc_cycles, osc_desc = self._detect_oscillation()
                if osc_cycles >= 3:
                    self.breaker_tripped = "anti_loop"
                    self.breaker_detail = f"Oscillerande verktygsloop upptäckt ({osc_desc})"
                elif osc_cycles == 2 and not strategy_hint:
                    strategy_hint = (
                        f"Strategiskifte: anropen växlar utan framsteg ({osc_desc}). "
                        "Bryt mönstret med en annan metod eller sammanfatta det som saknas."
                    )

            if self.breaker_tripped is None and self.consecutive_fail_or_empty >= 5:
                self.breaker_tripped = "stagnation"
                self.breaker_detail = f"{self.consecutive_fail_or_empty} raka anrop utan nytt framsteg"
            elif self.breaker_tripped is None and self.consecutive_fail_or_empty == 3 and not strategy_hint:
                strategy_hint = (
                    "Strategiskifte: flera verktygsanrop i rad gav fel eller tomt resultat. "
                    "Byt strategi eller sammanfatta tydligt vad som blockerar."
                )

        breaker_reason = self.check_hard_ceilings(
            wall_elapsed_s=wall_elapsed_s, tool_elapsed_s=tool_elapsed_s
        )
        allow_continue = breaker_reason is None

        return CallDecision(
            allow_continue=allow_continue,
            breaker_reason=breaker_reason,
            strategy_hint=strategy_hint,
            counted_as_recovery=counted_as_recovery,
            counted_as_progress=counted_as_progress,
            is_continuation_chunk=is_continuation,
            is_duplicate=is_duplicate,
            phase_advanced=phase_advanced,
            is_transient_retry=is_transient_retry,
            non_retryable_blocker=detected_blocker,
        )

    def _dimension_at_ceiling(self, dim: str) -> bool:
        pairs: dict[str, tuple[int | float | None, int | float | None]] = {
            "calls": (self.effective_max_calls, self.hard_max_calls),
            "reads": (self.effective_max_reads, self.hard_max_reads),
            "searches": (self.effective_max_searches, self.hard_max_searches),
            "web_searches": (self.effective_max_web_searches, self.hard_max_web_searches),
            "web_fetches": (self.effective_max_web_fetches, self.hard_max_web_fetches),
            "web_seconds": (self.effective_max_web_seconds, self.hard_max_web_seconds),
            "tool_seconds": (self.effective_max_tool_seconds, self.hard_max_tool_seconds),
            "wall_seconds": (self.effective_max_wall_seconds, self.hard_max_wall_seconds),
            "total_bytes": (self.effective_max_total_bytes, self.hard_max_total_bytes),
        }
        eff, hard = pairs.get(dim, (None, None))
        if eff is None or hard is None:
            return True
        return eff >= hard

    def _select_milestone(self, *, wall_elapsed_s: float, trigger_dim: str = "calls") -> str | None:
        if self.profile_name in {"wp_file", "wp_file_pre_clarify"}:
            if (
                self.workspace_opened
                and not self.workspace_mutated
                and len(self.distinct_successful_tools) >= 2
                and "workspace_opened" not in self.earned_milestones
            ):
                return "workspace_opened"
            unverified = self.unverified_plans
            unclaimed_unverified = unverified - self.authored_milestone_plans
            if (
                self.workspace_mutated
                and not self.verification_completed
                and self.distinct_successful_tools_before_authoring >= 2
                and "authored_needs_verify" not in self.earned_milestones
            ):
                return "authored_needs_verify"
            if (
                unclaimed_unverified
                and self.distinct_successful_tools_before_authoring >= 2
            ):
                if len(self.opened_plans) >= 2 or bool(self.verified_plans):
                    return "multi_variant_in_progress"
                return "authored_needs_verify"
            if (
                trigger_dim in {"tool_seconds", "wall_seconds"}
                and bool(self.opened_plans)
                and self.progress_since_time_extension >= 2
                and len(self.distinct_successful_tools) >= 2
                and (not self.workspace_mutated or self.distinct_successful_tools_before_authoring >= 2)
            ):
                return "multi_variant_in_progress" if len(self.opened_plans) >= 2 else "multi_step_discovery"
            if (
                trigger_dim in {"reads", "searches", "total_bytes"}
                and self.calls_since_last_progress == 0
                and self.consecutive_fail_or_empty == 0
                and (
                    self.progress_since_last_extension >= 2
                    or (self.extensions_used > 0 and self.progress_since_last_extension >= 1)
                )
            ):
                return "multi_step_discovery"
            if self.progress_since_last_extension >= min(3, max(1, int(self.profile.ext_calls or 1))):
                return "multi_step_discovery"
            return None

        # wp_drift / fast_read / non_wp_read
        if self.progress_since_last_extension < 2 or self.calls_since_last_progress > 0:
            return None
        if self.hard_max_wall_seconds is not None and (self.hard_max_wall_seconds - wall_elapsed_s) < 10.0:
            return None
        if (
            self.effective_max_wall_seconds is not None
            and (self.effective_max_wall_seconds - wall_elapsed_s) < 10.0
            and self.effective_max_wall_seconds >= (self.hard_max_wall_seconds or self.effective_max_wall_seconds)
        ):
            return None
        return "sustained_progress"

    def maybe_extend(
        self,
        trigger: str,
        *,
        wall_elapsed_s: float = 0.0,
        tool_elapsed_s: float = 0.0,
    ) -> BudgetExtension | None:
        """Grant one bounded, progress-earned budget extension if all safety & milestone gates pass."""
        with self._lock:
            return self._maybe_extend_locked(
                trigger,
                wall_elapsed_s=wall_elapsed_s,
                tool_elapsed_s=tool_elapsed_s,
            )

    def _maybe_extend_locked(
        self,
        trigger: str,
        *,
        wall_elapsed_s: float = 0.0,
        tool_elapsed_s: float = 0.0,
    ) -> BudgetExtension | None:
        if not math.isfinite(wall_elapsed_s) or not math.isfinite(tool_elapsed_s):
            return None
        dim = _TRIGGER_TO_DIM.get(str(trigger or "").strip().lower(), str(trigger or "").strip().lower())
        if dim in self.override_locks:
            return None
        if self.breaker_tripped is not None:
            return None
        max_stale_calls = (
            3
            if (
                dim in {"tool_seconds", "wall_seconds"}
                and bool(self.unverified_plans)
                and self.consecutive_fail_or_empty < 3
            )
            else 2
        )
        if self.calls_since_last_progress >= max_stale_calls:
            return None
        if self.extensions_used >= self.max_extensions:
            return None
        if self.total_attempts >= self.max_total_attempts:
            return None
        if self._dimension_at_ceiling(dim):
            return None
        if self.hard_max_wall_seconds is not None and wall_elapsed_s >= self.hard_max_wall_seconds:
            return None
        if self.hard_max_tool_seconds is not None and tool_elapsed_s >= self.hard_max_tool_seconds:
            return None

        milestone = self._select_milestone(wall_elapsed_s=wall_elapsed_s, trigger_dim=dim)
        if milestone is None:
            return None
        # Keep WP file-loop web sub-budgets isolated unless a WP workspace/authoring phase is active.
        if (
            self.profile_name in {"wp_file", "wp_file_pre_clarify"}
            and dim in {"web_searches", "web_fetches", "web_seconds"}
            and not (self.workspace_opened or self.workspace_mutated)
        ):
            return None

        old_calls = self.effective_max_calls
        old_reads = self.effective_max_reads
        old_searches = self.effective_max_searches
        old_web_searches = self.effective_max_web_searches
        old_web_fetches = self.effective_max_web_fetches
        old_web_seconds = self.effective_max_web_seconds
        old_tool_s = self.effective_max_tool_seconds
        old_wall_s = self.effective_max_wall_seconds
        old_bytes = self.effective_max_total_bytes
        old_rec = self.effective_max_recovery_retries

        cfg = self.profile
        new_calls = int(
            _bump_int(old_calls, cfg.ext_calls, self.hard_max_calls, locked="calls" in self.override_locks)
            or old_calls
        )
        new_reads = _bump_int(
            old_reads, cfg.ext_reads, self.hard_max_reads, locked="reads" in self.override_locks
        )
        new_searches = _bump_int(
            old_searches, cfg.ext_searches, self.hard_max_searches, locked="searches" in self.override_locks
        )
        new_web_searches = _bump_int(
            old_web_searches,
            cfg.ext_web_searches,
            self.hard_max_web_searches,
            locked="web_searches" in self.override_locks,
        )
        new_web_fetches = _bump_int(
            old_web_fetches,
            cfg.ext_web_fetches,
            self.hard_max_web_fetches,
            locked="web_fetches" in self.override_locks,
        )
        new_web_seconds = _bump_float(
            old_web_seconds,
            cfg.ext_web_seconds,
            self.hard_max_web_seconds,
            locked="web_seconds" in self.override_locks,
        )
        new_tool_s = _bump_float(
            old_tool_s,
            cfg.ext_tool_seconds,
            self.hard_max_tool_seconds,
            locked="tool_seconds" in self.override_locks,
        )
        new_wall_s = _bump_float(
            old_wall_s,
            cfg.ext_wall_seconds,
            self.hard_max_wall_seconds,
            locked="wall_seconds" in self.override_locks,
        )
        new_bytes = _bump_int(
            old_bytes,
            cfg.ext_total_bytes,
            self.hard_max_total_bytes,
            locked="total_bytes" in self.override_locks,
        )
        new_rec = (
            int(
                _bump_int(
                    old_rec,
                    cfg.ext_recovery_retries,
                    self.hard_max_recovery_retries,
                    locked="recovery_retries" in self.override_locks,
                )
                or old_rec
            )
            if milestone in {"workspace_opened", "authored_needs_verify", "multi_variant_in_progress"}
            else old_rec
        )

        # Ensure the triggered dimension actually increased before committing any state change.
        changed = {
            "calls": new_calls > old_calls,
            "reads": (new_reads or 0) > (old_reads or 0),
            "searches": (new_searches or 0) > (old_searches or 0),
            "web_searches": (new_web_searches or 0) > (old_web_searches or 0),
            "web_fetches": (new_web_fetches or 0) > (old_web_fetches or 0),
            "web_seconds": (new_web_seconds or 0.0) > (old_web_seconds or 0.0),
            "tool_seconds": (new_tool_s or 0.0) > (old_tool_s or 0.0),
            "wall_seconds": (new_wall_s or 0.0) > (old_wall_s or 0.0),
            "total_bytes": (new_bytes or 0) > (old_bytes or 0),
        }
        if not changed.get(dim, False):
            return None

        self.effective_max_calls = new_calls
        self.effective_max_reads = new_reads
        self.effective_max_searches = new_searches
        self.effective_max_web_searches = new_web_searches
        self.effective_max_web_fetches = new_web_fetches
        self.effective_max_web_seconds = new_web_seconds
        self.effective_max_tool_seconds = new_tool_s
        self.effective_max_wall_seconds = new_wall_s
        self.effective_max_total_bytes = new_bytes
        self.effective_max_recovery_retries = new_rec

        self.extensions_used += 1
        self.progress_since_last_extension = 0
        if dim in {"tool_seconds", "wall_seconds"}:
            self.progress_since_time_extension = 0
        if milestone in {"authored_needs_verify", "multi_variant_in_progress"}:
            self.authored_milestone_plans.update(self.unverified_plans)
        if milestone in {"workspace_opened", "authored_needs_verify"}:
            self.earned_milestones.add(milestone)

        ext = BudgetExtension(
            index=self.extensions_used,
            trigger=dim,
            reason=milestone,
            phase=self.phase,
            old_max_calls=old_calls,
            new_max_calls=self.effective_max_calls,
            old_max_reads=old_reads,
            new_max_reads=self.effective_max_reads,
            old_max_searches=old_searches,
            new_max_searches=self.effective_max_searches,
            old_max_tool_seconds=old_tool_s,
            new_max_tool_seconds=self.effective_max_tool_seconds,
            old_max_wall_seconds=old_wall_s,
            new_max_wall_seconds=self.effective_max_wall_seconds,
            old_max_total_bytes=old_bytes,
            new_max_total_bytes=self.effective_max_total_bytes,
            old_max_recovery_retries=old_rec,
            new_max_recovery_retries=self.effective_max_recovery_retries,
        )
        self.extension_events.append(ext)
        return ext

    def record_semantic_signal(
        self,
        kind: str,
        *,
        detail: str = "",
    ) -> CallDecision:
        """Track semantic stalls (overlay_noop, css_zero_matches, visual_health_warning).

        Returns targeted strategy-shift hints and trips a bounded ``stagnation``
        breaker when the same semantic failure repeats ``semantic_stall_threshold``
        times (default 3), preserving all existing hard ceilings.
        """
        with self._lock:
            norm_kind = str(kind or "").strip().lower()
            if norm_kind not in _SEMANTIC_SIGNAL_HINTS:
                norm_kind = "semantic_stall"
            count = self.semantic_signals.get(norm_kind, 0) + 1
            self.semantic_signals[norm_kind] = count
            self.semantic_stall_history.append(norm_kind)
            self.calls_since_last_progress += 1

            threshold = max(2, int(self.profile.semantic_stall_threshold or 3))
            hint = _semantic_hint_for(norm_kind, detail)
            if count >= threshold and self.breaker_tripped is None:
                clean_detail = " ".join(str(detail or "").split())[:80]
                self.breaker_tripped = "stagnation"
                self.breaker_detail = (
                    f"Upprepat semantiskt fel: {norm_kind} x{count}"
                    + (f" ({clean_detail})" if clean_detail else "")
                )
                return CallDecision(
                    allow_continue=False,
                    breaker_reason=self.breaker_tripped,
                    strategy_hint=hint,
                    counted_as_progress=False,
                )
            return CallDecision(
                allow_continue=self.breaker_tripped is None,
                breaker_reason=self.breaker_tripped,
                strategy_hint=hint,
                counted_as_progress=False,
            )

    def snapshot_metrics(self) -> dict[str, Any]:
        """Return a zero-PII summary snapshot suitable for telemetry and ToolLoopResult."""
        with self._lock:
            return {
                "profile": self.profile_name,
                "phase": self.phase,
                "effective_max_calls": self.effective_max_calls,
                "hard_max_calls": self.hard_max_calls,
                "extensions_used": self.extensions_used,
                "extension_reasons": [ev.reason for ev in self.extension_events],
                "recovery_retries": self.recovery_retries_used,
                "breaker_tripped": self.breaker_tripped,
                "total_attempts": self.total_attempts,
                "unique_progress_count": len(self.unique_progress_keys),
                "semantic_signals": dict(self.semantic_signals),
                "duplicate_count": self.duplicate_count,
                "cache_hits": self.cache_hits,
                "calls_since_last_progress": self.calls_since_last_progress,
                "chunk_continuations": self.total_chunk_continuations,
                "verification_failures": self.verification_failures,
                "unverified_count": len(self.unverified_plans),
                "remaining_attempts": max(0, self.max_total_attempts - self.total_attempts),
                "mission_required_plans": sorted(
                    p for p in self.mission_required_plans if re.fullmatch(r"wr-[a-f0-9]{12}", p)
                ),
                "mission_verified_plans": sorted(
                    p for p in self.mission_verified_plans if re.fullmatch(r"wr-[a-f0-9]{12}", p)
                ),
            }


__all__ = [
    "BudgetExtension",
    "CORE_RECOVERY_ERROR_CLASSES",
    "CallDecision",
    "DEFAULT_AUTHORING_TOOLS",
    "DEFAULT_CHUNKED_READ_TOOLS",
    "DEFAULT_LOOP_PROFILES",
    "DEFAULT_TOOL_TIMEOUTS_SECONDS",
    "DEFAULT_VERIFICATION_TOOLS",
    "DEFAULT_WORKSPACE_OPEN_TOOLS",
    "DynamicLoopController",
    "LoopAdvice",
    "LoopProfileConfig",
    "PHASE_ORDER",
    "SOFT_RECOVERY_ERROR_CLASSES",
    "TRANSIENT_READ_ERROR_CLASSES",
    "get_loop_profile",
    "get_tool_timeout",
    "load_loop_profiles",
    "load_tool_timeouts",
]
