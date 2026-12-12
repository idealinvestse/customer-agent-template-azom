"""Contract tests for WordPress staging mirror infrastructure, sync script, and runbook."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNC_SCRIPT = REPO_ROOT / "bin" / "wp-staging-sync.sh"
NGINX_CONF = REPO_ROOT / "infrastructure" / "nginx" / "staging.azom.no.conf"
CADDY_CONF = REPO_ROOT / "infrastructure" / "caddy" / "Caddyfile.staging.example"
DOCKER_COMPOSE = REPO_ROOT / "infrastructure" / "docker-compose.staging-wp.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "wp-ops-staging-mirror.md"


def _find_working_bash() -> str | None:
    """Return a bash executable that can actually execute commands (skips uninitialized WSL stubs)."""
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
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip() == "ok":
                return candidate
        except OSError:
            continue
    return None


def _bash_path(bash: str, path: Path) -> str:
    """Translate a host path into the POSIX path expected by the chosen bash binary."""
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


def _parse_env_example(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        values[key.strip()] = val.strip()
    return values


class TestWpStagingSyncScript:
    def test_exists_and_uses_lf_strict_bash(self) -> None:
        assert SYNC_SCRIPT.is_file(), f"Missing {SYNC_SCRIPT}"
        raw = SYNC_SCRIPT.read_bytes()
        assert b"\r\n" not in raw, "bin/wp-staging-sync.sh must use Unix LF line endings"
        text = raw.decode("utf-8")
        assert text.startswith("#!/usr/bin/env bash\n")
        assert "set -euo pipefail" in text

    def test_bash_syntax_check_when_bash_available(self) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        proc = subprocess.run(
            [bash, "-n", "bin/wp-staging-sync.sh"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"

    def test_supports_required_cli_flags_and_defaults_to_dry_run(self) -> None:
        text = SYNC_SCRIPT.read_text(encoding="utf-8")
        assert 'MODE="dry-run"' in text
        for flag in ("--dry-run", "--execute", "--anonymize-customers", "--skip-uploads", "--config"):
            assert flag in text, f"Missing CLI flag {flag}"

    def test_enforces_preflight_fail_closed_guards(self) -> None:
        text = SYNC_SCRIPT.read_text(encoding="utf-8")
        for var in (
            "PROD_WP_PATH",
            "STAGING_WP_PATH",
            "PROD_URL",
            "STAGING_URL",
            "PROD_DB_NAME",
            "STAGING_DB_NAME",
            "STAGING_GUARD_SRC",
            "BRIDGE_PLUGIN_SRC",
            "SYNC_MODE",
            "PROD_SSH_TARGET",
            "ALLOW_CUSTOM_STAGING_HOST",
        ):
            assert var in text, f"Missing configurable env var {var}"
        assert "WP_ENVIRONMENT_TYPE" in text
        assert "staging" in text
        # Checks equality guards for URL, path, DB
        assert 'PROD_URL_LC" == "$STAGING_URL_LC"' in text
        assert 'PROD_WP_PATH" == "$STAGING_WP_PATH"' in text
        assert 'PROD_DB_NAME" == "$STAGING_DB_NAME"' in text

    def test_db_rsync_rewrite_guard_and_hardening_steps(self) -> None:
        text = SYNC_SCRIPT.read_text(encoding="utf-8")
        # Permissions: default umask 022, umask 077 scoped only to temp dump, chmod 0755 on created WP dirs
        assert "umask 022" in text
        assert "umask 077" in text
        assert text.index("umask 022") < text.index("umask 077")
        assert "chmod 0755" in text
        # Step 1: consistent DB export + skip-plugins/themes + table_prefix parity + temp file permissions + trap cleanup
        assert "--single-transaction" in text
        assert "--quick" in text
        assert "--skip-plugins --skip-themes" in text
        assert "config get table_prefix" in text
        assert "chmod 600" in text
        assert "trap cleanup EXIT" in text
        # Guard MU-plugin MUST be installed BEFORE wp db import; DB hardening runs BEFORE rsync
        idx_guard_install = text.index('install -m 0644 "$STAGING_GUARD_SRC"')
        idx_db_import = text.index("db import")
        idx_blog_public = text.index("option update blog_public 0")
        idx_rsync = text.index("rsync -a --delete")
        assert idx_guard_install < idx_db_import, "azom-staging-guard.php must be installed BEFORE wp db import"
        assert idx_db_import < idx_blog_public < idx_rsync, "DB hardening must run after import and BEFORE rsync"
        # Hardening covers SQL blog_public, _application_passwords, woocommerce_api_keys, nonces, webhooks, actionscheduler
        assert "UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s" in text
        assert "_application_passwords" in text
        assert "woocommerce_api_keys" in text
        assert "azom_ops_nonces" in text
        assert "wc_webhooks" in text
        assert "paused" in text
        assert "actionscheduler_actions" in text
        # Expanded Nordic & WooCommerce payment gateways + live credential scrubbing
        for gw in (
            "woocommerce_stripe_settings",
            "woocommerce_kco_settings",
            "woocommerce_klarna_payments_settings",
            "woocommerce_vipps_settings",
            "woocommerce_svea_checkout_settings",
            "woocommerce_paypal_settings",
            "woocommerce_ppcp-gateway_settings",
            "woocommerce-ppcp-settings",
            "woocommerce_dibs_easy_settings",
            "woocommerce_nets_easy_settings",
            "woocommerce_woocommerce_payments_settings",
        ):
            assert gw in text, f"Missing payment gateway disarm for {gw}"
        for flag in ("developermode", "testmode_no", "testmode_se", "testmode_fi", "testmode_dk", "sandbox_on"):
            assert flag in text, f"Missing gateway test flag {flag}"
        # Serialized-safe search-replace + Elementor JSON escape
        assert "--all-tables --precise --skip-columns=guid" in text
        assert "json_escape_url" in text
        # Extended GDPR anonymization coverage
        for anon_tok in (
            "wc_customer_lookup",
            "wc_orders_meta",
            "ip_address",
            "user_agent",
            "customer_note",
            "wpdb->comments",
            "user_login",
            "user_pass",
        ):
            assert anon_tok in text, f"Missing GDPR anonymization target {anon_tok}"
        # MU-plugin installation
        assert "mu-plugins" in text
        assert "azom-staging-guard.php" in text
        # Rsync exclusions (anchored top-level /cache/ instead of unanchored cache/) + SSH safety
        assert '--exclude="cache/"' not in text, "Unanchored --exclude=\"cache/\" strips plugin internal cache/ dirs"
        for excl in (
            "/azom-ops-vault/",
            "/cache/",
            "/w3tc-config/",
            "/wflogs/",
            "debug.log",
            "wp-config.php",
            "azom-staging-guard.php",
        ):
            assert f'--exclude="{excl}"' in text, f"Missing rsync exclusion {excl}"
        assert 'test -d $(printf' in text
        assert '-e "ssh -o BatchMode=yes"' in text
        # Sync metadata options & flushes
        assert "azom_staging_synced_at" in text
        assert "azom_staging_source_host" in text
        assert "azom_staging_sync_version" in text
        assert "rewrite flush" in text
        assert "elementor flush-css" in text
        assert "cache flush" in text

    def test_runtime_fail_closed_refuses_prod_equals_staging(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (staging_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
            encoding="utf-8",
        )
        prod_posix = _bash_path(bash, tmp_path / "prod")
        staging_posix = _bash_path(bash, staging_dir)
        cfg_file = tmp_path / "sync.env"
        cfg_file.write_text(
            "\n".join(
                [
                    'PROD_URL="https://azom.no"',
                    'STAGING_URL="https://azom.no"',
                    f'PROD_WP_PATH="{prod_posix}"',
                    f'STAGING_WP_PATH="{staging_posix}"',
                    'PROD_DB_NAME="azom_prod"',
                    'STAGING_DB_NAME="azom_staging"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proc = subprocess.run(
            [bash, "bin/wp-staging-sync.sh", "--config", _bash_path(bash, cfg_file), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode != 0
        assert "identical" in proc.stderr.lower() or "refusing" in proc.stderr.lower()

    def test_runtime_dry_run_succeeds_with_valid_staging_config(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (staging_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
            encoding="utf-8",
        )
        prod_posix = _bash_path(bash, tmp_path / "prod")
        staging_posix = _bash_path(bash, staging_dir)
        cfg_file = tmp_path / "sync.env"
        cfg_file.write_text(
            "\n".join(
                [
                    'PROD_URL="https://azom.no"',
                    'STAGING_URL="https://staging.azom.no"',
                    f'PROD_WP_PATH="{prod_posix}"',
                    f'STAGING_WP_PATH="{staging_posix}"',
                    'PROD_DB_NAME="azom_prod"',
                    'STAGING_DB_NAME="azom_staging"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proc = subprocess.run(
            [
                bash,
                "bin/wp-staging-sync.sh",
                "--config",
                _bash_path(bash, cfg_file),
                "--dry-run",
                "--anonymize-customers",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"dry-run failed: {proc.stderr}"
        assert "[DRY-RUN]" in proc.stdout
        assert "azom_staging_synced_at" in proc.stdout
        # Verify DB hardening appears before rsync in dry-run output
        assert proc.stdout.index("blog_public") < proc.stdout.index("rsync")

    def test_runtime_dry_run_ssh_mode_uses_batchmode_rsync(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (staging_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'staging');\n",
            encoding="utf-8",
        )
        cfg_file = tmp_path / "sync-ssh.env"
        cfg_file.write_text(
            "\n".join(
                [
                    'SYNC_MODE="ssh"',
                    'PROD_SSH_TARGET="azom-reader@prod.example.invalid"',
                    'PROD_URL="https://azom.no"',
                    'STAGING_URL="https://staging.azom.no"',
                    'PROD_WP_PATH="/var/www/azom.no"',
                    f'STAGING_WP_PATH="{_bash_path(bash, staging_dir)}"',
                    'PROD_DB_NAME="azom_prod"',
                    'STAGING_DB_NAME="azom_staging"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proc = subprocess.run(
            [bash, "bin/wp-staging-sync.sh", "--config", _bash_path(bash, cfg_file), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"ssh dry-run failed: {proc.stderr}"
        assert "BatchMode=yes" in proc.stdout
        assert "rsync" in proc.stdout
        assert proc.stdout.index("woocommerce_api_keys") < proc.stdout.index("rsync")

    def test_runtime_fail_closed_refuses_missing_staging_env_type(self, tmp_path: Path) -> None:
        bash = _find_working_bash()
        if bash is None:
            pytest.skip("No working bash interpreter available on this host")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (staging_dir / "wp-config.php").write_text(
            "<?php define('WP_ENVIRONMENT_TYPE', 'production');\n",
            encoding="utf-8",
        )
        cfg_file = tmp_path / "sync.env"
        cfg_file.write_text(
            "\n".join(
                [
                    'PROD_URL="https://azom.no"',
                    'STAGING_URL="https://staging.azom.no"',
                    f'PROD_WP_PATH="{_bash_path(bash, tmp_path / "prod")}"',
                    f'STAGING_WP_PATH="{_bash_path(bash, staging_dir)}"',
                    'PROD_DB_NAME="azom_prod"',
                    'STAGING_DB_NAME="azom_staging"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proc = subprocess.run(
            [bash, "bin/wp-staging-sync.sh", "--config", _bash_path(bash, cfg_file), "--dry-run"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode != 0
        assert "WP_ENVIRONMENT_TYPE" in proc.stderr


class TestStagingProxyAndDockerTemplates:
    def test_nginx_staging_conf_contract(self) -> None:
        assert NGINX_CONF.is_file(), f"Missing {NGINX_CONF}"
        text = NGINX_CONF.read_text(encoding="utf-8")
        assert "staging.azom.no" in text
        assert "ssl_certificate" in text
        assert 'add_header X-Robots-Tag "noindex, nofollow, noarchive" always;' in text
        assert "auth_basic" in text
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
        assert "deny all;" in text
        assert "/wp-content/uploads/" in text

    def test_caddy_staging_conf_contract(self) -> None:
        assert CADDY_CONF.is_file(), f"Missing {CADDY_CONF}"
        text = CADDY_CONF.read_text(encoding="utf-8")
        assert "staging.azom.no" in text
        assert "X-Robots-Tag" in text
        assert "noindex, nofollow, noarchive" in text
        assert "basic_auth" in text
        assert "/wp-json/azom-ops/v1/*" in text
        assert "/wp-json/wp/v2/*" in text
        assert "/wp-json/wc/v3/*" in text
        assert "<AZOM_AGENT_IP>/32" in text
        assert "remote_ip 127.0.0.1 ::1" in text
        assert "header_up -Authorization" in text
        assert "/wp-content/azom-ops-vault" in text
        assert "/wp-config.php" in text
        assert "/wp-content/uploads/*" in text

    def test_docker_compose_staging_wp_contract(self) -> None:
        assert DOCKER_COMPOSE.is_file(), f"Missing {DOCKER_COMPOSE}"
        text = DOCKER_COMPOSE.read_text(encoding="utf-8")
        assert "mariadb:11" in text
        assert "wordpress:6.7-php8.3" in text
        assert "wpcli:" in text
        assert 'profiles: ["cli"]' in text
        assert "127.0.0.1:${STAGING_WP_PORT:-8088}:80" in text
        assert "a2enmod remoteip" in text
        assert "RemoteIPHeader X-Forwarded-For" in text
        assert "chown -R 33:33 /var/azom-ops-vault" in text
        assert "AZOM_BRIDGE_PROBE_BASE_URL" in text
        assert "WORDPRESS_CONFIG_EXTRA" in text
        assert "define('WP_ENVIRONMENT_TYPE', 'staging');" in text
        assert "define('AZOM_BRIDGE_ENV', 'staging');" in text
        assert "define('AZOM_OPS_VAULT_DIR', '/var/azom-ops-vault');" in text
        assert "../wordpress-plugin/azom-staging-guard/azom-staging-guard.php:/var/www/html/wp-content/mu-plugins/azom-staging-guard.php:ro" in text
        assert "../wordpress-plugin/azom-ops-bridge:/var/www/html/wp-content/plugins/azom-ops-bridge:ro" in text


class TestEnvExampleStagingContract:
    def test_env_example_contains_all_staging_and_bridge_vars_with_fail_closed_defaults(self) -> None:
        assert ENV_EXAMPLE.is_file()
        text = ENV_EXAMPLE.read_text(encoding="utf-8")
        parsed = _parse_env_example(text)

        # Existing core entries preserved
        assert parsed.get("AZOM_USE_MOCK") == "1"
        assert parsed.get("AZOM_SHOP_INTEL_LIVE_ENABLED") == "0"
        assert parsed.get("AZOM_WEB_SEARCH_ENABLED") == "0"

        # New secret placeholders must exist and be empty
        for secret_key in (
            "WP_SECRET_AZOM_NO_STAGING",
            "WP_BRIDGE_SECRET_AZOM_NO",
            "WP_BRIDGE_SECRET_AZOM_NO_STAGING",
            "WOO_SECRET_AZOM_NO_STAGING",
        ):
            assert secret_key in parsed, f"Missing {secret_key} in .env.example"
            assert parsed[secret_key] == "", f"{secret_key} must be empty in .env.example"

        # Live write/enable/kill flags default OFF (0)
        for off_key in (
            "AZOM_WP_BRIDGE_ENABLED",
            "AZOM_WP_STAGING_DEPLOY_ENABLED",
            "AZOM_WP_LIVE_DEPLOY_ENABLED",
            "AZOM_WP_ALLOW_PROD_PAGE_PUBLISH",
            "AZOM_WP_DEPLOY_SSH",
            "AZOM_WP_RESTORE_ENABLED",
            "AZOM_WP_DEPLOY_KILL",
            "AZOM_WP_PLUGIN_UPDATES_ENABLED",
            "AZOM_WP_AUTOUPDATE_WRITE_ENABLED",
            "AZOM_WP_PLUGIN_MUTATE_KILL",
        ):
            assert parsed.get(off_key) == "0", f"{off_key} must default to 0 in .env.example"

        # Mandatory safety flags default ON (1)
        for on_key in (
            "AZOM_WP_STAGING_FIRST_REQUIRED",
            "AZOM_WP_STAGING_SAFETY_REQUIRED",
        ):
            assert parsed.get(on_key) == "1", f"{on_key} must default to 1 in .env.example"


class TestStagingMirrorRunbook:
    def test_runbook_exists_follows_doc_style_and_contains_no_secrets(self) -> None:
        assert RUNBOOK.is_file(), f"Missing {RUNBOOK}"
        text = RUNBOOK.read_text(encoding="utf-8")

        # DOC_STYLE.md required Swedish opening metadata
        assert "**Syfte:**" in text
        assert "**Målgrupp:**" in text
        assert "**Läs detta först:**" in text
        assert "## Ordlista" in text

        # Key operator workflow and safety content
        for expected in (
            "staging.azom.no",
            "bin/wp-staging-sync.sh",
            "--dry-run",
            "--execute",
            "--anonymize-customers",
            "WP_SECRET_AZOM_NO_STAGING",
            "WP_BRIDGE_SECRET_AZOM_NO_STAGING",
            "WOO_SECRET_AZOM_NO_STAGING",
            "AZOM_OPS_VAULT_DIR",
            "wp staging-status",
            "wp staging-deploy",
            "wp staging-approve",
            "wp promote",
            "wp rollback",
            "--base-sha256",
            "--work-sha256",
            "staging_approval",
            "staging_safety.safe_for_staging_deploy",
            "AZOM_BRIDGE_PROBE_BASE_URL",
            "/wp-json/wc/v3/",
            "AZOM_WP_DEPLOY_KILL=1",
            "noindex",
            "CPX31",
            "4 GB",
        ):
            assert expected in text, f"Runbook missing expected content: {expected}"

        assert "staging_signoff" not in text, "Stale staging_signoff reference remains in runbook"
        assert "safety_ok: true" not in text, "Stale safety_ok reference remains in runbook"

        # Ensure no hardcoded 64-hex secrets, private keys, or live consumer keys
        assert not re.search(r"\b[0-9a-f]{64}\b", text), "Found 64-hex string that looks like a secret"
        assert "BEGIN PRIVATE KEY" not in text
        assert "BEGIN OPENSSH PRIVATE KEY" not in text
        assert not re.search(r"\bck_[0-9a-f]{32,}\b", text)
        assert not re.search(r"\bcs_[0-9a-f]{32,}\b", text)

    def test_ci_lints_all_wordpress_plugins_and_wordpress_ops_doc_mentions_stg_push(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert "find wordpress-plugin -type f -name '*.php'" in ci_text
        assert "find wordpress-plugin/azom-ops-bridge" not in ci_text

        wp_ops_doc = (REPO_ROOT / "docs" / "WORDPRESS_OPS.md").read_text(encoding="utf-8")
        assert "wpreview:stg_push:wr-" in wp_ops_doc
