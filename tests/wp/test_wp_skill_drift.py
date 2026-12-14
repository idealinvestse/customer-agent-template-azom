"""Regression tests preventing drift between WP ops code, playbooks, docs, and skill cards."""

from __future__ import annotations

import re
from pathlib import Path

from ecom_ops.model_router.router import ROUTE_IDS
from ecom_ops.research.firewall import MAX_QUERY_CHARS, MAX_URL_CHARS
from ecom_ops.research.profiles import list_profiles
from ecom_ops.research.tools import RESEARCH_TOOL_SCHEMAS
from ecom_ops.shop_intel.models import VALID_DOMAINS, VALID_MODES, VALID_PURPOSES
from ecom_ops.skill_loader import list_skills
from ecom_ops.wp_ops.agent_tools import (
    _FILE_READ_DEFAULT,
    _FILE_READ_MAX,
    ALL_FILE_TOOLS,
    FILE_LOOP_MAX_CALLS,
    FILE_LOOP_MAX_READS,
    FILE_LOOP_MAX_RESULT_BYTES,
    FILE_LOOP_MAX_SEARCHES,
    FILE_LOOP_MAX_TOTAL_BYTES,
    WP_TOOL_NAMES,
)
from ecom_ops.wp_ops.page_review_loop import PAGE_REVIEW_TOOLS
from ecom_ops.wp_ops.playbooks import PLAYBOOK_TOPICS, PLAYBOOKS
from ecom_ops.wp_ops.plugin_policy import AUTOUPDATE_PRESET_CHOICES
from ecom_ops.wp_ops.tools.registry import PARALLEL_SAFE_TOOLS, READ_ONLY_TOOLS, TOOL_REGISTRY

ROOT = Path(__file__).resolve().parents[2]

VALID_WP_TOOLS = frozenset(ALL_FILE_TOOLS) | frozenset(WP_TOOL_NAMES) | frozenset(PAGE_REVIEW_TOOLS)

# Legitimate WordPress/WooCommerce PHP API functions, output fields, and clarify
# category enums that share the wp_/wc_ prefix but are not agent tool names.
NON_TOOL_WP_IDENTIFIERS = frozenset(
    {
        "wc_get_order",
        "wc_tested_up_to",
        "wp_code",
        "wp_enqueue_script",
        "wp_enqueue_style",
        "wp_kses_post",
        "wp_verify_nonce",
        "wp_visual",
    }
)

WP_SKILL_CARDS = (
    ROOT / "skills" / "wordpress-page-builder" / "SKILL.md",
    ROOT / "skills" / "wordpress-plugin-dev" / "SKILL.md",
    ROOT / "skills" / "wordpress-plugin-ops" / "SKILL.md",
    ROOT / "skills" / "wordpress-review" / "SKILL.md",
    ROOT / "skills" / "wordpress-seo" / "SKILL.md",
    ROOT / "skills" / "wordpress-theme-dev" / "SKILL.md",
    ROOT / "skills" / "wordpress-ui-iteration" / "SKILL.md",
    ROOT / "skills" / "change-verification" / "SKILL.md",
)
ALL_SKILL_DOCS = (*WP_SKILL_CARDS, ROOT / "skills" / "ecom-ops" / "SKILL.md")
GUARDRAILS_DOC = ROOT / "docs" / "WP_SKILL_GUARDRAILS.md"
WORDPRESS_OPS_DOC = ROOT / "docs" / "WORDPRESS_OPS.md"
PLAYBOOKS_SRC = ROOT / "skills" / "ecom_ops" / "wp_ops" / "playbooks.py"

_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_WP_TOOL_TOKEN_RE = re.compile(r"(?<![./\w])((?:wp|wc)_[a-z][a-z0-9_]*)(?!\s*\.\s*\w)(?![/\w])")
_BARE_WP_PAGE_REVIEW_RE = re.compile(r"\bwp_page_review\b")


def _extract_backticked_wp_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for span in _BACKTICK_SPAN_RE.findall(text):
        for match in _WP_TOOL_TOKEN_RE.findall(span):
            tokens.add(match)
    return tokens


def test_playbooks_reference_only_real_wp_tools() -> None:
    assert NON_TOOL_WP_IDENTIFIERS.isdisjoint(VALID_WP_TOOLS)
    assert "wp_page_review" not in NON_TOOL_WP_IDENTIFIERS

    for topic in PLAYBOOK_TOPICS:
        entry = PLAYBOOKS[topic]
        unknown_tools = [tool for tool in entry["tools"] if tool not in VALID_WP_TOOLS]
        assert unknown_tools == [], f"playbooks[{topic!r}]['tools'] has unknown tools: {unknown_tools}"

    src = PLAYBOOKS_SRC.read_text(encoding="utf-8")
    assert not _BARE_WP_PAGE_REVIEW_RE.search(src), "bare wp_page_review drift found in playbooks.py"
    raw_tokens = set(_WP_TOOL_TOKEN_RE.findall(src)) - NON_TOOL_WP_IDENTIFIERS
    unknown_in_src = sorted(raw_tokens - VALID_WP_TOOLS)
    assert unknown_in_src == [], f"playbooks.py mentions non-existent WP tools: {unknown_in_src}"


def test_wp_skill_cards_and_guardrails_reference_only_real_wp_tools() -> None:
    for path in (*ALL_SKILL_DOCS, GUARDRAILS_DOC):
        text = path.read_text(encoding="utf-8")
        assert not _BARE_WP_PAGE_REVIEW_RE.search(text), f"bare wp_page_review drift in {path.relative_to(ROOT)}"
        found = _extract_backticked_wp_tokens(text) - NON_TOOL_WP_IDENTIFIERS
        unknown = sorted(found - VALID_WP_TOOLS)
        assert unknown == [], f"{path.relative_to(ROOT)} references unknown WP tools: {unknown}"

    wp_ops_doc = WORDPRESS_OPS_DOC.read_text(encoding="utf-8")
    assert not _BARE_WP_PAGE_REVIEW_RE.search(wp_ops_doc), "bare wp_page_review drift in docs/WORDPRESS_OPS.md"


def test_wordpress_review_skill_has_no_leaked_permission_tokens_and_accurate_runtimes() -> None:
    review_skill = (ROOT / "skills" / "wordpress-review" / "SKILL.md").read_text(encoding="utf-8")
    assert "WP_OPS_" not in review_skill
    assert "AZOM_WP_SANDBOX=1" in review_skill
    assert "AZOM_WP_LIVE_PREVIEW=1" in review_skill
    assert "still require isolated runtimes that are not wired in" not in review_skill


def test_wp_skill_cards_link_shared_guardrails_and_fix_ui_numbering() -> None:
    assert GUARDRAILS_DOC.is_file()
    for path in ALL_SKILL_DOCS:
        text = path.read_text(encoding="utf-8")
        assert "docs/WP_SKILL_GUARDRAILS.md" in text, f"{path.relative_to(ROOT)} must reference docs/WP_SKILL_GUARDRAILS.md"

    ui_skill = (ROOT / "skills" / "wordpress-ui-iteration" / "SKILL.md").read_text(encoding="utf-8")
    sec1 = ui_skill.split("## 1. Visual intake", 1)[1].split("## 2. Iterative", 1)[0]
    numbered = re.findall(r"(?m)^(\d+)\.\s+\*\*", sec1)
    assert numbered == ["1", "2", "3"], f"unexpected section 1 numbering in wordpress-ui-iteration/SKILL.md: {numbered}"


def test_wp_docs_and_skills_byte_limits_match_code() -> None:
    result_kib = FILE_LOOP_MAX_RESULT_BYTES // 1024
    total_kib = FILE_LOOP_MAX_TOTAL_BYTES // 1024
    assert (FILE_LOOP_MAX_CALLS, FILE_LOOP_MAX_READS, FILE_LOOP_MAX_SEARCHES) == (16, 10, 5)

    for path in (
        WORDPRESS_OPS_DOC,
        GUARDRAILS_DOC,
        ROOT / "skills" / "ecom-ops" / "SKILL.md",
        ROOT / "skills" / "wordpress-theme-dev" / "SKILL.md",
        ROOT / "skills" / "wordpress-plugin-dev" / "SKILL.md",
        ROOT / "skills" / "wordpress-plugin-ops" / "SKILL.md",
        ROOT / "skills" / "wordpress-seo" / "SKILL.md",
        ROOT / "skills" / "wordpress-review" / "SKILL.md",
    ):
        text = path.read_text(encoding="utf-8")
        assert f"{result_kib} KiB" in text, f"{path.relative_to(ROOT)} missing {result_kib} KiB result cap"
        assert f"{total_kib} KiB" in text, f"{path.relative_to(ROOT)} missing {total_kib} KiB total cap"
        assert "16 KiB" not in text, f"{path.relative_to(ROOT)} still has stale 16 KiB cap"
        assert "48 KiB per result" not in text
        assert "/ 48 KiB total" not in text
        assert "48 KiB` total" not in text

    for path in (WORDPRESS_OPS_DOC, GUARDRAILS_DOC, ROOT / "skills" / "ecom-ops" / "SKILL.md"):
        text = path.read_text(encoding="utf-8")
        assert str(_FILE_READ_DEFAULT) in text, f"{path.relative_to(ROOT)} missing default read limit {_FILE_READ_DEFAULT}"
        assert str(_FILE_READ_MAX) in text, f"{path.relative_to(ROOT)} missing max read limit {_FILE_READ_MAX}"
        assert "12288" not in text, f"{path.relative_to(ROOT)} still has stale 12288 read limit"
        assert "4096 bytes and the maximum is 8192" not in text

    wp_ops_text = WORDPRESS_OPS_DOC.read_text(encoding="utf-8")
    assert f"across the {len(PLAYBOOK_TOPICS)} `PLAYBOOK_TOPICS`" in wp_ops_text
    assert "10 `PLAYBOOK_TOPICS`" not in wp_ops_text


def test_all_17_skill_cards_have_valid_frontmatter_and_loader_coverage() -> None:
    skill_dirs = sorted(p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_dirs) == 17
    assert "nordic-localization" in skill_dirs
    loaded = list_skills()
    assert [item["name"] for item in loaded] == skill_dirs
    for item in loaded:
        assert item["description"].strip(), f"SKILL.md for {item['name']} missing description"
        assert item["version"].strip(), f"SKILL.md for {item['name']} missing version"
        assert item["total_chars"] > 0


def test_guardrails_and_ecom_ops_match_exact_tool_registry_counts() -> None:
    shared_count = len(set(ALL_FILE_TOOLS) & set(WP_TOOL_NAMES))
    assert (
        len(TOOL_REGISTRY),
        len(ALL_FILE_TOOLS),
        len(WP_TOOL_NAMES),
        len(READ_ONLY_TOOLS),
        len(PARALLEL_SAFE_TOOLS),
        shared_count,
    ) == (119, 112, 18, 69, 69, 11)

    guardrails = GUARDRAILS_DOC.read_text(encoding="utf-8")
    ecom_skill = (ROOT / "skills" / "ecom-ops" / "SKILL.md").read_text(encoding="utf-8")

    for text, label in ((guardrails, "WP_SKILL_GUARDRAILS.md"), (ecom_skill, "ecom-ops/SKILL.md")):
        assert "119" in text, f"{label} missing total TOOL_REGISTRY count 119"
        assert "112" in text, f"{label} missing ALL_FILE_TOOLS count 112"
        assert "18" in text, f"{label} missing WP_TOOL_NAMES count 18"
        assert "69" in text, f"{label} missing READ_ONLY/PARALLEL_SAFE count 69"
        assert "wp_staging_status" in text, f"{label} missing wp_staging_status"
        assert "wp_vps_health" in text, f"{label} missing wp_vps_health"
        assert "wp_i18n_discover" in text, f"{label} missing wp_i18n_discover"
        assert "wp_verify_acceptance_criteria" in text, f"{label} missing wp_verify_acceptance_criteria"
        assert "79`" not in text and "(**79**" not in text, f"{label} still has stale 79 tool count"
        assert "(**81**" not in text and "TOOL_REGISTRY=81" not in text, f"{label} still has stale 81 tool count"
        assert "84`" not in text and "(**84**" not in text, f"{label} still has stale 84 tool count"
        assert "77`" not in text and "**77**" not in text, f"{label} still has stale 77 tool count"
        assert "(**100**" not in text and "TOOL_REGISTRY=100" not in text, f"{label} still has stale 100 tool count"
        for removed_tool in (
            "wp_apply_staging",
            "wp_request_production",
            "wp_deploy_production",
            "wp_verify_change",
            "wp_rollback_file",
            "expose_to_llm=False",
        ):
            assert re.search(rf"(?<!\w){re.escape(removed_tool)}(?!\w)", text) is None, (
                f"{label} still references removed {removed_tool}"
            )
        for seo_tool in (
            "wp_seo_batch_plan",
            "wp_seo_drift_digest",
            "wp_seo_autopilot",
            "wp_seo_list_vendors",
            "wp_seo_verify_link_package",
            "wp_seo_anchor_mix",
            "seob-*",
        ):
            assert seo_tool in text, f"{label} missing {seo_tool}"

    assert "Legacy" in guardrails or "legacy" in guardrails
    assert "version discovery, update execution, and production restore are not implemented" not in ecom_skill


def test_web_research_and_research_profiles_skills_match_code() -> None:
    web_research = (ROOT / "skills" / "web-research" / "SKILL.md").read_text(encoding="utf-8")
    profiles_skill = (ROOT / "skills" / "research-profiles" / "SKILL.md").read_text(encoding="utf-8")

    profiles = list_profiles()
    assert len(profiles) == 13
    for prof in profiles:
        assert prof.id in web_research, f"web-research/SKILL.md missing profile {prof.id}"
        assert prof.id in profiles_skill, f"research-profiles/SKILL.md missing profile {prof.id}"

    assert str(MAX_QUERY_CHARS) in web_research
    assert str(MAX_URL_CHARS) in web_research
    assert 'default `"auto"`' in web_research
    assert 'default `"standard"`' in web_research
    assert 'default `5`' in web_research
    assert 'default `5000`' in web_research
    assert 'default `"summary"`' in web_research
    assert str(RESEARCH_TOOL_SCHEMAS["web_research_start"]["parameters"]["properties"]["topic"]["maxLength"]) in web_research


def test_webshop_intelligence_skill_matches_code() -> None:
    si_skill = (ROOT / "skills" / "webshop-intelligence" / "SKILL.md").read_text(encoding="utf-8")
    for domain in VALID_DOMAINS:
        assert domain in si_skill, f"webshop-intelligence/SKILL.md missing domain {domain}"
    for mode in VALID_MODES:
        assert mode in si_skill, f"webshop-intelligence/SKILL.md missing mode {mode}"
    for purpose in VALID_PURPOSES:
        assert purpose in si_skill, f"webshop-intelligence/SKILL.md missing purpose {purpose}"
    for env_key in ("AZOM_SHOP_INTEL_LIVE_ENABLED", "AZOM_SHOP_INTEL_KILL", "AZOM_SHOP_INTEL_INJECT"):
        assert env_key in si_skill


def test_ops_and_model_router_skills_match_invariants() -> None:
    safe_ops = (ROOT / "skills" / "azom-safe-ops" / "SKILL.md").read_text(encoding="utf-8")
    assert "--mock" in safe_ops
    assert "--null-send" in safe_ops
    assert "/cases approve" in safe_ops
    assert "FU9" in safe_ops

    router_health = (ROOT / "skills" / "model-router-health" / "SKILL.md").read_text(encoding="utf-8")
    oauth_inc = (ROOT / "skills" / "oauth-incident" / "SKILL.md").read_text(encoding="utf-8")
    for doc, label in ((router_health, "model-router-health"), (oauth_inc, "oauth-incident")):
        for route_id in ROUTE_IDS:
            assert route_id in doc, f"{label}/SKILL.md missing route {route_id}"
        assert "auth.json" in doc

    upgrade = (ROOT / "skills" / "openclaw-upgrade" / "SKILL.md").read_text(encoding="utf-8")
    assert r"C:\Users\Django\clawd" not in upgrade
    assert "2026.11.6" not in upgrade
    assert "2026.6.10" not in upgrade
    assert "<openclaw-workspace>" in upgrade
    assert "<installed-version>" in upgrade


def test_wp_skill_cards_playbooks_and_integrations_synced_wave3() -> None:
    page_builder = (ROOT / "skills" / "wordpress-page-builder" / "SKILL.md").read_text(encoding="utf-8")
    for domain in (".invalid", ".example", "@example.com", "@example.org", "@example.net"):
        assert domain in page_builder, f"wordpress-page-builder/SKILL.md missing {domain}"

    plugin_ops = (ROOT / "skills" / "wordpress-plugin-ops" / "SKILL.md").read_text(encoding="utf-8")
    for preset in AUTOUPDATE_PRESET_CHOICES:
        assert preset in plugin_ops, f"wordpress-plugin-ops/SKILL.md missing preset {preset}"

    seo_skill = (ROOT / "skills" / "wordpress-seo" / "SKILL.md").read_text(encoding="utf-8")
    for tool_name in (
        "wp_seo_list_vendors",
        "wp_seo_verify_link_package",
        "wp_seo_anchor_mix",
        "wp_seo_drift_digest",
        "wp_seo_batch_plan",
        "wp_seo_autopilot",
    ):
        assert tool_name in seo_skill, f"wordpress-seo/SKILL.md missing {tool_name}"
    assert "require_seo_read" in seo_skill
    assert "MARKETING_MUTATE" in seo_skill

    review_skill = (ROOT / "skills" / "wordpress-review" / "SKILL.md").read_text(encoding="utf-8")
    assert "ecom_ops.wp_ops.review.knowledge" in review_skill
    assert "granska sidan <slug|id> källkod" in review_skill

    pb_src = PLAYBOOKS_SRC.read_text(encoding="utf-8")
    assert "wp_apply_staging" not in pb_src
    assert "wp_deploy_production" not in pb_src
    assert "wpreview:stage:wr-" in PLAYBOOKS["staging_and_hitl"]["steps"][0]
    assert "wpreview:push_draft:wr-" in PLAYBOOKS["staging_and_hitl"]["steps"][1]
    assert "<site-plugin>" in PLAYBOOKS["plugin_hooks_and_compat"]["steps"][1]
    assert "<site-plugin>" in PLAYBOOKS["site_plugin_scaffold"]["summary"]

    integrations_src = (ROOT / "skills" / "ecom-ops" / "integrations.py").read_text(encoding="utf-8")
    assert "azom-vps" not in integrations_src
