"""Round-5 P0 & P1 hardening verification suite:

- P0.1 / P0.2: Only MATCH marks ``rolled_back``; NOT_SUPPORTED -> ``rollback_unverified``.
- P0.3: Real independent readback for plugin_* and i18n_* categories.
- P0.4: Batch rollback never returns ok=True when any item lacks verification.
- P0.5: Telegram, Dashboard, and CLI visibility + settlement for ``rollback_unverified`` & ``drift_unknown``.
- P1.1: Bounded delayed readback convergence when initial post-rollback read returns MISMATCH.
- P1.2: ``page_css`` and ``page_template`` verification across Bridge and WP REST page rollbacks.
- P1.3: Explicit 3-state ``drift_status`` (``no_drift``, ``drift_detected``, ``drift_unknown``) & prod guard.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
if str(_TESTS_WP_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_WP_DIR))

from _helpers import (  # noqa: E402
    MOCK_REGISTRY,
    clear_dashboard_password_env,
    dashboard_auth_headers,
    load_dashboard_app,
    mock_wp_content,
)
from test_wp_staging_bot_and_cli import (  # noqa: E402
    _run_cli,
    _setup_env,
)

from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.rbac import clear_rbac_cache  # noqa: E402
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.plugin_service import PluginOpsService  # noqa: E402
from ecom_ops.wp_ops.rollback_service import ChangeRollbackService  # noqa: E402


def _make_bot(tmp_path: Path) -> BotHandler:
    conv = ConversationStore(tmp_path / "conv.json")
    jobs = TelegramJobStore(tmp_path / "jobs.sqlite3")
    return BotHandler(store=conv, proposal_store=jobs)


def test_p01_p02_p05_unverified_rollback_never_marks_rolled_back_and_surfaces_across_all_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Silently ignored plugin_autoupdate without readback -> RollbackUnverified everywhere; Oscar settles."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "round5-secret-key")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    rec1 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_autoupdate",
        transport="bridge",
        actor="oscar",
        summary="Aktiverade autouppdatering utan läsbar Bridge",
        target_ref="autoupdate:mock-staging",
        before_data={"auto_update_plugins": []},
        after_data={"auto_update_plugins": ["wordpress-seo/wp-seo.php"]},
    )
    rec2 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_autoupdate",
        transport="bridge",
        actor="oscar",
        summary="Aktiverade autouppdatering (för CLI not_applied)",
        target_ref="autoupdate:mock-staging",
        before_data={"auto_update_plugins": []},
        after_data={"auto_update_plugins": ["akismet/akismet.php"]},
    )

    class _NoReadbackSilentBridge:
        is_live = False

        def set_plugin_autoupdates(self, *, changes: list[dict[str, Any]]) -> dict[str, Any]:
            # Pretend success while ignoring mutation; exposes NO readback endpoint.
            return {"ok": True, "applied": changes}

    res1 = rb_svc.execute_rollback(
        "mock-staging",
        rec1["change_id"],
        actor="oscar",
        expected_before_sha256=rec1["before_sha256"],
        bridge_client=_NoReadbackSilentBridge(),
    )
    assert res1.ok is False
    assert res1.data["error_class"] == "RollbackUnverified"
    assert res1.data["rollback_unverified"] is True
    assert res1.data["rollback_verified"] is False
    assert res1.data["rollback_verification"] == "unverified"
    assert res1.data["executed"] is True

    # Original change is NEVER marked rolled_back; child attempt recorded as rollback_unverified.
    after_rec1 = ledger.get_change("mock-staging", rec1["change_id"])
    assert after_rec1 is not None
    assert after_rec1["status"] == "applied"
    assert after_rec1["rolled_back_by"] is None
    assert after_rec1["metadata"]["rollback_status"] == "rollback_unverified"
    assert after_rec1["metadata"]["reconciliation_pending"] is True

    attempts1 = ledger.find_rollback_attempts("mock-staging", rec1["change_id"])
    assert len(attempts1) == 1
    assert attempts1[0]["status"] == "rollback_unverified"

    unresolved = ledger.find_unresolved_writes("mock-staging")
    assert any(r["change_id"] == attempts1[0]["change_id"] for r in unresolved)

    # Second blind rollback is blocked cleanly with RollbackUnverified
    prev1 = rb_svc.preview_rollback("mock-staging", rec1["change_id"], actor="jonatan")
    assert prev1["ok"] is True
    assert prev1["can_rollback"] is False
    assert prev1["block_reason"] == "RollbackUnverified"

    # Inspect is read-only and classifies as rollback_unverified
    insp = rb_svc.inspect_write_outcome("mock-staging", rec1["change_id"], actor="jonatan")
    assert insp["ok"] is True
    assert insp["classification"] == "rollback_unverified"
    assert insp["would_be_status"] == "rollback_unverified"

    # Telegram /wp rollback and /wp reconcile surface rollback_unverified accurately
    bot = _make_bot(tmp_path)
    bot.handle(100, "/wp use mock-staging")
    tg_rb = bot.handle(100, f"/wp rollback {rec1['change_id']}")
    assert "återställning ej verifierbar" in tg_rb.text
    assert "RollbackUnverified" in tg_rb.text
    assert f"/wp reconcile {rec1['change_id']}" in tg_rb.text

    tg_rec = bot.handle(100, f"/wp reconcile {rec1['change_id']}")
    assert "rollback_unverified" in tg_rec.text
    assert "rolled_back|not_applied" in tg_rec.text

    # Dashboard renders Återställning ej verifierbar & Oscar manual settlement buttons
    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar_hdr = dashboard_auth_headers(client, "oscar")
    detail_html = client.get(
        f"/wp/mock-staging/changes/{rec1['change_id']}", headers=oscar_hdr
    ).get_data(as_text=True)
    assert "rollback_unverified" in detail_html
    assert "Återställning ej verifierbar" in detail_html
    assert 'name="manual_resolution" value="rolled_back"' in detail_html
    assert 'name="manual_resolution" value="not_applied"' in detail_html

    # Oscar settles rec1 via Dashboard manual_resolution=rolled_back -> finally marks rolled_back
    settle_resp = client.post(
        f"/wp/mock-staging/changes/{rec1['change_id']}/reconcile",
        data={"manual_resolution": "rolled_back"},
        headers=oscar_hdr,
    )
    assert settle_resp.status_code in {302, 303}
    settled1 = ledger.get_change("mock-staging", rec1["change_id"])
    assert settled1 is not None and settled1["status"] == "rolled_back"
    assert settled1["rolled_back_by"] == attempts1[0]["change_id"]

    # CLI settles rec2 via --manual-resolution not_applied
    res2 = rb_svc.execute_rollback(
        "mock-staging",
        rec2["change_id"],
        actor="oscar",
        expected_before_sha256=rec2["before_sha256"],
        bridge_client=_NoReadbackSilentBridge(),
    )
    assert res2.ok is False and res2.data["error_class"] == "RollbackUnverified"
    rc_cli, out_cli = _run_cli(
        [
            "--actor",
            "oscar",
            "wp",
            "reconcile",
            "--id",
            "mock-staging",
            "--change",
            rec2["change_id"],
            "--execute",
            "--manual-resolution",
            "not_applied",
        ],
        capsys=capsys,
    )
    assert rc_cli == 0
    assert isinstance(out_cli, dict)
    cli_payload = out_cli
    assert cli_payload["ok"] is True
    assert cli_payload["classification"] == "not_applied"
    after_rec2 = ledger.get_change("mock-staging", rec2["change_id"])
    assert after_rec2 is not None and after_rec2["status"] == "applied"
    assert after_rec2["metadata"].get("rollback_status") == ""


def test_p03_plugin_and_i18n_real_readback_verifies_match_and_catches_silent_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.3: Real Bridge/local readback for plugin_* & i18n_* verifies MATCH and fails on MISMATCH."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)

    # 1a. plugin_autoupdate verified MATCH + MISMATCH when silently ignored
    au_before = sorted(pf for pf, r in tr.plugins.items() if r.get("auto_update"))
    au_res = bc.set_plugin_autoupdates(changes=[{"plugin_file": "wordpress-seo/wp-seo.php", "enabled": True}])
    au_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_autoupdate",
        transport="bridge",
        actor="oscar",
        summary="Autoupdate Yoast",
        target_ref="autoupdate:mock-staging",
        before_data={"auto_update_plugins": au_before},
        after_data={"auto_update_plugins": list(au_res["after"])},
    )

    class _SilentIgnoreAutoupdateBridge:
        is_live = False

        def set_plugin_autoupdates(self, *, changes: list[dict[str, Any]]) -> dict[str, Any]:
            del changes
            return {"ok": True}

        def plugin_inventory(self, *, include_updates: bool = False) -> dict[str, Any]:
            del include_updates
            # Drift still matches after_data, rollback write ignored
            return {
                "plugins": [
                    {"plugin_file": pf, "auto_update": True}
                    for pf in au_res["after"]
                ]
            }

    au_mismatch = rb_svc.execute_rollback(
        "mock-staging",
        au_rec["change_id"],
        actor="oscar",
        expected_before_sha256=au_rec["before_sha256"],
        bridge_client=_SilentIgnoreAutoupdateBridge(),
    )
    assert au_mismatch.ok is False
    assert au_mismatch.data["error_class"] == "RollbackVerificationFailed"
    assert ledger.get_change("mock-staging", au_rec["change_id"])["status"] == "applied"

    au_ok = rb_svc.execute_rollback(
        "mock-staging",
        au_rec["change_id"],
        actor="oscar",
        expected_before_sha256=au_rec["before_sha256"],
        bridge_client=bc,
    )
    assert au_ok.ok is True
    assert au_ok.data["rollback_verified"] is True
    assert ledger.get_change("mock-staging", au_rec["change_id"])["status"] == "rolled_back"

    # 1b. plugin_update stale version caught as MISMATCH
    upd_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_update",
        transport="bridge",
        actor="oscar",
        summary="Update LiteSpeed",
        target_ref="plugin:litespeed-cache",
        before_data={"slug": "litespeed-cache", "plugin_file": "litespeed-cache/litespeed-cache.php", "version": "6.5.0"},
        after_data={"slug": "litespeed-cache", "plugin_file": "litespeed-cache/litespeed-cache.php", "version": "6.5.2"},
        metadata={"slug": "litespeed-cache", "plugin_file": "litespeed-cache/litespeed-cache.php", "backup_id": "pbackup-1-litespeed-cache.zip"},
    )

    class _StalePluginUpdateBridge:
        is_live = False

        def rollback_plugin(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "restored_version": "6.5.0"}

        def plugin_inventory(self, *, include_updates: bool = False) -> dict[str, Any]:
            del include_updates
            return {"plugins": [{"plugin_file": "litespeed-cache/litespeed-cache.php", "slug": "litespeed-cache", "version": "6.5.2"}]}

    upd_mismatch = rb_svc.execute_rollback(
        "mock-staging",
        upd_rec["change_id"],
        actor="oscar",
        expected_before_sha256=upd_rec["before_sha256"],
        bridge_client=_StalePluginUpdateBridge(),
    )
    assert upd_mismatch.ok is False
    assert upd_mismatch.data["error_class"] == "RollbackVerificationFailed"

    # 1c. plugin_rollback (deactivate) verified MATCH
    tr.plugins["wordpress-seo/wp-seo.php"]["active"] = False
    deact_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_rollback",
        transport="bridge",
        actor="oscar",
        summary="Emergency deactivate Yoast",
        target_ref="plugin:wordpress-seo",
        before_data={"plugin_file": "wordpress-seo/wp-seo.php", "active": True},
        after_data={"plugin_file": "wordpress-seo/wp-seo.php", "active": False},
        metadata={"recovery_action": "deactivate", "plugin_file": "wordpress-seo/wp-seo.php"},
    )
    deact_ok = rb_svc.execute_rollback(
        "mock-staging",
        deact_rec["change_id"],
        actor="oscar",
        expected_before_sha256=deact_rec["before_sha256"],
        bridge_client=bc,
    )
    assert deact_ok.ok is True and deact_ok.data["rollback_verified"] is True

    # 1d. plugin_quarantine verified via LocalTree mock filesystem
    pdir = mock_wp_content(tmp_path, "mock-staging") / "plugins" / "broken-plug"
    pdir.mkdir(parents=True)
    (pdir / "broken-plug.php").write_text("<?php\n// ok\n", encoding="utf-8")
    p_svc = PluginOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    q_res = p_svc.quarantine_plugin("mock-staging", "broken-plug", actor="oscar", kind="plugin")
    assert q_res.ok is True and not pdir.exists()
    q_rec = ledger.get_change("mock-staging", q_res.data["change_id"])
    assert q_rec is not None
    q_rb = rb_svc.execute_rollback(
        "mock-staging",
        q_rec["change_id"],
        actor="oscar",
        expected_before_sha256=q_rec["before_sha256"],
    )
    assert q_rb.ok is True and q_rb.data["rollback_verified"] is True
    assert pdir.is_dir() and (pdir / "broken-plug.php").is_file()

    # 2. i18n_elementor stale digest caught as MISMATCH when rollback_snapshot is ignored
    el_before = bc.i18n_elementor_get(post_id=2)
    el_apply = bc.i18n_elementor_apply(
        change_id="chg-el-r5",
        post_id=2,
        patches=[{"node_id": "hd001", "field": "title", "value": "Ny Titel"}],
        expected_before_sha256=el_before["before_sha256"],
    )
    el_rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="i18n_elementor",
        transport="bridge",
        actor="oscar",
        summary="Elementor DK",
        target_ref="elementor:2",
        before_data={"post_id": 2, "before_sha256": el_before["before_sha256"]},
        after_data={"post_id": 2, "after_sha256": el_apply["after_sha256"], "bridge_change_id": "chg-el-r5"},
        metadata={"post_id": 2, "bridge_change_id": "chg-el-r5", "after_sha256": el_apply["after_sha256"]},
    )

    class _StaleI18nBridge:
        is_live = False

        def rollback_snapshot(self, _cid: str, *, probe_health: bool = True) -> dict[str, Any]:
            del probe_health
            return {"ok": True}

        def i18n_elementor_get(self, *, post_id: int) -> dict[str, Any]:
            del post_id
            return {"ok": True, "before_sha256": el_apply["after_sha256"]}

    el_mismatch = rb_svc.execute_rollback(
        "mock-staging",
        el_rec["change_id"],
        actor="oscar",
        expected_before_sha256=el_rec["before_sha256"],
        bridge_client=_StaleI18nBridge(),
    )
    assert el_mismatch.ok is False and el_mismatch.data["error_class"] == "RollbackVerificationFailed"
    el_ok = rb_svc.execute_rollback(
        "mock-staging",
        el_rec["change_id"],
        actor="oscar",
        expected_before_sha256=el_rec["before_sha256"],
        bridge_client=bc,
    )
    assert el_ok.ok is True and el_ok.data["rollback_verified"] is True


def test_p04_batch_rollback_fails_when_any_item_lacks_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.4: Batch containing 1 verifiable item + 1 NOT_SUPPORTED item never returns ok=True."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    batch_id = "dep-r5mix00001"

    tr = InMemoryWpBridgeTransport(site_id="mock-staging", base_url="https://staging.example.test")
    bc = WpBridgeClient(site_id="mock-staging", transport=tr)

    # Item 1 (oldest -> rolled back second in reverse order)
    red0 = bc.seo_redirects()
    red1 = bc.seo_apply_redirects(
        change_id="chg-r5b-red",
        rules=[{"op": "upsert", "source": "/old-r5", "target": "/new-r5", "status_code": 301, "enabled": True}],
        expected_before_sha256=red0["before_sha256"],
    )
    c_red = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="seo_redirect",
        transport="bridge",
        actor="oscar",
        summary="Add /old-r5",
        target_ref="seo:redirects",
        batch_id=batch_id,
        before_data={"redirects": red0["redirects"], "before_sha256": red0["before_sha256"]},
        after_data={"redirects": red1["after"]["redirects"], "after_sha256": red1["after_sha256"]},
    )

    # Item 2 (newest -> rolled back first) using _HybridBridge where set_plugin_autoupdates works
    # without any plugin readback method, while seo_apply_redirects DOES verify via seo_redirects.
    c_au = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="plugin_autoupdate",
        transport="bridge",
        actor="oscar",
        summary="Autoupdate without readback",
        target_ref="autoupdate:mock-staging",
        batch_id=batch_id,
        before_data={"auto_update_plugins": []},
        after_data={"auto_update_plugins": ["akismet/akismet.php"]},
    )

    class _HalfBridge:
        is_live = False

        def set_plugin_autoupdates(self, *, changes: list[dict[str, Any]]) -> dict[str, Any]:
            return {"ok": True, "applied": changes}

        def seo_redirects(self) -> dict[str, Any]:
            return bc.seo_redirects()

        def seo_apply_redirects(self, **kw: Any) -> dict[str, Any]:
            return bc.seo_apply_redirects(**kw)

    batch_res = rb_svc.execute_batch_rollback(
        "mock-staging",
        batch_id,
        actor="oscar",
        confirm_batch_id=batch_id,
        bridge_client=_HalfBridge(),
    )
    assert batch_res["ok"] is False
    assert batch_res["error_class"] == "BatchRollbackPartialFailure"
    assert batch_res["unverified_count"] >= 1
    assert batch_res["failed"][0]["change_id"] == c_au["change_id"]
    assert batch_res["failed"][0]["error_class"] == "RollbackUnverified"
    assert ledger.get_change("mock-staging", c_au["change_id"])["status"] == "applied"
    assert c_red["change_id"] in {r["change_id"] for r in batch_res["not_attempted"]}


def test_p11_delayed_mismatch_readback_converges_and_persistent_mismatch_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.1: Initial post-rollback MISMATCH retries across poll_readback and converges when read #2 matches."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WRITE_RECONCILE_READS", "3")
    monkeypatch.setenv("AZOM_WRITE_RECONCILE_DELAY_S", "0")
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    rec = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 100 -> 150",
        target_ref="product:501",
        before_data={"regular_price": "100"},
        after_data={"regular_price": "150"},
    )

    class _EventualWoo:
        def __init__(self, converge_on_post_write_read: int | None) -> None:
            self.writes = 0
            self.post_write_reads = 0
            self.converge_on = converge_on_post_write_read

        def get_product(self, pid: str | int) -> dict[str, Any]:
            if self.writes == 0:
                return {"id": int(pid), "regular_price": "150", "price": "150"}
            self.post_write_reads += 1
            if self.converge_on is not None and self.post_write_reads >= self.converge_on:
                return {"id": int(pid), "regular_price": "100", "price": "100"}
            return {"id": int(pid), "regular_price": "150", "price": "150"}

        def update_product(self, pid: str | int, _fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            self.writes += 1
            return {"id": int(pid), "regular_price": "100", "price": "100"}

    # Fails cleanly when persistent MISMATCH lasts all 3 reads
    always_stale = _EventualWoo(converge_on_post_write_read=None)
    fail_res = rb_svc.execute_rollback(
        "mock-staging",
        rec["change_id"],
        actor="oscar",
        expected_before_sha256=rec["before_sha256"],
        woo_client=always_stale,
    )
    assert fail_res.ok is False
    assert fail_res.data["error_class"] == "RollbackVerificationFailed"
    assert always_stale.post_write_reads == 3

    # Re-create fresh entry and test convergence on post-write read #2
    rec2 = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Pris 100 -> 150 (delayed)",
        target_ref="product:501",
        before_data={"regular_price": "100"},
        after_data={"regular_price": "150"},
    )
    eventual = _EventualWoo(converge_on_post_write_read=2)
    ok_res = rb_svc.execute_rollback(
        "mock-staging",
        rec2["change_id"],
        actor="oscar",
        expected_before_sha256=rec2["before_sha256"],
        woo_client=eventual,
    )
    assert ok_res.ok is True
    assert ok_res.data["rollback_verified"] is True
    assert eventual.post_write_reads == 2
    assert ledger.get_change("mock-staging", rec2["change_id"])["status"] == "rolled_back"


def test_p12_page_deploy_readback_verifies_css_and_template_on_wp_rest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.2: WP REST page rollback verifies template/_azom_page_css and refuses false MATCH when omitted."""
    _setup_env(tmp_path, monkeypatch)
    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    base_before = {
        "exists": True,
        "id": 77,
        "slug": "kampanj",
        "title": "Gammal",
        "content": "<p>Före</p>",
        "status": "publish",
        "page_css": ".hero { color: #111; }",
        "page_template": "template-landing.php",
    }
    base_after = {
        "id": 77,
        "slug": "kampanj",
        "title": "Ny",
        "content": "<p>Efter</p>",
        "status": "publish",
        "page_css": ".hero { color: #999; }",
        "page_template": "default",
    }

    # Case 1: WP REST omits template & _azom_page_css -> RollbackUnverified (never false rolled_back)
    c_omit = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="page_draft",
        transport="wp_rest",
        actor="oscar",
        summary="REST page omit css/tpl",
        target_ref="page_draft:77",
        before_data=base_before,
        after_data=base_after,
        metadata={"item_id": "77", "slug": "kampanj"},
    )

    class _RestOmitFieldsWp:
        def __init__(self) -> None:
            self.title = "Ny"
            self.content = "<p>Efter</p>"
            self.status = "publish"

        def get_page(self, pid: str | int, **_kw: Any) -> dict[str, Any]:
            return {"id": int(pid), "title": self.title, "content": self.content, "status": self.status}

        def update_page(self, _pid: str | int, **kw: Any) -> dict[str, Any]:
            if kw.get("title") is not None:
                self.title = str(kw["title"])
            if kw.get("content") is not None:
                self.content = str(kw["content"])
            if kw.get("status") is not None:
                self.status = str(kw["status"])
            return {"id": 77}

    omit_res = rb_svc.execute_rollback(
        "mock-staging",
        c_omit["change_id"],
        actor="oscar",
        expected_before_sha256=c_omit["before_sha256"],
        wp_client=_RestOmitFieldsWp(),
    )
    assert omit_res.ok is False
    assert omit_res.data["error_class"] == "RollbackUnverified"
    assert ledger.get_change("mock-staging", c_omit["change_id"])["status"] == "applied"

    # Case 2: WP REST returns mismatched _azom_page_css -> RollbackVerificationFailed
    c_bad_css = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_page_deploy",
        transport="wp_rest",
        actor="oscar",
        summary="REST page stale css",
        target_ref="staging_page_deploy:77",
        before_data=base_before,
        after_data=base_after,
        metadata={"item_id": "77", "slug": "kampanj"},
    )

    class _RestFullWp:
        def __init__(self, *, stale_css: bool) -> None:
            self.stale_css = stale_css
            self.title = "Ny"
            self.content = "<p>Efter</p>"
            self.status = "publish"
            self.template = ""
            self.css = ".hero { color: #999; }"

        def get_page(self, pid: str | int, **_kw: Any) -> Any:
            return SimpleNamespace(
                id=int(pid),
                title=self.title,
                content=self.content,
                status=self.status,
                raw={
                    "id": int(pid),
                    "title": {"raw": self.title},
                    "content": {"raw": self.content},
                    "status": self.status,
                    "template": self.template,
                    "meta": {"_azom_page_css": self.css},
                },
            )

        def update_page(self, _pid: str | int, **kw: Any) -> dict[str, Any]:
            if kw.get("title") is not None:
                self.title = str(kw["title"])
            if kw.get("content") is not None:
                self.content = str(kw["content"])
            if kw.get("status") is not None:
                self.status = str(kw["status"])
            if kw.get("page_template") is not None:
                self.template = str(kw["page_template"])
            if not self.stale_css:
                self.css = ".hero { color: #111; }"
            return {"id": 77}

    bad_css_res = rb_svc.execute_rollback(
        "mock-staging",
        c_bad_css["change_id"],
        actor="oscar",
        expected_before_sha256=c_bad_css["before_sha256"],
        wp_client=_RestFullWp(stale_css=True),
    )
    assert bad_css_res.ok is False
    assert bad_css_res.data["error_class"] == "RollbackVerificationFailed"

    # Case 3: WP REST restores & verifies title, content, status, template, and _azom_page_css -> MATCH
    c_ok = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        category="staging_page_deploy",
        transport="wp_rest",
        actor="oscar",
        summary="REST page full match",
        target_ref="staging_page_deploy:77",
        before_data=base_before,
        after_data=base_after,
        metadata={"item_id": "77", "slug": "kampanj"},
    )
    ok_res = rb_svc.execute_rollback(
        "mock-staging",
        c_ok["change_id"],
        actor="oscar",
        expected_before_sha256=c_ok["before_sha256"],
        wp_client=_RestFullWp(stale_css=False),
    )
    assert ok_res.ok is True
    assert ok_res.data["rollback_verified"] is True


def test_p13_three_state_drift_status_and_production_drift_unknown_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.3: Preview exposes no_drift/drift_detected/drift_unknown; prod blocks drift_unknown without override."""
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "round5-drift-secret")
    clear_dashboard_password_env(monkeypatch)
    clear_rbac_cache()

    ledger = ChangeLedger(data_dir=tmp_path)
    rb_svc = ChangeRollbackService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)

    prod_rec = ledger.record_change(
        site_id="mock-shop",
        environment="production",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Prod pris 1490 -> 1390",
        target_ref="product:501",
        before_data={"regular_price": "1490"},
        after_data={"regular_price": "1390"},
    )

    # 1. With no Woo client in mock mode -> drift_status == drift_unknown -> prod blocked!
    prev_unknown = rb_svc.preview_rollback("mock-shop", prod_rec["change_id"], actor="jonatan")
    assert prev_unknown["ok"] is True
    assert prev_unknown["drift_status"] == "drift_unknown"
    assert prev_unknown["drift_detected"] is False
    assert prev_unknown["can_rollback"] is False
    assert prev_unknown["block_reason"] == "DriftCheckUnknown"

    blocked_exec = rb_svc.execute_rollback(
        "mock-shop",
        prod_rec["change_id"],
        actor="oscar",
        expected_before_sha256=prod_rec["before_sha256"],
    )
    assert blocked_exec.ok is False
    assert blocked_exec.data["error_class"] == "DriftCheckUnknown"
    assert blocked_exec.data["executed"] is False

    # Telegram and Dashboard clearly show drift_unknown & DriftCheckUnknown override path
    bot = _make_bot(tmp_path)
    bot.handle(100, "/wp use mock-shop")
    tg_txt = bot.handle(100, f"/wp rollback {prod_rec['change_id']}").text
    assert "drift_unknown" in tg_txt
    assert "DriftCheckUnknown" in tg_txt

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()
    oscar_hdr = dashboard_auth_headers(client, "oscar")
    html = client.get(
        f"/wp/mock-shop/changes/{prod_rec['change_id']}", headers=oscar_hdr
    ).get_data(as_text=True)
    assert "drift_unknown" in html
    assert "DriftCheckUnknown" in html
    assert 'name="allow_drift_override"' in html

    # 2. With readable matching client -> drift_status == no_drift
    woo_state = {"price": "1390"}

    class _ProdWoo:
        def get_product(self, pid: str | int) -> dict[str, Any]:
            val = woo_state["price"]
            return {"id": int(pid), "regular_price": val, "price": val}

        def update_product(self, pid: str | int, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            if "regular_price" in fields:
                woo_state["price"] = str(fields["regular_price"])
            return self.get_product(pid)

    prev_clean = rb_svc.preview_rollback(
        "mock-shop", prod_rec["change_id"], actor="oscar", woo_client=_ProdWoo()
    )
    assert prev_clean["drift_status"] == "no_drift"
    assert prev_clean["can_rollback"] is True

    # 3. External overwrite -> drift_status == drift_detected
    woo_state["price"] = "1690"
    prev_drift = rb_svc.preview_rollback(
        "mock-shop", prod_rec["change_id"], actor="oscar", woo_client=_ProdWoo()
    )
    assert prev_drift["drift_status"] == "drift_detected"
    assert prev_drift["drift_detected"] is True
    assert prev_drift["block_reason"] == "PostChangeDriftDetected"

    # 4. Production seo_meta / drift_unknown with explicit Oscar allow_drift_override=True proceeds cleanly
    prod_seo = ledger.record_change(
        site_id="mock-shop",
        environment="production",
        category="seo_meta",
        transport="bridge",
        actor="oscar",
        summary="Prod meta with drift_unknown override",
        target_ref="product:501",
        before_data={"object_type": "product", "object_id": 501, "meta_title": "Original Prod"},
        after_data={"object_type": "product", "object_id": 501, "meta_title": "New Prod"},
        metadata={"object_type": "product", "object_id": 501},
    )

    class _OverrideSeoBridge:
        is_live = False

        def __init__(self) -> None:
            self.title = "New Prod"

        def seo_update_meta(self, *, fields: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            self.title = str(fields.get("meta_title") or self.title)
            return {"ok": True}

        def seo_entities(self, **_kw: Any) -> dict[str, Any]:
            return {"entities": [{"object_type": "product", "object_id": 501, "meta_title": self.title}]}

    # Without bridge client on preview -> drift_unknown blocks prod; wait: if bridge lacks seo_entities on preview:
    class _WriteAndMinimalReadBridge(_OverrideSeoBridge):
        pass

    prev_prod_seo = rb_svc.preview_rollback("mock-shop", prod_seo["change_id"], actor="oscar")
    assert prev_prod_seo["drift_status"] == "drift_unknown"
    assert prev_prod_seo["block_reason"] == "DriftCheckUnknown"

    ov_res = rb_svc.execute_rollback(
        "mock-shop",
        prod_seo["change_id"],
        actor="oscar",
        expected_before_sha256=prod_seo["before_sha256"],
        allow_drift_override=True,
        bridge_client=_WriteAndMinimalReadBridge(),
    )
    assert ov_res.ok is True
    assert ov_res.data["rollback_verified"] is True
