"""Opt-in integration test for an empty, disposable local WordPress + WooCommerce site.

Use the mkit_ table prefix with InnoDB and WP_ENVIRONMENT_TYPE=local. Define loopback
WP_HOME, WP_HTTP_BLOCK_EXTERNAL=true and DISABLE_WP_CRON=true in wp-config.php.
The AZMK_TEST_BOOTSTRAP PHP file loads wp-load.php, selects a test administrator
and loads wp-admin/includes/admin.php. Activate only WooCommerce. Supply the test
php.ini through PHPRC when PHP needs extra extensions (GD, mbstring, DOM, mysqli).
Run python -m pytest -q tests/mekede/test_wordpress.py from the repository root.
"""

import os
import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

SCRIPT = Path(__file__).with_name("wordpress.php")


def test_wordpress_requires_an_explicit_local_bootstrap(tmp_path: Path) -> None:
    php = resolve_php_binary()
    if php is None:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([php, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("Azom Mekede requires PHP 8.1+")
    env = os.environ.copy()
    env.pop("AZMK_TEST_BOOTSTRAP", None)
    missing = subprocess.run([php, str(SCRIPT)], capture_output=True, timeout=10, env=env)
    assert missing.returncode == 2 and b"AZMK_TEST_BOOTSTRAP" in missing.stderr
    blocked = tmp_path / "bootstrap.php"
    blocked.write_text("<?php define('WP_ENVIRONMENT_TYPE', 'production');", encoding="utf-8")
    env["AZMK_TEST_BOOTSTRAP"] = str(blocked)
    result = subprocess.run([php, str(SCRIPT)], capture_output=True, timeout=10, env=env)
    assert result.returncode == 1 and b"isolated mkit_" in result.stderr


def test_disposable_wordpress_catalogue_and_drafts() -> None:
    bootstrap = os.getenv("AZMK_TEST_BOOTSTRAP")
    if not bootstrap:
        pytest.skip("Set AZMK_TEST_BOOTSTRAP to opt in to an isolated local WooCommerce test")
    assert Path(bootstrap).is_file(), "Missing disposable WordPress bootstrap"
    php = resolve_php_binary()
    assert php is not None, "Install PHP CLI before opting in to WordPress integration tests"
    result = subprocess.run(
        [php, "-d", "zend.exception_ignore_args=1", "-d", "display_errors=stderr", str(SCRIPT)],
        capture_output=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert not result.stderr
    assert result.stdout.strip() == b"MEKEDE WordPress integration passed"
