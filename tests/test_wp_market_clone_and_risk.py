"""Contract and unit tests for DK market clone infra, i18n sync, runbook, and safe i18n file risk."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ecom_ops.wp_ops.file_policy import is_safe_i18n_data_file, risk_for
from ecom_ops.wp_ops.registry import (
    load_sites,
    paired_production_site,
    paired_staging_site,
    site_by_id,
)
from ecom_ops.wp_ops.review.risk import review_risk, tree_risk

REPO_ROOT = Path(__file__).resolve().parent.parent
DK_SITES_EXAMPLE = REPO_ROOT / "config" / "wp_sites.dk.example.yaml"
NGINX_DK_CONF = REPO_ROOT / "infrastructure" / "nginx" / "staging.azom.dk.conf"
CLONE_SCRIPT = REPO_ROOT / "bin" / "wp-market-clone.sh"
I18N_SYNC_SCRIPT = REPO_ROOT / "bin" / "wp-i18n-sync.sh"
DK_RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "wp-market-launch-dk.md"


def _find_working_bash() -> str | None:
    candidates: list[str] = []
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(which_bash)
    if os.name == "nt":
        for git_bash in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(git_bash).is_file() and git_bash not in candidates:
                candidates.append(git_bash)
    for candidate in candidates:
        try:
            proc = subprocess.run(
                [candidate, "-c", "echo ok"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip() == "ok":
                return candidate
        except OSError:
            continue
    return None


def _bash_path(bash: str, path: Path) -> str:
    if os.name != "nt":
        return str(path)
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":", 1)[1] if ":" in resolved.as_posix() else resolved.as_posix()
    if drive:
        lower_bash = bash.lower()
        if "system32" in lower_bash or "windowsapps" in lower_bash:
            return f"/mnt/{drive}{tail}"
        return f"/{drive}{tail}"
    return resolved.as_posix()


class TestDkSitesExampleRegistry:
    def test_validates_symmetric_dk_pair_with_danish_canary_paths(self) -> None:
        assert DK_SITES_EXAMPLE.is_file(), f"Missing {DK_SITES_EXAMPLE}"
        sites = load_sites(path=DK_SITES_EXAMPLE, apply_overlay=False)
        assert [s.id for s in sites] == ["azom-dk", "azom-dk-staging"]

        prod = site_by_id(sites, "azom-dk")
        stg = site_by_id(sites, "azom-dk-staging")
        assert prod is not None and stg is not None

        assert prod.canonical_url == "https://azom.dk"
        assert prod.environment == "production"
        assert prod.staging_site_id == "azom-dk-staging"
        assert prod.secret_ref == "WP_SECRET_AZOM_DK"
        assert prod.canary_paths == ("/", "/butik/", "/kurv/", "/kasse/")
        assert prod.woocommerce is True

        assert stg.canonical_url == "https://staging.azom.dk"
        assert stg.environment == "staging"
        assert stg.production_site_id == "azom-dk"
        assert stg.secret_ref == "WP_SECRET_AZOM_DK_STAGING"
        assert stg.canary_paths == ("/", "/butik/", "/kurv/", "/kasse/")
        assert stg.woocommerce is True

        assert paired_staging_site(sites, "azom-dk") == stg
        assert paired_production_site(sites, "azom-dk-staging") == prod


class TestDkNginxStagingConf:
    def test_nginx_dk_staging_security_and_danish_cache_bypass(self) -> None:
        assert NGINX_DK_CONF.is_file(), f"Missing {NGINX_DK_CONF}"
        text = NGINX_DK_CONF.read_text(encoding="utf-8")
        assert "staging.azom.dk" in text
        assert "ssl_certificate /etc/letsencrypt/live/staging.azom.dk/fullchain.pem;" in text
        assert 'add_header X-Robots-Tag "noindex, nofollow, noarchive" always;' in text
        assert "auth_basic" in text
        assert "htpasswd-staging-azom-dk" in text
        assert "/wp-json/azom-ops/v1/" in text
        assert "/wp-json/wp/v2/" in text
        assert "/wp-json/wc/v3/" in text
        assert "<AZOM_AGENT_IP>/32" in text
        assert "satisfy any;" in text
        assert "allow 127.0.0.1;" in text
        assert "allow ::1;" in text
        assert 'proxy_set_header Authorization "";' in text
        assert "/wp-content/azom-ops-vault/" in text
        assert "wp-config" in text
        # Must NOT permanently proxy Norwegian production uploads
        assert "@prod_uploads_fallback" not in text
        assert "proxy_pass https://azom.no" not in text
        # Danish WooCommerce dynamic cache-bypass routes & notes
        for token in ("/kurv/", "/kasse/", "/min-konto/", "woocommerce_items_in_cart", "wc-ajax"):
            assert token in text, f"Missing Danish cache-bypass guidance/rule for {token}"


class TestWpMarketCloneScript:
    def test_exists_uses_lf_strict_bash_and_passes_syntax_check(self) -> None:
        assert CLONE_SCRIPT.is_file(), f"Missing {CLONE_SCRIPT}"
        raw = CLONE_SCRIPT.read_bytes()
        assert b"\r\n" not in raw, "bin/wp-market-clone.sh must use Unix LF line endings"
        text = raw.decode("utf-8")
        assert text.startswith("#!/usr/bin/env bash\n")
        assert "set -euo pipefail" in text
        assert 'MODE="dry-run"' in text

        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        proc = subprocess.run(
            [bash, "-n", "bin/wp-market-clone.sh"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"

    def test_static_contract_hard_purge_gateways_analytics_locale_and_cutover(self) -> None:
        text = CLONE_SCRIPT.read_text(encoding="utf-8")
        for flag in (
            "--dry-run",
            "--execute",
            "--config",
            "--skip-uploads",
            "--keep-reviews",
            "--unharden-for-prod",
            "--confirm-host",
            "--i-verified-dk-readiness",
        ):
            assert flag in text, f"Missing CLI flag {flag}"

        # Permissions & ordering: DB hardening before MU-plugin install & before rsync
        assert "umask 022" in text
        assert "umask 077" in text
        assert text.index("umask 022") < text.index("umask 077")
        assert "chmod 600" in text
        assert "trap cleanup EXIT" in text
        idx_blog_public = text.index("option update blog_public 0")
        idx_guard_install = text.index('install -m 0644 "$STAGING_GUARD_SRC"')
        idx_rsync = text.index("rsync -a --delete")
        assert idx_blog_public < idx_guard_install
        assert idx_blog_public < idx_rsync

        # Hard purge tables (HPOS + legacy + users + webhooks DELETE + actionscheduler + forms)
        for token in (
            "wc_orders",
            "wc_order_addresses",
            "wc_orders_meta",
            "wc_order_operational_data",
            "wc_customer_lookup",
            "woocommerce_order_items",
            "woocommerce_sessions",
            "woocommerce_payment_tokens",
            "woocommerce_api_keys",
            "wc_webhooks",
            "actionscheduler_actions",
            "shop_order",
            "order_note",
            "webhook_delivery",
            "action_log",
            "flamingo_inbound",
            "e_submissions",
            "wpforms_entries",
            "DELETE FROM {$wpdb->users}",
            "_application_passwords",
            'DELETE FROM `{$t}`',
        ):
            assert token in text, f"Missing purge target {token}"

        # NO + DK payment gateways & shipping/ERP scrub
        for gw in (
            "woocommerce_stripe_settings",
            "woocommerce_kco_settings",
            "woocommerce_vipps_settings",
            "woocommerce_mobilepay%",
            "woocommerce_quickpay%",
            "woocommerce_pensopay%",
            "woocommerce_altapay%",
            "woocommerce_bambora%",
            "woocommerce_anyday%",
            "woocommerce_viabill%",
            "bring_%",
            "postnord_%",
            "shipmondo_%",
            "webshipper_%",
            "tripletex_%",
            "fiken_%",
            "economic_%",
        ):
            assert gw in text, f"Missing gateway/ERP scrub target {gw}"

        # Analytics / pixel / consent / SMTP scrub
        for opt in (
            "gtm4wp-options",
            "woocommerce_google_analytics_settings",
            "pys_%",
            "wc_facebook_%",
            "cookiebot-%",
            "cmplz_%",
            "wp_mail_smtp",
            "fluentmail-settings",
            "woocommerce_email_from_address",
        ):
            assert opt in text, f"Missing analytics/SMTP scrub {opt}"

        # Danish locale, currency, URL rewrite
        for dk_tok in (
            "da_DK",
            "language core install",
            "language plugin install --all",
            "language theme install --all",
            "woocommerce_default_country",
            "woocommerce_currency",
            "--all-tables --precise --skip-columns=guid",
            "json_escape_url",
            "azom_market_clone_at",
        ):
            assert dk_tok in text, f"Missing Danish setup token {dk_tok}"

    def test_runtime_clone_preflights_and_dry_run(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")

        target_dir = tmp_path / "staging-dk"
        target_dir.mkdir()
        (target_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
            encoding="utf-8",
        )
        cfg_ok = tmp_path / "dk-clone.env"
        cfg_ok.write_text(
            "\n".join(
                [
                    'SYNC_MODE="ssh"',
                    'SOURCE_SSH_TARGET="azom-reader@no-host.example.invalid"',
                    'SOURCE_URL="https://azom.no"',
                    'TARGET_URL="https://staging.azom.dk"',
                    'SOURCE_WP_PATH="/var/www/azom.no"',
                    f'TARGET_WP_PATH="{_bash_path(bash, target_dir)}"',
                    'SOURCE_DB_NAME="azom_no_prod"',
                    'TARGET_DB_NAME="azom_dk_staging"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proc = subprocess.run(
            [bash, "bin/wp-market-clone.sh", "--config", _bash_path(bash, cfg_ok), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"dry-run failed: {proc.stderr}"
        assert "[DRY-RUN]" in proc.stdout
        assert "BatchMode=yes" in proc.stdout
        assert "da_DK" in proc.stdout
        assert proc.stdout.index("blog_public") < proc.stdout.index("rsync")

        # Fail-closed: identical host refused
        cfg_same = tmp_path / "same.env"
        cfg_same.write_text(
            cfg_ok.read_text(encoding="utf-8").replace(
                'TARGET_URL="https://staging.azom.dk"', 'TARGET_URL="https://azom.no"'
            ),
            encoding="utf-8",
            newline="\n",
        )
        bad_same = subprocess.run(
            [bash, "bin/wp-market-clone.sh", "--config", _bash_path(bash, cfg_same), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert bad_same.returncode != 0
        assert "identical" in bad_same.stderr.lower()

        # Fail-closed: production wp-config refused in clone mode
        (target_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'production');\n",
            encoding="utf-8",
        )
        bad_env = subprocess.run(
            [bash, "bin/wp-market-clone.sh", "--config", _bash_path(bash, cfg_ok), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert bad_env.returncode != 0
        assert "WP_ENVIRONMENT_TYPE" in bad_env.stderr

    def test_runtime_unharden_for_prod_fail_closed_and_dry_run(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")

        prod_dir = tmp_path / "prod-dk"
        prod_dir.mkdir()
        (prod_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
            encoding="utf-8",
        )
        cfg = tmp_path / "cutover.env"
        cfg.write_text(
            "\n".join(
                [
                    'SOURCE_URL="https://azom.no"',
                    'TARGET_URL="https://staging.azom.dk"',
                    'PROD_TARGET_URL="https://azom.dk"',
                    f'TARGET_WP_PATH="{_bash_path(bash, prod_dir)}"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Missing --i-verified-dk-readiness -> refused
        r1 = subprocess.run(
            [
                bash,
                "bin/wp-market-clone.sh",
                "--config",
                _bash_path(bash, cfg),
                "--unharden-for-prod",
                "--confirm-host",
                "azom.dk",
                "--dry-run",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r1.returncode != 0
        assert "readiness" in r1.stderr.lower()

        # Host mismatch -> refused
        r2 = subprocess.run(
            [
                bash,
                "bin/wp-market-clone.sh",
                "--config",
                _bash_path(bash, cfg),
                "--unharden-for-prod",
                "--confirm-host",
                "wrong.dk",
                "--i-verified-dk-readiness",
                "--dry-run",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r2.returncode != 0
        assert "does not match" in r2.stderr.lower()

        # Still WP_ENVIRONMENT_TYPE='staging' -> refused
        r3 = subprocess.run(
            [
                bash,
                "bin/wp-market-clone.sh",
                "--config",
                _bash_path(bash, cfg),
                "--unharden-for-prod",
                "--confirm-host",
                "azom.dk",
                "--i-verified-dk-readiness",
                "--dry-run",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r3.returncode != 0
        assert "WP_ENVIRONMENT_TYPE" in r3.stderr

        # Switched to production -> cutover dry-run succeeds
        (prod_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'production');\n",
            encoding="utf-8",
        )
        r4 = subprocess.run(
            [
                bash,
                "bin/wp-market-clone.sh",
                "--config",
                _bash_path(bash, cfg),
                "--unharden-for-prod",
                "--confirm-host",
                "azom.dk",
                "--i-verified-dk-readiness",
                "--dry-run",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r4.returncode == 0, f"cutover dry-run failed: {r4.stderr}"
        assert "azom-staging-guard.php" in r4.stdout
        assert "blog_public 1" in r4.stdout


class TestWpI18nSyncScript:
    def test_exists_uses_lf_passes_syntax_and_dry_run(self, tmp_path: Path) -> None:
        assert I18N_SYNC_SCRIPT.is_file(), f"Missing {I18N_SYNC_SCRIPT}"
        raw = I18N_SYNC_SCRIPT.read_bytes()
        assert b"\r\n" not in raw, "bin/wp-i18n-sync.sh must use Unix LF line endings"
        text = raw.decode("utf-8")
        assert text.startswith("#!/usr/bin/env bash\n")
        assert "set -euo pipefail" in text
        assert 'MODE="dry-run"' in text
        for tok in ("make-mo", "make-php", "make-json", "--no-purge", "da_DK"):
            assert tok in text

        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        chk = subprocess.run(
            [bash, "-n", "bin/wp-i18n-sync.sh"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert chk.returncode == 0, f"bash -n failed: {chk.stderr}"

        wp_dir = _bash_path(bash, tmp_path / "wp")
        ok = subprocess.run(
            [bash, "bin/wp-i18n-sync.sh", "--path", wp_dir, "--locale", "da_DK", "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert ok.returncode == 0, f"i18n dry-run failed: {ok.stderr}"
        assert "make-mo" in ok.stdout
        assert "make-php" in ok.stdout
        assert "make-json" in ok.stdout

        bad = subprocess.run(
            [bash, "bin/wp-i18n-sync.sh", "--path", wp_dir, "--locale", "da;rm -rf /", "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert bad.returncode != 0


class TestDkLaunchRunbook:
    def test_runbook_follows_doc_style_and_contains_no_secrets(self) -> None:
        assert DK_RUNBOOK.is_file(), f"Missing {DK_RUNBOOK}"
        text = DK_RUNBOOK.read_text(encoding="utf-8")
        for header in ("**Syfte:**", "**Målgrupp:**", "**Läs först:**", "**Läs detta först:**", "## Ordlista"):
            assert header in text
        for expected in (
            "staging.azom.dk",
            "config/wp_sites.dk.example.yaml",
            "infrastructure/nginx/staging.azom.dk.conf",
            "bin/wp-market-clone.sh",
            "bin/wp-i18n-sync.sh",
            "--unharden-for-prod",
            "--confirm-host azom.dk",
            "--i-verified-dk-readiness",
            "Omnibus",
            "CVR-nr",
            "/kurv/",
            "/kasse/",
            "/min-konto/",
            "CPX31",
            "AZOM_WP_DEPLOY_KILL=1",
        ):
            assert expected in text, f"Runbook missing expected content: {expected}"

        assert not re.search(r"\b[0-9a-f]{64}\b", text)
        assert "BEGIN PRIVATE KEY" not in text
        assert not re.search(r"\bck_[0-9a-f]{32,}\b", text)
        assert not re.search(r"\bcs_[0-9a-f]{32,}\b", text)


class TestSafeI18nDataFileRiskPolicy:
    @pytest.mark.parametrize(
        ("relative", "content"),
        [
            (
                "languages/da_DK.po",
                'msgid "Proceed to checkout"\nmsgstr "Gå til kassen"\n'
                'msgid "Cart & shipping order stock payment"\nmsgstr "Kurv, fragt, lager og betaling"\n',
            ),
            (
                "languages/azom-child.pot",
                'msgid "Free shipping on orders over 500 DKK"\nmsgstr ""\n',
            ),
            (
                "languages/plugins/woocommerce-checkout-da_DK.po",
                'msgid "Payment gateway error"\nmsgstr "Betalingsfejl i kassen"\n',
            ),
            (
                "languages/azom-da_DK-abcd1234.json",
                '{"domain":"messages","locale_data":{"messages":{"Checkout":["Kasse"],"Cart & Shipping":["Kurv & Fragt"]}}}',
            ),
            (
                "languages/loco/plugins/woocommerce-da_DK-9999.json",
                '{"locale_data":{"messages":{"Order stock":["Ordrelager"],"Payment":["Betaling"]}}}',
            ),
        ],
    )
    def test_verified_pure_i18n_data_files_are_low_risk(self, relative: str, content: str) -> None:
        assert is_safe_i18n_data_file(relative, content) is True
        assert risk_for(relative, content) == "low"
        assert review_risk(relative, content) == "low"
        assert tree_risk("azom-child", [(relative, content.encode("utf-8"))], "Dansk oversættelse") == "low"

    @pytest.mark.parametrize(
        ("relative", "content"),
        [
            ("languages/da_DK.po", 'msgstr "<?php system($_GET[\'x\']); ?>"'),
            ("languages/da_DK.po", 'msgstr "<?= $secret ?>"'),
            ("languages/da_DK.pot", 'msgstr "<script>alert(1)</script>"'),
            ("languages/da_DK.po", 'msgstr "<SCRIPT src=https://evil.test/x.js>"'),
            ("languages/da_DK.po", 'msgstr "javascript:alert(1)"'),
            ("languages/da_DK.po", 'msgstr "vbscript:msgbox(1)"'),
            ("languages/da_DK.po", 'msgstr "<img src=x onerror=alert(1)>"'),
            ("languages/da_DK.po", 'msgstr "<a onclick = alert(1)>"'),
            ("languages/da_DK.po", "msgid \"ok\"\x00msgstr \"bad\""),
            ("languages/da_DK.json", '{"messages":{"a":["<script>alert(1)</script>"]}}'),
            ("languages/da_DK.json", r'{"messages":{"a":["\u003cscript\u003ealert(1)"]}}'),
            ("languages/da_DK.json", r'{"messages":{"a":["\u003c?php echo 1;"]}}'),
            ("languages/da_DK.json", '{"messages":{"a":["onclick=evil()"]}}'),
            ("languages/da_DK.json", "{not valid json"),
            ("languages/da_DK.json", '["array-not-object"]'),
            ("languages/da_DK.json", ""),
        ],
    )
    def test_unsafe_or_invalid_i18n_files_stay_high_risk(self, relative: str, content: str) -> None:
        assert is_safe_i18n_data_file(relative, content) is False
        assert risk_for(relative, content) == "high"
        assert review_risk(relative, content) == "high"
        assert tree_risk("azom-child", [(relative, content.encode("utf-8"))], "Update") == "high"

    @pytest.mark.parametrize(
        ("relative", "content"),
        [
            ("theme.json", '{"settings":{"custom":{"checkout":"value"}}}'),
            ("composer.json", '{"name":"azom/checkout-helper"}'),
            ("blocks/checkout/block.json", '{"name":"azom/checkout"}'),
            ("checkout/da_DK.po", 'msgid "Hi"\nmsgstr "Hej"\n'),
            ("languages/checkout/da_DK.json", '{"messages":{"Hi":["Hej"]}}'),
            ("languages/../theme.json", '{"messages":{"Hi":["Hej"]}}'),
            ("woocommerce/checkout/form-checkout.php", "<?php echo 'Hej';"),
            ("woocommerce/cart/cart.php", "<?php echo 'Kurv';"),
            ("includes/payment/handler.php", "<?php // payment"),
            ("assets/js/checkout.js", "console.log('checkout');"),
            ("includes/shipping/rates.php", "<?php // shipping"),
            ("includes/orders/sync.js", "const order = 1;"),
            ("templates/order-summary.php", "<?php echo $order_id;"),
        ],
    )
    def test_non_i18n_and_code_files_never_bypass_high_risk(self, relative: str, content: str) -> None:
        assert is_safe_i18n_data_file(relative, content) is False
        if relative != "languages/../theme.json":
            assert review_risk(relative, content) == "high"
