"""Tests for the read-only ``wp_staging_status`` tool, paired-prod checks, and staging playbook."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from _helpers import passing_catalog

from ecom_ops.wp_ops import review_plan as review_plan_mod
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS, get_playbook, select_playbooks
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.drift_loop import _BRIDGE_READ_TOOLS
from ecom_ops.wp_ops.tools.guides import WP_DRIFT_TOOL_GUIDE, WP_TOOL_GUIDE
from ecom_ops.wp_ops.tools.registry import (
    ALL_FILE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_REGISTRY,
    UNTRUSTED_OUTPUT_TOOLS,
    WP_TOOL_NAMES,
)


def _setup_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    registry_path: Path | None = None,
) -> tuple[WpOpsService, WpAgentTools]:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AZOM_WP_DEPLOY_KILL", raising=False)
    svc = WpOpsService(data_dir=tmp_path, registry_path=registry_path)
    return svc, WpAgentTools(service=svc)


def test_wp_staging_status_registered_and_zero_execution_tools() -> None:
    assert "wp_staging_status" in TOOL_REGISTRY
    assert "wp_staging_status" in WP_TOOL_NAMES
    assert "wp_staging_status" in ALL_FILE_TOOLS
    assert "wp_staging_status" in READ_ONLY_TOOLS
    assert "wp_staging_status" in PARALLEL_SAFE_TOOLS
    assert "wp_staging_status" in _BRIDGE_READ_TOOLS
    assert "wp_staging_status" in UNTRUSTED_OUTPUT_TOOLS
    assert "wp_staging_status" in WP_DRIFT_TOOL_GUIDE
    assert "wp_staging_status" in WP_TOOL_GUIDE

    spec = TOOL_REGISTRY["wp_staging_status"]
    assert spec.read_only is True
    assert spec.parallel_safe is True
    assert spec.expose_to_llm is True
    assert spec.schema.get("additionalProperties") is False
    assert set(spec.schema["properties"]) == {
        "site_id",
        "component_kind",
        "component_slug",
        "verify_plan_id",
        "verify_target",
    }

    # Zero LLM-callable deploy/promote/staging-approve execution tools exist in TOOL_REGISTRY.
    forbidden_exact = {
        "wp_staging_deploy",
        "wp_deploy_to_staging",
        "wp_promote_to_production",
        "wp_promote",
        "wp_staging_approve",
        "wp_staging_reject",
        "wp_apply_staging",
        "wp_request_production",
        "wp_deploy_production",
        "wp_verify_change",
        "wp_rollback_file",
    }
    assert forbidden_exact.isdisjoint(TOOL_REGISTRY)
    forbidden_re = re.compile(r"(?:deploy|promote|staging_approve|staging_reject|push_draft)")
    read_only_verify_allowlist = {"wp_verify_deploy_coverage"}
    for tool_name in TOOL_REGISTRY:
        if tool_name in read_only_verify_allowlist:
            spec = TOOL_REGISTRY[tool_name]
            assert spec.read_only is True
            assert spec.mutates_workspace is False
            continue
        assert not forbidden_re.search(tool_name), f"Unexpected execution tool in TOOL_REGISTRY: {tool_name}"


def test_wp_staging_status_dispatch_mock_paired_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools = _setup_tools(tmp_path, monkeypatch)

    for actor in ("jonatan", "oscar", "agent"):
        res = tools.execute("wp_staging_status", {"site_id": "mock-shop"}, actor=actor)
        assert res.data["ok"] is True, f"actor={actor} failed: {res.data}"
        assert res.data["site_id"] == "mock-shop"
        assert res.data["environment"] == "production"
        assert res.data["paired"] is True
        assert res.data["production_site_id"] == "mock-shop"
        assert res.data["staging_site_id"] == "mock-staging"
        assert res.data["staging_url"].startswith("https://")
        safety = res.data["staging_safety"]
        assert isinstance(safety, dict)
        assert safety["safe_for_staging_deploy"] is True
        assert safety["noindex_ok"] is True
        assert safety["mail_sink_active"] is True
        assert safety["webhooks_paused"] is True
        assert safety["payment_gateways_safe"]["safe"] is True
        assert safety["blocking_reasons"] == []
        assert res.data["parity"] is None
        assert res.data["pending_staging_review"] == []
        assert res.data["ready_for_promotion"] == []
        assert res.data["gates"]["staging_first_required"] is False
        assert res.data["dashboard_path"] == "/wp/mock-shop"
        assert res.data["live_calls"] is False

    parity_res = tools.execute(
        "wp_staging_status",
        {
            "site_id": "mock-shop",
            "component_kind": "theme",
            "component_slug": "twentytwentyfive",
        },
        actor="jonatan",
    )
    assert parity_res.data["ok"] is True
    parity = parity_res.data["parity"]
    assert isinstance(parity, dict)
    assert parity["kind"] == "theme"
    assert parity["slug"] == "twentytwentyfive"
    assert parity["in_sync"] is True
    assert parity["prod_count"] >= 1
    assert parity["staging_count"] >= 1
    assert parity["changed_files"] == []


def test_wp_staging_status_rbac_and_argument_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc, tools = _setup_tools(tmp_path, monkeypatch)

    denied = tools.execute("wp_staging_status", {"site_id": "mock-shop"}, actor="unknown-actor")
    assert denied.data["ok"] is False
    assert denied.data["error_class"] == "AccessDenied"

    for bad_args in (
        {"site_id": "mock-shop", "component_kind": "theme"},
        {"site_id": "mock-shop", "component_slug": "twentytwentyfive"},
        {"site_id": "mock-shop", "component_kind": "core", "component_slug": "wp"},
        {"site_id": "mock-shop", "component_kind": "theme", "component_slug": "../etc"},
        {"site_id": "mock-shop", "url": "https://staging.azom.no"},
    ):
        bad = tools.execute("wp_staging_status", bad_args, actor="jonatan")
        assert bad.data["ok"] is False
        assert bad.data["error_class"] == "InvalidToolArguments"


def _seed_mock_theme(tmp_path: Path, site_id: str, slug: str = "azom-child") -> None:
    theme_dir = tmp_path / "wp_files_mock" / site_id / "wp-content" / "themes" / slug
    (theme_dir / "assets").mkdir(parents=True, exist_ok=True)
    (theme_dir / "style.css").write_text("/* Theme Name: Azom Child */\n", encoding="utf-8")


def test_paired_prod_run_checks_exposes_stage_button_and_staging_queues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tools = _setup_tools(tmp_path, monkeypatch)
    _seed_mock_theme(tmp_path, "mock-shop")
    _seed_mock_theme(tmp_path, "mock-staging")
    monkeypatch.setattr(review_plan_mod, "run_catalog", passing_catalog)

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "CTA polish"},
        actor="oscar",
    )
    assert opened.data["ok"] is True
    plan_id = opened.data["plan_id"]

    created = tools.execute(
        "wp_workspace_create_file",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "path": "assets/cta.css",
            "content": ".azom-cta { border-radius: 8px; }\n",
        },
        actor="oscar",
    )
    assert created.data["ok"] is True

    checked = tools.execute(
        "wp_workspace_run_checks",
        {"site_id": "mock-shop", "plan_id": plan_id},
        actor="oscar",
    )
    assert checked.data["ok"] is True
    assert checked.data["status"] == "tests_passed"
    assert checked.data["staging_ready"] is True
    assert checked.data["staging_site_id"] == "mock-staging"
    assert checked.data["staging_url"].startswith("https://")
    assert checked.review_stage_plan_id == plan_id
    assert "artifact_path" not in json.dumps(checked.data)

    plan_row = ReviewPlans(data_dir=tmp_path).get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    base_sha = str(plan_row["base_sha256"])
    work_sha = str(plan_row["work_sha256"])

    deployed = svc.deploy_to_staging(
        "mock-shop",
        plan_id,
        base_sha256=base_sha,
        work_sha256=work_sha,
        actor="oscar",
    )
    assert deployed.ok is True

    st_pending = tools.execute("wp_staging_status", {"site_id": "mock-shop"}, actor="jonatan")
    assert st_pending.data["ok"] is True
    assert [row["plan_id"] for row in st_pending.data["pending_staging_review"]] == [plan_id]
    assert st_pending.data["ready_for_promotion"] == []

    approved = svc.approve_staging_review(
        "mock-shop",
        plan_id,
        work_sha256=work_sha,
        actor="jonatan",
        note="Ser bra ut på staging.",
    )
    assert approved.ok is True

    st_ready = tools.execute("wp_staging_status", {"site_id": "mock-shop"}, actor="oscar")
    assert st_ready.data["ok"] is True
    assert st_ready.data["pending_staging_review"] == []
    assert len(st_ready.data["ready_for_promotion"]) == 1
    ready_row = st_ready.data["ready_for_promotion"][0]
    assert ready_row["plan_id"] == plan_id
    assert ready_row["approved_by"] == "jonatan"
    assert ready_row["status"] == "staging_approved"


def test_unpaired_prod_site_reports_not_paired_and_suppresses_stage_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry_file = tmp_path / "wp_sites.unpaired.yaml"
    registry_file.write_text(
        "sites:\n"
        "  - id: solo-prod\n"
        "    display_name: Solo Prod\n"
        "    canonical_url: https://solo.example.test\n"
        "    environment: production\n"
        "    business_owner: customer\n"
        "    hosting_provider: unconfigured\n"
        "    wordpress_version: '6.7'\n"
        "    php_version: '8.3'\n"
        "    woocommerce: true\n"
        "    critical_urls:\n"
        "      - https://solo.example.test/\n"
        "    maintenance_window: 'not agreed'\n"
        "    secret_ref: WP_SECRET_SOLO\n"
        "    files_root: /var/www/solo\n"
        "    ssh_host: solo.example.test\n"
        "    alert_owner: unassigned\n"
        "    alert_confirmations: 2\n"
        "    check_interval_seconds: 300\n"
        "    timeout_seconds: 10\n"
        "    dedupe_window_seconds: 30\n"
        "    capabilities:\n"
        "      hosting_api: unknown\n"
        "      wp_cli: unknown\n"
        "      staging: unknown\n"
        "      backup: unknown\n"
        "      restore: unknown\n"
        "      uptime: available\n"
        "      security_scanner: unknown\n",
        encoding="utf-8",
    )
    _svc, tools = _setup_tools(tmp_path, monkeypatch, registry_path=registry_file)
    _seed_mock_theme(tmp_path, "solo-prod")
    monkeypatch.setattr(review_plan_mod, "run_catalog", passing_catalog)

    st = tools.execute("wp_staging_status", {"site_id": "solo-prod"}, actor="jonatan")
    assert st.data["ok"] is True
    assert st.data["paired"] is False
    assert st.data["staging_site_id"] == ""

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "solo-prod", "kind": "theme", "slug": "azom-child", "summary": "Solo edit"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]
    tools.execute(
        "wp_workspace_create_file",
        {
            "site_id": "solo-prod",
            "plan_id": plan_id,
            "path": "assets/solo.css",
            "content": ".solo { color: #111; }\n",
        },
        actor="oscar",
    )
    checked = tools.execute(
        "wp_workspace_run_checks",
        {"site_id": "solo-prod", "plan_id": plan_id},
        actor="oscar",
    )
    assert checked.data["ok"] is True
    assert checked.data["staging_ready"] is False
    assert checked.data["staging_site_id"] == ""
    assert checked.review_stage_plan_id is None


def test_staging_mirror_and_promotion_playbook() -> None:
    assert "staging_mirror_and_promotion" in PLAYBOOK_TOPICS
    assert len(PLAYBOOK_TOPICS) == 27
    pb = get_playbook("staging_mirror_and_promotion")
    assert pb["ok"] is True
    assert len(pb["steps"]) == 4
    assert "wp_staging_status" in pb["tools"]
    assert "staging.azom.no" in pb["summary"]
    matched = select_playbooks("Hur fungerar 4-stegs staging-kopia och promovering till produktion?")
    assert matched and matched[0]["topic"] == "staging_mirror_and_promotion"


def test_chat_wp_file_exposes_wp_staging_status_and_4_stage_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix #5 (tools) & #9: chat_wp_file exposes wp_staging_status in focused guide & native tools, and uses 4-stage policy."""
    from ecom_ops.bot.wp_turn import WpTurnState, resolve_focus_capabilities, resolve_native_tools
    from ecom_ops.wp_ops.tools.guides import render_wp_tool_guide

    assert len(WP_TOOL_GUIDE) <= 7000
    assert "Prod/restore avstängda." not in WP_TOOL_GUIDE
    assert "4-stegs staging-kopia" in WP_TOOL_GUIDE

    dummy_state = WpTurnState(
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
    caps = resolve_focus_capabilities(dummy_state, user_message="Ändra knappfärgen på produktsidan")
    assert caps is not None
    assert "drift_analysis" not in caps

    focused_guide = render_wp_tool_guide(focus_capabilities=caps)
    assert "wp_staging_status" in focused_guide

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_FIRST_REQUIRED", "1")
    native_tools = resolve_native_tools(dummy_state, focus_capabilities=caps)
    assert native_tools is not None
    native_names = {str(t.get("name") or "") for t in native_tools}
    assert "wp_staging_status" in native_names

    # Unrelated strict scopes (e.g. shop_intel) must NOT be polluted with wp_staging_status
    si_only = resolve_native_tools(dummy_state, focus_capabilities=("shop_intel",))
    assert si_only is not None
    assert "wp_staging_status" not in {str(t.get("name") or "") for t in si_only}


def test_page_draft_and_product_edit_guidance_and_loop_nudge_unlock_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #2: prompts/guides/hints/playbook instruct wp_workspace_run_checks, and loop nudges it after preview."""
    import yaml

    from ecom_ops.prompts import _BUILTIN, get_prompt
    from ecom_ops.wp_ops.tools.loops import run_bounded_file_tool_loop
    from ecom_ops.wp_ops.tools.types import ToolOutput

    # 1. Guides, playbook, and synced prompts all instruct wp_workspace_run_checks
    assert "wp_preview_page → wp_workspace_run_checks" in WP_TOOL_GUIDE
    pb = get_playbook("new_page_and_sample_data")
    assert "wp_workspace_run_checks" in pb["tools"]
    assert any("wp_workspace_run_checks" in s for s in pb["steps"])

    prompts_yaml = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "config" / "prompts.yaml").read_text(encoding="utf-8")
    )
    assert prompts_yaml["chat"]["version"] == "1.11"
    assert prompts_yaml["wp_coder"]["version"] == "1.10"
    assert prompts_yaml["chat"] == _BUILTIN["chat"]
    assert prompts_yaml["wp_coder"] == _BUILTIN["wp_coder"]
    chat_sys, chat_ver = get_prompt("chat")
    coder_sys, coder_ver = get_prompt("wp_coder")
    assert chat_ver == "1.11" and "wp_workspace_run_checks" in chat_sys
    assert coder_ver == "1.10" and "wp_workspace_run_checks" in coder_sys

    # 2. Tool outputs for page_draft and product_edit mention wp_workspace_run_checks
    _svc, tools = _setup_tools(tmp_path, monkeypatch)
    _seed_mock_theme(tmp_path, "mock-shop")
    _seed_mock_theme(tmp_path, "mock-staging")
    monkeypatch.setattr(review_plan_mod, "run_catalog", passing_catalog)

    opened = tools.execute(
        "wp_open_review_workspace",
        {"site_id": "mock-shop", "kind": "theme", "slug": "azom-child", "summary": "Draft+Product"},
        actor="oscar",
    )
    plan_id = opened.data["plan_id"]
    draft_res = tools.execute(
        "wp_workspace_page_draft",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "slug": "kampanj-test",
            "title": "Kampanj Test",
            "page_type": "landing",
            "body_html": "<section><h1>Hej</h1></section>",
        },
        actor="oscar",
    )
    assert draft_res.data["ok"] is True
    assert "wp_workspace_run_checks" in draft_res.data["note"]

    prod_res = tools.execute(
        "wp_workspace_product_edit",
        {
            "site_id": "mock-shop",
            "plan_id": plan_id,
            "product_path": "/produkt/azom-pro-headset/",
            "title": "Azom Pro 2026",
        },
        actor="oscar",
    )
    assert prod_res.data["ok"] is True
    assert "wp_workspace_run_checks" in prod_res.data["hint"]

    # 3. Loop nudge: page_draft -> wp_preview_page -> model tries to stop -> nudge calls wp_workspace_run_checks
    orig_execute = tools.execute

    def _wrapped_execute(name: str, arguments: dict, **kwargs):
        if name == "wp_preview_page":
            return ToolOutput(
                {
                    "ok": True,
                    "site_id": "mock-shop",
                    "plan_id": plan_id,
                    "preview_kind": "standalone_page",
                    "preview_url": f"/wp/mock-shop/reviews/{plan_id}/preview/",
                    "visual_health": {"ok": True},
                },
                site_id="mock-shop",
            )
        return orig_execute(name, arguments, **kwargs)

    tools.execute = _wrapped_execute  # type: ignore[method-assign]

    prompts_seen: list[list[dict[str, str]]] = []
    step_preview = (
        "<tool_call>"
        + json.dumps({"name": "wp_preview_page", "arguments": {"site_id": "mock-shop", "plan_id": plan_id}})
        + "</tool_call>"
    )
    step_checks = (
        "<tool_call>"
        + json.dumps({"name": "wp_workspace_run_checks", "arguments": {"site_id": "mock-shop", "plan_id": plan_id}})
        + "</tool_call>"
    )
    responses = iter(
        [
            (step_preview, 0.0),
            ("Förhandsvisningen är klar!", 0.0),
            (step_checks, 0.0),
            ("Kontroller godkända och redo för staging!", 0.0),
        ]
    )

    def fake_complete(msgs: list[dict[str, str]]) -> tuple[str, float]:
        prompts_seen.append([dict(m) for m in msgs])
        return next(responses)

    first_call = (
        "<tool_call>"
        + json.dumps(
            {
                "name": "wp_workspace_page_draft",
                "arguments": {
                    "site_id": "mock-shop",
                    "plan_id": plan_id,
                    "slug": "kampanj-test-2",
                    "title": "Kampanj Test 2",
                    "page_type": "landing",
                    "body_html": "<section><h1>Kampanj</h1></section>",
                },
            }
        )
        + "</tool_call>"
    )
    loop_res = run_bounded_file_tool_loop(
        first_call,
        [{"role": "user", "content": "Skapa en kampanjsida i sandlådan"}],
        complete=fake_complete,
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        tools=tools,
    )
    assert loop_res.handled is True
    assert "wp_preview_page" in loop_res.completed_tools
    assert "wp_workspace_run_checks" in loop_res.completed_tools
    assert loop_res.review_stage_plan_id == plan_id
    assert any(
        "wp_workspace_run_checks" in m.get("content", "")
        for m in prompts_seen[2]
        if m.get("role") == "user"
    )


def test_wp_staging_status_never_flushes_cache_and_flags_recommendation(
    tmp_path, monkeypatch
) -> None:
    """Read-only tool wp_staging_status and non-admin actors must never call flush_cache()."""
    from _helpers import MOCK_REGISTRY, REPO_ROOT, passing_catalog, seed_mock_child_theme

    from ecom_ops.wp_ops.review.plans import ReviewPlans
    from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme
    from ecom_ops.wp_ops.staging_promotion import StagingPromotionService

    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_FILES_SSH", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("WP_SECRET_MOCK_SHOP", "shop-user:shop-pass")
    monkeypatch.setenv("WP_SECRET_MOCK_STAGING", "stg-user:stg-pass")
    monkeypatch.setattr("ecom_ops.wp_ops.review_plan.run_catalog", passing_catalog)

    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-shop",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Read guard test",
        verified_theme=VerifiedTheme("azom-child", "parent-base"),
    )
    assert opened.ok is True
    plan_id = str(opened.data["plan_id"])
    assert plans.patch_file(
        "mock-shop",
        plan_id,
        "style.css",
        ".btn { background: #111; color: #fff; }",
        ".btn { background: #0a7; color: #fff; }",
        actor="oscar",
    ).ok
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    base_sha = str(row["base_sha256"])
    work_sha = str(row["work_sha256"])

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok
    assert promo.approve_staging_review(
        "mock-shop", plan_id, work_sha256=work_sha, actor="jonatan", note="OK"
    ).ok
    assert promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    ).ok

    class _NoFlushBridge:
        is_live: bool = False

        def __init__(self) -> None:
            self.flush_calls = 0

        def health(self) -> dict[str, object]:
            return {
                "ok": True,
                "home_host": "mock-shop.example.test",
                "wordpress_version": "7.1.5",
                "woocommerce_version": "11.3.1",
                "php_version": "8.3.6",
            }

        def flush_cache(self, *, scope: str = "all", targets: object = None) -> dict[str, object]:
            del scope, targets
            self.flush_calls += 1
            return {"ok": True}

        def canary_probe(self, *, canary_paths: list[str] | None = None) -> dict[str, object]:
            return {
                "ok": False,
                "http_status": 500,
                "canary_results": [
                    {"path": p, "status": 500, "ok": False, "fatal_detected": False}
                    for p in (canary_paths or ["/"])
                ],
            }

    from ecom_ops.wp_ops import staging_promotion as _stg_prom

    orig_bridge_for_site = _stg_prom.bridge_client_for_site
    bc = _NoFlushBridge()
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: bc if site.id == "mock-shop" else orig_bridge_for_site(site),
    )

    # 1. Read-only actor calling verify_deployment must never trigger flush_cache.
    jonatan_ver = promo.verify_deployment(
        "mock-shop", plan_id, target="production", actor="jonatan", bridge_client=bc
    )
    assert jonatan_ver.ok is False
    assert jonatan_ver.data is not None
    assert jonatan_ver.data["verdict"] == "failed"
    assert jonatan_ver.data["cache_flushed_and_retried"] is False
    assert jonatan_ver.data["cache_flush_recommended"] is True
    assert bc.flush_calls == 0

    # 2. Even Oscar calling the read-only wp_staging_status tool must never trigger flush_cache.
    svc = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    tools = WpAgentTools(service=svc)
    status_out = tools.execute(
        "wp_staging_status",
        {"site_id": "mock-shop", "verify_plan_id": plan_id, "verify_target": "production"},
        actor="oscar",
        sticky_site_id="mock-shop",
        channel="telegram",
        conversation_id="telegram:100",
    )
    assert status_out.data["ok"] is True
    ver_block = (status_out.data or {}).get("deployment_verification") or {}
    assert ver_block.get("verdict") == "failed"
    assert ver_block.get("cache_flush_recommended") is True
    assert bc.flush_calls == 0
