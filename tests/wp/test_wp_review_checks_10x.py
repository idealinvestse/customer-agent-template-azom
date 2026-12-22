"""10x regression tests for sandbox check matrix, memoization, version hydration, PII, and tool friction."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ecom_ops.wp_ops.models import parse_site
from ecom_ops.wp_ops.pii import contains_real_pii, detect_pii_kinds
from ecom_ops.wp_ops.review import check_executor
from ecom_ops.wp_ops.review.checks import (
    is_page_draft_only,
    requirements,
    run_catalog,
    run_job,
    suite_status,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.risk import tree_risk
from ecom_ops.wp_ops.review.runner import versions_unknown
from ecom_ops.wp_ops.review.workspace_io import VerifiedTheme
from ecom_ops.wp_ops.tools.arg_normalizer import (
    enrich_invalid_tool_arguments,
    normalize_tool_arguments,
)
from ecom_ops.wp_ops.tools.registry import TOOL_REGISTRY
from ecom_ops.wp_ops.tools.types import ToolContext, ToolOutput
from ecom_ops.wp_ops.tools.validation import error_payload

ROOT = Path(__file__).resolve().parents[2]
MOCK_REGISTRY = ROOT / "config" / "wp_sites.mock.yaml"


def _make_theme_fixture(tmp_path: Path) -> Path:
    theme_dir = (
        tmp_path
        / "data"
        / "wp_files_mock"
        / "mock-staging"
        / "wp-content"
        / "themes"
        / "azom-child"
    )
    theme_dir.mkdir(parents=True, exist_ok=True)
    (theme_dir / "style.css").write_text("/* Theme Name: Azom Child */\n", encoding="utf-8")
    (theme_dir / "functions.php").write_text("<?php\n// child theme bootstrap\n", encoding="utf-8")
    return theme_dir


def _valid_page_draft_json(**overrides: object) -> str:
    draft = {
        "schema_version": 1,
        "slug": "azom-thankyou-sandbox",
        "title": "Tak for din ordre",
        "page_type": "thankyou",
        "shell_path": "/",
        "template_file": "",
        "focus_selector": ".az-ty",
        "body_html": "<section class='az-ty'><h1>Tak for din ordre</h1><p>Kontakt support@azom.dk</p></section>",
        "page_css": ".az-ty { padding: 24px; }",
        "synthetic_context": {"order_number": "AZ-TEST-1042", "email": "test@example.invalid"},
        "synthetic_data": True,
        "contains_real_pii": False,
    }
    draft.update(overrides)
    return json.dumps(draft, ensure_ascii=False, indent=2) + "\n"


def test_page_draft_only_check_matrix_passes_and_skips_code_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(audit_path))

    _make_theme_fixture(tmp_path)
    plans = ReviewPlans(data_dir=tmp_path / "data", registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-staging",
        "theme",
        "azom-child",
        actor="oscar",
        summary="Ny dansk tacksida efter order",
        verified_theme=VerifiedTheme("azom-child", "azom-parent"),
    )
    assert opened.ok is True
    plan_id = opened.data["plan_id"]

    # Write ONLY page_draft.json — functions.php and style.css stay untouched boilerplate
    created = plans.create_file(
        "mock-staging",
        plan_id,
        "page_draft.json",
        _valid_page_draft_json(),
        actor="oscar",
    )
    assert created.ok is True
    plan_row = plans.get(plan_id, site_id="mock-staging")
    assert plan_row is not None
    # Benign "order" in summary must NOT force high risk on standalone page_draft workspace
    assert plan_row["risk"] == "low"

    res = plans.run_checks("mock-staging", plan_id, actor="oscar")
    assert res.ok is True
    assert res.data["page_draft_only"] is True
    assert res.data["status"] == "tests_passed"
    assert res.data["check_run"]["published"] is True
    assert res.data["cached"] is False
    assert res.data["retryable"] is True

    by_job = {row["job"]: row for row in res.data["checks"]}
    assert by_job["page_draft_validate"]["status"] == "passed"
    for code_job in ("php_lint", "wpcs_php", "plugin_check", "phpunit", "assets_lint", "woo_static", "browser_smoke", "egress_probe"):
        assert by_job[code_job]["status"] == "not_applicable"

    # Evidence verification agrees with page_draft_only policy
    assert check_executor.verify_current_evidence(tmp_path / "data", plans.get(plan_id, site_id="mock-staging")) is None

    # Second run on unchanged work_sha256 is memoized (cached=True, 0 extra audit spam)
    audit_before = audit_path.read_text(encoding="utf-8").splitlines()
    check_rows_before = [json.loads(line) for line in audit_before if '"wp_review_check"' in line]
    assert len(check_rows_before) == 1
    assert check_rows_before[0]["success"] is True

    res_cached = plans.run_checks("mock-staging", plan_id, actor="oscar")
    assert res_cached.ok is True
    assert res_cached.data["cached"] is True
    assert res_cached.data["status"] == "tests_passed"
    audit_after = audit_path.read_text(encoding="utf-8").splitlines()
    check_rows_after = [json.loads(line) for line in audit_after if '"wp_review_check"' in line]
    assert len(check_rows_after) == 1


def test_page_draft_validate_catches_unsafe_html_and_real_pii() -> None:
    bad_files = [("page_draft.json", _valid_page_draft_json(body_html="<script>alert(1)</script><p>kunde@gmail.com</p>"))]
    assert is_page_draft_only(bad_files) is True
    pol = requirements("theme", bad_files, "low")
    assert pol["page_draft_validate"] == "required"
    assert pol["wpcs_php"] == "not_applicable"
    assert pol["egress_probe"] == "not_applicable"

    rows = run_catalog("theme", bad_files, "low")
    pd_row = next(r for r in rows if r["job"] == "page_draft_validate")
    assert pd_row["status"] == "failed"
    assert "unsafe_body_html" in pd_row["findings"]
    assert "pii_detected:email" in pd_row["findings"]
    assert suite_status("theme", bad_files, "low", rows) == "tests_failed"


def test_woo_static_headers_only_required_for_plugins_not_themes() -> None:
    theme_files = [("functions.php", "<?php\n// order confirmation layout helper\n")]
    assert requirements("theme", theme_files, "high")["woo_static"] == "not_applicable"
    theme_woo = run_job("woo_static", "theme", theme_files, "high")
    assert theme_woo["status"] == "not_applicable"

    # Legacy shop_order CPT in theme PHP still triggers shop_order finding (not plugin headers!)
    legacy_theme = [("functions.php", "<?php\n$q = ['post_type' => 'shop_order'];\n")]
    assert requirements("theme", legacy_theme, "low")["woo_static"] == "required"
    legacy_row = run_job("woo_static", "theme", legacy_theme, "low")
    assert legacy_row["status"] == "failed"
    assert legacy_row["findings"] == ["shop_order"]

    # Plugins still require WC tested up to + HPOS declaration
    plugin_files = [("my-plugin.php", "<?php\nwc_get_order(1);\n")]
    assert requirements("plugin", plugin_files, "high")["woo_static"] == "required"
    plugin_row = run_job("woo_static", "plugin", plugin_files, "high")
    assert plugin_row["status"] == "failed"
    assert "wc_tested_up_to" in plugin_row["findings"]
    assert "hpos_declaration" in plugin_row["findings"]


def test_checks_incomplete_on_host_unavailable_sets_retryable_false_and_memoizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "0")
    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "0")
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AZOM_AUDIT_PATH", str(audit_path))

    _make_theme_fixture(tmp_path)
    plans = ReviewPlans(data_dir=tmp_path / "data", registry_path=MOCK_REGISTRY)
    opened = plans.open(
        "mock-staging",
        "theme",
        "azom-child",
        actor="oscar",
        verified_theme=VerifiedTheme("azom-child", "azom-parent"),
    )
    plan_id = opened.data["plan_id"]
    patched = plans.patch_file(
        "mock-staging",
        plan_id,
        "style.css",
        "/* Theme Name: Azom Child */",
        "/* Theme Name: Azom Child */\n.hero { color: #111; }",
        actor="oscar",
    )
    assert patched.ok is True

    monkeypatch.setattr(
        "ecom_ops.wp_ops.review.checks.run_php_lint",
        lambda _f, _ad: {
            "job": "php_lint",
            "status": "unavailable",
            "reason": "php_binary_unavailable",
            "summary": "php unavailable",
            "command": [],
            "started_at": "2026-11-24T00:00:00+00:00",
            "finished_at": "2026-11-24T00:00:01+00:00",
            "exit_code": None,
            "artifact_path": None,
            "executed": False,
            "simulated": False,
        },
    )
    first = plans.run_checks("mock-staging", plan_id, actor="oscar")
    assert first.ok is True
    assert first.data["status"] == "checks_incomplete"
    assert first.data["retryable"] is False
    assert "php_lint" in first.data["unavailable_jobs"]
    assert "wpcs_php" in first.data["unavailable_jobs"]
    assert "isolated_phpcs_runtime_unavailable" in first.data["non_retryable_reasons"]
    assert first.data["cached"] is False

    # Audit wrote exactly ONE summary wp_review_check row (not 7 False rows!)
    check_audits = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if '"wp_review_check"' in line
    ]
    assert len(check_audits) == 1
    assert check_audits[0]["success"] is True

    # Calling again with unchanged work_sha256 returns cached=True and writes 0 more audit rows
    second = plans.run_checks("mock-staging", plan_id, actor="oscar")
    assert second.ok is True
    assert second.data["cached"] is True
    assert second.data["retryable"] is False
    check_audits_after = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if '"wp_review_check"' in line
    ]
    assert len(check_audits_after) == 1


def test_hydrate_site_versions_from_bridge_resolves_versions_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    check_executor._BRIDGE_VERSION_CACHE.clear()
    site = parse_site(
        {
            "id": "azom-dk",
            "display_name": "Azom DK",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "environment": "production",
            "market": "dk",
            "business_owner": "Azom",
            "hosting_provider": "hetzner",
            "wordpress_version": "",
            "php_version": "",
            "woocommerce": True,
            "critical_urls": ["https://azomdk.staging.intelliserve.se/"],
            "maintenance_window": "not agreed",
            "secret_ref": "WP_SECRET_AZOM_DK",
        }
    )
    assert versions_unknown(site) is True

    fake_bridge = SimpleNamespace(
        is_live=True,
        health=lambda: {
            "ok": True,
            "wp_version": "6.7.2",
            "php_version": "8.3.14",
            "woocommerce_version": "9.6.1",
        },
    )
    with patch("ecom_ops.integrations.wp.bridge_client.bridge_client_for_site", return_value=fake_bridge):
        hydrated = check_executor._hydrate_site_versions_from_bridge(site)

    assert hydrated.wordpress_version == "6.7.2"
    assert hydrated.php_version == "8.3.14"
    assert hydrated.woo_version == "9.6.1"
    assert versions_unknown(hydrated) is False


def test_pii_allows_merchant_public_role_emails_and_reports_zero_pii_kinds() -> None:
    for pub_addr in ("support@azom.dk", "kundeservice@azom.dk", "hei@azom.no", "info@azom.se"):
        assert contains_real_pii(f"Har du spørgsmål? Skriv til {pub_addr}") is False
        assert detect_pii_kinds(pub_addr) == []

    # Personal emails (even on azom.dk!), customer emails, phones, and CPR stay strictly blocked
    assert detect_pii_kinds("oscar@azom.dk") == ["email"]
    assert detect_pii_kinds("kunde@gmail.com") == ["email"]
    assert detect_pii_kinds("Ring +45 12 34 56 78") == ["phone"]
    assert detect_pii_kinds("CPR 280290-1234") == ["dk_cpr"]
    assert detect_pii_kinds({"a": "kunde@gmail.com", "b": "+45 12 34 56 78"}) == ["email", "phone"]


def test_tree_risk_does_not_escalate_benign_order_summary_for_page_draft() -> None:
    files = [
        ("functions.php", b"<?php\n// child theme\n"),
        ("style.css", b"/* Theme Name: Child */\n"),
        ("page_draft.json", _valid_page_draft_json().encode("utf-8")),
    ]
    assert tree_risk("azom-child", files, summary="Ny dansk tacksida efter order och frakt") == "low"


def test_arg_normalizer_aliases_synonyms_and_argument_types_enrichment() -> None:
    # 1. wp_build_sample_data aliases + scenario synonym
    sd_spec = TOOL_REGISTRY["wp_build_sample_data"]
    norm_sd = normalize_tool_arguments(
        "wp_build_sample_data",
        {"page_type": "order-received", "limit": "2", "search": "levering"},
        sd_spec.schema,
    )
    assert norm_sd == {"scenario": "thankyou", "product_count": 2, "guide_search": "levering"}

    # 2. wp_workspace_page_draft aliases + page_type synonym
    pd_spec = TOOL_REGISTRY["wp_workspace_page_draft"]
    norm_pd = normalize_tool_arguments(
        "wp_workspace_page_draft",
        {
            "workspace_id": "wr-abcdef012345",
            "page_slug": "azom-ty",
            "title": "Tak",
            "type": "thank-you",
            "html": "<section>Tak</section>",
            "css": ".a { color: #000; }",
        },
        pd_spec.schema,
    )
    assert norm_pd["plan_id"] == "wr-abcdef012345"
    assert norm_pd["slug"] == "azom-ty"
    assert norm_pd["page_type"] == "thankyou"
    assert norm_pd["body_html"] == "<section>Tak</section>"
    assert norm_pd["page_css"] == ".a { color: #000; }"

    # 3. wp_workspace_fork base_plan_id -> plan_id + schema clarifies in-place rule
    fork_spec = TOOL_REGISTRY["wp_workspace_fork"]
    norm_fork = normalize_tool_arguments(
        "wp_workspace_fork",
        {"base_plan_id": "wr-abcdef012345", "title": "Variant B"},
        fork_spec.schema,
    )
    assert norm_fork == {"plan_id": "wr-abcdef012345", "summary": "Variant B"}
    assert "låst wr-*" in fork_spec.schema["properties"]["plan_id"]["description"]

    # 4. wp_code_index strips empty symbols=[] / query="" and aliases search -> query
    ci_spec = TOOL_REGISTRY["wp_code_index"]
    norm_ci = normalize_tool_arguments(
        "wp_code_index",
        {"theme": "azom-child", "symbols": [], "query": "  "},
        ci_spec.schema,
    )
    assert norm_ci == {"kind": "theme", "slug": "azom-child"}

    # 5. wp_template_hierarchy normalizes thank-you / order_received -> woo_order_confirmation
    th_spec = TOOL_REGISTRY["wp_template_hierarchy"]
    norm_th = normalize_tool_arguments(
        "wp_template_hierarchy",
        {"page_type": "order-received", "theme": "azom-child"},
        th_spec.schema,
    )
    assert norm_th == {"context": "woo_order_confirmation", "theme_slug": "azom-child"}

    # 6. enrich_invalid_tool_arguments attaches argument_types
    bad_out = ToolOutput(error_payload("InvalidToolArguments"), site_id="azom-dk")
    enriched = enrich_invalid_tool_arguments("wp_build_sample_data", sd_spec.schema, bad_out)
    assert "argument_types" in enriched.data
    assert "thankyou" in enriched.data["argument_types"]["scenario"]
    assert enriched.data["example"]["scenario"] == "thankyou"


def test_preview_path_refused_returns_recovery_hint_without_plan_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ecom_ops.wp_ops.tools.preview import handle_fetch_page_html, handle_inspect_element

    monkeypatch.setenv("AZOM_WP_LIVE_PREVIEW", "1")
    site = parse_site(
        {
            "id": "azom-dk",
            "display_name": "Azom DK",
            "canonical_url": "https://azomdk.staging.intelliserve.se",
            "environment": "production",
            "market": "dk",
            "business_owner": "Azom",
            "hosting_provider": "hetzner",
            "woocommerce": True,
            "critical_urls": ["https://azomdk.staging.intelliserve.se/"],
            "maintenance_window": "not agreed",
            "secret_ref": "WP_SECRET_AZOM_DK",
        }
    )

    class _FakeTools:
        service = SimpleNamespace(registry_path=MOCK_REGISTRY, data_dir=Path("."))

        def _require_site(self, _site_id: str, _actor: str):
            return site, None

    with (
        patch("ecom_ops.wp_ops.tools.preview.site_for_preview", return_value=(site, None)),
        patch("ecom_ops.integrations.wp_live_preview.live_preview_enabled", return_value=True),
    ):
        out_inspect = handle_inspect_element(
            _FakeTools(),
            ToolContext(site_id="azom-dk", actor="oscar"),
            {"path": "/checkout/order-received/", "selector": ".woocommerce-order"},
        )
        out_fetch = handle_fetch_page_html(
            _FakeTools(),
            ToolContext(site_id="azom-dk", actor="oscar"),
            {"path": "/checkout/order-received/"},
        )

    assert out_inspect.data["error_class"] == "PreviewPathRefused"
    assert out_inspect.data["recovery_tool"] == "wp_search_component"
    assert "wp_search_component" in out_inspect.data["hint"]

    assert out_fetch.data["error_class"] == "PreviewPathRefused"
    assert out_fetch.data["recovery_tool"] == "wp_search_component"
    assert "wp_workspace_page_draft" in out_fetch.data["hint"]
    assert "/checkout" in TOOL_REGISTRY["wp_inspect_element"].schema["properties"]["path"]["description"]
