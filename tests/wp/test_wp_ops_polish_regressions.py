"""Targeted regression tests for WP ops & file tool runtime polish."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from _helpers import (
    MOCK_REGISTRY,
    REPO_ROOT,
    passing_catalog,
    seed_mock_child_theme,
    sha256_text,
    write_theme_file,
)

from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.wp_ops.agent_tools import ToolOutput, WpAgentTools, run_bounded_file_tool_loop
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.preview_coordinator import artifact_file, resolve_self_check_image_path
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, tree_hash, workspace_root
from ecom_ops.wp_ops.review.workspace_ops import list_work_changes, work_diff
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
    WP_TOOL_NAMES,
)


def _setup_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WpOpsService:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)
    for key in (
        "AZOM_WP_DEPLOY_KILL",
        "AZOM_WP_LIVE_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_DEPLOY_ENABLED",
        "AZOM_WP_STAGING_FIRST_REQUIRED",
        "AZOM_WP_STAGING_SAFETY_REQUIRED",
        "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
        "AZOM_WP_BRIDGE_ENABLED",
        "AZOM_WP_RESTORE_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    clear_rbac_cache()
    return WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)


def test_tool_registry_invariant_counts_preserved() -> None:
    assert len(TOOL_REGISTRY) == 112
    assert sum(1 for spec in TOOL_REGISTRY.values() if spec.expose_to_llm) == 112
    assert len(ALL_FILE_TOOLS) == 105
    assert len(WP_TOOL_NAMES) == 18
    assert len(PARALLEL_SAFE_TOOLS) == 66
    assert len(READ_ONLY_TOOLS) == 66
    assert len(PLAYBOOK_TOPICS) == 27
    assert not any(name.startswith("fe-") for name in TOOL_REGISTRY)


def test_preview_overlay_excluded_from_tree_hash_list_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Check preview_overlay exclusion",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    patched = plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0a7; color: #fff; }",
        actor="oscar",
    )
    assert patched.ok is True, patched

    plan_dir = workspace_root(tmp_path, "mock-shop", plan_id)
    work_dir = plan_dir / "work"
    hash_before = tree_hash(work_dir)
    changes_before = list_work_changes(plan_dir)
    diff_before = work_diff(plan_dir)

    # Simulate preview shim writing preview_overlay.json directly into work/
    (work_dir / "preview_overlay.json").write_text('{"files": {"style.css": "x"}}', encoding="utf-8")

    assert tree_hash(work_dir) == hash_before
    changes_after = list_work_changes(plan_dir)
    diff_after = work_diff(plan_dir)
    assert changes_after == changes_before
    assert not any(row.get("path") == "preview_overlay.json" for row in changes_after)
    assert diff_after == diff_before


def test_preview_coordinator_rejects_symlinked_artifacts_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Check symlinked artifacts guard",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    plan_dir = workspace_root(tmp_path, "mock-shop", plan_id)
    art_dir = plan_dir / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "after.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == art_dir:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    res_path, res_err = artifact_file(plans, "mock-shop", plan_id, "after.png", actor="oscar")
    assert res_path is None
    assert res_err is not None and res_err.ok is False
    assert (
        resolve_self_check_image_path(
            f"wp_workspaces/mock-shop/{plan_id}/artifacts/after.png",
            data_dir=tmp_path,
        )
        is None
    )


def test_workspace_apply_changes_upsert_empty_file_preserves_base_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _setup_mock(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    write_theme_file(tmp_path, "mock-shop", "azom-child", "empty.css", "")

    tools = WpAgentTools(svc)
    opened = tools.execute(
        "wp_open_review_workspace",
        {
            "site_id": "mock-shop",
            "kind": "theme",
            "slug": "azom-child",
            "summary": "Upsert empty file with digest check",
        },
        actor="oscar",
    )
    assert opened.data["ok"] is True, opened.data
    plan_id = str(opened.data["plan_id"])

    wrong = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [
                {
                    "path": "empty.css",
                    "op": "upsert",
                    "base_sha256": "f" * 64,
                    "content": "body { margin: 0; }\n",
                }
            ],
        },
        actor="oscar",
    )
    assert wrong.data["ok"] is False
    assert wrong.data.get("error_class") == "DigestMismatch"

    right = tools.execute(
        "wp_workspace_apply_changes",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "changes": [
                {
                    "path": "empty.css",
                    "op": "upsert",
                    "base_sha256": sha256_text(""),
                    "content": "body { margin: 0; }\n",
                }
            ],
        },
        actor="oscar",
    )
    assert right.data["ok"] is True, right.data
    assert (workspace_root(tmp_path, "mock-shop", plan_id) / "work" / "empty.css").read_text(
        encoding="utf-8"
    ) == "body { margin: 0; }\n"


def test_reject_staging_review_reports_executed_rollback_across_multiple_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Multi-change staging reject test",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True, opened
    plan_id = str(opened.data["plan_id"])
    patched = plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0a7; color: #fff; }",
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks("mock-shop", plan_id, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    deployed = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        actor="oscar",
        base_sha256=str(row["base_sha256"]),
        work_sha256=str(row["work_sha256"]),
    )
    assert deployed.ok is True, deployed
    cid_first = str(deployed.data["change_id"])

    # Record a second staging ledger change on the plan and pre-rollback it so
    # reversed(staging_change_ids) encounters an already_rolled_back item first.
    ledger = ChangeLedger(data_dir=tmp_path)
    second = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page",
        transport="wp_rest",
        actor="oscar",
        summary="Secondary staging page tweak",
        target_ref="page:999",
        before_data={"id": 999, "title": "Azom Staging", "status": "draft"},
        after_data={"id": 999, "title": "Azom Staging 2", "status": "publish"},
    )
    cid_second = second["change_id"]
    ledger.mark_rolled_back(
        "mock-staging",
        cid_second,
        rollback_change_id="chg-preexisting00",
    )

    plan_row = plans.get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    sd = dict(plan_row.get("staging_deploy") or {})
    sd["change_ids"] = [cid_first, cid_second]
    plan_row["staging_deploy"] = sd
    plans.store.replace(plan_row)

    rejected = promo.reject_staging_review(
        "mock-shop",
        plan_id,
        actor="oscar",
        work_sha256=str(row["work_sha256"]),
        note="Revert staging deployment cleanly",
        rollback=True,
    )
    assert rejected.ok is True, rejected
    assert rejected.data["rolled_back"] is True
    assert rejected.data["rollback"] is not None
    assert not rejected.data["rollback"].get("already_rolled_back")
    rb_cid = str(rejected.data["rollback"].get("rollback_change_id") or "")
    assert rb_cid.startswith("chg-")
    assert rb_cid != "chg-preexisting00"
    assert ledger.get_change("mock-staging", cid_first)["status"] == "rolled_back"


def test_staging_deploy_preserves_live_calls_flag_on_preflight_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Live preflight live_calls flag check",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    plan_id = str(opened.data["plan_id"])
    plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #09f; color: #fff; }",
        actor="oscar",
    )
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha = str(row["base_sha256"])
    work_sha = str(row["work_sha256"])

    class _UnsafeLiveStagingBridge:
        is_live = True

        def staging_safety(self) -> dict[str, Any]:
            return {
                "ok": True,
                "home_host": "staging.mock-shop.example.test",
                "wp_environment_type": "production",
                "safe_for_staging_deploy": False,
                "blocking_reasons": ["environment_type=production"],
            }

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")

    res = promo.deploy_to_staging(
        "mock-shop",
        plan_id,
        actor="oscar",
        base_sha256=base_sha,
        work_sha256=work_sha,
        transport_mode="bridge",
        bridge_client=_UnsafeLiveStagingBridge(),  # type: ignore[arg-type]
    )
    assert res.ok is False
    assert res.data["error_class"] == "StagingUnsafe"
    assert res.data["live_calls"] is True


def test_rollback_service_seo_meta_uses_site_woo_client_and_live_bridge_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    seo_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="seo_meta",
        transport="woo_rest",
        actor="oscar",
        summary="SEO Woo product name update",
        target_ref="product:42",
        before_data={"object_type": "product", "object_id": 42, "name": "Old Name"},
        after_data={"object_type": "product", "object_id": 42, "name": "New Name"},
        metadata={"object_type": "product", "object_id": 42},
    )

    svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    seen_sites: list[str] = []

    woo_state = {"name": "New Name"}

    class _FakeWoo:
        def get_product(self, pid: Any) -> dict[str, Any]:
            assert int(pid) == 42
            return {"id": int(pid), **woo_state}

        def update_product(
            self, pid: Any, payload: dict[str, Any], *, allow_empty: bool = False
        ) -> dict[str, Any]:
            assert int(pid) == 42
            assert allow_empty is True
            woo_state.update({k: str(v) for k, v in payload.items()})
            return {"id": int(pid), **woo_state}

    def _fake_woo_client(site: Any, *, domain: str | None = None, use_mock: bool = False) -> _FakeWoo:
        del domain, use_mock
        seen_sites.append(site.id)
        return _FakeWoo()

    monkeypatch.setattr(svc, "_woo_client", _fake_woo_client)
    rb_seo = svc.execute_rollback(
        "mock-staging",
        seo_row["change_id"],
        actor="oscar",
        expected_before_sha256=seo_row["before_sha256"],
    )
    assert rb_seo.ok is True, rb_seo
    assert seen_sites == ["mock-staging"]

    # Live Bridge file rollback returning ok=False must fail closed (not mark rolled_back)
    file_row = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="file_edit",
        transport="wp_bridge",
        actor="oscar",
        summary="Live bridge rollback fail test",
        target_ref="theme:azom-child:style.css",
        file_entries=[{"path": "style.css", "kind": "theme", "slug": "azom-child", "op": "modified"}],
        before_files={"style.css": b"/* old */\n"},
        after_files={"style.css": b"/* new */\n"},
        metadata={"kind": "theme", "slug": "azom-child"},
    )

    class _FailingBridge:
        def rollback(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": False, "error": "bridge_rollback_denied"}

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_BRIDGE_ENABLED", "1")
    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.bridge_enabled", lambda: True)
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda _site: _FailingBridge(),
    )
    monkeypatch.setattr(
        svc,
        "_resolve_site",
        lambda _site_id: parse_site(
            {
                "id": "mock-staging",
                "display_name": "Mock Staging",
                "canonical_url": "https://staging.azom.no/",
                "environment": "staging",
                "production_site_id": "mock-shop",
                "business_owner": "Azom",
                "hosting_provider": "unconfigured",
                "woocommerce": False,
                "critical_urls": ["https://staging.azom.no/"],
                "maintenance_window": "not agreed",
                "secret_ref": "WP_SECRET_MOCK_STAGING",
                "files_root": "/var/www/mock-staging",
            }
        ),
    )

    rb_fail = svc.execute_rollback(
        "mock-staging",
        file_row["change_id"],
        actor="oscar",
        expected_before_sha256=file_row["before_sha256"],
    )
    assert rb_fail.ok is False
    assert "bridge_rollback_denied" in rb_fail.message or "bridge_rollback_denied" in json.dumps(
        rb_fail.data
    )
    assert ledger.get_change("mock-staging", file_row["change_id"])["status"] == "applied"


@pytest.mark.parametrize(
    ("tool_name", "limit_attr", "expected_err"),
    [
        ("web_search", "FILE_LOOP_MAX_WEB_SEARCHES", "WebSearchBudgetExceeded"),
        ("web_fetch_extract", "FILE_LOOP_MAX_WEB_FETCHES", "WebFetchBudgetExceeded"),
    ],
)
def test_parallel_batch_reserves_web_search_and_fetch_slots_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    limit_attr: str,
    expected_err: str,
) -> None:
    _setup_mock(tmp_path, monkeypatch)
    monkeypatch.setattr(f"ecom_ops.wp_ops.agent_tools.{limit_attr}", 1)

    executed: list[dict[str, Any]] = []
    exec_lock = threading.Lock()
    captured_msgs: list[list[dict[str, str]]] = []

    class _SlowWebTools:
        def execute(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            actor: str,
            sticky_site_id: str | None = None,
            channel: str = "",
            conversation_id: str = "",
        ) -> ToolOutput:
            del actor, sticky_site_id, channel, conversation_id
            time.sleep(0.05)
            with exec_lock:
                executed.append({"name": name, "arguments": dict(arguments)})
            return ToolOutput({"ok": True, "status": "ok", "tool": name, "results": []})

    arg1 = {"query": "alpha"} if tool_name == "web_search" else {"url": "https://example.test/1"}
    arg2 = {"query": "beta"} if tool_name == "web_search" else {"url": "https://example.test/2"}
    batch = (
        "<tool_calls>"
        + json.dumps(
            [
                {"name": tool_name, "arguments": arg1},
                {"name": tool_name, "arguments": arg2},
            ]
        )
        + "</tool_calls>"
    )

    def _complete(msgs: list[dict[str, str]]) -> tuple[str, float]:
        captured_msgs.append([dict(m) for m in msgs])
        return ("Budget cap respected.", 0.0)

    res = run_bounded_file_tool_loop(
        batch,
        [{"role": "user", "content": "Test parallel web budget"}],
        complete=_complete,
        actor="jonatan",
        channel="telegram",
        conversation_id=f"telegram:web-{tool_name}",
        tools=_SlowWebTools(),  # type: ignore[arg-type]
    )
    assert res.handled is True
    assert len(executed) == 1, f"Expected at most 1 {tool_name} execution, got {executed}"
    all_contents = [str(m.get("content") or "") for m in captured_msgs[0]]
    assert any(expected_err in content for content in all_contents), all_contents
