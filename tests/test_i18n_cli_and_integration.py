"""Integration tests for i18n PROTECTED_OVERLAY_KEYS, CLI subcommands, and SEO redirects/term CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ecom_ops.cli import main
from ecom_ops.runtime_env import PROTECTED_OVERLAY_KEYS, overlay_key_allowed


class TestProtectedI18nOverlayKeys:
    def test_four_new_i18n_keys_are_protected_and_blocked_from_overlays(self) -> None:
        new_keys = (
            "AZOM_WP_I18N_WRITE_ENABLED",
            "AZOM_WP_I18N_KILL",
            "AZOM_I18N_LIVE_ENABLED",
            "AZOM_I18N_KILL",
        )
        for key in new_keys:
            assert key in PROTECTED_OVERLAY_KEYS, f"{key} missing from PROTECTED_OVERLAY_KEYS"
            assert overlay_key_allowed(key) is False, f"{key} must not be allowed from overlay"
        assert "AZOM_TELEGRAM_BOT_DISABLED" in PROTECTED_OVERLAY_KEYS
        assert len(PROTECTED_OVERLAY_KEYS) == 46


class TestI18nCliIntegration:
    def test_i18n_eval_cli_passes_offline(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--mock", "i18n-eval"])
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert rc == 0
        assert payload["ok"] is True
        assert payload["n"] >= 15
        assert payload["pass_rate"] >= 0.95

    def test_i18n_plan_run_status_review_budget_and_scan_assets_cli(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AZOM_USE_MOCK", "1")
        monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

        items = [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "sku": "AZ-CP-PRO",
                "field_path": "description",
                "source_text": "Enkel montering og rask levering med fri frakt til hele bilen.",
                "context": {"content_kind": "product_desc"},
            },
            {
                "entity_type": "homepage",
                "source_entity_id": "2",
                "field_path": "hero_title",
                "source_text": "Trådløs Apple CarPlay med ryggekamera og enkel montering",
                "context": {"content_kind": "page_html", "review_scope": "homepage"},
            },
        ]
        items_file = tmp_path / "items.json"
        items_file.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

        # 1. i18n plan
        rc_plan = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "i18n",
                "plan",
                "--source-site",
                "azom-no",
                "--target-site",
                "azom-dk",
                "--mode",
                "full",
                "--items-file",
                str(items_file),
                "--source-lang",
                "nb",
                "--target-lang",
                "da",
            ]
        )
        plan_res = json.loads(capsys.readouterr().out)
        assert rc_plan == 0
        assert plan_res["ok"] is True
        assert plan_res["planned_items"] == 2
        job_id = plan_res["job"]["job_id"]
        assert job_id.startswith("i18n-")

        # 2. i18n run
        rc_run = main(
            ["--mock", "--actor", "agent", "i18n", "run", "--job", job_id, "--max-items", "10"]
        )
        run_res = json.loads(capsys.readouterr().out)
        assert rc_run == 0
        assert run_res["ok"] is True
        assert run_res["processed"] == 2

        # 3. i18n status
        rc_status = main(["--mock", "--actor", "jonatan", "i18n", "status", "--job", job_id])
        status_res = json.loads(capsys.readouterr().out)
        assert rc_status == 0
        assert status_res["ok"] is True
        assert status_res["job"]["job_id"] == job_id
        assert status_res["reviews_total"] >= 1

        # 4. i18n review-export -> review-import
        export_file = tmp_path / "review.json"
        rc_exp = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "i18n",
                "review-export",
                "--job",
                job_id,
                "--format",
                "json",
                "--out",
                str(export_file),
            ]
        )
        exp_res = json.loads(capsys.readouterr().out)
        assert rc_exp == 0
        assert exp_res["ok"] is True
        assert export_file.is_file()
        exported_rows = json.loads(export_file.read_text(encoding="utf-8"))
        assert len(exported_rows) >= 1

        decisions_file = tmp_path / "decisions.json"
        decisions = [
            {"review_id": r["review_id"], "decision": "approved", "note": "Godkendt dansk"}
            for r in exported_rows
        ]
        decisions_file.write_text(json.dumps(decisions, ensure_ascii=False), encoding="utf-8")

        rc_imp = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "i18n",
                "review-import",
                "--job",
                job_id,
                "--file",
                str(decisions_file),
            ]
        )
        imp_res = json.loads(capsys.readouterr().out)
        assert rc_imp == 0
        assert imp_res["ok"] is True
        assert imp_res["applied"] == len(decisions)
        assert imp_res["pending_reviews"] == 0

        # 5. i18n budget
        rc_budget = main(["--mock", "--actor", "jonatan", "i18n", "budget", "--job", job_id])
        budget_res = json.loads(capsys.readouterr().out)
        assert rc_budget == 0
        assert budget_res["ok"] is True
        assert "monthly_usd_cap" in budget_res
        assert budget_res["allowed"] is True

        # 6. i18n scan-assets (media-json + --out)
        media_payload = [
            {
                "id": 101,
                "url": "https://azom.no/wp-content/uploads/2026/05/fri-frakt-banner.png",
                "filename": "fri-frakt-banner.png",
                "alt_text": "Fri frakt i hele Norge med Vipps",
                "mime_type": "image/png",
            },
            {
                "id": 102,
                "url": "https://azom.no/wp-content/uploads/2026/05/bruksanvisning-carplay.pdf",
                "filename": "bruksanvisning-carplay.pdf",
                "mime_type": "application/pdf",
            },
        ]
        manifest_out = tmp_path / "media_manifest.json"
        rc_scan = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "i18n",
                "scan-assets",
                "--site",
                "azom-no",
                "--media-json",
                json.dumps(media_payload),
                "--out",
                str(manifest_out),
            ]
        )
        scan_res = json.loads(capsys.readouterr().out)
        assert rc_scan == 0
        assert scan_res["ok"] is True
        assert scan_res["flagged_count"] >= 2
        assert manifest_out.is_file()


class TestSeoRedirectsAndTermCliIntegration:
    def test_seo_redirects_propose_and_apply_cli(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AZOM_USE_MOCK", "1")
        monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

        rules = [
            {
                "source": "/butikk/carplay-no/",
                "target": "/butik/carplay-dk/",
                "status_code": 301,
                "enabled": True,
            }
        ]
        rc_prop = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "seo",
                "redirects-propose",
                "--site",
                "mock-shop",
                "--rules-json",
                json.dumps(rules),
                "--mode",
                "merge",
                "--summary",
                "DK launch slug redirect",
                "--market",
                "dk",
            ]
        )
        prop_res = json.loads(capsys.readouterr().out)
        assert rc_prop == 0
        assert prop_res["ok"] is True
        plan = prop_res["plan"]
        assert plan["plan_id"].startswith("seor-")
        assert plan["plan_sha256"]

        # Jonatan denied on apply (Oscar WP_OPS_ADMIN only)
        rc_denied = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "seo",
                "redirects-apply",
                "--site",
                "mock-shop",
                "--plan",
                plan["plan_id"],
                "--expected-sha256",
                plan["plan_sha256"],
            ]
        )
        denied_res = json.loads(capsys.readouterr().out)
        assert rc_denied == 1
        assert denied_res["ok"] is False
        assert denied_res["error_class"] == "AccessDenied"

        # Oscar applies with SHA-256 pin
        rc_apply = main(
            [
                "--mock",
                "--actor",
                "oscar",
                "seo",
                "redirects-apply",
                "--site",
                "mock-shop",
                "--plan",
                plan["plan_id"],
                "--expected-sha256",
                plan["plan_sha256"],
            ]
        )
        apply_res = json.loads(capsys.readouterr().out)
        assert rc_apply == 0
        assert apply_res["ok"] is True
        assert apply_res["executed"] is True
        assert apply_res["change_id"].startswith("chg-")

    def test_seo_fix_propose_term_with_taxonomy_product_cat(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AZOM_USE_MOCK", "1")
        monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

        fields = {
            "meta_title": "Trådløs Apple CarPlay til bil | Azom Danmark",
            "meta_description": "Opgrader din bil med trådløs CarPlay. Hurtig levering i Danmark og nem montering.",
        }
        rc = main(
            [
                "--mock",
                "--actor",
                "jonatan",
                "seo",
                "fix-propose",
                "--site",
                "mock-shop",
                "--fix-type",
                "seo_meta",
                "--target-type",
                "term",
                "--taxonomy",
                "product_cat",
                "--target-id",
                "15",
                "--json-fields",
                json.dumps(fields),
                "--summary",
                "DK category SEO metadata",
                "--market",
                "dk",
            ]
        )
        res = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert res["ok"] is True
        plan = res["plan"]
        assert plan["plan_id"].startswith("seom-")
        assert plan["target_type"] == "term"
        assert plan["before"]["taxonomy"] == "product_cat"
