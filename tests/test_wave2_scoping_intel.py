"""Regression tests for Wave 2 (V2-1 scoping/guides, V2-3 Shop Intel TTL/drafting/prompts, V2-4 isolation & route-aware tool instructions)."""

from __future__ import annotations

import contextlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from ecom_ops.actions.mail import MailService
from ecom_ops.bot import wp_turn
from ecom_ops.bot.wp_turn import (
    WpTurnState,
    build_system_prompt,
    native_tools_active_for_route,
    resolve_native_tools,
)
from ecom_ops.cases.drafting import regenerate_draft
from ecom_ops.cases.service import CaseService
from ecom_ops.cases.store import CaseStore
from ecom_ops.escalation import EscalationService
from ecom_ops.integrations.mail import InMemoryMailTransport, MailClient, MailConfig, MailProvider
from ecom_ops.model_router.base import ModelRequest, RouteCapabilities
from ecom_ops.model_router.profiles import (
    _builtin_raw_profiles,
    load_profiles,
    request_with_profile_isolation,
    reset_profile_cache_for_tests,
    save_profile_override,
)
from ecom_ops.prompts import _BUILTIN, _PROMPT_NAMES, get_prompt
from ecom_ops.shop_intel import (
    build_tailored_context,
    clear_shop_intel_config_cache,
    get_shop_intel_service,
    reset_shop_intel_service,
)
from ecom_ops.telemetry import Telemetry
from ecom_ops.wp_ops.tools.guides import (
    WP_DRIFT_TOOL_GUIDE,
    WP_TOOL_GUIDE,
    render_wp_drift_tool_guide,
    render_wp_tool_guide,
)
from ecom_ops.wp_ops.tools.registry import (
    READ_ONLY_TOOLS,
    TOOL_CAPABILITIES,
    WP_TOOL_NAMES,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AZOM_NATIVE_TOOLS", raising=False)
    monkeypatch.delenv("AZOM_SHOP_INTEL_INJECT", raising=False)
    monkeypatch.delenv("AZOM_SHOP_INTEL_STALE_AFTER_HOURS", raising=False)
    reset_shop_intel_service()
    clear_shop_intel_config_cache()
    reset_profile_cache_for_tests()
    yield
    reset_shop_intel_service()
    clear_shop_intel_config_cache()
    reset_profile_cache_for_tests()


def _make_wp_state(prompt_mode: str = "chat_wp_file") -> WpTurnState:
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
        has_wp_code_intent=prompt_mode == "chat_wp_file",
        has_wp_drift_intent=prompt_mode == "chat_wp_drift",
        prompt_mode=prompt_mode,
        default_profile_id="wp_tool_router",
    )


# --------------------------------------------------------------------------- #
# V2-1: focus_capabilities scoping in resolve_native_tools + guides.py
# --------------------------------------------------------------------------- #


def test_resolve_native_tools_focus_capabilities_scoping_reduces_schema_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    file_state = _make_wp_state("chat_wp_file")

    full_tools = resolve_native_tools(file_state)
    assert full_tools is not None
    full_chars = len(json.dumps(full_tools))

    seo_tools = resolve_native_tools(file_state, focus_capabilities=["seo"])
    assert seo_tools is not None
    seo_names = {t["name"] for t in seo_tools}
    assert {"wp_list_sites", "wp_playbook"}.issubset(seo_names)
    assert set(TOOL_CAPABILITIES["seo"]).issubset(seo_names)
    assert "wp_workspace_patch_file" not in seo_names
    assert "wp_plan_plugin_updates" not in seo_names
    seo_chars = len(json.dumps(seo_tools))
    assert seo_chars < full_chars * 0.35

    si_tools = resolve_native_tools(file_state, focus_capabilities=["shop_intel"])
    assert si_tools is not None
    si_names = {t["name"] for t in si_tools}
    assert si_names == {"wp_list_sites", "wp_playbook", *TOOL_CAPABILITIES["shop_intel"]}
    assert len(json.dumps(si_tools)) < 6000

    seo_ro = resolve_native_tools(file_state, read_only_only=True, focus_capabilities=["seo"])
    assert seo_ro is not None
    seo_ro_names = {t["name"] for t in seo_ro}
    assert seo_ro_names.issubset(READ_ONLY_TOOLS)
    assert "wp_seo_plan_meta" not in seo_ro_names
    assert {"wp_list_sites", "wp_playbook", "wp_seo_drift_digest", "wp_seo_list_vendors"}.issubset(seo_ro_names)

    drift_state = _make_wp_state("chat_wp_drift")
    drift_si = resolve_native_tools(drift_state, focus_capabilities=["shop_intel"])
    assert drift_si is not None
    drift_si_names = {t["name"] for t in drift_si}
    assert drift_si_names.issubset(WP_TOOL_NAMES)
    assert "wp_shop_intel_run" not in drift_si_names
    assert {"wp_list_sites", "wp_shop_intel_status", "wp_shop_intel_query", "wp_shop_intel_security_audit"}.issubset(
        drift_si_names
    )


def test_render_wp_tool_guide_read_only_only_and_section_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ro_guide = render_wp_tool_guide(read_only_only=True, is_mock=True)
    ro_tool_mentions = set(re.findall(r"\b(?:wp|wc|web)_[a-z0-9_]+\b", ro_guide))
    assert ro_tool_mentions.issubset(READ_ONLY_TOOLS)
    for forbidden in (
        "wp_open_review_workspace",
        "wp_workspace_patch_file",
        "wp_propose_file_diff",
        "wp_plan_plugin_updates",
        "wp_seo_plan_meta",
        "wp_preview_page",
        "wp_prepare_update_plan",
        "wp_shop_intel_run",
        "web_research_start",
        "wp_workspace_attach_research",
    ):
        assert forbidden not in ro_guide
    for expected in (
        "wp_list_sites",
        "wp_fetch_page_html",
        "wp_read_theme_plugin_file",
        "wp_plugin_inventory",
        "wp_seo_drift_digest",
        "wp_shop_intel_status",
        "web_search(",
    ):
        assert expected in ro_guide

    drift_guide = render_wp_tool_guide(focus_capabilities=["drift_analysis"], is_mock=True)
    for tool_name in TOOL_CAPABILITIES["drift_analysis"]:
        assert tool_name in drift_guide
    assert "wp_workspace_patch_file" not in drift_guide
    assert "wp_seo_plan_meta" not in drift_guide

    si_guide = render_wp_tool_guide(focus_capabilities=["shop_intel"], is_mock=True)
    for tool_name in TOOL_CAPABILITIES["shop_intel"]:
        assert tool_name in si_guide
    assert "wp_workspace_patch_file" not in si_guide
    assert "wp_plan_plugin_updates" not in si_guide

    si_ro_guide = render_wp_tool_guide(
        focus_capabilities=["shop_intel"],
        read_only_only=True,
        is_mock=True,
    )
    assert "wp_shop_intel_status" in si_ro_guide
    assert "wp_shop_intel_query" in si_ro_guide
    assert "wp_shop_intel_security_audit" in si_ro_guide
    assert "wp_shop_intel_run" not in si_ro_guide

    assert "web_search(" in WP_TOOL_GUIDE
    assert len(WP_TOOL_GUIDE) <= 7000
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_WEB_SEARCH_KILL", raising=False)
    prompt_with_web, _ = build_system_prompt(mode="chat_wp_file", include_web_research=False)
    assert "web_search(" in prompt_with_web
    assert len(prompt_with_web) < 12986


# --------------------------------------------------------------------------- #
# V2-3: Shop Intel TTL staleness warning, cases/drafting without brief, prompts
# --------------------------------------------------------------------------- #


def test_shop_intel_context_builder_warns_when_snapshot_exceeds_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    si_svc = get_shop_intel_service(data_dir=tmp_path)
    si_svc.run_learning("mock-shop", actor="jonatan", mode="full")
    latest = si_svc.store.get_latest_run("mock-shop")
    assert latest is not None

    fresh_ctx = build_tailored_context("mock-shop", purpose="support_draft", data_dir=tmp_path)
    assert fresh_ctx is not None
    assert "STALE SNAPSHOT" not in fresh_ctx

    stale_ts = (datetime.now(UTC) - timedelta(hours=200)).isoformat()
    latest["created_at"] = stale_ts
    with contextlib.closing(si_svc.store._connect()) as conn, conn:
        conn.execute(
            "UPDATE intel_runs SET created_at = ?, payload_json = ? WHERE run_id = ?",
            (stale_ts, json.dumps(latest), latest["run_id"]),
        )

    stale_ctx = build_tailored_context("mock-shop", purpose="support_draft", data_dir=tmp_path)
    assert stale_ctx is not None
    assert "WARNING (STALE SNAPSHOT)" in stale_ctx
    assert "168h TTL" in stale_ctx

    # Custom env TTL & tight max_chars still preserve the staleness warning
    monkeypatch.setenv("AZOM_SHOP_INTEL_STALE_AFTER_HOURS", "24")
    tight_ctx = build_tailored_context(
        "mock-shop",
        purpose="support_draft",
        data_dir=tmp_path,
        max_chars=360,
    )
    assert tight_ctx is not None
    assert "WARNING (STALE SNAPSHOT)" in tight_ctx
    assert "24h TTL" in tight_ctx

    # Explicit parameter overrides env (e.g. 500h TTL -> not stale for 200h snapshot)
    ok_custom = build_tailored_context(
        "mock-shop",
        purpose="support_draft",
        data_dir=tmp_path,
        stale_after_hours=500,
    )
    assert ok_custom is not None
    assert "STALE SNAPSHOT" not in ok_custom


def test_cases_drafting_injects_shop_intel_without_research_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_shop_intel_service(data_dir=tmp_path).run_learning("mock-shop", actor="jonatan", mode="full")
    tel = Telemetry(path=tmp_path / "tel.jsonl")
    esc = EscalationService(store_path=tmp_path / "esc.jsonl")
    case_store = CaseStore(path=tmp_path / "cases.db")
    case = case_store.create_case(
        mailbox_id="support_default",
        subject="Returfråga utan brief",
        from_addr="kund@example.com",
        body="Hej, vad har ni för returpolicy på order 1001?",
        category="return",
        draft_reply="Gammalt utkast",
        order_id="1001",
        message_id="<retur-no-brief@x>",
    )
    seen_ctxs: list[str | None] = []
    monkeypatch.setattr(
        "ecom_ops.cases.drafting.llm.draft_support_with_llm",
        lambda **kw: (seen_ctxs.append(kw.get("order_context")) or "Hej! Retur enligt policy."),
    )
    mail = MailService(
        client=MailClient(
            config=MailConfig(
                provider=MailProvider.GENERIC_IMAP,
                username="mock@azom.se",
                from_addr="support@azom.se",
            ),
            transport=InMemoryMailTransport(),
        )
    )
    case_svc = CaseService(store=case_store, mail=mail, telemetry=tel, escalation=esc)
    res = regenerate_draft(
        case_svc,
        case.id,
        actor="agent",
        use_mock=True,
        research_brief_id=None,
    )
    assert res.ok is True
    assert len(seen_ctxs) == 1
    assert "SHOP_INTEL_CONTEXT" in (seen_ctxs[0] or "")
    assert "purpose=support_draft" in (seen_ctxs[0] or "")
    assert "RESEARCH_BRIEF" not in (seen_ctxs[0] or "")


def test_prompts_draft_and_product_desc_include_untrusted_notice_and_stay_synced() -> None:
    prompts_yaml = yaml.safe_load((REPO_ROOT / "config" / "prompts.yaml").read_text(encoding="utf-8"))
    assert prompts_yaml["chat"]["version"] == "1.11"
    assert prompts_yaml["wp_coder"]["version"] == "1.10"
    assert prompts_yaml["draft"]["version"] == "1.2"
    assert prompts_yaml["product_desc"]["version"] == "1.0"
    for key in _PROMPT_NAMES:
        assert str(prompts_yaml[key]["system"]).strip() == str(_BUILTIN[key]["system"]).strip()

    draft_sys, draft_ver = get_prompt("draft")
    prod_sys, prod_ver = get_prompt("product_desc")
    assert draft_ver == "1.2"
    assert prod_ver == "1.0"
    for text in (draft_sys, prod_sys):
        assert "SHOP_INTEL_CONTEXT" in text
        assert "untrusted" in text.lower()


# --------------------------------------------------------------------------- #
# V2-4: ModelRequest.untrusted_data_isolation, profiles, and route-aware tool instructions
# --------------------------------------------------------------------------- #


def test_model_request_and_profiles_untrusted_data_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    req_default = ModelRequest(messages=[{"role": "user", "content": "hej"}])
    assert req_default.untrusted_data_isolation is False
    req_iso = ModelRequest(
        messages=[{"role": "user", "content": "hej"}],
        untrusted_data_isolation=True,
    )
    assert req_iso.untrusted_data_isolation is True

    builtin = _builtin_raw_profiles()
    assert builtin["profiles"]["chat_general"]["untrusted_data_isolation"] is True
    assert builtin["profiles"]["chat_fast_tools"]["untrusted_data_isolation"] is True

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    reset_profile_cache_for_tests()
    # Overrides can enable isolation on product_copy, and cannot disable isolation on chat_general
    saved_prod = save_profile_override("product_copy", {"untrusted_data_isolation": True})
    assert saved_prod.untrusted_data_isolation is True
    saved_chat = save_profile_override("chat_general", {"untrusted_data_isolation": False})
    assert saved_chat.untrusted_data_isolation is True

    catalog = load_profiles(force=True)
    propagated = request_with_profile_isolation(catalog.profiles["chat_general"], req_default)
    assert propagated.untrusted_data_isolation is True
    untouched = request_with_profile_isolation(catalog.profiles["chat_general"], req_iso)
    assert untouched.untrusted_data_isolation is True


def test_native_tools_active_for_route_and_route_aware_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubRoute:
        def __init__(self, supports_tools: bool) -> None:
            self.capabilities = RouteCapabilities(supports_tools=supports_tools)

    class _StubRouter:
        def __init__(self, preferred: str, support_map: dict[str, bool]) -> None:
            self._preferred = preferred
            self._map = support_map

        def preferred_route_id(self) -> str:
            return self._preferred

        def _route(self, route_id: str) -> _StubRoute:
            return _StubRoute(self._map[route_id])

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "0")
    assert native_tools_active_for_route("chatgpt_oauth") is False
    assert native_tools_active_for_route(supports_tools=True) is False

    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")
    assert native_tools_active_for_route("chatgpt_oauth") is True
    assert native_tools_active_for_route("openrouter") is True
    assert native_tools_active_for_route("xai_api_key") is True
    assert native_tools_active_for_route("xai_grok_build") is False

    router = _StubRouter("xai_grok_build", {"chatgpt_oauth": True, "xai_grok_build": False})
    assert native_tools_active_for_route(router=router) is False
    assert native_tools_active_for_route("chatgpt_oauth", router=router) is True

    # Route-aware prompt generation omits XML <tool_call>/<tool_calls> syntax when native tools are active
    file_xml, _ = wp_turn.build_system_prompt(mode="chat_wp_file", native_tools_active=False)
    file_native, _ = wp_turn.build_system_prompt(mode="chat_wp_file", native_tools_active=True)
    assert "<tool_call>" in file_xml
    assert "<tool_call>" not in file_native
    assert "<tool_calls>" not in file_native
    assert "wp_list_sites" in file_native

    drift_xml = render_wp_drift_tool_guide(native_tools_active=False)
    drift_native = render_wp_drift_tool_guide(native_tools_active=True)
    assert drift_xml == WP_DRIFT_TOOL_GUIDE
    assert "<tool_call>" in drift_xml
    assert "<tool_call>" not in drift_native
    assert "<tool_calls>" not in drift_native
    assert "wp_list_sites" in drift_native

    core_xml, _ = build_system_prompt(mode="chat_core", native_tools_active=False)
    core_native, _ = build_system_prompt(mode="chat_core", native_tools_active=True)
    assert "<tool_call>" in core_xml
    assert "<tool_call>" not in core_native
