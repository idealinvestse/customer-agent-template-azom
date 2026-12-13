"""Round-11 master audit remediation regression tests (Waves 1-5, strict mock/sandbox)."""

from __future__ import annotations

import json
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import LIVE_REGISTRY, MOCK_REGISTRY, REPO_ROOT, seed_mock_child_theme  # noqa: E402
from test_wp_staging_bot_and_cli import (  # noqa: E402
    _run_cli,
    _seed_prod_plan,
    _setup_env,
)

from ecom_ops.bot import __main__ as bot_main  # noqa: E402
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.messenger_adapter import actions_to_messenger_buttons  # noqa: E402
from ecom_ops.bot.reply import ActionButton, ActionMarkup  # noqa: E402
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.bot.wp_handlers import bind_staging_callback_proposals  # noqa: E402
from ecom_ops.integrations._http_transport import (  # noqa: E402
    RemoteRateLimited,
    RequestsTransport,
)
from ecom_ops.integrations.wp import woo_runtime as _woo_rt  # noqa: E402
from ecom_ops.integrations.wp.bridge_client import (  # noqa: E402
    BridgeError,
    InMemoryWpBridgeTransport,
    WpBridgeClient,
)
from ecom_ops.ops_status import release_status  # noqa: E402
from ecom_ops.seo.service import SeoStudioService  # noqa: E402
from ecom_ops.wp_ops.agent_tools import WpAgentTools  # noqa: E402
from ecom_ops.wp_ops.change_ledger import ChangeLedger  # noqa: E402
from ecom_ops.wp_ops.direct_write_policy import (  # noqa: E402
    DirectWritePolicyError,
    guard_unresolved_target_writes,
    is_definitive_write_rejection,
    verify_staging_write_allowed,
)
from ecom_ops.wp_ops.locks import LockTimeout  # noqa: E402
from ecom_ops.wp_ops.plugin_service import PluginOpsService  # noqa: E402
from ecom_ops.wp_ops.registry import load_sites, site_by_id  # noqa: E402
from ecom_ops.wp_ops.review_plan import ReviewPlans  # noqa: E402
from ecom_ops.wp_ops.review_workspace import workspace_root  # noqa: E402
from ecom_ops.wp_ops.rollback_readback import MATCH, readback_matches  # noqa: E402
from ecom_ops.wp_ops.rollback_service import (  # noqa: E402
    ChangeRollbackService,
    _raise_bridge_rpc_failure,
)
from ecom_ops.wp_ops.service import WpOpsService  # noqa: E402
from ecom_ops.wp_ops.staging_promotion import _resolve_plan_global_scope_components  # noqa: E402
from ecom_ops.wp_ops.woo_dev_engine import detect_global_scope_components  # noqa: E402

# ---------------------------------------------------------------------------
# Wave 1: Global-scope parity & CLI confirmation gates
# ---------------------------------------------------------------------------


def test_wave1_global_scope_detection_and_cli_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    global_php = (
        "<?php\ndefined('ABSPATH') || exit;\n"
        "add_filter('woocommerce_product_single_add_to_cart_text', function ($t) { return 'Buy'; });\n"
    )
    scoped_php = (
        "<?php\ndefined('ABSPATH') || exit;\n"
        "add_filter('woocommerce_product_single_add_to_cart_text', function ($t) {\n"
        "    global $product;\n"
        "    if ($product && $product->get_id() === 501) { return 'Buy'; }\n"
        "    return $t;\n"
        "});\n"
    )
    explicit_global_php = (
        "<?php\n/* @azom-scope: global */\ndefined('ABSPATH') || exit;\n$x = 1;\n"
    )
    assert detect_global_scope_components({"functions.php": global_php}) != []
    assert detect_global_scope_components({"functions.php": explicit_global_php}) != []
    assert detect_global_scope_components({"functions.php": scoped_php}) == []
    assert (
        detect_global_scope_components(
            {"functions.php": global_php, "other.php": "<?php echo 1;"},
            changed_paths=["other.php"],
        )
        == []
    )

    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)
    patched = plans.workspace_apply_changes(
        "mock-shop",
        plan_id,
        [{"path": "azom-global.php", "op": "create", "content": global_php}],
        actor="oscar",
    )
    assert patched.ok is True, patched
    checked = plans.run_checks("mock-shop", plan_id, actor="oscar")
    assert checked.ok is True, checked
    row = plans.get(plan_id, site_id="mock-shop")
    assert row is not None
    work_sha = str(row["work_sha256"])

    ws_root = workspace_root(tmp_path, "mock-shop", plan_id)
    assert _resolve_plan_global_scope_components(ws_root, row) != []

    rc, dep = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "staging-deploy",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc == 0 and dep["ok"] is True

    # CLI wp staging-approve refuses without --confirm-global-scope and succeeds with it
    rc_deny, res_deny = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-approve",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_deny != 0
    assert res_deny["data"]["error_class"] == "GlobalScopeApprovalRequired"

    rc_ok, res_ok = _run_cli(
        [
            "--mock",
            "--actor",
            "jonatan",
            "wp",
            "staging-approve",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--work-sha256",
            work_sha,
            "--confirm-global-scope",
        ],
        capsys,
    )
    assert rc_ok == 0 and res_ok["ok"] is True

    rc_p_deny, res_p_deny = _run_cli(
        [
            "--mock",
            "--actor",
            "oscar",
            "wp",
            "promote",
            "--id",
            "mock-shop",
            "--plan",
            plan_id,
            "--base-sha256",
            base_sha,
            "--work-sha256",
            work_sha,
        ],
        capsys,
    )
    assert rc_p_deny != 0
    assert res_p_deny["data"]["error_class"] == "GlobalScopeApprovalRequired"


# ---------------------------------------------------------------------------
# Wave 2: Staging sync ordering, gateway allowlist parity & release_status
# ---------------------------------------------------------------------------


def test_wave2_sync_order_gateway_allowlist_and_release_status() -> None:
    sync_sh = (REPO_ROOT / "bin" / "wp-staging-sync.sh").read_text(encoding="utf-8")
    idx_guard = sync_sh.find("azom-staging-guard.php")
    idx_import = sync_sh.find('db import "$DUMP_FILE"')
    idx_public = sync_sh.find("blog_public")
    idx_rsync = sync_sh.find("rsync -a --delete --protect-args")
    assert -1 not in (idx_guard, idx_import, idx_public, idx_rsync)
    assert idx_guard < idx_import < idx_public < idx_rsync

    guard_php = (
        REPO_ROOT / "wordpress-plugin" / "azom-staging-guard" / "azom-staging-guard.php"
    ).read_text(encoding="utf-8")
    bridge_staging_php = (
        REPO_ROOT / "wordpress-plugin" / "azom-ops-bridge" / "includes" / "class-staging.php"
    ).read_text(encoding="utf-8")
    for gw in ("bacs", "cheque", "cod"):
        assert f"'{gw}'" in guard_php
        assert f"'{gw}'" in bridge_staging_php
    assert "AZOM_STAGING_ALLOWED_GATEWAYS" in guard_php

    rel = release_status(repo_root=REPO_ROOT, require_telegram=False)
    assert isinstance(rel, dict)
    assert "release_sha" in rel and "alignment_reason" in rel


# ---------------------------------------------------------------------------
# Wave 3: Cross-market redirect block, transport, policies, Bridge & locks
# ---------------------------------------------------------------------------


def test_wave3_cross_market_site_domain_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("WP_USERNAME_SE", "se-user")
    monkeypatch.setenv("WP_APP_PASSWORD_SE", "se-pass")
    monkeypatch.setenv("WP_USERNAME_DK", "dk-user")
    monkeypatch.setenv("WP_APP_PASSWORD_DK", "dk-pass")
    dk_site = site_by_id(load_sites(MOCK_REGISTRY), "azom-dk")
    if dk_site is None:
        base_site = site_by_id(load_sites(LIVE_REGISTRY), "azom-no")
        assert base_site is not None
        from dataclasses import replace

        dk_site = replace(
            base_site,
            id="azom-dk",
            canonical_url="https://azom.dk",
            environment="production",
            market="dk",
        )
    svc = ChangeRollbackService(data_dir=tmp_path)
    with pytest.raises(DirectWritePolicyError, match="SiteDomainMismatch"):
        svc._wp_client(dk_site, domain="se", use_mock=False)


def test_wave3_http_transport_post_no_429_retry_and_json_secret_redaction() -> None:
    calls: list[str] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict[str, Any], headers: dict[str, str]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)
            self.content = self.text.encode("utf-8")
            self.headers = headers

        def json(self) -> dict[str, Any]:
            return dict(self._body)

    class _Sess:
        def request(self, method: str, _url: str, **_kw: Any) -> _Resp:
            calls.append(method)
            if len(calls) == 1:
                return _Resp(
                    429,
                    {"error": "rate_limited", "secret": "super-secret-value", "token": "tok-abc"},
                    {"Retry-After": "1"},
                )
            return _Resp(200, {"ok": True}, {})

    tr = RequestsTransport(session=_Sess(), max_retries=3)  # type: ignore[arg-type]
    with pytest.raises(RemoteRateLimited) as exc_info:
        tr.request("POST", "https://example.test/wp-json/wc/v3/products/501")
    assert calls == ["POST"]
    assert "super-secret-value" not in str(exc_info.value)
    assert "tok-abc" not in str(exc_info.value)


def test_wave3_staging_safety_unresolved_rollback_and_json_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    monkeypatch.setenv("AZOM_WP_STAGING_SAFETY_REQUIRED", "1")
    stg_site = site_by_id(load_sites(LIVE_REGISTRY), "azom-no-staging")
    assert stg_site is not None

    class _StubBridge:
        def staging_safety(self) -> dict[str, Any]:
            return {}

    for bad_payload in (
        {"safe_for_staging_deploy": False},
        {"safe_for_staging_deploy": True, "mail_sink_active": False},
        {"safe_for_staging_deploy": True, "webhooks_blocked": False},
        {"safe_for_staging_deploy": True, "noindex_ok": False},
        {"safe_for_staging_deploy": True, "payment_gateways_safe": {"safe": False}},
    ):
        br = _StubBridge()
        br.staging_safety = lambda p=bad_payload: dict(p)  # type: ignore[method-assign]
        with pytest.raises(DirectWritePolicyError):
            verify_staging_write_allowed(
                stg_site,
                resolved_site_id="azom-no-staging",
                bridge_client=br,
            )

    ledger = ChangeLedger(data_dir=tmp_path)
    orig = ledger.record_change(
        site_id="mock-shop",
        environment="production",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Prisändring",
        target_ref="product:501",
        before_data={"regular_price": "1990"},
        after_data={"regular_price": "1790"},
    )
    att = ledger.prepare_change(
        site_id="mock-shop",
        environment="production",
        category="rollback",
        transport="woo_rest",
        actor="oscar",
        summary="Återställning",
        target_ref="product:501",
        before_data={"regular_price": "1790"},
        parent_change_id=orig["change_id"],
        metadata={"rollback_of": orig["change_id"]},
    )
    ledger.finalize_change(
        "mock-shop",
        att["change_id"],
        status="rollback_outcome_unknown",
        verification_status="unknown",
        metadata_updates={"reconciliation_pending": True},
    )
    with pytest.raises(DirectWritePolicyError, match="UnresolvedRollbackOutcome"):
        guard_unresolved_target_writes(
            ledger, site_id="mock-shop", target_ref="product:501"
        )

    assert is_definitive_write_rejection(json.JSONDecodeError("bad", "x", 0)) is False


def test_wave3_bridge_pages_upsert_guards_css_and_readback_probe() -> None:
    tr = InMemoryWpBridgeTransport(
        site_id="mock-shop",
        base_url="https://mock-shop.example.test",
    )
    bc = WpBridgeClient(site_id="mock-shop", transport=tr)

    created = bc.pages_upsert(
        slug="kampanj",
        title="Kampanj",
        content="<p>Innehåll</p>",
        page_css=".hero { color: #111; }",
        page_template="template-landing.php",
        status="publish",
        allow_prod_publish=True,
        change_id="pub-1",
    )
    pid = int(created["page_id"])
    assert created["page_css"] == ".hero { color: #111; }"
    assert created["page_template"] == "template-landing.php"

    with pytest.raises(BridgeError) as pub_exc:
        bc.pages_upsert(
            slug="kampanj",
            title="Kampanj",
            content="<p>Uppdaterad</p>",
            page_id=pid,
            preserve_existing_status=True,
            allow_prod_publish=False,
            change_id="pub-2",
        )
    assert "prod_publish_requires_explicit_flag" in str(pub_exc.value).lower() or pub_exc.value.status == 403

    with pytest.raises(BridgeError) as dg_exc:
        bc.pages_upsert(
            slug="kampanj",
            title="Kampanj",
            content="<p>Nedgraderad</p>",
            page_id=pid,
            status="draft",
            change_id="pub-3",
        )
    assert dg_exc.value.status == 409

    for bad_css in (
        ".x { width: e/* bypass */xpression(alert(1)); }",
        r".x { background: \65 xpression(1); }",
    ):
        with pytest.raises(BridgeError):
            bc.pages_upsert(
                slug="kampanj",
                title="Kampanj",
                content="<p>CSS</p>",
                page_css=bad_css,
                page_id=pid,
                status="publish",
                allow_prod_publish=True,
                change_id="css-bad",
            )

    rec = {
        "site_id": "mock-shop",
        "category": "page_draft",
        "target_ref": f"page_draft:{pid}",
        "metadata": {"item_id": str(pid), "slug": "kampanj"},
    }
    snap_created = {
        "kind": "entity",
        "before": {"exists": False, "id": pid, "slug": "kampanj", "title": "Ny", "content": "<p>A</p>"},
        "after": {"id": pid, "slug": "kampanj", "title": "Ny", "content": "<p>A</p>", "status": "publish"},
    }

    class _CreatedProbeBridge:
        def pages_upsert(self, **kw: Any) -> dict[str, Any]:
            assert kw["dry_run"] is True
            assert kw["status"] == "draft"
            assert kw["allow_status_downgrade"] is True
            return {"ok": True, "before": {"existed": False}}

    state, _detail = readback_matches(
        rec,
        snap_created,
        side="before",
        clients={"bridge": _CreatedProbeBridge()},
    )
    assert state == MATCH


def test_wave3_raise_bridge_rpc_failure_classifications() -> None:
    with pytest.raises(BridgeError) as e_non_dict:
        _raise_bridge_rpc_failure(None, default_message="fail", default_code="BridgeErr")
    assert e_non_dict.value.status == 500
    assert e_non_dict.value.error_code == "unexpected_response_shape"
    assert is_definitive_write_rejection(e_non_dict.value) is False

    with pytest.raises(BridgeError) as e_ambig:
        _raise_bridge_rpc_failure(
            {"ok": False, "error": "partial_unknown"},
            default_message="fail",
            default_code="BridgeErr",
        )
    assert e_ambig.value.status == 500
    assert is_definitive_write_rejection(e_ambig.value) is False

    with pytest.raises(BridgeError) as e_503:
        _raise_bridge_rpc_failure(
            {"ok": False, "status": 503, "error": "upstream"},
            default_message="fail",
            default_code="BridgeErr",
        )
    assert e_503.value.status == 503
    assert is_definitive_write_rejection(e_503.value) is False

    with pytest.raises(BridgeError) as e_reverted:
        _raise_bridge_rpc_failure(
            {"ok": False, "auto_reverted": True, "http_status": 500, "error": "probe_failed"},
            default_message="fail",
            default_code="BridgeErr",
        )
    assert e_reverted.value.status == 422
    assert is_definitive_write_rejection(e_reverted.value) is True

    with pytest.raises(BridgeError) as e_denied:
        _raise_bridge_rpc_failure(
            {"ok": False, "error": "bridge_write_denied"},
            default_message="fail",
            default_code="BridgeErr",
        )
    assert e_denied.value.status == 403
    assert is_definitive_write_rejection(e_denied.value) is True


def test_wave3_mutation_locks_fail_closed_on_lock_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AZOM_WP_RESTORE_ENABLED", "1")
    seed_mock_child_theme(tmp_path, site_id="mock-staging")
    ledger = ChangeLedger(data_dir=tmp_path)
    chg = ledger.record_change(
        site_id="mock-staging",
        environment="staging",
        batch_id="seob-aaaaaaaaaaaa",
        category="product",
        transport="woo_rest",
        actor="oscar",
        summary="Prisjustering",
        target_ref="product:501",
        before_data={"regular_price": "1990"},
        after_data={"regular_price": "1890"},
    )
    ledger.finalize_change("mock-staging", chg["change_id"], status="write_outcome_unknown")

    @contextmanager
    def _busy_lock(*_args: Any, **_kwargs: Any):
        raise LockTimeout("Sajten är upptagen")
        yield  # pragma: no cover

    monkeypatch.setattr("ecom_ops.wp_ops.rollback_service.hold_mutation_locks", _busy_lock)
    rb_svc = ChangeRollbackService(data_dir=tmp_path)

    r1 = rb_svc.execute_rollback(
        "mock-staging",
        chg["change_id"],
        actor="oscar",
        expected_before_sha256=chg["before_sha256"],
    )
    assert r1.ok is False and r1.data["error_class"] == "LockTimeout"

    r2 = rb_svc.reconcile_write_outcome("mock-staging", chg["change_id"], actor="oscar")
    assert r2["ok"] is False and r2["error_class"] == "LockTimeout"

    r3 = rb_svc.execute_batch_rollback(
        "mock-staging",
        "seob-aaaaaaaaaaaa",
        actor="oscar",
        confirm_batch_id="seob-aaaaaaaaaaaa",
    )
    assert r3["ok"] is False and r3["error_class"] == "LockTimeout"

    monkeypatch.setattr("ecom_ops.wp_ops.plugin_service.hold_mutation_locks", _busy_lock)
    p_svc = PluginOpsService(data_dir=tmp_path)
    p_res = p_svc.quarantine_plugin("mock-staging", "woocommerce", actor="oscar")
    assert p_res.ok is False and p_res.data["error_class"] == "LockTimeout"

    monkeypatch.setattr("ecom_ops.seo.service.hold_mutation_locks", _busy_lock)
    seo_svc = SeoStudioService(data_dir=tmp_path)
    plan_res = seo_svc.propose_fix(
        site_id="mock-staging",
        fix_type="seo_meta",
        target_type="product",
        target_id=501,
        proposed={"meta_title": "Ny titel"},
        actor="jonatan",
    )
    assert plan_res["ok"] is True
    plan = plan_res["plan"]
    s_apply = seo_svc.apply_fix(
        site_id="mock-staging",
        plan_id=plan["plan_id"],
        actor="oscar",
        expected_sha256=plan["plan_sha256"],
    )
    assert s_apply["ok"] is False and s_apply["error_class"] == "LockTimeout"

    rplan_res = seo_svc.propose_redirects(
        site_id="mock-staging",
        rules=[{"source": "/gammal", "target": "/ny", "status_code": 301}],
        actor="jonatan",
    )
    assert rplan_res["ok"] is True
    rplan = rplan_res["plan"]
    r_apply = seo_svc.apply_redirects(
        "mock-staging",
        rplan["plan_id"],
        expected_sha256=rplan["plan_sha256"],
        actor="oscar",
    )
    assert r_apply["ok"] is False and r_apply["error_class"] == "LockTimeout"


# ---------------------------------------------------------------------------
# Wave 4: PHP sandbox open_basedir tightening, browser semaphore & ok parity
# ---------------------------------------------------------------------------


def test_wave4_php_sandbox_jail_real_php_semaphore_and_runtime_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _woo_rt._php_hardening_args(tmp_path)
    ob = next(a for a in args if a.startswith("open_basedir=")).split("=", 1)[1].split(_woo_rt.os.pathsep)
    assert ob == [str(tmp_path)]

    newly_banned = (
        ("posix_kill(1, 9);", "posix_kill"),
        ("proc_nice(5);", "proc_nice"),
        ("ffi_cdef('void x();');", "ffi_cdef"),
        ("ini_set('memory_limit', '1G');", "ini_set"),
        ("$x = getenv('HOME');", "getenv"),
        ("assert('phpinfo()');", "assert"),
        ("phpinfo();", "phpinfo"),
        ("chroot('/');", "chroot"),
        ("stream_context_create(array());", "stream_context_create"),
    )
    for snippet, sym in newly_banned:
        findings = _woo_rt.scan_php_sandbox_violations({"inc/evil.php": f"<?php {snippet}"})
        assert any(f["symbol"] == sym for f in findings), (snippet, findings)

    benign = (
        "<?php\ndefined('ABSPATH') || exit;\n"
        "if (file_exists(__FILE__)) { $s = file_get_contents(__FILE__); }\n"
        "preg_replace_callback('/a/', function ($m) { return $m[0]; }, 'a');\n"
        "call_user_func('trim', ' x ');\n"
    )
    assert _woo_rt.scan_php_sandbox_violations({"functions.php": benign}) == []

    if _woo_rt.resolve_php_binary() is not None:
        monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
        out = _woo_rt.execute_woo_php_runtime(
            {
                "functions.php": (
                    "<?php defined('ABSPATH') || exit;\n"
                    "add_action('woocommerce_thankyou', function ($oid) {\n"
                    "    $a = @file_get_contents(dirname(__DIR__) . '/payload.json') === false ? 'B' : 'L';\n"
                    "    $b = @file_get_contents(dirname(__DIR__) . '/_azom_harness.php') === false ? 'B' : 'L';\n"
                    "    echo $a . '|' . $b;\n"
                    "});\n"
                )
            },
            mode="render_confirmation",
            payload={"fixture": {"order_id": 901}},
        )
        assert out["ok"] is True, out
        assert "B|B" in str(out.get("rendered_html") or "")

    # Browser audit acquires _runtime_semaphore() and ALWAYS releases it even on exception
    sem = threading.Semaphore(1)
    monkeypatch.setattr(_woo_rt, "_runtime_semaphore", lambda: sem)
    monkeypatch.setattr(_woo_rt, "find_browser_binary", lambda: "/usr/bin/chromium")

    class _BoomSession:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            raise RuntimeError("boom browser")

    monkeypatch.setattr(_woo_rt, "HeadlessBrowserSession", _BoomSession)
    with pytest.raises(RuntimeError, match="boom browser"):
        _woo_rt.run_sandbox_browser_audit("<p>Test</p>", tmp_path / "art")
    assert sem.acquire(blocking=False) is True
    sem.release()

    # wp_runtime_inspect & wp_runtime_trace_hooks ok parity
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    seed_mock_child_theme(tmp_path, site_id="mock-shop")
    plans = ReviewPlans(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
    opened = plans.open("mock-shop", "theme", "azom-child", actor="oscar", summary="Runtime ok parity")
    pid = str(opened.data["plan_id"])
    tools = WpAgentTools(service=WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY))

    for avail, want_ok in (("refused", False), ("error", False), ("unavailable", True)):
        monkeypatch.setattr(
            _woo_rt,
            "execute_woo_php_runtime",
            lambda *_a, a=avail, **_kw: {
                "ok": False,
                "runtime_executed": False,
                "availability": a,
                "reason": a,
            },
        )
        r_insp = tools.execute("wp_runtime_inspect", {"site_id": "mock-shop", "plan_id": pid}, actor="jonatan")
        r_trace = tools.execute("wp_runtime_trace_hooks", {"site_id": "mock-shop", "plan_id": pid}, actor="jonatan")
        assert r_insp.data["ok"] is want_ok
        assert r_trace.data["ok"] is want_ok


# ---------------------------------------------------------------------------
# Wave 5: Cross-chat reconciliation, sibling cancel, TTL/single-use & Messenger
# ---------------------------------------------------------------------------


def _seed_needs_reconciliation_job(
    store: TelegramJobStore, chat_id: str | int, *, prefix: str, seq_hint: int
) -> str:
    job_id = prefix + f"{seq_hint:024x}"
    with store._connection() as conn:
        store._begin(conn)
        conn.execute(
            "INSERT INTO bot_jobs(job_id,conversation_id,chat_id,source_update_id,kind,payload_json,state,"
            "sequence,side_effect_started,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                f"telegram:{chat_id}",
                str(chat_id),
                None,
                "action",
                "{}",
                "needs_reconciliation",
                seq_hint,
                1,
                time.time(),
                time.time(),
            ),
        )
        conn.commit()
    return job_id


def test_wave5_cross_chat_reconciliation_session_ttl_sibling_partial_and_messenger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    cstore = ConversationStore(tmp_path / "conv.sqlite3")
    jstore = TelegramJobStore(tmp_path / "jobs.sqlite3")

    jid_jonatan = _seed_needs_reconciliation_job(jstore, 300, prefix="deadbeef", seq_hint=101)
    assert jstore.resolve_reconciliation(100, jid_jonatan[:8], outcome="done", actor="oscar") == "not_found"
    assert (
        jstore.resolve_reconciliation(
            100, jid_jonatan[:8], outcome="done", actor="oscar", allow_any_chat=True
        )
        == "resolved"
    )

    # Ambiguous prefix across two chats fails closed with "invalid"
    _seed_needs_reconciliation_job(jstore, 200, prefix="cafebabe", seq_hint=102)
    _seed_needs_reconciliation_job(jstore, 300, prefix="cafebabe", seq_hint=103)
    assert (
        jstore.resolve_reconciliation(
            100, "cafebabe", outcome="done", actor="oscar", allow_any_chat=True
        )
        == "invalid"
    )

    # _control_reply /reconcile resolves another chat's job when invoked by Oscar (chat 100)
    jid_other = _seed_needs_reconciliation_job(jstore, 300, prefix="feedface", seq_hint=104)
    bot_with_store = BotHandler(store=cstore, proposal_store=jstore)
    sent_replies: list[tuple[str, str]] = []
    monkeypatch.setattr(
        bot_main,
        "_send_reply",
        lambda _tok, cid, rep: sent_replies.append((str(cid), str(rep.text))),
    )
    bot_main._control_reply(
        "tok",
        bot_with_store,
        jstore,
        {"chat_id": "100", "update_id": 9001, "action": "reconcile", "args": f"{jid_other[:8]} not_applied"},
    )
    assert any("avstämt" in txt.lower() for _, txt in sent_replies)

    # _delivery_worker reconciliation prompt includes /reconcile <prefix> done|not_applied
    jid_prompt = _seed_needs_reconciliation_job(jstore, 300, prefix="aabbccdd", seq_hint=105)
    stopped_ev = threading.Event()
    notif_sent: list[str] = []

    def _capture_notify(_tok: str, _cid: str | int, rep: Any) -> None:
        notif_sent.append(str(rep.text))
        stopped_ev.set()

    monkeypatch.setattr(bot_main, "_send_reply", _capture_notify)
    bot_main._delivery_worker("tok", jstore, stopped_ev, handler=bot_with_store)
    assert any(f"/reconcile {jid_prompt[:8]} done|not_applied" in t for t in notif_sent)

    # Cross-chat cancel_callback_proposal + stg_ok canceling stg_no in another chat
    jstore.bind_callback_proposal(300, "wpreview:stg_no:wr-111122223333", actor="", payload={"k": 1})
    assert jstore.cancel_callback_proposal(100, "wpreview:stg_no:wr-111122223333") == 0
    assert jstore.cancel_callback_proposal(100, "wpreview:stg_no:wr-111122223333", all_chats=True) == 1

    monkeypatch.setenv("AZOM_WP_STAGING_DEPLOY_ENABLED", "1")
    plans, plan_id, base_sha, work_sha = _seed_prod_plan(tmp_path)
    dep = WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY).deploy_to_staging(
        "mock-shop", plan_id, base_sha256=base_sha, work_sha256=work_sha, actor="oscar"
    )
    assert dep.ok is True
    plan_row = plans.get(plan_id)
    assert plan_row is not None
    # Jonatan (chat 300) receives review buttons, Oscar (chat 100) taps stg_ok -> Jonatan's stg_no must cancel
    bind_staging_callback_proposals(
        bot_with_store,
        300,
        plan=plan_row,
        actor="jonatan",
        callbacks=(f"wpreview:stg_ok:{plan_id}", f"wpreview:stg_no:{plan_id}"),
        allow_human_reviewers=True,
    )
    bind_staging_callback_proposals(
        bot_with_store,
        100,
        plan=plan_row,
        actor="oscar",
        callbacks=(f"wpreview:stg_ok:{plan_id}", f"wpreview:stg_no:{plan_id}"),
        allow_human_reviewers=True,
    )
    ok_res = bot_with_store.handle_callback(100, f"wpreview:stg_ok:{plan_id}")
    assert "godkänd av oscar" in ok_res.text.lower()
    replayed_other_chat = bot_with_store.handle_callback(300, f"wpreview:stg_no:{plan_id}")
    assert "redan använd" in replayed_other_chat.text.lower()

    # Session-fallback (proposal_store=None): expires_at recorded, expired denied/cleared, valid single-use
    bot_sess_only = BotHandler(store=cstore, proposal_store=None)
    plans2, pid2, b2, w2 = _seed_prod_plan(tmp_path)
    assert (
        WpOpsService(data_dir=tmp_path, registry_path=MOCK_REGISTRY)
        .deploy_to_staging("mock-shop", pid2, base_sha256=b2, work_sha256=w2, actor="oscar")
        .ok
        is True
    )
    row2 = plans2.get(pid2)
    assert row2 is not None
    bind_staging_callback_proposals(
        bot_sess_only,
        300,
        plan=row2,
        actor="jonatan",
        callbacks=(f"wpreview:stg_ok:{pid2}",),
        allow_human_reviewers=True,
        ttl_seconds=-10,
    )
    bind_staging_callback_proposals(
        bot_sess_only,
        100,
        plan=row2,
        actor="oscar",
        callbacks=(f"wpreview:prod_prom_g:{pid2}",),
        allow_human_reviewers=False,
        ttl_seconds=600,
        global_scope_confirm_pending=True,
    )
    sess_300 = (cstore.get(300) or {}).get("session") or {}
    sess_100 = (cstore.get(100) or {}).get("session") or {}
    assert "expires_at" in sess_300["wp_staging_review_hashes"][pid2]
    assert "expires_at" in sess_100["wp_prod_global_confirm_hashes"][pid2]

    exp_reply = bot_sess_only.handle_callback(300, f"wpreview:stg_ok:{pid2}")
    assert "gått ut" in exp_reply.text.lower()
    assert pid2 not in (((cstore.get(300) or {}).get("session") or {}).get("wp_staging_review_hashes") or {})

    bind_staging_callback_proposals(
        bot_sess_only,
        300,
        plan=row2,
        actor="jonatan",
        callbacks=(f"wpreview:stg_ok:{pid2}",),
        allow_human_reviewers=True,
        ttl_seconds=600,
    )
    single_ok = bot_sess_only.handle_callback(300, f"wpreview:stg_ok:{pid2}")
    assert "godkänd" in single_ok.text.lower()
    replay = bot_sess_only.handle_callback(300, f"wpreview:stg_ok:{pid2}")
    assert "MissingApprovalHash" in replay.text

    # _handle_wpreview_prod_prep blocks unresolved promotion_partial marker
    monkeypatch.setenv("AZOM_WP_LIVE_DEPLOY_ENABLED", "1")
    row2_fresh = plans2.get(pid2)
    assert row2_fresh is not None
    plans2.store.replace(
        {**row2_fresh, "promotion_partial": {"state": "partial_failed", "batch_id": "b-1"}}
    )
    prep_blocked = bot_sess_only.handle_callback(100, f"wpreview:prod_prep:{pid2}")
    assert "PromotionPartialBlocked" in prep_blocked.text

    # actions_to_messenger_buttons keeps primary wpreview buttons above show / qr: / cancel
    mixed = ActionMarkup(
        rows=[
            [ActionButton(label="Avbryt", payload="action:no")],
            [ActionButton(label="Visa logg", payload="cases:show:12345678")],
            [ActionButton(label="Snabbval", payload="qr:qr-111122223333:1")],
            [ActionButton(label="Godkänn staging", payload=f"wpreview:stg_ok:{pid2}")],
            [ActionButton(label="Bekräfta prod", payload=f"wpreview:prod_promote:{pid2}")],
            [ActionButton(label="Dashboard", url=f"https://ops.example.test/wp/mock-shop/reviews/{pid2}")],
        ]
    )
    titles = [b["title"] for b in actions_to_messenger_buttons(mixed)]
    assert titles == ["Dashboard", "Godkänn staging", "Bekräfta prod"]
