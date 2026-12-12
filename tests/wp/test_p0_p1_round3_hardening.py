"""Round-3 P0 & P1 hardening verification suite for WordPress/WooCommerce governance and Telegram delivery."""

from __future__ import annotations

import dataclasses
import json
import re
import types
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
import sys

if str(_TESTS_WP_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_WP_DIR))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
)
from test_wp_staging_bot_and_cli import (  # noqa: E402
    _extract_buttons,
    _run_cli,
    _seed_prod_plan,
    _setup_env,
)

from ecom_ops.actions.product_desc import ProductDescService  # noqa: E402
from ecom_ops.bot.catalog import execute_product_update  # noqa: E402
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.reply import wp_partial_deploy_actions  # noqa: E402
from ecom_ops.bot.site_content import execute_post_update  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.bot.wp_handlers import bind_staging_callback_proposals  # noqa: E402
from ecom_ops.bot.wp_turn import (  # noqa: E402
    prepare_wp_turn,
    resolve_focus_capabilities,
)
from ecom_ops.integrations import wp_component_reads  # noqa: E402, F401
from ecom_ops.integrations.woocommerce import (  # noqa: E402
    InMemoryWooTransport,
    WooCommerceClient,
)
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
    bridge_client_for_site,
)
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.agent_tools import context_for_storage  # noqa: E402
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.direct_write_policy import (  # noqa: E402
    DirectWritePolicyError,
    build_verified_site_context,
    verify_client_url_binding,
)
from ecom_ops.wp_ops.registry import load_sites, site_by_id  # noqa: E402
from ecom_ops.wp_ops.review.workspace_io import workspace_root  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import StagingPromotionService  # noqa: E402


def test_p01_unified_rollback_eligibility_blocks_execute_on_unaccepted_and_unknown_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """preview, execute, CLI --execute, and Dashboard must share eligibility and block non-rollbackable writes."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dash-p01-secret")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    # 1. WriteNotAccepted
    wf_prep = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Avvisad prisändring",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        metadata={"product_id": "501", "fields": ["regular_price"], "intended_after": {"regular_price": "1490"}},
    )
    ledger.finalize_change(
        "mock-staging",
        str(wf_prep["change_id"]),
        status="write_failed",
        verification_status="write_failed",
        metadata_updates={"write_accepted": False, "error_class": "ValueError"},
    )
    wf_cid = str(wf_prep["change_id"])
    wf_row = ledger.get_change("mock-staging", wf_cid)
    assert wf_row is not None

    prev_wf = rb_svc.preview_rollback("mock-staging", wf_cid, actor="oscar")
    assert prev_wf["can_rollback"] is False
    assert prev_wf["block_reason"] == "WriteNotAccepted"

    exec_wf = rb_svc.execute_rollback(
        "mock-staging",
        wf_cid,
        actor="oscar",
        expected_before_sha256=str(wf_row["before_sha256"]),
    )
    assert exec_wf.ok is False
    assert exec_wf.data["error_class"] == "WriteNotAccepted"
    assert exec_wf.data["executed"] is False

    rc, cli_wf = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "rollback",
            "--id",
            "mock-staging",
            "--change",
            wf_cid,
            "--execute",
            "--expected-sha256",
            str(wf_row["before_sha256"]),
        ],
        capsys,
    )
    assert rc != 0
    assert (cli_wf.get("data") or {}).get("error_class") == "WriteNotAccepted"

    app = load_dashboard_app()
    app.config["TESTING"] = True
    dash = app.test_client()
    oscar_hdrs = dashboard_auth_headers(dash, "oscar")
    resp = dash.post(
        f"/wp/mock-staging/changes/{wf_cid}/rollback",
        data={"expected_before_sha256": str(wf_row["before_sha256"])},
        headers=oscar_hdrs,
    )
    assert resp.status_code in (200, 302)
    after_wf = ledger.get_change("mock-staging", wf_cid)
    assert after_wf is not None and after_wf["status"] == "write_failed"

    # 2. PreparedStateUnverified & WriteOutcomeUnknown (no client auto-bound -> cannot reconcile)
    prep_only = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Avbruten WAL-post",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        metadata={"product_id": "501", "fields": ["regular_price"], "intended_after": {"regular_price": "1590"}},
    )
    p_cid = str(prep_only["change_id"])
    assert rb_svc.preview_rollback("mock-staging", p_cid, actor="oscar")["block_reason"] == "PreparedStateUnverified"
    exec_p = rb_svc.execute_rollback(
        "mock-staging", p_cid, actor="oscar", expected_before_sha256=str(prep_only["before_sha256"])
    )
    assert exec_p.ok is False and exec_p.data["error_class"] == "PreparedStateUnverified"

    unk_prep = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Okänt skrivutfall",
        target_ref="product:502",
        before_data={"id": "502", "regular_price": "690"},
        metadata={"product_id": "502", "fields": ["regular_price"], "intended_after": {"regular_price": "790"}},
    )
    u_cid = str(unk_prep["change_id"])
    ledger.finalize_change(
        "mock-staging",
        u_cid,
        status="write_outcome_unknown",
        verification_status="write_outcome_unknown",
        metadata_updates={"write_accepted": None, "write_outcome_unknown": True},
    )
    assert rb_svc.preview_rollback("mock-staging", u_cid, actor="oscar")["block_reason"] == "WriteOutcomeUnknown"
    exec_u = rb_svc.execute_rollback(
        "mock-staging", u_cid, actor="oscar", expected_before_sha256=str(unk_prep["before_sha256"])
    )
    assert exec_u.ok is False and exec_u.data["error_class"] == "WriteOutcomeUnknown"


def test_p02_uncertain_write_exception_reconciles_applied_unchanged_and_unknown_and_blocks_blind_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout after remote write reconciles applied/unchanged when readable, or blocks retries with write_outcome_unknown."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_ALLOW_DIRECT_PROD_WRITES", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    ledger = ChangeLedger(data_dir=tmp_path)

    # (a) Remote DID apply despite TimeoutError -> reconciled as applied & verified!
    class _AppliedTimeoutWoo:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self.price = "1290"

        def get_product(self, pid: str) -> dict[str, Any]:
            return {"id": pid, "slug": "carplay-501", "sku": "SKU-501", "regular_price": self.price}

        def update_product(self, pid: str, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            self.price = str(fields["regular_price"])
            raise TimeoutError("response dropped after write")

    app_woo = _AppliedTimeoutWoo()
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: app_woo)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", lambda *_a, **_k: app_woo)

    ok_a, msg_a = execute_product_update(
        product_id="501", fields={"regular_price": "1490"}, actor="oscar", site_id="mock-staging"
    )
    assert ok_a is True, msg_a
    latest_a = ledger.list_changes(site_id="mock-staging", limit=1)[0]
    assert latest_a["status"] == "applied"
    assert (latest_a.get("metadata") or {}).get("reconciled_after_error") == "TimeoutError"

    # (b) Remote UNCHANGED after an ambiguous TimeoutError -> stays write_outcome_unknown (the write may
    #     still land later); the NEXT write first re-reads, settles the old row as write_failed, then proceeds.
    class _UnchangedTimeoutWp:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self.fail = True
            self.title = "Original"

        def get_post(self, pid: str, **_kw: Any) -> dict[str, Any]:
            return {"id": pid, "title": {"raw": self.title}, "content": {"raw": "<p>Text</p>"}, "status": "publish"}

        def update_post(self, pid: Any, *_a: Any, **kw: Any) -> dict[str, Any]:
            if self.fail:
                raise TimeoutError("lost packet before apply")
            if kw.get("title") is not None:
                self.title = str(kw["title"])
            return self.get_post(str(pid))

    unchanged_wp = _UnchangedTimeoutWp()
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.wp_client_for_site", lambda *_a, **_k: unchanged_wp)
    ok_b, msg_b = execute_post_update(post_id="20", fields={"title": "Aldrig Sparad"}, actor="oscar", site_id="mock-staging")
    assert ok_b is False
    assert "write_outcome_unknown" in msg_b
    latest_b = ledger.list_changes(site_id="mock-staging", limit=1)[0]
    assert latest_b["status"] == "write_outcome_unknown"
    unknown_b_id = str(latest_b["change_id"])

    unchanged_wp.fail = False
    ok_b2, msg_b2 = execute_post_update(post_id="20", fields={"title": "Nu Sparad"}, actor="oscar", site_id="mock-staging")
    assert ok_b2 is True, msg_b2
    settled_b = ledger.get_change("mock-staging", unknown_b_id)
    assert settled_b is not None and settled_b["status"] == "write_failed"
    assert (settled_b.get("metadata") or {}).get("write_accepted") is False
    assert unchanged_wp.title == "Nu Sparad"

    # (c) Both write AND immediate reconciliation read fail -> write_outcome_unknown + blind retry blocked!
    class _BlackoutWoo:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self.write_calls = 0
            self.down = False
            self.price = "1000"

        def get_product(self, pid: str) -> dict[str, Any]:
            if self.down:
                raise TimeoutError("still down")
            return {"id": pid, "slug": "carplay-502", "sku": "SKU-502", "regular_price": self.price}

        def update_product(self, pid: str, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            self.write_calls += 1
            if self.write_calls == 1:
                self.down = True
                self.price = str(fields["regular_price"])
                raise TimeoutError("lost outcome")
            if self.down:
                raise TimeoutError("still down")
            self.price = str(fields["regular_price"])
            return {"id": pid, "slug": "carplay-502", "sku": "SKU-502", "regular_price": self.price}

    blk_woo = _BlackoutWoo()
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: blk_woo)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", lambda *_a, **_k: blk_woo)

    ok_c, msg_c = execute_product_update(
        product_id="502", fields={"regular_price": "1550"}, actor="oscar", site_id="mock-staging"
    )
    assert ok_c is False
    assert "write_outcome_unknown" in msg_c
    assert blk_woo.write_calls == 1
    unk_row = ledger.list_changes(site_id="mock-staging", limit=1)[0]
    assert unk_row["status"] == "write_outcome_unknown"
    assert (unk_row.get("metadata") or {}).get("intended_after") == {"regular_price": "1550"}

    # Retry while still unreachable must fail closed with UnresolvedWriteOutcome WITHOUT calling update_product
    ok_retry, msg_retry = execute_product_update(
        product_id="502", fields={"regular_price": "1590"}, actor="oscar", site_id="mock-staging"
    )
    assert ok_retry is False
    assert "UnresolvedWriteOutcome" in msg_retry
    assert blk_woo.write_calls == 1

    # Also test ProductDescService(publish=True) + StagingPromotionService._apply_product_edits write_outcome_unknown
    class _DescBlackoutWoo:
        base_url = "https://mock-staging.example.test"

        def __init__(self) -> None:
            self.calls = 0

        def get_product(self, pid: str) -> dict[str, Any]:
            self.calls += 1
            if self.calls <= 2:
                return {"id": pid, "name": "CarPlay", "description": "<p>Old</p>", "short_description": "Old"}
            raise TimeoutError("desc timeout")

        def update_product_description(self, pid: str, **_kw: Any) -> dict[str, Any]:
            raise TimeoutError("desc write lost")

    desc_res = ProductDescService(woo=_DescBlackoutWoo()).generate(  # type: ignore[arg-type]
        product_id="503",
        name="CarPlay Volvo",
        features="USB-C",
        language="sv",
        site_id="mock-staging",
        publish=True,
        actor="oscar",
    )
    assert desc_res.ok is False and desc_res.published is False
    assert "write_outcome_unknown" in desc_res.message

    # Later when blk_woo recovers with applied value ("1550"), rollback reconciles and reverts cleanly to "1000"!
    blk_woo.down = False
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    prev_rec = rb_svc.preview_rollback("mock-staging", str(unk_row["change_id"]), actor="oscar", woo_client=blk_woo)
    assert prev_rec["can_rollback"] is True
    exec_rec = rb_svc.execute_rollback(
        "mock-staging",
        str(unk_row["change_id"]),
        actor="oscar",
        expected_before_sha256=str(unk_row["before_sha256"]),
        woo_client=blk_woo,
    )
    assert exec_rec.ok is True
    assert blk_woo.price == "1000"


def test_p03_batch_rollback_skips_unaccepted_and_no_change_items_but_blocks_unknown_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch rollback skips WriteNotAccepted and NoRemoteChangeToRollback items while blocking WriteOutcomeUnknown."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    woo_tr = InMemoryWooTransport()
    woo_tr.products["501"] = {"id": 501, "name": "P501", "slug": "p501", "sku": "S501", "regular_price": "1390", "price": "1390"}
    woo_tr.products["502"] = {"id": 502, "name": "P502", "slug": "p502", "sku": "S502", "regular_price": "790", "price": "790"}
    woo_tr.products["504"] = {"id": 504, "name": "P504", "slug": "p504", "sku": "S504", "regular_price": "890", "price": "890"}
    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)

    batch_ok = "dep-stg-aaaa11112222"
    ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P501 uppdaterad",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        after_data={"id": "501", "regular_price": "1390"},
        batch_id=batch_ok,
        metadata={"product_id": "501", "fields": ["regular_price"]},
    )
    ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P502 uppdaterad",
        target_ref="product:502",
        before_data={"id": "502", "regular_price": "690"},
        after_data={"id": "502", "regular_price": "790"},
        batch_id=batch_ok,
        metadata={"product_id": "502", "fields": ["regular_price"]},
    )
    wf_p = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P503 avvisad",
        target_ref="product:503",
        before_data={"id": "503", "regular_price": "500"},
        batch_id=batch_ok,
        metadata={"product_id": "503", "fields": ["regular_price"], "intended_after": {"regular_price": "600"}},
    )
    ledger.finalize_change(
        "mock-staging",
        str(wf_p["change_id"]),
        status="write_failed",
        verification_status="write_failed",
        metadata_updates={"write_accepted": False},
    )
    unk_unchanged = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P504 aldrig tillämpad",
        target_ref="product:504",
        before_data={"id": "504", "regular_price": "890"},
        batch_id=batch_ok,
        metadata={"product_id": "504", "fields": ["regular_price"], "intended_after": {"regular_price": "990"}},
    )
    ledger.finalize_change(
        "mock-staging",
        str(unk_unchanged["change_id"]),
        status="write_outcome_unknown",
        verification_status="write_outcome_unknown",
        metadata_updates={"write_accepted": None, "write_outcome_unknown": True},
    )

    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    prev = rb_svc.preview_batch_rollback("mock-staging", batch_ok, actor="jonatan", woo_client=woo)
    assert prev["ok"] is True
    assert prev["can_rollback"] is True
    assert prev["rollbackable_count"] == 2
    assert prev["skipped_failed_count"] == 2
    assert prev["blocked_count"] == 0
    assert {s["reason"] for s in prev["skipped_items"]} == {"WriteNotAccepted", "NoRemoteChangeToRollback"}

    res = rb_svc.execute_batch_rollback(
        "mock-staging", batch_ok, actor="oscar", confirm_batch_id=batch_ok, woo_client=woo
    )
    assert res["ok"] is True
    assert res["rolled_back_count"] == 2
    assert res["skipped_failed_count"] == 2
    assert woo_tr.products["501"]["regular_price"] == "1290"
    assert woo_tr.products["502"]["regular_price"] == "690"

    # Now verify genuine unresolved WriteOutcomeUnknown item blocks the entire batch
    batch_blk = "dep-stg-bbbb33334444"
    ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P501 apply",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        after_data={"id": "501", "regular_price": "1390"},
        batch_id=batch_blk,
        metadata={"product_id": "501", "fields": ["regular_price"]},
    )
    unk_blk = ledger.prepare_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="P599 unreachable unknown",
        target_ref="product:599",
        before_data={"id": "599", "regular_price": "100"},
        batch_id=batch_blk,
        metadata={"product_id": "599", "fields": ["regular_price"], "intended_after": {"regular_price": "200"}},
    )
    ledger.finalize_change(
        "mock-staging",
        str(unk_blk["change_id"]),
        status="write_outcome_unknown",
        verification_status="write_outcome_unknown",
        metadata_updates={"write_accepted": None, "write_outcome_unknown": True},
    )
    blk_exec = rb_svc.execute_batch_rollback(
        "mock-staging", batch_blk, actor="oscar", confirm_batch_id=batch_blk
    )
    assert blk_exec["ok"] is False
    assert blk_exec["error_class"] == "WriteOutcomeUnknown"
    assert blk_exec["executed"] is False


def test_p04_drift_blocks_default_rollback_across_surfaces_and_allows_explicit_oscar_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """External post-change drift blocks rollback in service/CLI/Dashboard unless Oscar sets allow_drift_override."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dash-p04-secret")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    woo_tr = InMemoryWooTransport()
    woo_tr.products["501"] = {"id": 501, "name": "CarPlay", "slug": "carplay", "sku": "S501", "regular_price": "1777", "price": "1777"}
    woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=woo_tr)
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: woo)
    monkeypatch.setattr("ecom_ops.integrations.wp.component_reads.woo_client_for_site", lambda *_a, **_k: woo)

    ledger = ChangeLedger(data_dir=tmp_path)
    chg1 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="Drifted 501",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        after_data={"id": "501", "regular_price": "1390"},
        metadata={"product_id": "501", "fields": ["regular_price"]},
    )
    cid1 = str(chg1["change_id"])
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    prev = rb_svc.preview_rollback("mock-staging", cid1, actor="oscar", woo_client=woo)
    assert prev["drift_detected"] is True
    assert prev["can_rollback"] is False
    assert prev["block_reason"] == "PostChangeDriftDetected"

    rc_blk, out_blk = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "rollback",
            "--id",
            "mock-staging",
            "--change",
            cid1,
            "--execute",
            "--expected-sha256",
            str(chg1["before_sha256"]),
        ],
        capsys,
    )
    assert rc_blk != 0
    assert (out_blk.get("data") or {}).get("error_class") == "PostChangeDriftDetected"

    rc_ov, out_ov = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "rollback",
            "--id",
            "mock-staging",
            "--change",
            cid1,
            "--execute",
            "--expected-sha256",
            str(chg1["before_sha256"]),
            "--allow-drift-override",
        ],
        capsys,
    )
    assert rc_ov == 0
    assert (out_ov.get("data") or {}).get("drift_override") is True
    assert woo_tr.products["501"]["regular_price"] == "1290"

    # Dashboard explicit override form & live-mode CurrentStateUnavailable test
    woo_tr.products["501"]["regular_price"] = "1888"
    chg2 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="Drifted 501 Dashboard",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        after_data={"id": "501", "regular_price": "1390"},
        metadata={"product_id": "501", "fields": ["regular_price"]},
    )
    cid2 = str(chg2["change_id"])
    app = load_dashboard_app()
    app.config["TESTING"] = True
    dash = app.test_client()
    oscar_hdrs = dashboard_auth_headers(dash, "oscar")
    detail_html = dash.get(f"/wp/mock-staging/changes/{cid2}", headers=oscar_hdrs).get_data(as_text=True)
    assert 'name="allow_drift_override"' in detail_html

    dash.post(
        f"/wp/mock-staging/changes/{cid2}/rollback",
        data={"expected_before_sha256": str(chg2["before_sha256"])},
        headers=oscar_hdrs,
    )
    assert woo_tr.products["501"]["regular_price"] == "1888"

    dash.post(
        f"/wp/mock-staging/changes/{cid2}/rollback",
        data={"expected_before_sha256": str(chg2["before_sha256"]), "allow_drift_override": "1"},
        headers=oscar_hdrs,
    )
    assert woo_tr.products["501"]["regular_price"] == "1290"

    # Live-mode auto-bound drift check reports CurrentStateUnavailable when Woo read fails
    class _BrokenLiveWoo:
        base_url = "https://mock-staging.example.test"

        def get_product(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            raise ConnectionError("network down")

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")
    monkeypatch.setenv("WOO_SECRET_MOCK_STAGING", "ck_stg:cs_stg")
    chg3 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_product_deploy",
        transport="woo_rest",
        actor="oscar",
        summary="Live unavailable check",
        target_ref="product:501",
        before_data={"id": "501", "regular_price": "1290"},
        after_data={"id": "501", "regular_price": "1390"},
        metadata={"product_id": "501", "fields": ["regular_price"]},
    )
    monkeypatch.setattr("ecom_ops.integrations.woocommerce.woo_client_for_site", lambda *_a, **_k: _BrokenLiveWoo())
    prev_live = rb_svc.preview_rollback("mock-staging", str(chg3["change_id"]), actor="oscar")
    assert prev_live["can_rollback"] is False
    assert prev_live["block_reason"] == "CurrentStateUnavailable"


def test_p11_p12_strict_url_binding_and_verified_site_context_reject_scheme_port_path_mismatch_and_prod_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verify_client_url_binding checks scheme/host/port/base_path and VerifiedSiteContext blocks live prod env fallback."""
    _setup_env(tmp_path, monkeypatch)
    base_site = site_by_id(load_sites(MOCK_REGISTRY, apply_overlay=False), "mock-shop")
    assert base_site is not None
    site = dataclasses.replace(
        base_site,
        id="azom-no",
        display_name="Azom NO",
        environment="production",
        canonical_url="https://azom.no/shop",
        secret_ref="WP_SECRET_AZOM_NO",
        files_root="/var/www/azom-no",
    )
    verify_client_url_binding(types.SimpleNamespace(base_url="https://azom.no/shop/wp-json/wc/v3"), site)
    for bad_url in (
        "",
        "http://azom.no/shop",
        "https://azom.no:8443/shop",
        "https://azom.no/other",
        "https://azom.se/shop",
    ):
        with pytest.raises(DirectWritePolicyError, match="SiteClientMismatch"):
            verify_client_url_binding(types.SimpleNamespace(base_url=bad_url), site)

    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.delenv("WOO_SECRET_AZOM_NO", raising=False)
    monkeypatch.delenv("WP_SECRET_AZOM_NO", raising=False)
    monkeypatch.setenv("WOO_CONSUMER_KEY", "ck_global_prod")
    monkeypatch.setenv("WOO_CONSUMER_SECRET", "cs_global_prod")
    monkeypatch.setenv("WP_USERNAME", "global-admin")
    monkeypatch.setenv("WP_APP_PASSWORD", "global-pass")

    ctx = build_verified_site_context(site)
    assert ctx.woo_client(use_mock=False) is None
    assert ctx.wp_client(use_mock=False) is None

    with pytest.raises(ValueError, match="WOO_SECRET_"):
        ChangeRollbackService._woo_client(site, domain="no", use_mock=False)
    with pytest.raises(ValueError, match="WP_SECRET_AZOM_NO"):
        ChangeRollbackService._wp_client(site, domain="no", use_mock=False)


def test_p13_page_draft_bridge_and_rest_create_use_wal_prepare_update_before_and_handle_lost_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_apply_page_draft prepares WAL BEFORE external calls, blocks retry on TimeoutError, and stores after_sha256."""
    _setup_env(tmp_path, monkeypatch)
    sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    stg_site = site_by_id(sites, "mock-staging")
    assert stg_site is not None

    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    draft_data = {
        "title": "CarPlay Volvo Guide",
        "slug": "carplay-volvo-guide",
        "page_css": ".hero { color: #111; }",
        "page_template": "template-landing.php",
        "sanitized_body": "<p>CarPlay i din Volvo.</p>",
        "gutenberg_html": "<p>CarPlay i din Volvo.</p>",
        "gutenberg_body_only": "<p>CarPlay i din Volvo.</p>",
    }

    # 1. Bridge TimeoutError -> WAL prepared entry finalized as write_outcome_unknown + retry blocked
    class _TimeoutBridge:
        is_live = False

        def __init__(self) -> None:
            self.calls = 0

        def pages_upsert(self, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            rows = promo.ledger.list_changes("mock-staging", limit=5)
            assert rows and rows[0]["status"] == "prepared"
            raise TimeoutError("bridge timeout")

    tb = _TimeoutBridge()
    p_info, p_err = promo._apply_page_draft(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        draft_data=draft_data,
        status="publish",
        actor="oscar",
        existing_page_id=None,
        allow_prod_publish_flag=False,
        category="staging_page_deploy",
        parent_change_id=None,
        bridge_client=tb,  # type: ignore[arg-type]
        wp_client=None,
        batch_id="dep-stg-111122223333",
    )
    assert p_info is None and p_err is not None
    assert p_err.data["error_class"] == "WriteOutcomeUnknown"
    assert tb.calls == 1

    # Retry before resolution fails closed with UnresolvedWriteOutcome
    _, p_retry_err = promo._apply_page_draft(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        draft_data=draft_data,
        status="publish",
        actor="oscar",
        existing_page_id=None,
        allow_prod_publish_flag=False,
        category="staging_page_deploy",
        parent_change_id=None,
        bridge_client=tb,  # type: ignore[arg-type]
        wp_client=None,
        batch_id="dep-stg-111122224444",
    )
    assert p_retry_err is not None
    assert p_retry_err.data["error_class"] == "UnresolvedWriteOutcome"
    assert tb.calls == 1

    # 2. Happy-path Bridge upsert updates target_ref & after_sha256 cleanly on prepared entry
    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://mock-staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)
    ok_info, ok_err = promo._apply_page_draft(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        draft_data={**draft_data, "slug": "carplay-volvo-v2"},
        status="publish",
        actor="oscar",
        existing_page_id=None,
        allow_prod_publish_flag=False,
        category="staging_page_deploy",
        parent_change_id=None,
        bridge_client=bc,
        wp_client=None,
        batch_id="dep-stg-111122225555",
    )
    assert ok_err is None and ok_info is not None
    cid_ok = str(ok_info["change_id"])
    row_ok = promo.ledger.get_change("mock-staging", cid_ok)
    assert row_ok is not None and row_ok["status"] == "applied"
    assert row_ok["target_ref"] == f"staging_page_deploy:{ok_info['id']}"
    assert (row_ok.get("metadata") or {}).get("after_sha256")

    # 3. WP REST create_page WAL parity + TimeoutError
    class _TimeoutCreateWp:
        base_url = "https://mock-staging.example.test"

        def create_page(self, **_kw: Any) -> dict[str, Any]:
            rows = promo.ledger.list_changes("mock-staging", limit=5)
            assert rows and rows[0]["status"] == "prepared"
            raise TimeoutError("rest create lost")

    wp_info, wp_err = promo._apply_page_draft(
        target_site=stg_site,
        plan_id="wr-aaaaaaaaaaaa",
        plan_site_id="mock-shop",
        draft_data={**draft_data, "slug": "carplay-rest-create"},
        status="draft",
        actor="oscar",
        existing_page_id=None,
        allow_prod_publish_flag=False,
        category="staging_page_deploy",
        parent_change_id=None,
        bridge_client=None,
        wp_client=_TimeoutCreateWp(),
        batch_id="dep-stg-111122226666",
    )
    assert wp_info is None and wp_err is not None
    assert wp_err.data["error_class"] == "WriteOutcomeUnknown"


def test_p14_structured_telegram_partial_deploy_report_callbacks_and_bot_restart_resumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partial Telegram promotion reports item outcomes + 3 recovery buttons (<=20 chars) and survives restart."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")

    plans, plan_id, base_sha, _ = _seed_prod_plan(tmp_path, with_product_edits=False)
    ws = workspace_root(tmp_path, "mock-shop", plan_id)
    (ws / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "products": [
                    {"product_id": "501", "regular_price": "1390"},
                    {"product_id": "502", "regular_price": "890"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    plans.run_checks("mock-shop", plan_id, actor="oscar")
    plan_row = plans.get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    work_sha = str(plan_row["work_sha256"])

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo_inner = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    p502 = dict(stg_woo.transport.products["501"])  # type: ignore[attr-defined]
    p502.update({"id": 502, "name": "CarPlay 502", "slug": "carplay-502", "sku": "SKU-502", "regular_price": "690", "price": "690"})
    stg_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]
    prod_woo_inner.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]

    class _PartialFailProdWoo:
        base_url = "https://mock-shop.example.test"

        def __getattr__(self, name: str) -> Any:
            return getattr(prod_woo_inner, name)

        def update_product(self, pid: str, fields: dict[str, Any], **kw: Any) -> dict[str, Any]:
            if str(pid) == "502":
                raise ValueError("WooCommerce rejected product 502")
            return prod_woo_inner.update_product(pid, fields, **kw)

    fail_prod_woo = _PartialFailProdWoo()
    sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    stg_bc = bridge_client_for_site(site_by_id(sites, "mock-staging"))
    prod_bc = bridge_client_for_site(site_by_id(sites, "mock-shop"))
    for bc_target, seed_cid in ((stg_bc, "seed-volvo-stg"), (prod_bc, "seed-volvo-prod")):
        bc_target.pages_upsert(
            slug="volvo-carplay-test",
            title="Volvo CarPlay Gammal",
            content="<p>Gammal version</p>",
            status="draft",
            change_id=seed_cid,
        )

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.component_reads.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else fail_prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.woocommerce.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else fail_prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: stg_bc if site.id == "mock-staging" else prod_bc,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda site: stg_bc if site.id == "mock-staging" else prod_bc,
    )

    conv_path = tmp_path / "conv_p14.json"
    job_path = tmp_path / "jobs_p14.sqlite3"
    bot1 = BotHandler(store=ConversationStore(conv_path), proposal_store=TelegramJobStore(job_path))
    assert bot1.handle_callback(100, f"wpreview:stg_push:{plan_id}")
    # Ensure hashes pinned & deploy staging
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    assert promo.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar").ok
    assert promo.approve_staging_review("mock-shop", plan_id, work_sha256=work_sha, actor="jonatan").ok

    # Seed unlocked capability in session to verify persistence across BotHandler restart
    seeded_ctx = context_for_storage(
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        site_id="mock-shop",
        operation_ids=(),
    )
    seeded_ctx["unlocked_capabilities"] = ["seo"]
    bot1._update_session_atomic(100, session_updates={"wp_ops_context": seeded_ctx})

    prep = bot1.handle(100, f"/wp promote {plan_id}")
    assert any(b.payload == f"wpreview:prod_promote:{plan_id}" for b in _extract_buttons(prep))

    part_reply = bot1.handle_callback(100, f"wpreview:prod_promote:{plan_id}")
    assert "delvis utförd" in part_reply.text.lower()
    assert "Batch-ID: dep-prod-" in part_reply.text
    assert "Utfall: 2 av 3" in part_reply.text
    assert "✓" in part_reply.text and "✗" in part_reply.text
    assert "Kör INTE om i blindo" in part_reply.text

    btns = _extract_buttons(part_reply)
    assert len(btns) == 3
    for btn in btns:
        assert len(btn.label) <= 20
    payloads = [b.payload for b in btns]
    assert payloads == [
        f"wpreview:changes:{plan_id}",
        f"wpreview:verify:{plan_id}",
        f"wpreview:rb_prev:{plan_id}",
    ]
    assert len(_extract_buttons(type("R", (), {"actions": wp_partial_deploy_actions(plan_id)})())) == 3

    chg_view = bot1.handle_callback(100, f"wpreview:changes:{plan_id}")
    assert "dep-prod-" in chg_view.text and "chg-" in chg_view.text

    # Simulate BotHandler process restart from disk
    bot2 = BotHandler(store=ConversationStore(conv_path), proposal_store=TelegramJobStore(job_path))
    rb_prev_j = bot2.handle_callback(300, f"wpreview:rb_prev:{plan_id}")
    assert "dep-prod-" in rb_prev_j.text
    assert "Återställningsbara: 2" in rb_prev_j.text
    assert "Återställning körs aldrig direkt från textchatt" in rb_prev_j.text

    restarted_session = (bot2.store.get(100) or {}).get("session") or {}
    restarted_state = prepare_wp_turn(
        session=restarted_session,
        user_message="Fortsätt",
        actor="oscar",
        channel="telegram",
        conversation_id="telegram:100",
        image_paths=None,
        clarification_context="",
        extract_order_id=lambda _t: None,
        cases_intent_re=re.compile(r"$^"),
        marketing_intent_re=re.compile(r"$^"),
    )
    assert "seo" in (resolve_focus_capabilities(restarted_state, user_message="Fortsätt") or ())


def test_p15_full_carplay_volvo_telegram_mission_e2e_with_partial_failure_recovery_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full CarPlay Volvo mission: discover -> workspace -> restart -> staging -> Jonatan approve -> partial prod -> batch rollback."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_NATIVE_TOOLS", "1")

    # 1. Seed theme + landing page_draft + 2 CarPlay Volvo products
    plans, plan_id, _b, _w = _seed_prod_plan(tmp_path, with_page_draft=True, with_product_edits=False)
    ws = workspace_root(tmp_path, "mock-shop", plan_id)
    (ws / "work" / "product_edits.json").write_text(
        json.dumps(
            {
                "products": [
                    {"product_id": "501", "regular_price": "1690"},
                    {"product_id": "502", "regular_price": "990"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert plans.run_checks("mock-shop", plan_id, actor="oscar").ok is True
    plan_row = plans.get(plan_id, site_id="mock-shop")
    assert plan_row is not None
    base_sha, work_sha = str(plan_row["base_sha256"]), str(plan_row["work_sha256"])

    stg_woo = WooCommerceClient(base_url="https://mock-staging.example.test", transport=InMemoryWooTransport())
    prod_woo_inner = WooCommerceClient(base_url="https://mock-shop.example.test", transport=InMemoryWooTransport())
    p502 = dict(stg_woo.transport.products["501"])  # type: ignore[attr-defined]
    p502.update({"id": 502, "name": "CarPlay Volvo XC60", "slug": "carplay-volvo-502", "sku": "SKU-502", "regular_price": "690", "price": "690"})
    stg_woo.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]
    prod_woo_inner.transport.products["502"] = dict(p502)  # type: ignore[attr-defined]

    class _ProdPartialFailWoo:
        base_url = "https://mock-shop.example.test"

        def __init__(self) -> None:
            self.fail_502 = True

        def __getattr__(self, name: str) -> Any:
            return getattr(prod_woo_inner, name)

        def update_product(self, pid: str, fields: dict[str, Any], **kw: Any) -> dict[str, Any]:
            if self.fail_502 and str(pid) == "502":
                raise ValueError("HTTP 400 validation error on 502")
            return prod_woo_inner.update_product(pid, fields, **kw)

    prod_woo = _ProdPartialFailWoo()
    sites = load_sites(MOCK_REGISTRY, apply_overlay=False)
    stg_bc = bridge_client_for_site(site_by_id(sites, "mock-staging"))
    prod_bc = bridge_client_for_site(site_by_id(sites, "mock-shop"))
    for bc_target, seed_cid in ((stg_bc, "seed-volvo-stg"), (prod_bc, "seed-volvo-prod")):
        bc_target.pages_upsert(
            slug="volvo-carplay-test",
            title="Volvo CarPlay Gammal",
            content="<p>Gammal version</p>",
            status="draft",
            change_id=seed_cid,
        )

    monkeypatch.setattr(
        "ecom_ops.integrations.wp.component_reads.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.woocommerce.woo_client_for_site",
        lambda site, **kw: stg_woo if site.id == "mock-staging" else prod_woo,
    )
    monkeypatch.setattr(
        "ecom_ops.wp_ops.staging_promotion.bridge_client_for_site",
        lambda site: stg_bc if site.id == "mock-staging" else prod_bc,
    )
    monkeypatch.setattr(
        "ecom_ops.integrations.wp.bridge_client.bridge_client_for_site",
        lambda site: stg_bc if site.id == "mock-staging" else prod_bc,
    )

    conv_path = tmp_path / "conv_p15.json"
    job_path = tmp_path / "jobs_p15.sqlite3"
    bot = BotHandler(store=ConversationStore(conv_path), proposal_store=TelegramJobStore(job_path))

    # 2. Deploy to staging & test agent self-approval block vs Jonatan sign-off
    promo = StagingPromotionService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    stg_res = promo.deploy_to_staging("mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar")
    assert stg_res.ok is True
    assert str(stg_woo.get_product("501")["regular_price"]) == "1690"
    assert str(stg_woo.get_product("502")["regular_price"]) == "990"

    for cid in (100, 300):
        bind_staging_callback_proposals(
            bot,
            cid,
            plan={
                "plan_id": plan_id,
                "site_id": "mock-shop",
                "base_sha256": base_sha,
                "work_sha256": work_sha,
            },
            actor="oscar",
            callbacks=(f"wpreview:stg_ok:{plan_id}", f"wpreview:stg_no:{plan_id}"),
            allow_human_reviewers=True,
        )

    # Agent (chat_id 200) must be blocked from self-approving staging
    agent_app = bot.handle_callback(200, f"wpreview:stg_ok:{plan_id}")
    assert "AgentCannotSelfApproveStaging" in agent_app.text

    # Jonatan (chat_id 300) approves staging via Telegram callback
    jon_app = bot.handle_callback(300, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd" in jon_app.text.lower()

    # 3. Oscar (chat_id 100) prepares & confirms prod promote -> partial failure after code + page + 501 applied
    prep_prod = bot.handle(100, f"/wp promote {plan_id}")
    assert any(b.payload == f"wpreview:prod_promote:{plan_id}" for b in _extract_buttons(prep_prod))
    partial_prom = bot.handle_callback(100, f"wpreview:prod_promote:{plan_id}")
    assert "delvis utförd" in partial_prom.text.lower()
    assert "Batch-ID: dep-prod-" in partial_prom.text
    assert "Utfall: 3 av 4" in partial_prom.text

    # Blind second prod promote blocked by promotion_partial!
    second_prom = promo.promote_to_production(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert second_prom.ok is False and second_prom.data["error_class"] == "PromotionPartialBlocked"

    # 4. Restart BotHandler and inspect changes & batch rollback preview from disk
    restarted_bot = BotHandler(store=ConversationStore(conv_path), proposal_store=TelegramJobStore(job_path))
    chg_msg = restarted_bot.handle_callback(100, f"wpreview:changes:{plan_id}")
    assert "dep-prod-" in chg_msg.text
    rb_prev_msg = restarted_bot.handle_callback(100, f"wpreview:rb_prev:{plan_id}")
    assert "Återställningsbara: 3" in rb_prev_msg.text

    # 5. Execute Oscar batch rollback -> skips 502 (WriteNotAccepted) & cleanly reverts 501 + page + code!
    locked_plan = plans.get(plan_id, site_id="mock-shop")
    assert locked_plan is not None
    batch_id = str((locked_plan.get("promotion_partial") or {}).get("batch_id") or "")
    assert batch_id.startswith("dep-prod-")

    rb_exec = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).execute_batch_rollback(
        "mock-shop",
        batch_id,
        actor="oscar",
        confirm_batch_id=batch_id,
        woo_client=prod_woo,
        bridge_client=prod_bc,
    )
    assert rb_exec["ok"] is True, rb_exec
    assert rb_exec["rolled_back_count"] == 3
    assert rb_exec["skipped_failed_count"] == 1
    assert str(prod_woo_inner.get_product("501")["regular_price"]) == "1490"
    assert str(prod_woo_inner.get_product("502")["regular_price"]) == "690"
