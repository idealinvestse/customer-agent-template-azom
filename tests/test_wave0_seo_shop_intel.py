"""Wave 0 (V0-4) regressions: wp_seo_audit flags, link_package cross-site check, unified SEO RBAC, and Shop Intel context isolation."""

from __future__ import annotations

import base64
import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ecom_ops.actions.support import resolve_shop_intel_context
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.store import ConversationStore
from ecom_ops.rbac import ROLE_PERMISSIONS, AccessDenied, Actor, Permission, clear_rbac_cache
from ecom_ops.seo.policy import require_seo_apply, require_seo_propose
from ecom_ops.seo.service import SeoStudioService
from ecom_ops.shop_intel import get_shop_intel_service
from ecom_ops.wp_ops.agent_tools import WpAgentTools
from ecom_ops.wp_ops.service import WpOpsService
from ecom_ops.wp_ops.tools.registry import PARALLEL_SAFE_TOOLS, TOOL_REGISTRY, WP_TOOL_NAMES

REPO_ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = REPO_ROOT / "infrastructure" / "dashboard"
MOCK_REGISTRY = REPO_ROOT / "config" / "wp_sites.mock.yaml"


def _load_dashboard_app():
    if str(REPO_ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "skills"))
    if str(DASH_DIR) not in sys.path:
        sys.path.insert(0, str(DASH_DIR))
    for name in (
        "azom_dashboard_wave0_seo_test",
        "auth",
        "cases_routes",
        "core_routes",
        "health_routes",
        "marketing_routes",
        "oauth_routes",
        "oscar_routes",
        "research_routes",
        "seo_routes",
        "secret_probes",
        "settings_store",
        "status",
        "support",
        "webhooks",
        "wp",
        "wp_routes",
    ):
        sys.modules.pop(name, None)
    for key in [k for k in list(sys.modules) if k.startswith(("wp.", "infrastructure.dashboard"))]:
        sys.modules.pop(key, None)

    spec = importlib.util.spec_from_file_location("azom_dashboard_wave0_seo_test", DASH_DIR / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["azom_dashboard_wave0_seo_test"] = mod
    spec.loader.exec_module(mod)
    app = mod.create_app()
    app.config["TESTING"] = True
    return app


def _basic_auth(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")
    return {"Authorization": f"Basic {tok}"}


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "Expected hidden _csrf input"
    return m.group(1)


def test_wp_seo_audit_and_drift_digest_registry_flags() -> None:
    audit_spec = TOOL_REGISTRY["wp_seo_audit"]
    assert audit_spec.in_wp_schemas is True
    assert "wp_seo_audit" in WP_TOOL_NAMES
    assert audit_spec.parallel_safe is False
    assert audit_spec.read_only is False
    assert "wp_seo_audit" not in PARALLEL_SAFE_TOOLS

    digest_spec = TOOL_REGISTRY["wp_seo_drift_digest"]
    assert digest_spec.parallel_safe is True
    assert digest_spec.read_only is True
    assert "wp_seo_drift_digest" in PARALLEL_SAFE_TOOLS


def test_wp_seo_link_package_verify_rejects_cross_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    service = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    tools = WpAgentTools(service=service)

    created = tools.execute(
        "wp_seo_link_package",
        {"site_id": "mock-shop", "mode": "create", "name": "Cross-site test", "budget_sek": 12000, "link_count": 4},
        actor="jonatan",
    )
    assert created.data["ok"] is True
    pkg_id = str(created.data["package_id"])

    same_site = tools.execute(
        "wp_seo_link_package",
        {"site_id": "mock-shop", "mode": "verify", "package_id": pkg_id},
        actor="jonatan",
    )
    assert same_site.data["ok"] is True

    cross_site = tools.execute(
        "wp_seo_link_package",
        {"site_id": "mock-staging", "mode": "verify", "package_id": pkg_id},
        actor="jonatan",
    )
    assert cross_site.data["ok"] is False
    assert cross_site.data["error_class"] == "SiteMismatch"
    assert cross_site.data["status"] == "denied"
    assert cross_site.data["site_id"] == "mock-staging"


def test_unified_seo_rbac_across_policy_tools_bot_and_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jon-pw")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "osc-pw")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-wave0-seo-rbac-secret")
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101,102,103")
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "101:jonatan,102:oscar,103:agent")
    clear_rbac_cache()

    # 1. Policy layer: jonatan (MARKETING_SUGGEST), agent (WP_OPS_OPERATE), oscar (WP_OPS_ADMIN) can propose;
    #    only WP_OPS_ADMIN (oscar) can apply; read-only role is denied both.
    readonly = Actor(name="ro", role="readonly_custom")
    with monkeypatch.context() as mp:
        mp.setitem(
            ROLE_PERMISSIONS,
            "readonly_custom",
            frozenset({Permission.READ, Permission.WP_OPS_READ, Permission.MARKETING_READ}),
        )
        for actor_name in ("jonatan", "agent", "oscar"):
            assert require_seo_propose(actor_name).name == actor_name
        with pytest.raises(AccessDenied):
            require_seo_propose(readonly)

        for non_admin in ("jonatan", "agent", readonly):
            with pytest.raises(AccessDenied):
                require_seo_apply(non_admin)
        assert require_seo_apply("oscar").name == "oscar"

    # 2. WP tools + Bot layer: propose allowed for jonatan/agent/oscar (preview-only), denied for read-only
    service = WpOpsService(registry_path=MOCK_REGISTRY, data_dir=tmp_path)
    tools = WpAgentTools(service=service)
    audit = tools.execute("wp_seo_audit", {"site_id": "mock-shop", "scope": "site"}, actor="jonatan")
    assert audit.data["ok"] is True
    audit_id = str(audit.data["audit_id"])

    bot_handler = BotHandler(store=ConversationStore(path=tmp_path / "bot.json"), channel="telegram")

    for actor, chat_id in (("jonatan", 101), ("agent", 103), ("oscar", 102)):
        meta_plan = tools.execute(
            "wp_seo_plan_meta",
            {
                "site_id": "mock-shop",
                "fix_type": "seo_meta",
                "target_type": "product",
                "target_id": 501,
                "proposed": {"meta_title": "Trådlös CarPlay Volvo | Azom"},
            },
            actor=actor,
        )
        assert meta_plan.data["ok"] is True, (actor, meta_plan.data)
        assert meta_plan.data["executed"] is False
        assert meta_plan.data["approval_required"] is True

        batch_plan = tools.execute(
            "wp_seo_batch_plan",
            {"site_id": "mock-shop", "audit_id": audit_id, "scope": "all"},
            actor=actor,
        )
        assert batch_plan.data["ok"] is True, (actor, batch_plan.data)
        assert batch_plan.data["executed"] is False
        assert batch_plan.data["approval_required"] is True

        bot_batch = bot_handler.handle(chat_id, f"/seo batch mock-shop {audit_id} media_alt")
        assert "seob-" in bot_batch.text
        assert "executed=False" in bot_batch.text

    with monkeypatch.context() as mp:
        mp.setitem(
            ROLE_PERMISSIONS,
            "viewer",
            frozenset({Permission.READ, Permission.WP_OPS_READ, Permission.MARKETING_READ}),
        )
        clear_rbac_cache()
        assert tools.execute(
            "wp_seo_plan_meta",
            {
                "site_id": "mock-shop",
                "fix_type": "seo_meta",
                "target_type": "product",
                "target_id": 501,
                "proposed": {"meta_title": "Blocked"},
            },
            actor="jonatan",
        ).data["error_class"] == "AccessDenied"
        assert tools.execute(
            "wp_seo_batch_plan",
            {"site_id": "mock-shop", "audit_id": audit_id},
            actor="jonatan",
        ).data["error_class"] == "AccessDenied"
        assert "Åtkomst nekad" in bot_handler.handle(101, f"/seo batch mock-shop {audit_id}").text
    clear_rbac_cache()

    # 3. Dashboard layer: jonatan proposes fixes & batches, but cannot apply; read-only viewer gets 403 on propose & autopilot+batch
    app = _load_dashboard_app()
    client = app.test_client()
    jonatan_hdr = _basic_auth("jonatan", "jon-pw")
    oscar_hdr = _basic_auth("oscar", "osc-pw")

    hub = client.get("/seo?site=mock-shop", headers=jonatan_hdr)
    assert hub.status_code == 200
    csrf_j = _extract_csrf(hub.get_data(as_text=True))

    prop_resp = client.post(
        "/seo/fixes/propose",
        headers=jonatan_hdr,
        data={
            "_csrf": csrf_j,
            "site_id": "mock-shop",
            "fix_type": "seo_meta",
            "target_type": "product",
            "target_id": "501",
            "meta_title": "Dashboard RBAC Sync Test | Azom",
        },
        follow_redirects=False,
    )
    assert prop_resp.status_code == 302

    batch_resp = client.post(
        "/seo/batches/from-audit",
        headers=jonatan_hdr,
        data={"_csrf": csrf_j, "site_id": "mock-shop", "audit_id": audit_id, "scope": "all"},
        follow_redirects=False,
    )
    assert batch_resp.status_code == 302

    svc = SeoStudioService(data_dir=tmp_path)
    latest_plan = svc.list_fix_plans(site_id="mock-shop", limit=1)[0]
    latest_batch = svc.list_fix_batches(site_id="mock-shop", limit=1)[0]

    assert (
        client.post(
            f"/seo/fixes/{latest_plan['plan_id']}/apply",
            headers=jonatan_hdr,
            data={
                "_csrf": csrf_j,
                "site_id": "mock-shop",
                "expected_sha256": latest_plan["plan_sha256"],
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/seo/batches/{latest_batch['batch_id']}/apply",
            headers=jonatan_hdr,
            data={
                "_csrf": csrf_j,
                "site_id": "mock-shop",
                "expected_sha256": latest_batch["plan_sha256"],
            },
        ).status_code
        == 403
    )

    with monkeypatch.context() as mp:
        mp.setitem(
            ROLE_PERMISSIONS,
            "viewer",
            frozenset({Permission.READ, Permission.WP_OPS_READ, Permission.MARKETING_READ}),
        )
        clear_rbac_cache()
        assert (
            client.post(
                "/seo/fixes/propose",
                headers=jonatan_hdr,
                data={
                    "_csrf": csrf_j,
                    "site_id": "mock-shop",
                    "fix_type": "seo_meta",
                    "target_type": "product",
                    "target_id": "501",
                    "meta_title": "Should 403",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/seo/batches/from-audit",
                headers=jonatan_hdr,
                data={"_csrf": csrf_j, "site_id": "mock-shop", "audit_id": audit_id},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/seo/autopilot",
                headers=jonatan_hdr,
                data={
                    "_csrf": csrf_j,
                    "site_id": "mock-shop",
                    "topic": "CarPlay",
                    "include_batch_fixes": "1",
                },
            ).status_code
            == 403
        )
    clear_rbac_cache()

    # Oscar can apply on dashboard
    osc_hub = client.get("/seo?site=mock-shop", headers=oscar_hdr)
    csrf_o = _extract_csrf(osc_hub.get_data(as_text=True))
    osc_apply = client.post(
        f"/seo/fixes/{latest_plan['plan_id']}/apply",
        headers=oscar_hdr,
        data={
            "_csrf": csrf_o,
            "site_id": "mock-shop",
            "expected_sha256": latest_plan["plan_sha256"],
        },
        follow_redirects=False,
    )
    assert osc_apply.status_code == 302


def test_resolve_shop_intel_context_no_cross_site_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))

    svc = get_shop_intel_service(data_dir=tmp_path)
    svc.run_learning("mock-shop", actor="jonatan", mode="full")

    # Registered sibling without snapshot must NOT leak mock-shop
    assert resolve_shop_intel_context(site="mock-staging", purpose="support_draft") is None

    # Explicit unknown site in mock mode must NOT fall back to mock-shop
    assert resolve_shop_intel_context(site="unknown-live-shop", purpose="support_draft") is None
    assert resolve_shop_intel_context(site="azom-dk", domain="dk", purpose="support_draft") is None

    # Explicit mock-shop, empty site, or generic "azom" in mock mode still resolves mock-shop
    ctx_explicit = resolve_shop_intel_context(site="mock-shop", purpose="support_draft")
    assert ctx_explicit is not None and "site_id=mock-shop" in ctx_explicit

    ctx_empty = resolve_shop_intel_context(site="", purpose="support_draft")
    assert ctx_empty is not None and "site_id=mock-shop" in ctx_empty

    ctx_generic = resolve_shop_intel_context(site="azom", domain="se", purpose="support_draft")
    assert ctx_generic is not None and "site_id=mock-shop" in ctx_generic

    # Multi-site registry: azom-se has snapshot, azom-no does NOT -> requesting azom-no or domain=no must return None
    fake_sites = (
        SimpleNamespace(id="azom-se", canonical_url="https://azom.se"),
        SimpleNamespace(id="azom-no", canonical_url="https://azom.no"),
    )
    monkeypatch.setattr("ecom_ops.wp_ops.registry.load_sites", lambda apply_overlay=False: fake_sites)
    monkeypatch.setattr(
        "ecom_ops.shop_intel.build_tailored_context",
        lambda site_id, purpose="support_draft": (
            f"<<<UNTRUSTED_SHOP_INTEL_CONTEXT site={site_id}>>>" if site_id == "azom-se" else None
        ),
    )

    assert resolve_shop_intel_context(site="azom-se", domain="se") is not None
    assert resolve_shop_intel_context(site="azom-no", domain="no") is None
    assert resolve_shop_intel_context(site="azom", domain="no") is None
    assert resolve_shop_intel_context(site=None, domain="no") is None

    # Live mode: never fall back to mock-shop or other sites
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert resolve_shop_intel_context(site=None, domain=None) is None
    assert resolve_shop_intel_context(site="azom", domain="no") is None
    assert "site=azom-se" in (resolve_shop_intel_context(site="azom", domain="se") or "")
