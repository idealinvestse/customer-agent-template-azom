"""Tests for simplified WordPress code editing, verification, backup-protected direct deploy, and 1-click rollback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY, REPO_ROOT, seed_mock_child_theme

from ecom_ops.agent_loop_controller import DynamicLoopController
from ecom_ops.bot import chat_agent
from ecom_ops.bot.callback_registry import parse_callback
from ecom_ops.bot.change_clarifier import detect_change_ambiguity
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.store import ConversationStore
from ecom_ops.integrations.wp.preview_scripts import inspect_element_script
from ecom_ops.integrations.wp.sandbox_smoke import _classify_theme_render, _write_egress_probe
from ecom_ops.rbac import clear_rbac_cache
from ecom_ops.runtime_env import staging_first_required
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.change_ledger import ChangeLedger
from ecom_ops.wp_ops.files import LocalTree
from ecom_ops.wp_ops.review.checks import requirements, run_catalog, suite_status
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.preview_coordinator import _evaluate_visual_health_ok
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme, workspace_root
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.static_checks import run_static_checks


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_DASHBOARD_PUBLIC_URL", "https://ops.example.test")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100,200,300")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,200:agent,300:jonatan")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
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


def _seed_webflow_theme(tmp_path: Path, site_id: str = "mock-shop") -> tuple[Path, Path]:
    child = tmp_path / "wp_files_mock" / site_id / "wp-content" / "themes" / "azom-child"
    parent = tmp_path / "wp_files_mock" / site_id / "wp-content" / "themes" / "parent-base"
    child.mkdir(parents=True, exist_ok=True)
    parent.mkdir(parents=True, exist_ok=True)
    (child / "style.css").write_text(
        "/*\nTheme Name: Azom Child\nTemplate: parent-base\n*/\n.btn { color: #fff; }\n",
        encoding="utf-8",
    )
    (child / "functions.php").write_text("<?php\n// child functions\n", encoding="utf-8")
    (parent / "style.css").write_text("/*\nTheme Name: Parent Base\n*/\n", encoding="utf-8")
    link_line = '<a href="/account/" class="f01_link"><?php _e(\'Din \', \'azom-no-woocommerce\') ?></a>'
    minified_line = ("<div>" + ("x" * 220)) + f"{link_line}<a href=\"/login/\" class=\"f01_link\">Log ind</a></div>"
    for tpl in ("index.php", "archive-product.php", "page-account.php", "page-about.php"):
        (parent / tpl).write_text(
            f"<?php\n// {tpl}\n?>\n<footer>\n{minified_line}\n</footer>\n",
            encoding="utf-8",
        )
    # Also ensure an untouched parent template has a pre-existing medium static finding
    (parent / "header.php").write_text(
        "<?php\n$p = wc_get_product(1);\n",
        encoding="utf-8",
    )
    return child, parent


def _extract_buttons(reply: Any) -> list[Any]:
    out: list[Any] = []
    if getattr(reply, "actions", None) is not None:
        for row in reply.actions.rows:
            out.extend(row)
    return out


def test_1_webflow_footer_link_search_and_bulk_replace_with_parent_in_minimal_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _seed_webflow_theme(tmp_path, "mock-shop")
    service = WpOpsService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        files_factory=lambda site: LocalTree(site.files_root, tmp_path / "wp_files_mock" / site.id),
    )
    tools = WpAgentTools(service=service)

    # 1. Open workspace
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Ta bort Din i footer"},
        actor="oscar",
    )
    assert opened.data["ok"] is True
    plan_id = opened.data["plan_id"]

    # 2. One search finds all 4 parent templates + match-centered 240-char excerpt
    searched = tools.execute(
        "wp_search_component",
        {"site_id": "mock-shop", "plan_id": plan_id, "query": "Din "},
        actor="oscar",
    )
    assert searched.data["ok"] is True
    assert searched.data["source_scope"] == "workspace+parent"
    assert searched.data["parent_slug"] == "parent-base"
    assert set(searched.data["parent_matched_files"]) == {
        "index.php",
        "archive-product.php",
        "page-account.php",
        "page-about.php",
    }
    assert any("Din " in h["excerpt"] for h in searched.data["hits"])

    # 3. One parent-aware bulk replace pulls and edits all 4 parent templates atomically
    target_snippet = '<a href="/account/" class="f01_link"><?php _e(\'Din \', \'azom-no-woocommerce\') ?></a>'
    replaced = tools.execute(
        "wp_workspace_bulk_replace",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "find": target_snippet,
            "replace": "",
            "include_parent": True,
        },
        actor="oscar",
    )
    assert replaced.data["ok"] is True
    assert replaced.data["files_changed"] == 4
    assert replaced.data["total_matches"] == 4
    assert set(replaced.data["copied_from_parent"]) == {
        "index.php",
        "archive-product.php",
        "page-account.php",
        "page-about.php",
    }

    # 4. Run checks passes cleanly without wpcs_php/browser_smoke/egress_probe blocking
    monkeypatch.setattr(
        "ecom_ops.wp_ops.review.checks.run_php_lint",
        lambda files, artifact_dir: {
            "job": "php_lint",
            "status": "passed",
            "summary": f"php -l: {len(files)} PHP file(s), exit 0",
            "command": ["/usr/bin/php", "-l", "<reviewed-file>"],
            "started_at": "2026-12-17T19:00:00+00:00",
            "finished_at": "2026-12-17T19:00:01+00:00",
            "exit_code": 0,
            "artifact_path": None,
            "executed": True,
            "simulated": False,
        },
    )
    checked = tools.execute(
        "wp_workspace_run_checks",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="oscar",
    )
    assert checked.data["ok"] is True
    assert checked.data["status"] == "tests_passed"
    assert checked.data["check_run"]["published"] is True


def test_2_batch_copy_from_parent_copies_multiple_files_in_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _seed_webflow_theme(tmp_path, "mock-staging")
    service = WpOpsService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        files_factory=lambda site: LocalTree(site.files_root, tmp_path / "wp_files_mock" / site.id),
    )
    tools = WpAgentTools(service=service)
    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-staging", "kind": "theme", "slug": "azom-child"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]
    copied = tools.execute(
        "wp_workspace_copy_from_parent",
        {
            "site_id": "mock-staging",
            "plan_id": plan_id,
            "paths": ["index.php", "archive-product.php", "page-account.php"],
        },
        actor="oscar",
    )
    assert copied.data["ok"] is True
    assert copied.data["count"] == 3
    assert set(copied.data["copied_paths"]) == {"index.php", "archive-product.php", "page-account.php"}


def test_3_change_clarifier_skips_clear_footer_removal_and_active_followups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Concrete footer link deletion should NOT trigger <clarify>
    res_fresh = detect_change_ambiguity(
        'Ta bort länken "Din" i sidfotens kolumn "NAVIGATION" mellan "Tilbehør" och "Log ind"'
    )
    assert res_fresh.is_change_request is True
    assert res_fresh.is_ambiguous is False

    # Active-review follow-up "Dawg det är denna du ska ta bort" should NOT lock into pre_clarify
    res_followup = detect_change_ambiguity(
        "Dawg det är denna du ska ta bort",
        has_active_wp_review=True,
        has_images=True,
    )
    assert res_followup.is_change_request is True
    assert res_followup.is_ambiguous is False

    # Genuinely vague requests MUST still trigger <clarify>
    res_vague = detect_change_ambiguity("Gör sidan snyggare")
    assert res_vague.is_change_request is True
    assert res_vague.is_ambiguous is True


def test_4_pre_clarify_loop_controller_does_not_deadlock_at_10_calls() -> None:
    ctrl = DynamicLoopController("wp_file_pre_clarify")
    # 10 base calls + 4 ext_calls -> must extend past 10 when progress continues
    for i in range(15):
        if i >= ctrl.effective_max_calls:
            ext = ctrl.maybe_extend("calls")
            assert ext is not None, f"Deadlocked at call {i}"
        dec = ctrl.record_call(
            "wp_search_component",
            {"query": f"q{i}"},
            ok=True,
            data={"ok": True, "hits": [{"path": f"f{i}.php"}]},
            is_read_only=True,
        )
        assert dec.allow_continue is True
    assert ctrl.effective_max_calls >= 14


def test_5_checks_optional_host_tools_and_bare_wp_sandbox_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [("index.php", "<?php echo 'ok';\n")]
    reqs = requirements("theme", files, "low")
    assert reqs["php_lint"] == "required"
    assert reqs["wpcs_php"] == "optional"
    assert reqs["browser_smoke"] == "optional"
    assert reqs["egress_probe"] == "optional"

    monkeypatch.setattr(
        "ecom_ops.wp_ops.review.checks.run_php_lint",
        lambda f, ad: {
            "job": "php_lint",
            "status": "passed",
            "summary": "php -l: 1 PHP file(s), exit 0",
            "command": ["/usr/bin/php", "-l", "<reviewed-file>"],
            "started_at": "2026-12-17T19:00:00+00:00",
            "finished_at": "2026-12-17T19:00:01+00:00",
            "exit_code": 0,
            "artifact_path": None,
            "executed": True,
            "simulated": False,
        },
    )
    results = run_catalog("theme", files, "low")
    assert suite_status("theme", files, "low", results) == "tests_passed"
    wpcs_row = next(r for r in results if r["job"] == "wpcs_php")
    assert wpcs_row["status"] == "unavailable"

    # Bare WP 500 with missing plugin function -> sandbox_not_representative even when synthetic_parent=False
    rep, reason = _classify_theme_render(
        {"work": {"viewports": {"desktop": {"http_status": 500, "fatal_markers": ["critical error"]}}}},
        slug="azom-no-woocommerce-26-1-5-child",
        php_errors={"work": ["PHP Fatal error: Call to undefined function wc_get_page_id()"]},
        synthetic_parent=False,
    )
    assert rep is False and reason == "sandbox_not_representative"

    # Benign Google Fonts CDN request does NOT fail egress_probe
    eg_row = _write_egress_probe(
        tmp_path,
        [{"url": "https://ajax.googleapis.com/ajax/libs/webfont/1.6.26/webfont.js", "host": "ajax.googleapis.com"}],
        started_at="2026-12-17T19:00:00+00:00",
        finished_at="2026-12-17T19:00:01+00:00",
        browser_isolated=True,
    )
    assert eg_row["status"] == "passed"


def test_6_static_checks_diff_scoped_ignores_preexisting_medium_but_blocks_new_high(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    baseline = {
        "header.php": "<?php\n$p = wc_get_product(1);\n",
    }
    work_clean = {
        "header.php": "<?php\n$p = wc_get_product(1);\n",
        "index.php": "<?php echo esc_html('Hej');\n",
    }
    res_clean = run_static_checks(
        work_clean,
        baseline_files=baseline,
        fail_on_medium=False,
    )
    assert res_clean["ok"] is True
    assert res_clean.get("preexisting_findings_count", 0) >= 1

    work_unsafe = {
        "header.php": "<?php\n$p = wc_get_product(1);\n",
        "index.php": "<?php echo $_GET['x'];\n",
    }
    res_unsafe = run_static_checks(
        work_unsafe,
        baseline_files=baseline,
        fail_on_medium=False,
    )
    assert res_unsafe["ok"] is False
    assert res_unsafe["counts"]["high"] >= 1


def test_7_small_tap_target_footer_links_do_not_fail_visual_health_and_override_unblocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. JS excludes footer/nav links and emits small_tap_target only in advisory_warnings
    script = inspect_element_script(selector="footer.f01")
    assert "advisoryWarnings" in script
    assert "closest('footer, nav" in script

    # 2. _evaluate_visual_health_ok ignores small_tap_target warnings
    assert _evaluate_visual_health_ok({"warnings": ["[desktop] small_tap_target: a 20px"], "ok": False}) is True
    assert _evaluate_visual_health_ok({"warnings": ["[desktop] broken_images: 1"], "ok": False}) is False

    # 3. User override "Hoppa över och kör ändå" clears blocker_decision in mission_steps.json
    _setup_env(tmp_path, monkeypatch)
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open("mock-shop", "theme", "azom-child", actor="oscar", verified_theme=VerifiedTheme("azom-child", "parent-base"))
    pid = opened.data["plan_id"]
    ws = workspace_root(tmp_path, "mock-shop", pid)
    (ws / "artifacts").mkdir(parents=True, exist_ok=True)
    ms_path = ws / "artifacts" / "mission_steps.json"
    ms_path.write_text(
        json.dumps(
            {
                "plan_id": pid,
                "blocked_decision": {"blocked": True, "blocker_kind": "repair_cap_reached", "reason_code": "wp_preview_page:visual_or_browser_failed"},
                "steps": [{"step_id": "browser_audit", "state": "blocked"}],
            }
        ),
        encoding="utf-8",
    )

    class _FakeRouter:
        def any_configured(self) -> bool:
            return True

        def has_route_outside_openrouter_budget(self) -> bool:
            return True

        def preferred_route_id(self) -> str:
            return "chatgpt_oauth"

    monkeypatch.setattr(chat_agent, "get_model_router", lambda: _FakeRouter())

    seen_calls: list[str] = []

    def _fake_wp_turn(**kwargs: Any) -> dict[str, Any]:
        seen_calls.append(kwargs["user_message"])
        return {
            "ok": True,
            "content": f"Körde vidare och slutförde {pid}.",
            "review_stage_plan_id": pid,
            "file_stage_plan_id": None,
            "tool_results": [],
            "used_tools": False,
            "stop_reason": None,
            "blocker_decision": None,
        }

    # Verify mission_steps.json blocker is cleared when chat_agent runs with "Hoppa över det och kör ändå"
    monkeypatch.setattr(
        "ecom_ops.bot.wp_turn.run_wp_turn",
        _fake_wp_turn,
        raising=False,
    )
    from datetime import UTC, datetime

    now_iso = datetime.now(UTC).isoformat()

    res = chat_agent.run_chat(
        "Hoppa över det och kör ändå",
        history=[],
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        session={
            "wp_ops_context": {
                "site_id": "mock-shop",
                "actor_id": "oscar",
                "channel": "telegram",
                "conversation_id": "telegram:100",
                "updated_at": now_iso,
                "pending_wp_task": {
                    "site_id": "mock-shop",
                    "prompt_mode": "chat_wp_file",
                    "plan_id": pid,
                    "updated_at": now_iso,
                    "blocker_decision": {
                        "blocked": True,
                        "blocker_kind": "repair_cap_reached",
                        "plan_id": pid,
                        "site_id": "mock-shop",
                        "reason_code": "wp_preview_page:visual_or_browser_failed",
                    },
                },
            }
        },
    )
    assert "⛔" not in res.text
    updated_ms = json.loads(ms_path.read_text(encoding="utf-8"))
    assert updated_ms["blocked_decision"] is None
    assert updated_ms["steps"][0]["state"] == "pending"


def test_8_direct_deploy_with_automatic_backup_and_1click_telegram_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    # Default staging_first_required() MUST be False
    assert staging_first_required() is False

    _seed_webflow_theme(tmp_path, "mock-shop")
    plans = ReviewPlans(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        transport_factory=lambda site: LocalTree(site.files_root, tmp_path / "wp_files_mock" / site.id),
    )
    monkeypatch.setattr(
        "ecom_ops.wp_ops.review.checks.run_php_lint",
        lambda files, artifact_dir: {
            "job": "php_lint",
            "status": "passed",
            "summary": "php -l: 1 PHP file(s), exit 0",
            "command": ["/usr/bin/php", "-l", "<reviewed-file>"],
            "started_at": "2026-12-17T19:00:00+00:00",
            "finished_at": "2026-12-17T19:00:01+00:00",
            "exit_code": 0,
            "artifact_path": None,
            "executed": True,
            "simulated": False,
        },
    )
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Ta bort Din i footer",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    pid = opened.data["plan_id"]
    patched = plans.patch_file(
        "mock-shop",
        pid,
        "functions.php",
        "<?php\n// child functions\n",
        "<?php\n// child functions updated\n",
        actor="oscar",
    )
    assert patched.ok is True
    checked = plans.run_checks("mock-shop", pid, actor="oscar")
    assert checked.ok is True and checked.data["status"] == "tests_passed"

    # Point live prod tree to a local Mock/LocalTree transport so DeployOrchestrator & ChangeRollbackService run end-to-end
    prod_functions = tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "functions.php"
    assert "// child functions\n" in prod_functions.read_text(encoding="utf-8")

    # Stub WpBridgeClient / DeployOrchestrator transport with an in-memory/local-tree mock Bridge
    from ecom_ops.integrations.wp.bridge_client import WpBridgeClient

    class _DummyTransport:
        is_mock = True
        base_url = "https://mock-shop.example.test"

    class _FakeBridge(WpBridgeClient):
        def __init__(self) -> None:
            super().__init__(site_id="mock-shop", transport=_DummyTransport())  # type: ignore[arg-type]

        def health(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "wp_version": "6.7", "php_version": "8.3", "woocommerce_version": "9.0"}

        def get_snapshot(self, *, kind: str, slug: str, path: str, **_kw: Any) -> dict[str, Any]:
            import base64
            import hashlib

            fp = tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / slug / path
            raw = fp.read_bytes()
            return {"exists": True, "content": base64.b64encode(raw).decode("ascii"), "sha256": hashlib.sha256(raw).hexdigest()}

        def apply_files(self, *, change_id: str, kind: str, slug: str, entries: list[dict[str, Any]], files: dict[str, bytes], **_kw: Any) -> dict[str, Any]:
            for e in entries:
                rel = e["path"]
                fp = tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / slug / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(files[rel])
            return {"ok": True, "http_status": 200, "canary_results": [{"path": "/", "status": 200}]}

        def rollback(self, *, change_id: str, kind: str, slug: str, entries: list[dict[str, Any]], files: dict[str, bytes], **_kw: Any) -> dict[str, Any]:
            for e in entries:
                rel = e["path"]
                fp = tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / slug / rel
                fp.write_bytes(files[rel])
            return {"ok": True, "http_status": 200}

    fake_bc = _FakeBridge()
    monkeypatch.setattr("ecom_ops.wp_ops.deploy_orchestrator.DeployOrchestrator._select_transport", lambda self, site, **_kw: ("bridge", fake_bc))
    monkeypatch.setattr("ecom_ops.integrations.wp.bridge_client.bridge_client_for_site", lambda site, **_kw: fake_bc)

    # Enable restore for rollback test
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")

    jstore = TelegramJobStore(tmp_path / "telegram_jobs.sqlite3")
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),
        proposal_store=jstore,
    )

    # 1. /wp plan <wr-*> as Oscar shows 1-click "Skicka till prod" (`wpreview:deploy_live:<wr-*>`)
    plan_reply = bot.handle(100, f"/wp plan {pid}")
    oscar_btns = _extract_buttons(plan_reply)
    assert any(b.payload == f"wpreview:deploy_live:{pid}" for b in oscar_btns), oscar_btns
    assert "Automatisk backup" in plan_reply.text

    # Non-Oscar (Jonatan) cannot execute wpreview:deploy_live
    denied = bot.handle_callback(300, f"wpreview:deploy_live:{pid}")
    assert "Oscar" in denied.text

    # 2. Oscar clicks wpreview:deploy_live:<wr-*> -> deploys to prod with Change Vault backup + returns 1-click rollback button!
    deploy_reply = bot.handle_callback(100, f"wpreview:deploy_live:{pid}")
    assert "✅ Live på mock-shop" in deploy_reply.text
    assert "// child functions updated\n" in prod_functions.read_text(encoding="utf-8")
    rb_btns = _extract_buttons(deploy_reply)
    rb_payloads = [b.payload for b in rb_btns if b.payload and b.payload.startswith("wprollback:exec:")]
    assert len(rb_payloads) == 1, rb_btns
    rb_cb = rb_payloads[0]
    assert len(rb_cb.encode("utf-8")) <= 64
    parsed_rb = parse_callback(rb_cb)
    assert parsed_rb is not None
    change_id = parsed_rb.target_id

    # Change Vault recorded the backup
    ledger_row = ChangeLedger(data_dir=tmp_path).get_change("mock-shop", change_id)
    assert ledger_row is not None and ledger_row["status"] == "applied"

    # Non-Oscar (Jonatan) cannot trigger 1-click rollback
    denied_rb = bot.handle_callback(300, rb_cb)
    assert "Oscar" in denied_rb.text

    # 3. Oscar clicks wprollback:exec:<chg-*> -> restores previous code!
    rb_reply = bot.handle_callback(100, rb_cb)
    assert "⏪ Backup" in rb_reply.text
    assert "// child functions\n" in prod_functions.read_text(encoding="utf-8")

    # Replay of single-use rollback button is rejected
    replay_rb = bot.handle_callback(100, rb_cb)
    assert "redan använd" in replay_rb.text or "ogiltig" in replay_rb.text


def test_9_opt_in_staging_first_required_enforces_4_stage_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    assert staging_first_required() is True

    _seed_webflow_theme(tmp_path, "mock-shop")
    _seed_webflow_theme(tmp_path, "mock-staging")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    monkeypatch.setattr(
        "ecom_ops.wp_ops.review.checks.run_php_lint",
        lambda files, artifact_dir: {
            "job": "php_lint",
            "status": "passed",
            "summary": "php -l ok",
            "command": ["/usr/bin/php", "-l", "<reviewed-file>"],
            "started_at": "2026-12-17T19:00:00+00:00",
            "finished_at": "2026-12-17T19:00:01+00:00",
            "exit_code": 0,
            "artifact_path": None,
            "executed": True,
            "simulated": False,
        },
    )
    opened = plans.open("mock-shop", "theme", "azom-child", actor="oscar", verified_theme=VerifiedTheme("azom-child", "parent-base"))
    pid = opened.data["plan_id"]
    plans.patch_file("mock-shop", pid, "functions.php", "<?php\n// child functions\n", "<?php\n// v2\n", actor="oscar")
    plans.run_checks("mock-shop", pid, actor="oscar")

    jstore = TelegramJobStore(tmp_path / "telegram_jobs.sqlite3")
    bot = BotHandler(
        store=ConversationStore(tmp_path / "conv.sqlite3"),
        proposal_store=jstore,
    )
    plan_reply = bot.handle(100, f"/wp plan {pid}")
    payloads = [b.payload for b in _extract_buttons(plan_reply) if b.payload]
    assert f"wpreview:stg_push:{pid}" in payloads
    assert f"wpreview:deploy_live:{pid}" not in payloads
