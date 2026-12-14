"""Wave 3 tests for WP autonomy, parallel sample data, pre-clarify rail, drift args, catalog hints, OpenAI export, and scoped guides."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY as REGISTRY
from _helpers import REPO_ROOT as ROOT

from ecom_ops.bot.wp_turn import build_system_prompt
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.agent_tools import (
    PARALLEL_SAFE_TOOLS,
    TOOL_REGISTRY,
    WP_TOOL_GUIDE,
    WP_TOOL_SCHEMAS,
    ToolOutput,
    WpAgentTools,
    render_wp_tool_guide,
    run_bounded_file_tool_loop,
)
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.registry import READ_ONLY_TOOLS, export_openai_tools


def _setup_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WpAgentTools:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()
    return WpAgentTools(WpOpsService(registry_path=REGISTRY, data_dir=tmp_path))


def _call(name: str, args: dict[str, Any] | None = None) -> str:
    return f'<tool_call>{{"name":"{name}","arguments":{json.dumps(args or {})}}}</tool_call>'


def test_wp_build_sample_data_parallelizes_product_and_guide_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_tools(tmp_path, monkeypatch)

    prod_barrier = threading.Barrier(3, timeout=2.0)
    page_barrier = threading.Barrier(4, timeout=2.0)

    def fake_get_product(site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
        del site_id, actor
        pid = int(args["product_id"])
        prod_barrier.wait()
        return ToolOutput(
            {
                "ok": True,
                "product": {
                    "id": pid,
                    "name": f"Produkt {pid}",
                    "slug": f"produkt-{pid}",
                    "sku": f"SKU-{pid}",
                    "path": f"/produkt/produkt-{pid}/",
                    "permalink": f"https://mock-shop.example.test/produkt/produkt-{pid}/",
                    "image_url": f"https://mock-shop.example.test/img/{pid}.jpg",
                    "price": str(1000 + pid),
                    "currency": "SEK",
                },
                "live_calls": False,
            }
        )

    def fake_list_pages(site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
        del site_id, actor
        term = str(args.get("search") or "")
        if term in {"guide", "setup", "hjelp", "hjälp"}:
            page_barrier.wait()
        return ToolOutput(
            {
                "ok": True,
                "pages": [
                    {
                        "title": f"Guide {term}",
                        "slug": f"guide-{term}",
                        "path": f"/guide-{term}/",
                        "link": f"https://mock-shop.example.test/guide-{term}/",
                        "excerpt": f"Hjälp för {term}",
                    }
                ],
                "live_calls": False,
            }
        )

    monkeypatch.setattr(tools, "_get_product", fake_get_product)
    monkeypatch.setattr(tools, "_list_pages", fake_list_pages)

    out = tools.execute(
        "wp_build_sample_data",
        {
            "site_id": "mock-shop",
            "scenario": "thankyou",
            "product_ids": [301, 102, 203],
            "product_count": 3,
        },
        actor="jonatan",
    )
    assert out.data["ok"] is True
    assert [p["id"] for p in out.data["products"]] == [301, 102, 203]
    assert [g["slug"] for g in out.data["guides"]] == [
        "guide-guide",
        "guide-setup",
        "guide-hjelp",
        "guide-hjälp",
    ]


def test_wp_build_sample_data_parallelizes_enrichment_pool_preserving_rank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_tools(tmp_path, monkeypatch)
    enrich_barrier = threading.Barrier(2, timeout=2.0)

    def fake_list_products(site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
        del site_id, args, actor
        return ToolOutput(
            {
                "ok": True,
                "products": [
                    {"id": 11, "name": "Prod A", "slug": "prod-a", "price": "", "image_url": ""},
                    {"id": 12, "name": "Prod B", "slug": "prod-b", "price": "", "image_url": ""},
                ],
                "live_calls": False,
            }
        )

    def fake_get_product(site_id: str, args: dict[str, Any], *, actor: str) -> ToolOutput:
        del site_id, actor
        pid = int(args["product_id"])
        enrich_barrier.wait()
        return ToolOutput(
            {
                "ok": True,
                "product": {
                    "id": pid,
                    "name": f"Full {pid}",
                    "slug": f"prod-{pid}",
                    "price": "1990" if pid == 12 else "",
                    "image_url": f"https://mock-shop.example.test/{pid}.jpg",
                    "currency": "SEK",
                },
                "live_calls": False,
            }
        )

    monkeypatch.setattr(tools, "_list_products", fake_list_products)
    monkeypatch.setattr(tools, "_get_product", fake_get_product)

    out = tools.execute(
        "wp_build_sample_data",
        {"site_id": "mock-shop", "product_count": 2},
        actor="jonatan",
    )
    assert out.data["ok"] is True
    assert [p["id"] for p in out.data["products"]] == [12, 11]


def test_file_loop_read_only_only_allows_reads_and_blocks_mutations_without_call_debit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_tools(tmp_path, monkeypatch)
    executed: list[str] = []
    real_execute = tools.execute

    def spy_execute(name: str, arguments: Any, **kwargs: Any) -> ToolOutput:
        executed.append(name)
        return real_execute(name, arguments, **kwargs)

    monkeypatch.setattr(tools, "execute", spy_execute)

    responses = iter(
        [
            _call("wp_open_review_workspace", {"site_id": "mock-shop", "kind": "theme", "summary": "Should block"}),
            "<clarify mode=\"options\">Vill du ändra tema eller skapa en ny sida?</clarify>",
        ]
    )
    messages: list[dict[str, str]] = [{"role": "user", "content": "Gör om kassan"}]
    blocked_res = run_bounded_file_tool_loop(
        '<tool_calls>[{"name":"wp_list_products","arguments":{"site_id":"mock-shop"}},'
        '{"name":"wp_list_pages","arguments":{"site_id":"mock-shop"}}]</tool_calls>',
        messages,
        complete=lambda _msgs: (next(responses), 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave3-ro",
        tools=tools,
        read_only_only=True,
    )
    assert blocked_res.handled is True
    assert blocked_res.calls == 2
    assert set(executed) == {"wp_list_products", "wp_list_pages"}
    assert "wp_open_review_workspace" not in executed
    clarify_errors = [r for r in blocked_res.results if r.get("error_class") == "ClarificationRequired"]
    assert len(clarify_errors) == 1
    assert "<clarify>" in clarify_errors[0]["hint"]
    assert "<clarify" in blocked_res.content


def test_drift_execute_normalizes_none_and_backticks_and_enriches_invalid_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_tools(tmp_path, monkeypatch)

    # Backtick-wrapped keys/values and None site_id fallback to sticky_site_id
    ok_res = tools.execute(
        "wp_site_status",
        {"`site_id`": "`mock-shop`"},
        actor="jonatan",
    )
    assert ok_res.data["ok"] is True
    assert ok_res.data["site_id"] == "mock-shop"

    none_site_res = tools.execute(
        "wp_site_status",
        {"site_id": None},
        actor="jonatan",
        sticky_site_id="mock-shop",
    )
    assert none_site_res.data["ok"] is True
    assert none_site_res.data["site_id"] == "mock-shop"

    # Missing required key on drift tool (wp_prepare_restore_plan) keeps InvalidToolArguments + hint
    missing_drift = tools.execute(
        "wp_prepare_restore_plan",
        {"site_id": "mock-shop", "backup_id": None},
        actor="oscar",
    )
    assert missing_drift.data["ok"] is False
    assert missing_drift.data["error_class"] == "InvalidToolArguments"
    assert missing_drift.data["missing_arguments"] == ["backup_id"]
    assert missing_drift.data["allowed_arguments"] == ["backup_id", "site_id"]
    assert "backup_id" in missing_drift.data["hint"]

    # Unexpected key on drift tool includes sorted allowed_arguments + hint
    unexpected_drift = tools.execute(
        "wp_site_status",
        {"site_id": "mock-shop", "bogus": 1},
        actor="jonatan",
    )
    assert unexpected_drift.data["error_class"] == "InvalidToolArguments"
    assert unexpected_drift.data["unexpected_arguments"] == ["bogus"]
    assert unexpected_drift.data["allowed_arguments"] == ["site_id"]
    assert "bogus" in unexpected_drift.data["hint"]

    # Content arguments preserve backticks inside code/text fields
    opened = tools.execute(
        "wp_open_review_workspace",
        {"`site_id`": "`mock-shop`", "kind": "`theme`", "summary": "`keep` ticks"},
        actor="oscar",
    )
    assert opened.data["ok"] is True


def test_catalog_list_products_returns_hints_on_overlong_and_empty_multiword_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_tools(tmp_path, monkeypatch)

    overlong = tools.execute(
        "wp_list_products",
        {"site_id": "mock-shop", "search": "a" * 81},
        actor="jonatan",
    )
    assert overlong.data["ok"] is False
    assert overlong.data["error_class"] == "InvalidToolArguments"
    assert "category" in overlong.data["hint"]
    assert "1–3" in overlong.data["hint"]

    empty_long = tools.execute(
        "wp_list_products",
        {"site_id": "mock-shop", "search": "nonexistent long multi word product query xyz"},
        actor="jonatan",
    )
    assert empty_long.data["ok"] is True
    assert empty_long.data["products"] == []
    assert "category" in empty_long.data["hint"]
    assert "1–3" in empty_long.data["hint"]


def test_export_openai_tools_and_registry_counts_preserved() -> None:
    assert len(WP_TOOL_SCHEMAS) == 18
    assert len(TOOL_REGISTRY) == 119
    assert len(PARALLEL_SAFE_TOOLS) == 69
    assert len(READ_ONLY_TOOLS) == 69

    all_exported = export_openai_tools()
    assert len(all_exported) == 119
    removed_fe = {
        "wp_apply_staging",
        "wp_request_production",
        "wp_deploy_production",
        "wp_verify_change",
        "wp_rollback_file",
    }
    assert removed_fe.isdisjoint(TOOL_REGISTRY)
    assert {e["name"] for e in all_exported} == set(TOOL_REGISTRY)
    for entry in all_exported:
        assert entry["type"] == "function"
        assert isinstance(entry["name"], str) and entry["name"] in TOOL_REGISTRY
        assert isinstance(entry["description"], str) and entry["description"]
        assert isinstance(entry["parameters"], dict) and entry["parameters"].get("type") == "object"

    ro_exported = export_openai_tools(read_only_only=True)
    assert len(ro_exported) == 69
    assert {e["name"] for e in ro_exported} == set(READ_ONLY_TOOLS)

    subset = export_openai_tools(
        ["wp_list_products", "wp_open_review_workspace", "wp_list_products", "nonexistent_tool"],
        read_only_only=True,
    )
    assert [e["name"] for e in subset] == ["wp_list_products"]
    subset[0]["parameters"]["type"] = "mutated"
    assert TOOL_REGISTRY["wp_list_products"].schema["type"] == "object"


def test_render_wp_tool_guide_supports_capability_scoping_and_preserves_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(WP_TOOL_GUIDE) <= 7000
    for token in (
        "wp_list_products",
        "wp_get_product",
        "wp_workspace_product_edit",
        "preview_url",
        "focus_section",
        "focus_text",
        "focus_selector",
        "hint/recovery_tool",
        "browser_smoke",
    ):
        assert token in WP_TOOL_GUIDE

    default_guide = render_wp_tool_guide(is_mock=True)
    assert default_guide == WP_TOOL_GUIDE

    seo_scoped = render_wp_tool_guide(
        focus_capabilities=["seo"],
        include_frontend_examples=False,
        is_mock=True,
    )
    assert "wp_seo_audit" in seo_scoped
    assert "wp_propose_file_diff" not in seo_scoped
    assert "wpfile:stage:fe-" not in seo_scoped
    assert "wp_plan_plugin_updates" not in seo_scoped
    assert len(seo_scoped) < len(WP_TOOL_GUIDE)

    no_fe = render_wp_tool_guide(include_frontend_examples=False, is_mock=True)
    assert "wp_workspace_static_checks" in no_fe
    assert "wp_propose_file_diff" not in no_fe
    assert "wpfile:stage:fe-" not in no_fe

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_SHOP_INTEL_LIVE_ENABLED", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_WPORG_INTEL", "0")
    monkeypatch.setenv("AZOM_WEB_SEARCH_ENABLED", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    full_prompt, _ = build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(full_prompt) < 12986
