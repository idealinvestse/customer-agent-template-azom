"""Regression tests for the Round 16 (Astra i18n) audit, one block per finding."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tests.test_i18n_autonomous_orchestrator import _seed_full_mock_stack


def _stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    return _seed_full_mock_stack(tmp_path)


def _applier(stack: dict[str, Any], tmp_path: Path, **kw: Any) -> Any:
    from ecom_ops.i18n.applier import StagingTranslationApplier

    return StagingTranslationApplier(
        store=stack["store"],
        market_map=stack["market_map"],
        ledger=stack["ledger"],
        woo_client=stack["woo"],
        data_dir=tmp_path,
        **kw,
    )


def _passed_job(
    stack: dict[str, Any],
    tmp_path: Path,
    items: list[dict[str, Any]],
    translations: dict[tuple[str, str], str],
) -> str:
    from ecom_ops.i18n.service import LocalizationService

    svc = LocalizationService(store=stack["store"], data_dir=tmp_path)
    planned = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        items=items,
        actor="oscar",
    )
    assert planned.get("ok"), planned
    job_id = str(planned["job"]["job_id"])
    for item in stack["store"].list_items(job_id):
        key = (str(item["entity_type"]), str(item["field_path"]))
        stack["store"].update_item(
            str(item["item_id"]),
            status="passed",
            translated_text=translations.get(key, "Dansk tekst"),
        )
    return job_id


# ---------------------------------------------------------------------------
# P0-1: target resolution respects MarketSyncMap (501 -> 999)
# ---------------------------------------------------------------------------


def test_p0_1_mapped_product_writes_only_to_mapped_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _stack(tmp_path, monkeypatch)
    stack["woo_tr"].products["999"] = {
        "id": 999,
        "name": "Anden DK produkt",
        "slug": "anden-dk-produkt",
        "sku": "AZ-CP-501",
        "regular_price": "1990",
        "sale_price": "",
    }
    stack["market_map"].upsert_mapping(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        source_type="product",
        source_id="501",
        target_id="999",
        sku="AZ-CP-501",
        status="mapped",
    )
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Trådløs CarPlay Skjerm Pro",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("product", "name"): "Dansk CarPlay Skærm"},
    )
    res = _applier(stack, tmp_path).apply_job(job_id, actor="oscar", propose_redirects=False)
    assert res["ok"] is True, res
    assert stack["woo_tr"].products["999"]["name"] == "Dansk CarPlay Skærm"
    assert stack["woo_tr"].products["501"]["name"] == "Trådløs CarPlay Skjerm Pro"
    mapping = stack["market_map"].get_by_source("mock-shop", "product", "501", "mock-staging")
    assert mapping is not None and str(mapping["target_id"]) == "999"


def test_p0_1_resolver_sku_conflict_blocks() -> None:
    import tempfile

    from ecom_ops.i18n.applier import StagingTranslationApplier
    from ecom_ops.seo.market_map import MarketSyncMap

    with tempfile.TemporaryDirectory() as t:
        mm = MarketSyncMap(data_dir=Path(t))
        mm.upsert_mapping(
            source_site_id="mock-shop",
            target_site_id="mock-staging",
            source_type="product",
            source_id="501",
            target_id="999",
            sku="EXPECTED-SKU",
            status="mapped",
        )
        applier = StagingTranslationApplier(market_map=mm, data_dir=Path(t))
        target, err = applier.resolve_target_entity(
            source_site_id="mock-shop",
            target_site_id="mock-staging",
            entity_type="product",
            source_id="501",
            sku="OTHER-SKU",
        )
        assert target == "" and err is not None and "conflict" in err
        target, err = applier.resolve_target_entity(
            source_site_id="mock-shop",
            target_site_id="mock-staging",
            entity_type="product",
            source_id="501",
            sku="EXPECTED-SKU",
        )
        assert (target, err) == ("999", None)


# ---------------------------------------------------------------------------
# P0-2: completion policy + verifier completeness
# ---------------------------------------------------------------------------


def test_p0_2_failed_apply_never_reports_converged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.i18n.orchestrator import SiteLocalizationOrchestrator
    from ecom_ops.i18n.service import LocalizationService
    from ecom_ops.i18n.verifier import StagingLocalizationVerifier

    stack = _stack(tmp_path, monkeypatch)
    svc = LocalizationService(store=stack["store"], data_dir=tmp_path)
    applier = _applier(stack, tmp_path)
    monkeypatch.setattr(
        applier,
        "apply_job",
        lambda *a, **kw: {"ok": False, "errors": ["woo_product_501:TimeoutError"], "applied_counts": {}},
    )
    discovery = Mock()
    discovery.discover_site.return_value = SimpleNamespace(
        items=[
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Produkt",
                "context": {"content_kind": "product_title"},
            }
        ],
        warnings=[],
        skipped_unchanged=0,
        language_pack_status={},
        asset_manifest=[],
        hardcoded_php_candidates=[],
        surface_counts={},
        seeded_mappings=0,
        skipped_locked=0,
        to_dict=lambda: {},
    )
    orch = SiteLocalizationOrchestrator(
        service=svc,
        discovery=discovery,
        applier=applier,
        verifier=StagingLocalizationVerifier(),
        data_dir=tmp_path,
    )
    res = orch.run_autonomous(
        "mock-shop", "mock-staging", actor="oscar", apply_to_staging=True, max_waves=1
    )
    assert res["ok"] is False, res
    assert res["status"] in {"apply_failed", "partially_applied"}
    assert res["apply_summary"]["ok"] is False


def test_p0_2_verifier_zero_checked_and_timeout_are_incomplete() -> None:
    from ecom_ops.i18n.verifier import StagingLocalizationVerifier

    empty = StagingLocalizationVerifier().verify_site("mock-staging")
    assert empty.total_checked == 0
    assert empty.converged is False
    assert empty.readiness_score == 0.0

    def _boom(*, per_page: int = 100, page: int = 1) -> list[dict[str, Any]]:
        raise TimeoutError("slow")

    timed = StagingLocalizationVerifier(
        woo_client=SimpleNamespace(list_products=_boom)
    ).verify_site("mock-staging")
    assert timed.converged is False
    assert timed.verification_complete is False
    assert "woo_products" in timed.incomplete_surfaces


def test_p1_3_verifier_paginates_beyond_first_page() -> None:
    from ecom_ops.i18n.verifier import StagingLocalizationVerifier

    def _products(*, per_page: int = 100, page: int = 1) -> list[dict[str, Any]]:
        if page == 1:
            return [
                {"id": i, "name": f"Produkt {i}", "description": "Dansk beskrivelse"}
                for i in range(1, 101)
            ]
        return [
            {
                "id": 101,
                "name": "Produkt 101",
                "description": 'Se <a href="https://azom.no/produkt/x/">her</a>',
            }
        ]

    report = StagingLocalizationVerifier(
        woo_client=SimpleNamespace(list_products=_products)
    ).verify_site("mock-staging")
    assert report.total_checked > 100
    assert report.defect_count >= 1
    assert report.converged is False


# ---------------------------------------------------------------------------
# P1-1 / P1-2: per-item batch outcomes
# ---------------------------------------------------------------------------


class _RejectingWoo:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def batch_products(self, **kw: Any) -> dict[str, Any]:
        return {"update": [{"id": 501, "error": {"code": "rejected"}}]}

    def get_product(self, pid: Any) -> dict[str, Any]:
        return self._inner.get_product(pid)


def test_p1_1_rejected_batch_item_is_failed_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.i18n.applier import StagingTranslationApplier

    stack = _stack(tmp_path, monkeypatch)
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Trådløs CarPlay Skjerm Pro",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("product", "name"): "Dansk CarPlay Skærm"},
    )
    applier = StagingTranslationApplier(
        store=stack["store"],
        market_map=stack["market_map"],
        ledger=stack["ledger"],
        woo_client=_RejectingWoo(stack["woo"]),
        data_dir=tmp_path,
    )
    res = applier.apply_job(job_id, actor="oscar", propose_redirects=False)
    assert res["ok"] is False, res
    assert res["applied_items_count"] == 0
    item = stack["store"].list_items(job_id)[0]
    assert item["status"] == "failed"
    assert stack["woo_tr"].products["501"]["name"] == "Trådløs CarPlay Skjerm Pro"


def test_p1_2_variation_timeout_is_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _stack(tmp_path, monkeypatch)
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "variation",
                "source_entity_id": "501:601",
                "field_path": "description",
                "source_text": "Rask levering av 7-tommers skjerm.",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("variation", "description"): "Dansk variantbeskrivelse"},
    )

    def _timeout(*a: Any, **kw: Any) -> Any:
        raise TimeoutError("slow")

    monkeypatch.setattr(stack["woo"], "batch_product_variations", _timeout)
    res = _applier(stack, tmp_path).apply_job(job_id, actor="oscar", propose_redirects=False)
    assert res["ok"] is False, res
    assert any("woo_variations" in e for e in res["errors"])
    item = stack["store"].list_items(job_id)[0]
    assert item["status"] == "outcome_unknown"
    assert res["applied_items_count"] == 0


# ---------------------------------------------------------------------------
# P1-4 / P1-5 / P2-1 / P2-2
# ---------------------------------------------------------------------------


def test_p1_4_apply_to_wrong_staging_site_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ecom_ops.i18n.applier import ProductionWriteRefused

    stack = _stack(tmp_path, monkeypatch)
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Trådløs CarPlay Skjerm Pro",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("product", "name"): "Dansk CarPlay Skærm"},
    )
    wrong_site = SimpleNamespace(
        id="other-staging",
        environment="staging",
        canonical_url="https://other-staging.example.test",
    )
    with pytest.raises(ProductionWriteRefused):
        _applier(stack, tmp_path).apply_job(
            job_id, actor="oscar", target_site=wrong_site, propose_redirects=False
        )


def test_p1_5_price_change_vault_keeps_all_price_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _stack(tmp_path, monkeypatch)
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "pricing",
                "source_text": "Original",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("product", "pricing"): '{"regular_price":"1200","sale_price":""}'},
    )
    res = _applier(stack, tmp_path).apply_job(job_id, actor="oscar", propose_redirects=False)
    assert res["ok"] is True, res
    assert stack["woo_tr"].products["501"]["sale_price"] == ""
    snapshots = [
        stack["ledger"].snapshots.read_snapshot("mock-staging", cid)
        for cid in res["change_ids"]
    ]
    product_snaps = [s for s in snapshots if "regular_price" in (s.get("before") or {})]
    assert product_snaps, snapshots
    before = product_snaps[0]["before"]
    assert before["regular_price"] == "1990"
    assert before["sale_price"] == "1490"


def test_p2_1_dry_run_writes_no_market_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _stack(tmp_path, monkeypatch)
    job_id = _passed_job(
        stack,
        tmp_path,
        [
            {
                "entity_type": "product",
                "source_entity_id": "501",
                "field_path": "name",
                "source_text": "Trådløs CarPlay Skjerm Pro",
                "context": {"content_kind": "product_title"},
            }
        ],
        {("product", "name"): "Dansk CarPlay Skærm"},
    )
    res = _applier(stack, tmp_path).apply_job(
        job_id, actor="oscar", dry_run=True, propose_redirects=False
    )
    assert res["ok"] is True, res
    assert (
        stack["market_map"].get_by_source("mock-shop", "product", "501", "mock-staging")
        is None
    )
    item = stack["store"].list_items(job_id)[0]
    assert item["status"] == "passed"
    assert stack["woo_tr"].products["501"]["name"] == "Trådløs CarPlay Skjerm Pro"


def test_p2_2_plan_schema_alias_and_validation(tmp_path: Path) -> None:
    from ecom_ops.i18n.service import LocalizationService
    from ecom_ops.i18n.store import I18nStore

    svc = LocalizationService(store=I18nStore(data_dir=tmp_path), data_dir=tmp_path)
    alias = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        items=[
            {
                "entity_type": "product",
                "entity_id": 501,
                "field": "name",
                "source_text": "Trådløs CarPlay Skjerm",
            }
        ],
        actor="agent",
    )
    assert alias.get("ok") is True, alias
    bad = svc.plan(
        source_site_id="mock-shop",
        target_site_id="mock-staging",
        items=[{"entity_type": "product", "source_text": "x"}],
        actor="agent",
    )
    assert bad.get("ok") is False
    assert bad.get("error") == "invalid_item"
