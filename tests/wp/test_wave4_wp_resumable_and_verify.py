"""Wave 4 tests for resumable WP checkpoints, pre-clarify snapshots, live SFTP trap guard, and autonomous pre-completion verification."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY as REGISTRY
from _helpers import PNG_1X1, write_theme_file
from _helpers import REPO_ROOT as ROOT

from ecom_ops.bot.wp_session import (
    PENDING_WP_TASK_TTL_SECONDS,
    build_pending_wp_task,
    build_pre_clarify_snapshot,
    valid_pending_wp_task,
    valid_pre_clarify_snapshot,
)
from ecom_ops.bot.wp_turn import build_system_prompt
from ecom_ops.integrations.wp_files_ssh import build_file_transport
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops import agent_tools
from ecom_ops.wp_ops.agent_tools import (
    FILE_LOOP_MAX_SECONDS,
    PARALLEL_SAFE_TOOLS,
    TOOL_REGISTRY,
    WP_TOOL_GUIDE,
    WP_TOOL_SCHEMAS,
    ToolLoopResult,
    WpAgentTools,
    run_bounded_file_tool_loop,
)
from ecom_ops.wp_ops.files import LocalTree
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.loop_state import FileLoopState
from ecom_ops.wp_ops.tools.registry import READ_ONLY_TOOLS


def _call(name: str, args: dict[str, Any] | None = None) -> str:
    return f'<tool_call>{{"name":"{name}","arguments":{json.dumps(args or {})}}}</tool_call>'


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mock: str = "1") -> WpAgentTools:
    monkeypatch.setenv("AZOM_USE_MOCK", mock)
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()
    return WpAgentTools(WpOpsService(registry_path=REGISTRY, data_dir=tmp_path))


def _live_site(tmp_path: Path) -> tuple[Any, Path]:
    reg = tmp_path / "live_sites.yaml"
    reg.write_text(
        """sites:
  - id: azom-no
    display_name: Azom NO
    canonical_url: https://azom.no/
    environment: production
    business_owner: customer
    hosting_provider: unconfigured
    wordpress_version: "6.7"
    php_version: "8.3"
    woocommerce: true
    critical_urls:
      - https://azom.no/
    maintenance_window: not agreed
    secret_ref: WP_SECRET_AZOM_NO
    alert_owner: unassigned
    alert_confirmations: 2
    check_interval_seconds: 60
    timeout_seconds: 10
    dedupe_window_seconds: 30
    capabilities:
      uptime: available
    files_root: /var/www/azom-no
    ssh_host: shop.internal
    ssh_user: azom-wp-reader
""",
        encoding="utf-8",
    )
    site = parse_site(
        {
            "id": "azom-no",
            "display_name": "Azom NO",
            "canonical_url": "https://azom.no/",
            "environment": "production",
            "business_owner": "customer",
            "hosting_provider": "unconfigured",
            "wordpress_version": "6.7",
            "php_version": "8.3",
            "woocommerce": True,
            "critical_urls": ["https://azom.no/"],
            "maintenance_window": "not agreed",
            "secret_ref": "WP_SECRET_AZOM_NO",
            "alert_owner": "unassigned",
            "alert_confirmations": 2,
            "check_interval_seconds": 60,
            "timeout_seconds": 10,
            "dedupe_window_seconds": 30,
            "capabilities": {"uptime": "available"},
            "files_root": "/var/www/azom-no",
            "ssh_host": "shop.internal",
            "ssh_user": "azom-wp-reader",
        }
    )
    return site, reg


def test_pending_wp_task_extended_fields_and_backward_compatibility() -> None:
    legacy = build_pending_wp_task(
        site_id="mock-shop",
        prompt_mode="chat_wp_file",
        needs_sandbox=True,
        last_tool="wp_list_products",
    )
    assert legacy is not None
    validated_legacy = valid_pending_wp_task(legacy, site_id="mock-shop")
    assert validated_legacy is not None
    assert validated_legacy["completed_tools"] == []
    assert validated_legacy["plan_id"] is None

    # Legacy stored shape missing new keys still validates cleanly
    raw_old = {
        "site_id": "mock-shop",
        "prompt_mode": "chat_wp_file",
        "needs_sandbox": False,
        "last_tool": "wp_get_product",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    assert valid_pending_wp_task(raw_old, site_id="mock-shop") is not None

    # Extended fields: deduplication, tail cap 12, regex & sanitization
    tools_in = [f"wp_tool_{i}" for i in range(15)] + ["wp_tool_14", "BAD-TOOL!", "wp_tool_0"]
    extended = build_pending_wp_task(
        site_id="mock-shop",
        needs_sandbox=True,
        last_tool="wp_preview_page",
        completed_tools=tools_in,
        plan_id="wr-0123456789ab",
        product_id=501,
        preview_path="/produkt/carplay-adapter/",
        focus_selector=".single_add_to_cart_button",
        stop_reason="call_budget",
    )
    assert extended is not None
    assert len(extended["completed_tools"]) == 12
    assert extended["completed_tools"][-1] == "wp_tool_14"
    assert "BAD-TOOL!" not in extended["completed_tools"]
    assert extended["plan_id"] == "wr-0123456789ab"
    assert extended["product_id"] == "501"
    assert extended["preview_path"] == "/produkt/carplay-adapter/"
    assert extended["focus_selector"] == ".single_add_to_cart_button"
    assert extended["stop_reason"] == "call_budget"

    # Invalid optional fields are sanitized to None / dropped
    bad_ext = build_pending_wp_task(
        site_id="mock-shop",
        plan_id="invalid-plan",
        preview_path="no-leading-slash",
        stop_reason="unknown_reason",
    )
    assert bad_ext is not None
    assert bad_ext["plan_id"] is None
    assert bad_ext["preview_path"] is None
    assert bad_ext["stop_reason"] is None

    assert build_pending_wp_task(site_id="INVALID SITE") is None


def test_pre_clarify_snapshot_ttl_and_zero_html_pii() -> None:
    snap = build_pre_clarify_snapshot(
        site_id="mock-shop",
        product_id=501,
        page_id="12",
        preview_path="/produkt/azom-pro/",
        focus_selector="button.single_add_to_cart_button",
        matched_title="<b>Azom Pro</b> Adapter",
        completed_tools=["wp_list_products", "wp_get_product", "wp_list_products"],
    )
    assert snap is not None
    assert snap["product_id"] == "501"
    assert snap["page_id"] == "12"
    assert snap["preview_path"] == "/produkt/azom-pro/"
    assert snap["matched_title"] == "Azom Pro Adapter"
    assert snap["completed_tools"] == ["wp_list_products", "wp_get_product"]

    valid = valid_pre_clarify_snapshot(snap, site_id="mock-shop")
    assert valid is not None
    assert valid_pre_clarify_snapshot(snap, site_id="other-site") is None

    # 2h TTL enforcement
    expired = dict(snap)
    expired["updated_at"] = (
        datetime.now(UTC) - timedelta(seconds=PENDING_WP_TASK_TTL_SECONDS + 10)
    ).isoformat()
    assert valid_pre_clarify_snapshot(expired, site_id="mock-shop") is None

    # Real PII must be scrubbed/dropped
    pii_snap = build_pre_clarify_snapshot(
        site_id="mock-shop",
        matched_title="Kund Anna@realshop.se +46 70 123 45 67",
        focus_selector="#el-19900101-1234",
        preview_path="/produkt/anna@realshop.se",
    )
    assert pii_snap is not None
    assert pii_snap["matched_title"] is None
    assert pii_snap["focus_selector"] is None
    assert pii_snap["preview_path"] is None


def test_live_sftp_trap_guard_preserves_local_tree_and_enriches_unmounted_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, reg = _live_site(tmp_path)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    clear_rbac_cache()

    # Locked contract: build_file_transport MUST return LocalTree when AZOM_USE_MOCK=0 and AZOM_WP_FILES_SSH=0
    transport = build_file_transport(site, tmp_path)
    assert isinstance(transport, LocalTree)

    tools = WpAgentTools(WpOpsService(registry_path=reg, data_dir=tmp_path))

    # 1. FileMissing on wp_read_theme_plugin_file
    read_out = tools.execute(
        "wp_read_theme_plugin_file",
        {"site_id": "azom-no", "kind": "theme", "slug": "azom-child", "path": "style.css"},
        actor="oscar",
    )
    assert read_out.data["ok"] is False
    assert read_out.data["error_class"] == "FileMissing"
    assert read_out.data["ssh_files_enabled"] is False
    assert read_out.data["recovery_tool"] == "wp_inspect_element"
    assert "AZOM_WP_FILES_SSH=0" in read_out.data["hint"]
    assert "wp_inspect_element" in read_out.data["hint"]
    assert "wp_open_review_workspace" in read_out.data["hint"]

    # 2. FileMissing on wp_list_component_tree
    tree_out = tools.execute(
        "wp_list_component_tree",
        {"site_id": "azom-no", "kind": "theme", "slug": "azom-child"},
        actor="oscar",
    )
    assert tree_out.data["ssh_files_enabled"] is False
    assert tree_out.data["recovery_tool"] == "wp_inspect_element"

    # 3. 0 search hits from unmounted tree on wp_search_component
    search_out = tools.execute(
        "wp_search_component",
        {"site_id": "azom-no", "kind": "theme", "slug": "azom-child", "query": "single_add_to_cart"},
        actor="oscar",
    )
    assert search_out.data["ok"] is True
    assert search_out.data["hits"] == []
    assert search_out.data["ssh_files_enabled"] is False
    assert search_out.data["recovery_tool"] == "wp_inspect_element"

    # 4. 0 entries on wp_code_index (installed scope)
    index_out = tools.execute(
        "wp_code_index",
        {"site_id": "azom-no", "kind": "theme", "slug": "azom-child"},
        actor="oscar",
    )
    assert index_out.data["ok"] is True
    assert index_out.data["entries"] == []
    assert index_out.data["ssh_files_enabled"] is False
    assert index_out.data["recovery_tool"] == "wp_inspect_element"

    # 5. Schema validation error_class stays InvalidToolArguments
    bad_args = tools.execute("wp_read_theme_plugin_file", {"site_id": "azom-no"}, actor="oscar")
    assert bad_args.data["error_class"] == "InvalidToolArguments"


def _seed_mock_child_theme(tmp_path: Path) -> None:
    write_theme_file(
        tmp_path,
        "mock-staging",
        "parent-theme",
        "style.css",
        "/*\nTheme Name: Parent Theme\n*/\n",
    )
    write_theme_file(
        tmp_path,
        "mock-staging",
        "child-theme",
        "style.css",
        "/*\nTheme Name: Child Theme\nTemplate: parent-theme\n*/\n.btn { color: #111; }\n",
    )
    write_theme_file(
        tmp_path,
        "mock-staging",
        "child-theme",
        "functions.php",
        "<?php\n// child functions\n",
    )


def _patch_preview_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    del tmp_path
    seen_preview_calls: list[dict[str, Any]] = []
    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.live_preview_enabled", lambda: True)
    monkeypatch.setattr(
        "ecom_ops.integrations.wp_live_preview.fetch_live_html",
        lambda site, path="/": {
            "status": 200,
            "final_url": f"{site.canonical_url}{path}",
            "html": "<html><body><main><button class='btn'>Köp</button></main></body></html>",
            "bytes": 72,
        },
    )

    def fake_capture(
        site: Any,
        *,
        path: str = "/",
        artifact_dir: Path,
        revisions: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del site, revisions
        artifact_dir.mkdir(parents=True, exist_ok=True)
        shot = artifact_dir / "preview-desktop.png"
        shot.write_bytes(PNG_1X1)
        seen_preview_calls.append({"path": path, "shot": str(shot)})
        return {
            "blocked_counts": {},
            "screenshots": ["preview-desktop.png"],
            "revisions": {"live": {"desktop": {}, "mobile": {}}, "work": {"desktop": {}, "mobile": {}}},
        }

    monkeypatch.setattr("ecom_ops.integrations.wp_live_preview.capture_preview", fake_capture)
    return seen_preview_calls


def test_autonomous_verification_nudge_runs_preview_after_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_env(tmp_path, monkeypatch, mock="1")
    _seed_mock_child_theme(tmp_path)
    _patch_preview_ok(monkeypatch, tmp_path)

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "child-theme", "summary": "CSS polish"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]

    prompts_seen: list[list[dict[str, str]]] = []
    responses = iter(
        [
            ("Jag har uppdaterat style.css i arbetsytan.", 0.0),
            (_call("wp_preview_page", {"site_id": "mock-staging", "plan_id": plan_id, "path": "/"}), 0.0),
            ("Verifierad i sandbox!", 0.0),
        ]
    )

    def fake_complete(msgs: list[dict[str, str]]) -> tuple[str, float]:
        prompts_seen.append([dict(m) for m in msgs])
        return next(responses)

    res = run_bounded_file_tool_loop(
        _call(
            "wp_workspace_patch_file",
            {
                "site_id": "mock-staging",
                "plan_id": plan_id,
                "path": "style.css",
                "old_text": ".btn { color: #111; }",
                "new_text": ".btn { color: #000; }",
            },
        ),
        [{"role": "user", "content": "Uppdatera knappfärgen och verifiera"}],
        complete=fake_complete,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave4-1",
        tools=tools,
    )
    assert res.handled is True
    assert "wp_workspace_patch_file" in res.completed_tools
    assert "wp_preview_page" in res.completed_tools
    assert res.stop_reason is None
    assert len(res.attachments) >= 1
    assert any("wp_preview_page" in m.get("content", "") for m in prompts_seen[1] if m.get("role") == "user")


def test_autonomous_auto_preview_fallback_when_model_ignores_verification_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_env(tmp_path, monkeypatch, mock="1")
    _seed_mock_child_theme(tmp_path)
    preview_calls = _patch_preview_ok(monkeypatch, tmp_path)

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "child-theme", "summary": "Add extra css"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]

    responses = iter(
        [
            ("Skapade extra.css i arbetsytan.", 0.0),
            ("Allt klart, ingen mer åtgärd.", 0.0),
        ]
    )

    res = run_bounded_file_tool_loop(
        _call(
            "wp_workspace_create_file",
            {
                "site_id": "mock-staging",
                "plan_id": plan_id,
                "path": "extra.css",
                "content": ".extra { color: red; }\n",
            },
        ),
        [{"role": "user", "content": "Skapa extra.css i sandboxen"}],
        complete=lambda _msgs: next(responses),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave4-2",
        tools=tools,
    )
    assert res.handled is True
    assert len(preview_calls) == 1
    assert "wp_workspace_create_file" in res.completed_tools
    assert "wp_preview_page" in res.completed_tools
    assert len(res.attachments) >= 1


def test_run_checks_sets_file_loop_state_checks_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = FileLoopState()
    assert state.checks_ran is False
    assert state.completed_tools == []

    tools = _setup_env(tmp_path, monkeypatch, mock="1")
    _seed_mock_child_theme(tmp_path)
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "child-theme", "summary": "Checks test"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]

    # Patch then run wp_workspace_run_checks -> should NOT trigger auto-preview fallback
    preview_calls = _patch_preview_ok(monkeypatch, tmp_path)
    responses = iter(
        [
            (_call("wp_workspace_run_checks", {"site_id": "mock-staging", "plan_id": plan_id}), 0.0),
            ("Kontrollerna är körda.", 0.0),
        ]
    )
    # Disable live preview inside run_checks attachments check by spying on calls:
    # Even if run_checks runs checks, checks_ran=True prevents redundant verification nudge.
    res = run_bounded_file_tool_loop(
        _call(
            "wp_workspace_patch_file",
            {
                "site_id": "mock-staging",
                "plan_id": plan_id,
                "path": "style.css",
                "old_text": ".btn { color: #111; }",
                "new_text": ".btn { color: #222; }",
            },
        ),
        [{"role": "user", "content": "Ändra och kör kontroller"}],
        complete=lambda _msgs: next(responses),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave4-3",
        tools=tools,
    )
    assert res.handled is True
    assert "wp_workspace_patch_file" in res.completed_tools
    assert "wp_workspace_run_checks" in res.completed_tools
    assert len(preview_calls) == 1  # only from wp_workspace_run_checks itself, no extra nudge/fallback


def test_budget_stops_populate_stop_reason_completed_tools_and_resume_cue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _setup_env(tmp_path, monkeypatch, mock="1")

    # 1. Call budget stop
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_CALLS", 2)
    calls_iter = iter(
        [
            (_call("wp_list_products", {"site_id": "mock-shop", "limit": 2}), 0.0),
            (_call("wp_list_pages", {"site_id": "mock-shop", "per_page": 1}), 0.0),
            ("Sammanfattning efter anropsgräns.", 0.0),
        ]
    )
    call_res = run_bounded_file_tool_loop(
        _call("wp_list_products", {"site_id": "mock-shop", "limit": 1}),
        [{"role": "user", "content": "Lista produkter"}],
        complete=lambda _msgs: next(calls_iter),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave4-budget-call",
        tools=tools,
        allow_wp_first=True,
    )
    assert isinstance(call_res, ToolLoopResult)
    assert call_res.stop_reason == "call_budget"
    assert call_res.completed_tools == ("wp_list_products",)
    assert "Skriv Fortsätt så tar jag vid direkt från utförda steg." in call_res.content

    # 2. Time budget stop
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_CALLS", 16)
    monkeypatch.setattr(agent_tools, "FILE_LOOP_MAX_SECONDS", 0.05)
    ticks = iter([0.0, 0.2, 0.2, 0.2, 0.2])
    monkeypatch.setattr(agent_tools.time, "monotonic", lambda: next(ticks, 0.2))

    time_res = run_bounded_file_tool_loop(
        _call("wp_list_products", {"site_id": "mock-shop", "limit": 1}),
        [{"role": "user", "content": "Lista produkter"}],
        complete=lambda _msgs: ("Sammanfattning efter tidsgräns.", 0.0),
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:wave4-budget-time",
        tools=tools,
        allow_wp_first=True,
    )
    assert time_res.stop_reason == "time_budget"
    assert time_res.completed_tools == ("wp_list_products",)
    assert "Skriv Fortsätt så tar jag vid direkt från utförda steg." in time_res.content


def test_locked_contracts_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    assert FILE_LOOP_MAX_SECONDS == 60.0
    assert len(WP_TOOL_SCHEMAS) == 18
    assert len(TOOL_REGISTRY) == 112
    assert len(PARALLEL_SAFE_TOOLS) == 66
    assert len(READ_ONLY_TOOLS) == 66
    assert len(WP_TOOL_GUIDE) <= 7000

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    prompt_text, _ver = build_system_prompt(mode="chat_wp_file", include_web_research=True)
    assert len(prompt_text) < 12986

    # Positional backward compatibility on ToolLoopResult
    legacy_res = ToolLoopResult(True, "ok", (), "mock-shop", ("op-1",), 1, 0.5, 0.0, False)
    assert legacy_res.stop_reason is None
    assert legacy_res.completed_tools == ()
