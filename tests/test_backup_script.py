"""BH-09: backup-azom-data.sh crash safety and rsync flags (temp dirs + fake binaries)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bash_support import BASH, REPO_ROOT, posix, run_script, write_fake

SCRIPT = REPO_ROOT / "bin" / "backup-azom-data.sh"

pytestmark = pytest.mark.skipif(BASH is None, reason="No working bash interpreter on this host")

FAKE_SQLITE = r"""
if [[ "$*" == *"PRAGMA integrity_check"* ]]; then echo "${FAKE_INTEGRITY:-ok}"; exit 0; fi
src="$1"; last="${@: -1}"
target="${last#.backup \'}"; target="${target%\'}"
cp "$src" "$target"
"""
FAKE_TAR = r"""
if [[ "$1" == "-czf" ]]; then
  [[ -n "${FAKE_TAR_FAIL:-}" ]] && exit 2
  n=$(( $(cat "$FAKE_TAR_COUNT" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$FAKE_TAR_COUNT"
  [[ "$n" == "${FAKE_TAR_FAIL_ON:-0}" ]] && exit 2
  echo "tarcontent-$n" > "$2"; exit 0
fi
if [[ "$1" == "-tzf" ]]; then
  [[ -n "${FAKE_TAR_LIST_FAIL:-}" ]] && exit 2
  exit 0
fi
exit 0
"""


@pytest.fixture
def sandbox(tmp_path: Path) -> dict:
    data = tmp_path / "data"
    data.mkdir()
    (data / "cases.db").write_bytes(b"sqlite-bytes")
    backups = tmp_path / "backups"
    fake = tmp_path / "fakebin"
    write_fake(fake, "sqlite3", FAKE_SQLITE)
    write_fake(fake, "tar", FAKE_TAR)
    return {
        "data": data,
        "backups": backups,
        "fake": fake,
        "env": {
            "AZOM_DATA_DIR": posix(BASH, data),
            "AZOM_BACKUP_DIR": posix(BASH, backups),
            "FAKE_TAR_COUNT": posix(BASH, tmp_path / "tar.count"),
        },
    }


def _run(sb: dict, args: list[str] | None = None, **extra_env: str):
    env = dict(sb["env"])
    env.update(extra_env)
    return run_script("backup-azom-data.sh", args or [], env=env, fake_bin=sb["fake"])


def _dirs(sb: dict) -> list[Path]:
    return (
        sorted(p for p in sb["backups"].iterdir() if p.is_dir()) if sb["backups"].exists() else []
    )


def test_script_is_lf_strict_bash() -> None:
    raw = SCRIPT.read_bytes()
    assert b"\r\n" not in raw
    assert raw.startswith(b"#!/usr/bin/env bash\n")
    assert b"set -euo pipefail" in raw


def test_success_publishes_dir_with_manifest_and_no_partial(sandbox: dict) -> None:
    proc = _run(sandbox)
    assert proc.returncode == 0, proc.stderr
    dirs = [d for d in _dirs(sandbox) if d.name != "outbox"]
    assert len(dirs) == 1 and not dirs[0].name.endswith(".partial")
    manifest = (dirs[0] / "manifest.txt").read_text()
    assert "tarball_sha256=" in manifest
    assert (dirs[0] / "cases.db").is_file()


def test_tar_failure_leaves_no_directory_and_exits_nonzero(sandbox: dict) -> None:
    proc = _run(sandbox, FAKE_TAR_FAIL="1")
    assert proc.returncode != 0
    assert _dirs(sandbox) == []


def test_tar_verify_failure_leaves_no_directory(sandbox: dict) -> None:
    proc = _run(sandbox, FAKE_TAR_LIST_FAIL="1")
    assert proc.returncode != 0
    assert _dirs(sandbox) == []


def test_integrity_check_failure_aborts(sandbox: dict) -> None:
    proc = _run(sandbox, FAKE_INTEGRITY="database disk image is malformed")
    assert proc.returncode != 0
    assert _dirs(sandbox) == []


def test_low_disk_space_dies_in_swedish_before_building(sandbox: dict) -> None:
    proc = _run(sandbox, AZOM_BACKUP_MIN_FREE_KB="999999999999")
    assert proc.returncode != 0
    assert "diskutrymme" in proc.stderr
    assert _dirs(sandbox) == []


def test_outbox_has_single_archive_and_matching_sha256_sidecar(sandbox: dict) -> None:
    import hashlib

    outbox = sandbox["backups"] / "outbox"
    proc = _run(sandbox)
    assert proc.returncode == 0, proc.stderr
    files = sorted(p.name for p in outbox.iterdir())
    assert len(files) == 2 and not any(f.endswith(".partial") for f in files)
    archive = next(outbox / f for f in files if f.endswith(".tar.gz"))
    sidecar = outbox / (archive.name + ".sha256")
    digest, name = sidecar.read_text().split()
    assert name == archive.name
    assert digest == hashlib.sha256(archive.read_bytes()).hexdigest()


def test_outbox_dir_is_configurable(sandbox: dict, tmp_path: Path) -> None:
    custom = tmp_path / "elsewhere"
    proc = _run(sandbox, AZOM_BACKUP_OUTBOX=posix(BASH, custom))
    assert proc.returncode == 0, proc.stderr
    assert len(list(custom.glob("azom-backup-*.tar.gz"))) == 1
    assert not (sandbox["backups"] / "outbox").exists()


def test_outbox_pack_failure_leaves_no_archive_but_keeps_local_backup(sandbox: dict) -> None:
    proc = _run(sandbox, FAKE_TAR_FAIL_ON="2")
    assert proc.returncode != 0
    outbox = sandbox["backups"] / "outbox"
    assert not outbox.exists() or list(outbox.iterdir()) == []
    complete = [d for d in _dirs(sandbox) if d.name != "outbox"]
    assert len(complete) == 1 and (complete[0] / "manifest.txt").is_file()


def test_script_has_no_rsync_or_delete() -> None:
    code = "\n".join(
        line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#")
    )
    assert "rsync " not in code.replace("rsync/off-box", "")
    assert "--delete" not in code.replace("--dest är borttaget", "")


def test_removed_dest_flag_is_rejected_and_env_dest_ignored(sandbox: dict) -> None:
    bad = _run(sandbox, ["--dest", "user@box:/x"])
    assert bad.returncode != 0 and "borttaget" in bad.stderr
    ok = _run(sandbox, AZOM_BACKUP_DEST="user@box:/x")
    assert ok.returncode == 0, ok.stderr
    assert "ignoreras" in ok.stderr


def test_dry_run_changes_nothing(sandbox: dict) -> None:
    proc = _run(sandbox, ["--dry-run"])
    assert proc.returncode == 0, proc.stderr
    assert not sandbox["backups"].exists()
    assert "outbox=" in proc.stdout


def test_rotation_ignores_dirs_without_manifest(sandbox: dict) -> None:
    import os
    import time

    sandbox["backups"].mkdir()
    old = time.time() - 90 * 86400
    complete = sandbox["backups"] / "20200101T000000Z"
    complete.mkdir()
    (complete / "manifest.txt").write_text("x")
    orphan = sandbox["backups"] / "20200102T000000Z"
    orphan.mkdir()
    for p in (complete, orphan):
        os.utime(p, (old, old))
    proc = _run(sandbox, ["--keep", "30"])
    assert proc.returncode == 0, proc.stderr
    assert not complete.exists()
    assert orphan.exists()


def test_missions_database_is_backed_up_and_declared(sandbox: dict) -> None:
    """The orchestrator's missions.sqlite3 must not trip the unregistered-database guard."""
    (sandbox["data"] / "missions.sqlite3").write_bytes(b"sqlite-bytes")
    proc = _run(sandbox)
    assert proc.returncode == 0, proc.stderr
    assert "Oregistrerad" not in proc.stderr
    backup = [d for d in _dirs(sandbox) if d.name != "outbox"][0]
    assert (backup / "missions.sqlite3").is_file()
    manifest = (backup / "manifest.txt").read_text()
    assert "db_missions_file=missions.sqlite3" in manifest
    assert "missions" in manifest.split("expected_databases=")[1].splitlines()[0].split(",")


def test_unregistered_database_still_fails_closed(sandbox: dict) -> None:
    (sandbox["data"] / "surprise.sqlite3").write_bytes(b"sqlite-bytes")
    proc = _run(sandbox)
    assert proc.returncode != 0
    assert "Oregistrerad" in proc.stderr
    assert _dirs(sandbox) == []


def test_agent_checkouts_stay_out_of_the_tarball_and_restore_knows_missions() -> None:
    backup_src = SCRIPT.read_text(encoding="utf-8")
    for token in (
        '--exclude="*/missions.sqlite3-wal"',
        '--exclude="*/agent-workspaces/*"',
        '--exclude="*/agent-repositories/*"',
        "missions_db_bytes=",
    ):
        assert token in backup_src
    restore_src = (REPO_ROOT / "bin" / "restore-azom-data.sh").read_text(encoding="utf-8")
    assert '[missions_db]="missions.sqlite3"' in restore_src
