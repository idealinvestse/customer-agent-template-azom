"""Run offline PHP regressions and package integrity checks with the normal pytest run."""

import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from build_plugin import PLUGIN, RUNTIME, SLUG, build

from ecom_ops.integrations.wp.woo_runtime import resolve_php_binary


@pytest.fixture(scope="module")
def php_cli() -> str:
    binary = resolve_php_binary()
    if not binary:
        pytest.skip("PHP CLI required")
    version = subprocess.check_output([binary, "-r", "echo PHP_VERSION_ID;"], timeout=10)
    if int(version) < 80100:
        pytest.skip("PHP 8.1+ required")
    return binary


def test_plugin_files(php_cli: str) -> None:
    for source in [*PLUGIN.rglob("*.php"), *Path(__file__).parent.glob("*.php")]:
        result = subprocess.run([php_cli, "-l", str(source)], capture_output=True, timeout=15)
        assert not result.returncode, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("source", b"MEKEDE source tests passed"),
        ("ai", b"MEKEDE synthetic AI checks passed"),
        ("woo_smoke", b"Woo smoke passed"),
        ("policy", b"MEKEDE policy checks passed"),
        ("identity", b"MEKEDE synthetic identity checks passed"),
        ("stream", b"MEKEDE ChatGPT stream checks passed"),
        ("codex_route", b"MEKEDE Codex route checks passed"),
        ("codex", b"MEKEDE Codex connection checks passed"),
    ],
)
def test_offline_php(php_cli: str, name: str, expected: bytes) -> None:
    modules = subprocess.check_output([php_cli, "-m"], timeout=10).lower().splitlines()
    if not {b"dom", b"mbstring"}.issubset(modules):
        pytest.skip("Enable DOM and mbstring to check the PHP integration")
    if name == "identity" and b"openssl" not in modules:
        pytest.skip("Enable OpenSSL to verify ID tokens")
    script = Path(__file__).with_name(f"{name}.php")
    result = subprocess.run(
        [php_cli, "-d", "display_errors=stderr", str(script)], capture_output=True, timeout=25
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout.strip() == expected
    assert not result.stderr


@pytest.mark.parametrize("filename", ["studio.js", "workbench.js", "editor.js"])
def test_dashboard_script(filename: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node not installed")
    subprocess.run([node, "--check", str(PLUGIN / "assets" / filename)], check=True, timeout=15)


def test_release_is_complete_and_reproducible(tmp_path: Path) -> None:
    first = build(tmp_path)
    assert first.read_bytes() == build(tmp_path / "second").read_bytes()
    assert (
        first.with_suffix(".zip.sha256").read_text().split()[0]
        == hashlib.sha256(first.read_bytes()).hexdigest()
    )
    assert set(RUNTIME) == {
        p.relative_to(PLUGIN).as_posix()
        for p in PLUGIN.rglob("*")
        if p.suffix in {".css", ".php", ".js"}
    }
    with zipfile.ZipFile(first) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == [f"{SLUG}/{name}" for name in RUNTIME]
        for name in RUNTIME:
            assert archive.read(f"{SLUG}/{name}") == (PLUGIN / name).read_bytes().replace(
                b"\r\n", b"\n"
            )
