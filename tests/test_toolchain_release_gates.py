"""Automated CI Release Gates derived from ``docs/TOOLCHAIN_REVIEW_FRAMEWORK.md`` §6."""

from __future__ import annotations

import argparse
import importlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from ecom_ops import cli as ecom_cli
from ecom_ops.bot import chat_agent
from ecom_ops.bot.wp_turn import (
    _FAST_READ_TOOL_SCHEMAS,
    WpTurnState,
    resolve_native_tools,
)
from ecom_ops.research.tools import RESEARCH_TOOL_SCHEMAS
from ecom_ops.skill_loader import get_skill, list_skills
from ecom_ops.wp_ops import plugin_policy
from ecom_ops.wp_ops.tools import plugins as wp_plugins_tools
from ecom_ops.wp_ops.tools.guides import WP_DRIFT_TOOL_GUIDE, WP_TOOL_GUIDE
from ecom_ops.wp_ops.tools.loops import _WP_DRIFT_ALLOWED_TOOLS
from ecom_ops.wp_ops.tools.registry import (
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_CAPABILITIES,
    TOOL_REGISTRY,
    UNTRUSTED_OUTPUT_TOOLS,
    WORKSPACE_MUTATING_TOOLS,
    WP_TOOL_NAMES,
    WP_TOOL_SCHEMAS,
    export_openai_tools,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

_REMOVED_LEGACY_FE_TOOLS = frozenset(
    {
        "wp_deploy_production",
        "wp_rollback_file",
        "wp_request_production",
        "wp_apply_staging",
        "wp_verify_change",
    }
)
_REMOVED_SHADOW_TOOLS = frozenset(
    {
        "list_products",
        "show_product",
        "list_pages",
        "show_page",
        "show_site",
        "list_themes",
        "list_plugins",
    }
)


def _walk_schema_properties(schema: dict[str, Any], path: str) -> list[str]:
    """Return dotted paths for any schema property (including nested/items) lacking description."""
    missing: list[str] = []
    props = schema.get("properties")
    if isinstance(props, dict):
        for prop_name, prop_schema in props.items():
            prop_path = f"{path}.{prop_name}"
            if not isinstance(prop_schema, dict) or not str(prop_schema.get("description") or "").strip():
                missing.append(prop_path)
            if isinstance(prop_schema, dict):
                missing.extend(_walk_schema_properties(prop_schema, prop_path))
                items = prop_schema.get("items")
                if isinstance(items, dict):
                    missing.extend(_walk_schema_properties(items, f"{prop_path}[]"))
    return missing


def _make_wp_file_state() -> WpTurnState:
    return WpTurnState(
        wp_ops_context=None,
        has_wp_site_context=True,
        prior_active_review=None,
        explicit_site_id="mock-shop",
        site_id="mock-shop",
        is_new_page_request=False,
        site_switch=False,
        active_review_followup=False,
        has_vision_wp_intent=False,
        inbound_images=[],
        valid_images=[],
        auto_attached_images=False,
        active_wp_review_out=None,
        clarify_ctx_wp_code=False,
        clarify_ctx_wp_drift=False,
        has_wp_code_intent=True,
        has_wp_drift_intent=False,
        prompt_mode="chat_wp_file",
        default_profile_id="wp_tool_router",
    )


def test_release_gate_100_percent_parameter_descriptions() -> None:
    """P2 gate: every property across TOOL_REGISTRY, _FAST_READ_TOOL_SCHEMAS, and RESEARCH_TOOL_SCHEMAS has a non-empty description."""
    missing: list[str] = []

    assert len(TOOL_REGISTRY) == 119
    for name, spec in sorted(TOOL_REGISTRY.items()):
        missing.extend(_walk_schema_properties(spec.schema, f"TOOL_REGISTRY.{name}"))

    assert len(_FAST_READ_TOOL_SCHEMAS) == 4
    for schema in _FAST_READ_TOOL_SCHEMAS:
        name = str(schema.get("name") or "<unnamed>")
        params = schema.get("parameters")
        assert isinstance(params, dict), f"_FAST_READ_TOOL_SCHEMAS.{name} missing parameters dict"
        missing.extend(_walk_schema_properties(params, f"_FAST_READ_TOOL_SCHEMAS.{name}"))

    assert len(RESEARCH_TOOL_SCHEMAS) == 5
    for name, schema in sorted(RESEARCH_TOOL_SCHEMAS.items()):
        params = schema.get("parameters")
        assert isinstance(params, dict), f"RESEARCH_TOOL_SCHEMAS.{name} missing parameters dict"
        missing.extend(_walk_schema_properties(params, f"RESEARCH_TOOL_SCHEMAS.{name}"))

    assert missing == [], f"Schema properties missing non-empty description: {missing}"


def test_release_gate_zero_three_way_drift_in_drift_loop_and_shop_intel_guides() -> None:
    """P2/P3 gate: WP_TOOL_NAMES == WP_TOOL_SCHEMAS == WP_DRIFT_TOOL_GUIDE (18 tools) and shop_intel in WP_TOOL_GUIDE."""
    assert len(WP_TOOL_NAMES) == 18
    assert WP_TOOL_NAMES == set(WP_TOOL_SCHEMAS)
    assert _WP_DRIFT_ALLOWED_TOOLS == WP_TOOL_NAMES

    drift_guide_tools = set(re.findall(r"\b(?:wp|wc|web)_[a-z0-9_]+\b", WP_DRIFT_TOOL_GUIDE))
    assert drift_guide_tools == WP_TOOL_NAMES
    assert len(drift_guide_tools) == 18

    for tool_name in (
        "wp_shop_intel_run",
        "wp_shop_intel_status",
        "wp_shop_intel_query",
        "wp_shop_intel_security_audit",
    ):
        assert tool_name in WP_TOOL_GUIDE, f"{tool_name} missing from WP_TOOL_GUIDE"


def test_release_gate_p5_safety_invariants_and_llm_exposure() -> None:
    """P5 gate: read/write/parallel disjointness, untrusted_output flags, read_only_only filtering, and zero legacy fe-* tools."""
    assert PARALLEL_SAFE_TOOLS & WORKSPACE_MUTATING_TOOLS == set()
    assert READ_ONLY_TOOLS & WORKSPACE_MUTATING_TOOLS == set()

    for stateful_tool in ("wp_seo_audit", "wp_shop_intel_run"):
        assert stateful_tool not in PARALLEL_SAFE_TOOLS
        assert stateful_tool not in READ_ONLY_TOOLS
        assert TOOL_REGISTRY[stateful_tool].parallel_safe is False
        assert TOOL_REGISTRY[stateful_tool].read_only is False

    for untrusted_tool in (
        "wp_plugin_overview",
        "wp_component_intel",
        "wp_workspace_static_checks",
        "wp_workspace_run_checks",
    ):
        assert untrusted_tool in UNTRUSTED_OUTPUT_TOOLS
        assert TOOL_REGISTRY[untrusted_tool].untrusted_output is True

    assert all(spec.expose_to_llm for spec in TOOL_REGISTRY.values())
    assert _REMOVED_LEGACY_FE_TOOLS.isdisjoint(TOOL_REGISTRY)

    ro_exported = export_openai_tools(read_only_only=True)
    ro_names = {entry["name"] for entry in ro_exported}
    expected_ro_names = {
        spec.name for spec in TOOL_REGISTRY.values() if spec.read_only and spec.expose_to_llm
    }
    assert ro_names == expected_ro_names
    for name in ro_names:
        spec = TOOL_REGISTRY[name]
        assert spec.read_only is True
        assert spec.expose_to_llm is True

    all_exported = export_openai_tools()
    assert len(all_exported) == 119
    all_exported_names = {entry["name"] for entry in all_exported}
    assert _REMOVED_LEGACY_FE_TOOLS.isdisjoint(all_exported_names)
    assert _REMOVED_LEGACY_FE_TOOLS.isdisjoint(ro_names)


def test_release_gate_zero_shadow_tools_in_fast_read_loop() -> None:
    """Hard CI gate: zero shadow tools remain in _READ_LOOP_TOOLS or _FAST_READ_TOOL_SCHEMAS."""
    assert _REMOVED_SHADOW_TOOLS.isdisjoint(chat_agent._READ_LOOP_TOOLS)
    assert chat_agent._READ_LOOP_TOOLS == frozenset(
        {"lookup_order", "list_recent_orders", "list_posts", "show_post"}
    )
    assert len(_FAST_READ_TOOL_SCHEMAS) == 4
    schema_names = {str(schema.get("name") or "") for schema in _FAST_READ_TOOL_SCHEMAS}
    assert _REMOVED_SHADOW_TOOLS.isdisjoint(schema_names)
    assert schema_names == chat_agent._READ_LOOP_TOOLS


def test_release_gate_autoupdate_presets_parity_across_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2/P8 gate: AUTOUPDATE_PRESET_CHOICES & normalize_autoupdate_preset match across policy, tools, CLI, and dashboard."""
    expected_choices = plugin_policy.AUTOUPDATE_PRESET_CHOICES
    assert len(expected_choices) >= 5
    for choice in expected_choices:
        normalized = plugin_policy.normalize_autoupdate_preset(choice)
        assert normalized in plugin_policy.AUTOUPDATE_PRESETS
    assert plugin_policy.normalize_autoupdate_preset("disable_all") == "all_off"

    # 1. tools/plugins.py
    assert wp_plugins_tools.AUTOUPDATE_PRESET_CHOICES == expected_choices
    assert wp_plugins_tools.normalize_autoupdate_preset is plugin_policy.normalize_autoupdate_preset
    tool_enum = TOOL_REGISTRY["wp_plan_plugin_autoupdate"].schema["properties"]["preset"]["enum"]
    assert tuple(tool_enum) == expected_choices

    # 2. cli.py
    parser = ecom_cli.build_parser()
    root_sub = next(a for a in parser._subparsers._actions if isinstance(a, argparse._SubParsersAction))
    wp_parser = root_sub.choices["wp"]
    wp_sub = next(a for a in wp_parser._subparsers._actions if isinstance(a, argparse._SubParsersAction))
    autoupdate_parser = wp_sub.choices["plugins-autoupdate"]
    preset_action = next(a for a in autoupdate_parser._actions if "--preset" in a.option_strings)
    assert tuple(preset_action.choices or ()) == expected_choices

    # 3. infrastructure/dashboard/wp/plugins_routes.py
    dashboard_dir = str(REPO_ROOT / "infrastructure" / "dashboard")
    monkeypatch.syspath_prepend(dashboard_dir)
    plugins_routes = importlib.import_module("wp.plugins_routes")
    assert plugins_routes.AUTOUPDATE_PRESET_CHOICES == expected_choices
    assert plugins_routes.normalize_autoupdate_preset is plugin_policy.normalize_autoupdate_preset


def test_release_gate_focus_capabilities_scoping_shrinks_native_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3 gate: resolve_native_tools(..., focus_capabilities=['seo']) sharply reduces exported schemas vs None."""
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    state = _make_wp_file_state()

    full_tools = resolve_native_tools(state, focus_capabilities=None)
    seo_tools = resolve_native_tools(state, focus_capabilities=["seo"])

    assert full_tools is not None
    assert seo_tools is not None
    assert len(full_tools) == len(export_openai_tools())
    assert len(seo_tools) < len(full_tools) / 2
    assert len(json.dumps(seo_tools)) < len(json.dumps(full_tools)) / 2

    seo_names = {entry["name"] for entry in seo_tools}
    assert set(TOOL_CAPABILITIES["seo"]).issubset(seo_names)
    assert "wp_workspace_patch_file" not in seo_names
    assert "wp_plan_plugin_updates" not in seo_names


def test_release_gate_skill_loader_health_all_17_skills() -> None:
    """P6 gate: list_skills() discovers and get_skill() loads all 17/17 skills/*/SKILL.md cleanly."""
    skill_dirs = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_dirs) == 17
    assert "nordic-localization" in skill_dirs

    listed = list_skills()
    assert len(listed) == 17
    assert [item["name"] for item in listed] == skill_dirs

    for skill_name in skill_dirs:
        loaded = get_skill(skill_name)
        assert loaded["ok"] is True, f"Failed to load SKILL.md for {skill_name}: {loaded}"
        assert loaded["name"] == skill_name
        assert str(loaded.get("description") or "").strip(), f"{skill_name} missing description"
        assert str(loaded.get("version") or "").strip(), f"{skill_name} missing version"
        assert str(loaded.get("content") or "").strip(), f"{skill_name} empty content"
        assert loaded["total_chars"] > 0

        full = get_skill(skill_name, max_chars=None)
        assert full["ok"] is True
        assert full["truncated"] is False
        assert full["returned_chars"] == full["total_chars"]
