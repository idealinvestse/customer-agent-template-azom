"""Offline contracts for the Danish launch dashboard and customer information."""

import shutil
import subprocess
from pathlib import Path

import pytest

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary

PLUGIN = Path(__file__).resolve().parents[2] / "wordpress-plugin" / "azom-dk-launch"


@pytest.fixture(scope="module")
def php():
    binary = resolve_php_binary()
    if not binary:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([binary, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("PHP 8.1+ required")
    cmd = [binary, "-d", "display_errors=stderr", "-d", "error_reporting=-1"]
    loaded = subprocess.check_output(
        [binary, "-r", 'echo (int)extension_loaded("mbstring");'], timeout=10
    )
    if loaded != b"1":
        ext = Path(binary).parent / "ext"
        if not (ext / "php_mbstring.dll").is_file():
            pytest.skip("mbstring required")
        cmd.extend(["-d", f"extension_dir={ext}", "-d", "extension=mbstring"])
    return cmd


@pytest.mark.parametrize(
    "scenario", ["permissions", "profile", "store", "privacy", "shipping", "consent", "hardening"]
)
def test_launch_contracts(php, scenario):
    script = Path(__file__).with_name("azom_dk_launch_smoke.php")
    result = subprocess.run([*php, str(script), scenario], capture_output=True, timeout=20)
    assert result.returncode == 0 and not result.stderr, result.stderr.decode("utf8")
    assert result.stdout == b"ok"


def test_php_syntax(php):
    scripts = list(PLUGIN.rglob("*.php"))
    assert scripts
    for script in scripts:
        subprocess.run([*php, "-l", str(script)], check=True, timeout=15, capture_output=True)


def test_preview_is_text_only():
    script = PLUGIN / "assets" / "admin.js"
    node = shutil.which("node")
    if node:
        subprocess.run([node, "--check", str(script)], check=True, timeout=10)
    source = script.read_text(encoding="utf-8")
    assert ".textContent" in source and ".innerHTML" not in source
    assert "confirmInput.checked = false" in source
    assert "fetch(" not in source
