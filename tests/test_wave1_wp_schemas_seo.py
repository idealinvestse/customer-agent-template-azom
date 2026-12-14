"""Wave 1 regression tests for V1-1 (WP schemas & silent params), V1-4 (honest truncation & structured SEO errors), and V1-5 (hide dead fe-* tools & split wp_seo_link_package)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.bot.chat_agent import _build_system_prompt
from ecom_ops.research.models import SearchPolicyError
from ecom_ops.seo.service import SeoStudioService, TargetNotFound
from ecom_ops.shop_intel import (
    clear_shop_intel_config_cache,
    get_shop_intel_service,
    reset_shop_intel_service,
)
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.guides import WP_TOOL_GUIDE
from ecom_ops.wp_ops.tools.plugins import _scrub_nested
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS,
    FILE_TOOL_SCHEMAS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_CAPABILITIES,
    TOOL_REGISTRY,
    WP_TOOL_NAMES,
    export_openai_tools,
)
from ecom_ops.wp_ops.tools.seo import _scrub_obj

REPO_ROOT = Path(__file__).resolve().parents[1]
MOCK_REGISTRY = REPO_ROOT / "config" / "wp_sites.mock.yaml"

_REMOVED_FE_TOOLS = frozenset(
    {
        "wp_apply_staging",
        "wp_request_production",
        "wp_deploy_production",
        "wp_verify_change",
        "wp_rollback_file",
    }
)


def _walk_schema_properties(schema: dict[str, Any], path: str) -> list[str]:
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


def _make_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WpAgentTools:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    reset_shop_intel_service()
    clear_shop_intel_config_cache()
    svc = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    return WpAgentTools(service=svc)


# --------------------------------------------------------------------------- #
# V1-1: 100% parameter descriptions & silent-parameter fixes
# --------------------------------------------------------------------------- #


def test_v1_1_all_wp_tool_properties_have_descriptions() -> None:
    missing: list[str] = []
    for name, spec in sorted(TOOL_REGISTRY.items()):
        missing.extend(_walk_schema_properties(spec.schema, name))
    assert missing == [], f"Properties missing description: {missing}"


def test_v1_1_shop_intel_query_respects_max_chars_without_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)
    get_shop_intel_service(data_dir=tmp_path).run_learning("mock-shop", actor="jonatan", mode="full")

    full_res = tools.execute(
        "wp_shop_intel_query",
        {"site_id": "mock-shop"},
        actor="jonatan",
    )
    assert full_res.data["ok"] is True
    assert full_res.data["total"] >= 1
    assert full_res.data["returned"] == len(full_res.data["facts"])

    capped = tools.execute(
        "wp_shop_intel_query",
        {"site_id": "mock-shop", "max_chars": 260},
        actor="jonatan",
    )
    assert capped.data["ok"] is True
    serialized_knowledge = json.dumps(
        {"facts": capped.data["facts"], "dossier": capped.data["dossier"]},
        ensure_ascii=False,
    )
    assert len(serialized_knowledge) <= 260
    assert capped.data["truncated"] is True
    assert capped.data["total"] == full_res.data["total"]
    assert capped.data["returned"] == len(capped.data["facts"])
    assert capped.data["returned"] < capped.data["total"]


def test_v1_1_seo_audit_forwards_market_to_gsc_deep_crawl_and_reports_parity_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)
    seen_calls: list[tuple[str, str]] = []

    orig_gsc = SeoStudioService.get_gsc_quick_wins
    orig_crawl = SeoStudioService.run_deep_crawl

    def spy_gsc(self, site_id: str, **kwargs: Any) -> dict[str, Any]:
        seen_calls.append(("gsc", str(kwargs.get("market"))))
        return orig_gsc(self, site_id, **kwargs)

    def spy_crawl(self, site_id: str, **kwargs: Any) -> dict[str, Any]:
        seen_calls.append(("deep_crawl", str(kwargs.get("market"))))
        return orig_crawl(self, site_id, **kwargs)

    monkeypatch.setattr(SeoStudioService, "get_gsc_quick_wins", spy_gsc)
    monkeypatch.setattr(SeoStudioService, "run_deep_crawl", spy_crawl)

    gsc_res = tools.execute(
        "wp_seo_audit",
        {"site_id": "mock-shop", "scope": "gsc", "market": "dk"},
        actor="jonatan",
    )
    assert gsc_res.data["ok"] is True
    assert gsc_res.data["market"] == "dk"

    crawl_res = tools.execute(
        "wp_seo_audit",
        {"site_id": "mock-shop", "scope": "deep_crawl", "market": "se", "max_pages": 3},
        actor="jonatan",
    )
    assert crawl_res.data["ok"] is True
    assert crawl_res.data["market"] == "se"
    assert ("gsc", "dk") in seen_calls
    assert ("deep_crawl", "se") in seen_calls

    parity_res = tools.execute(
        "wp_seo_audit",
        {"site_id": "mock-shop", "scope": "parity", "market": "se"},
        actor="jonatan",
    )
    assert parity_res.data["ok"] is True
    assert parity_res.data["market"] == "all_nordic"
    assert parity_res.data["market_scope"] == "all_nordic"
    assert parity_res.data["requested_market"] == "se"
    assert parity_res.data["ignored_fields"] == ["market"]
    assert "note" in parity_res.data


def test_v1_1_plan_plugin_autoupdate_rejects_preset_conflict_with_changes_and_keeps_custom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    conflict = tools.execute(
        "wp_plan_plugin_autoupdate",
        {
            "site_id": "mock-staging",
            "preset": "security_only",
            "changes": [{"plugin_file": "wordpress-seo/wp-seo.php", "enabled": True}],
        },
        actor="oscar",
    )
    assert conflict.data["ok"] is False
    assert conflict.data["error_class"] == "InvalidToolArguments"
    assert "custom" in conflict.data["hint"]

    custom_ok = tools.execute(
        "wp_plan_plugin_autoupdate",
        {
            "site_id": "mock-staging",
            "preset": "custom",
            "changes": [{"plugin_file": "wordpress-seo/wp-seo.php", "enabled": True}],
        },
        actor="oscar",
    )
    assert custom_ok.data["ok"] is True
    assert custom_ok.data["plan"]["preset"] == "custom"

    omitted_preset_ok = tools.execute(
        "wp_plan_plugin_autoupdate",
        {
            "site_id": "mock-staging",
            "changes": [{"plugin_file": "wordpress-seo/wp-seo.php", "enabled": True}],
        },
        actor="oscar",
    )
    assert omitted_preset_ok.data["ok"] is True
    assert omitted_preset_ok.data["plan"]["preset"] == "custom"


# --------------------------------------------------------------------------- #
# V1-4: Honest truncation & structured SEO errors
# --------------------------------------------------------------------------- #


def test_v1_4_scrub_and_list_tools_report_honest_truncation_and_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    # _scrub_obj (seo.py) & _scrub_nested (plugins.py) set truncated=True when clipping
    seo_clipped = _scrub_obj(tools, None, {"items": list(range(30)), "text": "x" * 300})
    assert len(seo_clipped["items"]) == 25
    assert seo_clipped["truncated"] is True

    seo_deep = _scrub_obj(tools, None, {"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}})
    assert seo_deep["truncated"] is True

    plug_clipped = _scrub_nested(tools, None, {"items": list(range(45))})
    assert len(plug_clipped["items"]) == 40
    assert plug_clipped["truncated"] is True

    # wp_plugin_inventory & wp_mu_plugins_and_dropins
    inv = tools.execute("wp_plugin_inventory", {"site_id": "mock-staging"}, actor="jonatan")
    assert inv.data["ok"] is True
    assert inv.data["total"] == len(inv.data["plugins"])
    assert inv.data["returned"] == len(inv.data["plugins"])
    assert inv.data["truncated"] is False

    mu = tools.execute("wp_mu_plugins_and_dropins", {"site_id": "mock-staging"}, actor="jonatan")
    assert mu.data["ok"] is True
    assert mu.data["total"] == len(mu.data["mu_plugins"]) + len(mu.data["dropins"])
    assert mu.data["returned"] == mu.data["total"]
    assert mu.data["truncated"] is False

    # Oversized inventory marks truncated=True with total > returned
    from ecom_ops.wp_ops.models import WpOpsResult

    monkeypatch.setattr(
        tools.service,
        "plugin_inventory",
        lambda *_a, **_kw: WpOpsResult(
            True,
            "ok",
            {
                "wp_version": "6.7",
                "php_version": "8.3",
                "plugins": [{"slug": f"p-{i}", "plugin_file": f"p-{i}/p.php", "name": f"P {i}"} for i in range(130)],
                "mu_plugins": [],
                "dropins": [],
            },
        ),
    )
    inv_clipped = tools.execute("wp_plugin_inventory", {"site_id": "mock-staging"}, actor="jonatan")
    assert inv_clipped.data["ok"] is True
    assert inv_clipped.data["total"] == 130
    assert inv_clipped.data["returned"] == 120
    assert inv_clipped.data["truncated"] is True

    # wp_list_translations
    monkeypatch.setattr(
        tools.service,
        "bridge_translations",
        lambda *_a, **_kw: WpOpsResult(
            True,
            "ok",
            {
                "translations": {
                    "provider": "polylang",
                    "default_lang": "sv",
                    "languages": [{"code": f"l{i}", "name": f"Lang {i}", "locale": "sv_SE", "active": True} for i in range(25)],
                    "post_id": 1,
                    "translations": {},
                }
            },
        ),
    )
    tr_res = tools.execute("wp_list_translations", {"site_id": "mock-staging", "post_id": 1}, actor="jonatan")
    assert tr_res.data["ok"] is True
    assert tr_res.data["total"] == 25
    assert tr_res.data["returned"] == 20
    assert tr_res.data["truncated"] is True

    # wp_shop_intel_security_audit with limit=1 reports total > returned and truncated=True
    si = get_shop_intel_service(data_dir=tmp_path)
    si.run_learning("mock-shop", actor="jonatan", mode="full")
    sec_full = tools.execute("wp_shop_intel_security_audit", {"site_id": "mock-shop", "limit": 50}, actor="jonatan")
    if sec_full.data["total"] >= 2:
        sec_one = tools.execute("wp_shop_intel_security_audit", {"site_id": "mock-shop", "limit": 1}, actor="jonatan")
        assert sec_one.data["returned"] == 1
        assert sec_one.data["total"] == sec_full.data["total"]
        assert sec_one.data["truncated"] is True


def test_v1_4_seo_tools_return_structured_errors_with_hint_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    monkeypatch.setattr(
        SeoStudioService,
        "vet_link_vendors",
        lambda *_a, **_kw: (_ for _ in ()).throw(SearchPolicyError("Blocked private host")),
    )
    blocked = tools.execute("wp_seo_list_vendors", {"site_id": "mock-shop", "market": "no"}, actor="jonatan")
    assert blocked.data["ok"] is False
    assert blocked.data["error_class"] == "SeoSearchPolicyBlocked"
    assert blocked.data["hint"]
    assert blocked.data["recovery_tool"] == "wp_seo_list_vendors"

    monkeypatch.setattr(
        SeoStudioService,
        "propose_fix",
        lambda *_a, **_kw: (_ for _ in ()).throw(TargetNotFound("Product 999 not found")),
    )
    not_found = tools.execute(
        "wp_seo_plan_meta",
        {
            "site_id": "mock-shop",
            "fix_type": "seo_meta",
            "target_type": "product",
            "target_id": 999,
            "proposed": {"meta_title": "Test"},
        },
        actor="jonatan",
    )
    assert not_found.data["ok"] is False
    assert not_found.data["error_class"] == "TargetNotFound"
    assert not_found.data["hint"]
    assert not_found.data["recovery_tool"] == "wp_list_products"

    monkeypatch.setattr(
        SeoStudioService,
        "run_audit",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    audit_fail = tools.execute("wp_seo_audit", {"site_id": "mock-shop"}, actor="jonatan")
    assert audit_fail.data["ok"] is False
    assert audit_fail.data["error_class"] == "SeoAuditFailed"
    assert audit_fail.data["hint"]
    assert audit_fail.data["recovery_tool"] == "wp_bridge_health"


# --------------------------------------------------------------------------- #
# V1-5: Remove dead fe-* tools completely & split wp_seo_link_package
# --------------------------------------------------------------------------- #


def test_v1_5_removed_fe_tools_absent_from_registry_and_openai_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exported_all = {entry["name"] for entry in export_openai_tools()}
    exported_named = {
        entry["name"] for entry in export_openai_tools(sorted(ALL_FILE_TOOLS | WP_TOOL_NAMES))
    }
    assert _REMOVED_FE_TOOLS.isdisjoint(TOOL_REGISTRY)
    assert _REMOVED_FE_TOOLS.isdisjoint(ALL_FILE_TOOLS)
    assert _REMOVED_FE_TOOLS.isdisjoint(FILE_TOOL_SCHEMAS)
    assert _REMOVED_FE_TOOLS.isdisjoint(exported_all)
    assert _REMOVED_FE_TOOLS.isdisjoint(exported_named)
    assert len(TOOL_REGISTRY) == 119
    assert len(exported_all) == 119
    assert exported_all == set(TOOL_REGISTRY)
    assert exported_named == set(TOOL_REGISTRY)
    assert all(spec.expose_to_llm for spec in TOOL_REGISTRY.values())

    for removed_name in _REMOVED_FE_TOOLS:
        assert re.search(rf"(?<!\w){re.escape(removed_name)}(?!\w)", WP_TOOL_GUIDE) is None

    for new_seo_name in (
        "wp_seo_list_vendors",
        "wp_seo_verify_link_package",
        "wp_seo_anchor_mix",
    ):
        assert new_seo_name in WP_TOOL_GUIDE

    assert len(WP_TOOL_GUIDE) <= 7000
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    prompt_with_web, _ = _build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(prompt_with_web) < 12986


def test_v1_5_split_seo_read_primitives_work_and_are_read_only_parallel_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _make_tools(tmp_path, monkeypatch)

    new_tools = {
        "wp_seo_list_vendors",
        "wp_seo_verify_link_package",
        "wp_seo_anchor_mix",
    }
    assert new_tools.issubset(READ_ONLY_TOOLS)
    assert new_tools.issubset(PARALLEL_SAFE_TOOLS)
    assert new_tools.issubset(set(TOOL_CAPABILITIES["seo"]))
    assert "wp_seo_link_package" not in READ_ONLY_TOOLS
    assert "wp_seo_link_package" not in PARALLEL_SAFE_TOOLS

    vend = tools.execute(
        "wp_seo_list_vendors",
        {"site_id": "mock-shop", "market": "no", "budget_sek": 15000, "link_count": 6},
        actor="agent",
    )
    assert vend.data["ok"] is True
    assert vend.data["mode"] == "vendors"
    assert vend.data["returned"] == len(vend.data["candidates"])
    assert vend.data["total"] >= vend.data["returned"]

    pkg = tools.execute(
        "wp_seo_link_package",
        {"site_id": "mock-shop", "name": "Wave 1 Pack", "budget_sek": 15000, "link_count": 5},
        actor="jonatan",
    )
    assert pkg.data["ok"] is True
    pkg_id = str(pkg.data["package_id"])

    mix = tools.execute(
        "wp_seo_anchor_mix",
        {"site_id": "mock-shop", "package_id": pkg_id},
        actor="agent",
    )
    assert mix.data["ok"] is True
    assert mix.data["mode"] == "cumulative"
    assert mix.data["package_id"] == pkg_id

    ver = tools.execute(
        "wp_seo_verify_link_package",
        {"site_id": "mock-shop", "package_id": pkg_id},
        actor="agent",
    )
    assert ver.data["ok"] is True
    assert ver.data["mode"] == "verify"
    assert ver.data["package_id"] == pkg_id
    assert ver.data["returned"] == len(ver.data["results"])

    # Cross-site mismatch still denied cleanly
    mismatch = tools.execute(
        "wp_seo_verify_link_package",
        {"site_id": "mock-staging", "package_id": pkg_id},
        actor="oscar",
    )
    assert mismatch.data["ok"] is False
    assert mismatch.data["error_class"] == "SiteMismatch"
