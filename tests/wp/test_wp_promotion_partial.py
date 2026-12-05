"""BH-10: ``promotion_partial`` blocking, human-only resolution and TTL re-check at finalize."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _helpers import MOCK_REGISTRY
from test_wp_staging_promotion import _seed_prod_code_plan, _setup_mock_env

from ecom_ops.integrations.wp.bridge_client import InMemoryWpBridgeTransport, WpBridgeClient
from ecom_ops.wp_ops.review.workspace_io import workspace_root
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService


class _BoomWp:
    """WordPress client whose every call fails (simulates a page upsert crash after the code step)."""

    def __getattr__(self, name: str) -> Any:
        def _raise(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("synthetic page upsert failure")

        return _raise


def _raw(plans: Any, plan_id: str) -> dict[str, Any] | None:
    return plans._row("mock-shop", plan_id)


def _staged_and_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_page: bool
) -> tuple[StagingPromotionService, Any, str, str, str, list[datetime], InMemoryWpBridgeTransport]:
    _setup_mock_env(tmp_path, monkeypatch)
    now_box = [datetime(2026, 12, 3, 10, 0, tzinfo=UTC)]
    plans, plan_id, base_sha, work_sha = _seed_prod_code_plan(tmp_path, clock=lambda: now_box[0])
    if with_page:
        root = workspace_root(tmp_path, "mock-shop", plan_id)
        (root / "work" / "page_draft.json").write_text(
            json.dumps({"schema_version": 1, "title": "Kampanj", "slug": "kampanj", "body_html": "<p>Hej</p>"}),
            encoding="utf-8",
        )
        plans.refresh("mock-shop", plan_id, actor="oscar")
        plans.run_checks("mock-shop", plan_id, actor="oscar")
        row = _raw(plans, plan_id)
        assert row is not None
        base_sha, work_sha = str(row["base_sha256"]), str(row["work_sha256"])
    orig = (
        tmp_path / "wp_files_mock" / "mock-shop" / "wp-content" / "themes" / "azom-child" / "style.css"
    ).read_bytes()
    tr_prod = InMemoryWpBridgeTransport(site_id="mock-shop", base_url="https://mock-shop.example.test")
    tr_stg = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    tr_prod.files["theme/azom-child/style.css"] = orig
    tr_stg.files["theme/azom-child/style.css"] = orig
    bridges = {
        "mock-shop": WpBridgeClient(site_id="mock-shop", transport=tr_prod),
        "mock-staging": WpBridgeClient(site_id="mock-staging", transport=tr_stg),
    }
    svc = StagingPromotionService(
        data_dir=tmp_path,
        registry_path=MOCK_REGISTRY,
        bridge_factory=lambda s: bridges[s.id],
        clock=lambda: now_box[0],
    )
    dep = svc.deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
    )
    assert dep.ok is True, dep
    app = svc.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan")
    assert app.ok is True, app
    return svc, plans, plan_id, base_sha, work_sha, now_box, tr_prod


def test_failure_after_code_step_persists_partial_blocks_and_needs_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, plans, plan_id, base_sha, work_sha, _now, tr_prod = _staged_and_approved(
        tmp_path, monkeypatch, with_page=True
    )
    kw: dict[str, Any] = {"base_sha256": base_sha, "work_sha256": work_sha, "transport_mode": "bridge"}
    res = svc.promote_to_production("mock-shop", plan_id, actor="oscar", wp_client=_BoomWp(), **kw)
    assert res.ok is False
    assert res.data["executed"] is True
    assert res.data["promotion_partial"] is True and res.data["partial_persisted"] is True
    assert res.data["error_class"]
    assert len(res.data["partial_change_ids"]) == 1
    assert b"#0a7" in tr_prod.files["theme/azom-child/style.css"]

    row = _raw(plans, plan_id)
    assert row is not None
    marker = row["promotion_partial"]
    assert marker["state"] == "blocked" and marker["change_ids"] == res.data["partial_change_ids"]
    assert row["status"] == "staging_approved"

    again = svc.promote_to_production("mock-shop", plan_id, actor="oscar", **kw)
    assert again.ok is False and again.data["error_class"] == "PromotionPartialBlocked"
    assert "manuellt" in again.message

    # Agent / operator / non-admin can never resolve.
    for who in ("agent", "jonatan", ""):
        denied = svc.resolve_promotion_partial("mock-shop", plan_id, actor=who, note="ok")
        assert denied.ok is False
    assert svc.resolve_promotion_partial("mock-shop", plan_id, actor="oscar", note=" ").data["error_class"] == (
        "NoteRequired"
    )
    still = svc.promote_to_production("mock-shop", plan_id, actor="oscar", **kw)
    assert still.data["error_class"] == "PromotionPartialBlocked"

    solved = svc.resolve_promotion_partial("mock-shop", plan_id, actor="oscar", note="Kontrollerat manuellt")
    assert solved.ok is True
    row2 = _raw(plans, plan_id)
    assert row2 is not None and row2["promotion_partial"]["resolved_by"] == "oscar"
    gone = svc.resolve_promotion_partial("mock-shop", plan_id, actor="oscar", note="igen")
    assert gone.data["error_class"] == "NoPartialPromotion"


def test_unknown_or_legacy_partial_marker_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, plans, plan_id, base_sha, work_sha, _now, _tr = _staged_and_approved(
        tmp_path, monkeypatch, with_page=False
    )
    for junk in (True, "old", {"state": "mystery"}, {}):
        with plans._locks("mock-shop", plan_id):
            plan = plans._row("mock-shop", plan_id)
            assert plan is not None
            plan["promotion_partial"] = junk
            plans._replace(plan)
        res = svc.promote_to_production(
            "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
        )
        assert res.ok is False and res.data["error_class"] == "PromotionPartialBlocked", junk


def test_clock_jump_past_ttl_between_deploy_and_finalize_is_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, plans, plan_id, base_sha, work_sha, now_box, tr_prod = _staged_and_approved(
        tmp_path, monkeypatch, with_page=False
    )
    orig_call = tr_prod.call

    def _jumping_call(method: str, route: str, **kwargs: Any) -> dict[str, Any]:
        out = orig_call(method, route, **kwargs)
        if method == "POST" and route == "/azom-ops/v1/apply" and not (kwargs.get("payload") or {}).get("dry_run"):
            now_box[0] = now_box[0] + timedelta(days=30)
        return out

    tr_prod.call = _jumping_call  # type: ignore[method-assign]
    res = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
    )
    assert res.ok is False
    assert res.data["error_class"] == "Expired"
    assert res.data["promotion_partial"] is True
    row = _raw(plans, plan_id)
    assert row is not None and row["status"] != "deployed"
    assert row["promotion_partial"]["state"] == "blocked"


def test_failure_before_any_write_leaves_no_partial_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, plans, plan_id, base_sha, work_sha, _now, _tr = _staged_and_approved(
        tmp_path, monkeypatch, with_page=False
    )
    res = svc.promote_to_production(
        "mock-shop", plan_id, base_sha256="0" * 64, work_sha256=work_sha, actor="oscar", transport_mode="bridge"
    )
    assert res.ok is False
    assert "promotion_partial" not in (res.data or {})
    row = _raw(plans, plan_id)
    assert row is not None and "promotion_partial" not in row
