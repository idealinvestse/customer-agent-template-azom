"""BH-15: deploy.sh and restore-azom-data.sh (dry-run default; temp dirs + fake binaries).

Nothing here touches a real host: systemctl, curl, rsync and sqlite3 are fakes on PATH.
"""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
from pathlib import Path

import pytest

from bash_support import BASH, REPO_ROOT, posix, run_script, write_fake

pytestmark = pytest.mark.skipif(BASH is None, reason="No working bash interpreter on this host")

DEPLOY = REPO_ROOT / "bin" / "deploy.sh"
RESTORE = REPO_ROOT / "bin" / "restore-azom-data.sh"

FAKE_SYSTEMCTL = r"""
echo "$@" >> "$FAKE_LOG"
if [[ "$1" == "is-active" ]]; then
  [[ -n "${FAKE_ACTIVE:-}" ]] && exit 0
  exit 3
fi
if [[ "$1" == "restart" && -n "${FAKE_RESTART_FAIL:-}" ]]; then exit 1; fi
exit 0
"""
FAKE_CURL = r"""
echo "curl $*" >> "$FAKE_LOG"
exit "${FAKE_CURL_RC:-0}"
"""
FAKE_RSYNC = r"""
echo "rsync $*" >> "$FAKE_LOG"
src="${@: -2:1}"; dst="${@: -1}"
cp -a "${src}." "$dst"
rm -f "${dst}.env"
"""
FAKE_SQLITE = r"""
echo "${FAKE_INTEGRITY:-ok}"
"""
FAKE_BACKUP = r"""
echo "backup-ran" >> "$FAKE_LOG"
exit "${FAKE_BACKUP_RC:-0}"
"""


def _symlinks_work(tmp: Path) -> bool:
    try:
        target = tmp / "t"
        target.mkdir()
        os.symlink(target, tmp / "l")
        return True
    except (OSError, NotImplementedError):
        return False


@pytest.fixture(autouse=True)
def _need_symlinks(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    name = request.node.name
    if name.startswith("test_deploy_") and "dry_run" not in name and "bad_sha" not in name:
        probe = tmp_path / "probe"
        probe.mkdir()
        if not _symlinks_work(probe):
            pytest.skip("symlinks not permitted on this host (needed for current-symlink tests)")


@pytest.fixture
def sb(tmp_path: Path) -> dict:
    fake = tmp_path / "fakebin"
    log = tmp_path / "calls.log"
    log.write_text("")
    write_fake(fake, "systemctl", FAKE_SYSTEMCTL)
    write_fake(fake, "curl", FAKE_CURL)
    write_fake(fake, "rsync", FAKE_RSYNC)
    write_fake(fake, "sqlite3", FAKE_SQLITE)
    backup = tmp_path / "fake-backup.sh"
    backup.write_bytes(("#!/usr/bin/env bash\n" + FAKE_BACKUP).encode())
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("print('hi')")
    (source / ".env").write_text("SECRET=1")
    return {
        "tmp": tmp_path,
        "fake": fake,
        "log": log,
        "root": tmp_path / "root",
        "source": source,
        "env": {
            "FAKE_LOG": posix(BASH, log),
            "AZOM_BACKUP_SCRIPT": posix(BASH, backup),
            "AZOM_DEPLOY_POLL_INTERVAL": "0",
            "MSYS": "winsymlinks:nativestrict",
        },
    }


def _deploy(sb: dict, *extra: str, **env: str):
    args = [
        "--source",
        posix(BASH, sb["source"]),
        "--sha",
        "abc1234",
        "--root",
        posix(BASH, sb["root"]),
        "--health-timeout",
        "1",
        *extra,
    ]
    return run_script("deploy.sh", args, env={**sb["env"], **env}, fake_bin=sb["fake"])


def _calls(sb: dict) -> str:
    return sb["log"].read_text()


def _link_name(sb: dict) -> str | None:
    link = sb["root"] / "current"
    return Path(os.readlink(link)).name if link.is_symlink() else None


@pytest.mark.parametrize("script", [DEPLOY, RESTORE])
def test_scripts_are_lf_strict_bash(script: Path) -> None:
    raw = script.read_bytes()
    assert b"\r\n" not in raw
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert b"set -euo pipefail" in raw
    assert b"--execute" in raw


def test_deploy_dry_run_changes_nothing(sb: dict) -> None:
    proc = _deploy(sb)
    assert proc.returncode == 0, proc.stderr
    assert "DRY-RUN" in proc.stdout
    assert not sb["root"].exists()
    assert _calls(sb) == ""


def test_deploy_success_swaps_symlink_restarts_and_excludes_env(sb: dict) -> None:
    proc = _deploy(sb, "--execute")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert _link_name(sb) == "abc1234"
    release = sb["root"] / "releases" / "abc1234"
    assert (release / "app.py").is_file()
    assert not (release / ".env").exists()
    calls = _calls(sb)
    assert "backup-ran" in calls
    assert "--exclude=.env" in calls
    assert "restart azom-dashboard" in calls
    assert "/live" in calls and "/ready" in calls
    assert not (sb["root"] / ".deploy.lock").exists()


def test_deploy_unhealthy_reverts_symlink_and_restarts_again(sb: dict) -> None:
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")
    proc = _deploy(sb, "--execute", FAKE_CURL_RC="22")
    assert proc.returncode != 0
    assert "återställd" in proc.stderr
    assert _link_name(sb) == "old0001"
    assert _calls(sb).count("restart azom-dashboard") == 2


def test_deploy_restart_failure_reverts(sb: dict) -> None:
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")
    proc = _deploy(sb, "--execute", FAKE_RESTART_FAIL="1")
    assert proc.returncode != 0
    assert _link_name(sb) == "old0001"


def test_deploy_backup_failure_aborts_before_any_change(sb: dict) -> None:
    proc = _deploy(sb, "--execute", FAKE_BACKUP_RC="1")
    assert proc.returncode != 0
    assert not (sb["root"] / "current").exists()
    assert not (sb["root"] / "releases" / "abc1234").exists()
    assert "restart" not in _calls(sb)


def test_deploy_rejects_bad_sha(sb: dict) -> None:
    proc = run_script(
        "deploy.sh",
        [
            "--source",
            posix(BASH, sb["source"]),
            "--sha",
            "../evil",
            "--root",
            posix(BASH, sb["root"]),
        ],
        env=sb["env"],
        fake_bin=sb["fake"],
    )
    assert proc.returncode != 0
    assert not sb["root"].exists()


# ---------------------------------------------------------------- restore


def _make_backup(tmp: Path, *, corrupt: bool = False) -> Path:
    backup = tmp / "backups" / "20261205T120000Z"
    backup.mkdir(parents=True)
    (backup / "cases.db").write_bytes(b"restored-db")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        payload = b"state-from-backup"
        info = tarfile.TarInfo("data/state.json")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    tarball = backup / "azom-data.tar.gz"
    tarball.write_bytes(buf.getvalue())
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    (backup / "manifest.txt").write_text(f"tarball_sha256={digest}\n")
    if corrupt:
        tarball.write_bytes(tarball.read_bytes() + b"x")
    return backup


@pytest.fixture
def rs(sb: dict) -> dict:
    data = sb["tmp"] / "data"
    data.mkdir()
    (data / "cases.db").write_bytes(b"live-db")
    (data / "state.json").write_text("live-state")
    sb["data"] = data
    return sb


def _restore(rs: dict, backup: Path, *extra: str, **env: str):
    args = ["--backup", posix(BASH, backup), "--data-dir", posix(BASH, rs["data"]), *extra]
    return run_script("restore-azom-data.sh", args, env={**rs["env"], **env}, fake_bin=rs["fake"])


def test_restore_dry_run_verifies_but_changes_nothing(rs: dict) -> None:
    backup = _make_backup(rs["tmp"])
    proc = _restore(rs, backup)
    assert proc.returncode == 0, proc.stderr
    assert "DRY-RUN" in proc.stdout
    assert (rs["data"] / "cases.db").read_bytes() == b"live-db"
    assert not (rs["data"] / "restore-safety").exists()


def test_restore_checksum_mismatch_refuses_even_with_execute(rs: dict) -> None:
    backup = _make_backup(rs["tmp"], corrupt=True)
    proc = _restore(rs, backup, "--execute")
    assert proc.returncode != 0
    assert "Checksumman" in proc.stderr
    assert (rs["data"] / "cases.db").read_bytes() == b"live-db"


def test_restore_missing_manifest_refuses(rs: dict) -> None:
    backup = _make_backup(rs["tmp"])
    (backup / "manifest.txt").unlink()
    proc = _restore(rs, backup, "--execute")
    assert proc.returncode != 0
    assert (rs["data"] / "state.json").read_text() == "live-state"


def test_restore_refuses_while_service_active(rs: dict) -> None:
    backup = _make_backup(rs["tmp"])
    proc = _restore(rs, backup, "--execute", FAKE_ACTIVE="1")
    assert proc.returncode != 0
    assert "Stoppa" in proc.stderr
    assert (rs["data"] / "cases.db").read_bytes() == b"live-db"


def test_restore_execute_restores_and_keeps_safety_copy(rs: dict) -> None:
    backup = _make_backup(rs["tmp"])
    proc = _restore(rs, backup, "--execute")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (rs["data"] / "cases.db").read_bytes() == b"restored-db"
    assert (rs["data"] / "state.json").read_bytes() == b"state-from-backup"
    safeties = list((rs["data"] / "restore-safety").glob("*/cases.db"))
    assert len(safeties) == 1 and safeties[0].read_bytes() == b"live-db"


def test_restore_integrity_failure_refuses_before_changes(rs: dict) -> None:
    backup = _make_backup(rs["tmp"])
    proc = _restore(rs, backup, "--execute", FAKE_INTEGRITY="malformed")
    assert proc.returncode != 0
    assert (rs["data"] / "cases.db").read_bytes() == b"live-db"
