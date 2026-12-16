"""BH-15: deploy.sh and restore-azom-data.sh (dry-run default; temp dirs + fake binaries).

Nothing here touches a real host: systemctl, curl, rsync and sqlite3 are fakes on PATH.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from bash_support import BASH, REPO_ROOT, posix, run_script, write_fake

pytestmark = pytest.mark.skipif(BASH is None, reason="No working bash interpreter on this host")

DEPLOY = REPO_ROOT / "bin" / "deploy.sh"
RESTORE = REPO_ROOT / "bin" / "restore-azom-data.sh"

FAKE_SYSTEMCTL = r"""
echo "$@" >> "$FAKE_LOG"
state_dir="${FAKE_SVC_STATE:-}"
if [[ "$1" == "is-active" ]]; then
  svc="${@: -1}"
  [[ -n "${FAKE_ACTIVE:-}" ]] && exit 0
  if [[ -n "${FAKE_INACTIVE_SVC:-}" && "${svc}" == "${FAKE_INACTIVE_SVC}" ]]; then
    exit 3
  fi
  if [[ -n "$state_dir" && -f "${state_dir}/${svc}.active" ]]; then
    exit 0
  fi
  exit 3
fi
if [[ "$1" == "restart" ]]; then
  if [[ -n "${FAKE_RESTART_FAIL:-}" ]]; then exit 1; fi
  svc="${@: -1}"
  if [[ -n "$state_dir" && "${svc}" != "${FAKE_INACTIVE_SVC:-}" ]]; then
    mkdir -p "$state_dir"
    touch "${state_dir}/${svc}.active"
  fi
  exit 0
fi
exit 0
"""
FAKE_PYTHON3 = r"""
if [[ "${1:-}" == "-m" && "${2:-}" == "venv" ]]; then
  vdir="${3:-}"
  echo "venv ${vdir}" >> "$FAKE_LOG"
  mkdir -p "${vdir}/bin"
  cat > "${vdir}/bin/python" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-m" && "${2:-}" == "pip" ]]; then
  echo "pip $*" >> "$FAKE_LOG"
  [[ "${FAKE_PIP_FAIL:-0}" -eq 0 ]] || exit 1
  exit 0
fi
if [[ "$*" == *"import ecom_ops"* && "${FAKE_VENV_IMPORT_FAIL:-0}" == "1" ]]; then
  exit 1
fi
exec "$REAL_PYTHON" "$@"
EOF
  chmod +x "${vdir}/bin/python"
  exit 0
fi
exec "$REAL_PYTHON" "$@"
"""
FAKE_CURL = r"""
echo "curl $*" >> "$FAKE_LOG"
[[ "${FAKE_CURL_RC:-0}" -eq 0 ]] || exit "${FAKE_CURL_RC}"
url="${@: -1}"
if [[ "$url" == */ready ]]; then
  if [[ -n "${FAKE_READY_RAW:-}" ]]; then
    printf '%s\n' "${FAKE_READY_RAW}"
    exit 0
  fi
  sha="${FAKE_READY_SHA:-}"
  if [[ -z "$sha" && -n "${FAKE_ROOT:-}" && -L "${FAKE_ROOT}/current" ]]; then
    tgt="$(readlink "${FAKE_ROOT}/current")"
    if [[ -f "${tgt}/RELEASE_SHA" ]]; then
      sha="$(cat "${tgt}/RELEASE_SHA")"
    fi
  fi
  now_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  dash_sha="${FAKE_DASH_SHA:-$sha}"
  dash_ts="${FAKE_DASH_STARTED_AT:-$now_iso}"
  bot_alive="${FAKE_BOT_ALIVE:-true}"
  bot_ts="${FAKE_BOT_STARTED_AT:-$now_iso}"
  aligned="${FAKE_ALIGNED:-true}"
  if [[ "${FAKE_BOT_SHA_NULL:-0}" == "1" ]]; then
    bot_sha_json="null"
  else
    bot_sha="${FAKE_BOT_SHA:-$sha}"
    bot_sha_json="\"${bot_sha}\""
  fi
  db_ready="${FAKE_DB_READY:-true}"
  cfg_valid="${FAKE_CONFIG_VALID:-true}"
  poll_ready="${FAKE_POLL_READY:-true}"
  ready_ok="${FAKE_READY_OK:-true}"
  if [[ "${FAKE_OMIT_ALIGNED:-0}" == "1" ]]; then
    printf '{"ok":%s,"database_ready":%s,"configuration_valid":%s,"poll_ready":%s,"release_sha":"%s","dashboard_release":"%s","dashboard_alive":true,"dashboard_started_at":"%s","telegram_release":%s,"telegram_alive":%s,"telegram_started_at":"%s"}\n' \
      "$ready_ok" "$db_ready" "$cfg_valid" "$poll_ready" "$sha" "$dash_sha" "$dash_ts" "$bot_sha_json" "$bot_alive" "$bot_ts"
  else
    printf '{"ok":%s,"database_ready":%s,"configuration_valid":%s,"poll_ready":%s,"release_sha":"%s","dashboard_release":"%s","dashboard_alive":true,"dashboard_started_at":"%s","telegram_release":%s,"telegram_alive":%s,"telegram_started_at":"%s","releases_aligned":%s}\n' \
      "$ready_ok" "$db_ready" "$cfg_valid" "$poll_ready" "$sha" "$dash_sha" "$dash_ts" "$bot_sha_json" "$bot_alive" "$bot_ts" "$aligned"
  fi
fi
exit 0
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
    write_fake(fake, "python3", FAKE_PYTHON3)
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
            "FAKE_ROOT": posix(BASH, tmp_path / "root"),
            "FAKE_SVC_STATE": posix(BASH, tmp_path / "svc_state"),
            "REAL_PYTHON": posix(BASH, Path(sys.executable)),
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
    assert (release / "RELEASE_SHA").read_text(encoding="utf-8").strip() == "abc1234"
    assert not (release / ".env").exists()
    calls = _calls(sb)
    assert "backup-ran" in calls
    assert "--exclude=.env" in calls
    assert "restart azom-dashboard" in calls
    assert "restart azom-bot" in calls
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
    assert _calls(sb).count("restart azom-bot") == 2


def test_deploy_stale_release_sha_or_unaligned_bot_triggers_auto_revert(sb: dict) -> None:
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")
    proc_stale = _deploy(sb, "--execute", FAKE_READY_SHA="old0001")
    assert proc_stale.returncode != 0
    assert _link_name(sb) == "old0001"
    assert _calls(sb).count("restart azom-dashboard") == 2

    proc_unaligned = _deploy(sb, "--sha", "def5678", "--execute", FAKE_ALIGNED="false")
    assert proc_unaligned.returncode != 0
    assert _link_name(sb) == "old0001"


def test_deploy_shared_env_venv_and_strict_ready_contract(sb: dict) -> None:
    shared_dir = sb["root"] / "shared"
    shared_dir.mkdir(parents=True)
    shared_env = shared_dir / ".env"
    shared_env.write_text("SECRET=shared-live\n", encoding="utf-8")
    (sb["source"] / "requirements.txt").write_text("flask>=3\n", encoding="utf-8")
    (sb["source"] / "skills" / "ecom_ops").mkdir(parents=True)
    (sb["source"] / "skills" / "ecom_ops" / "__init__.py").write_text("__version__='3.0.0'\n", encoding="utf-8")

    # Symlink app_link -> current
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")
    app_link = sb["tmp"] / "opt_azom_agent"
    os.symlink(sb["root"] / "current", app_link)

    proc = _deploy(
        sb,
        "--app-link",
        f"{posix(BASH, sb['tmp'])}/opt_azom_agent",
        "--env-file",
        posix(BASH, shared_env),
        "--execute",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    release = sb["root"] / "releases" / "abc1234"
    assert (release / ".venv" / "bin" / "python").is_file()
    assert f"venv {posix(BASH, release)}/.venv" in _calls(sb)
    if sys.platform != "win32":
        assert release.stat().st_mode & 0o005 == 0o005
        assert (release / ".venv").stat().st_mode & 0o005 == 0o005
        assert (release / "RELEASE_SHA").stat().st_mode & 0o004
    assert (release / ".env").is_symlink()
    assert (release / ".env").read_text(encoding="utf-8").strip() == "SECRET=shared-live"
    assert "pip -m pip install --no-input -r" in _calls(sb)


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("rsync"), reason="Requires Linux and rsync")
def test_deploy_linux_venv_is_usable_after_swap_and_rollback(sb: dict) -> None:
    """Use real rsync and Python; simulate only backup, systemd and health responses."""
    (sb["fake"] / "rsync").unlink()
    (sb["source"] / ".env").unlink()
    (sb["source"] / ".azom-data").mkdir()
    (sb["source"] / ".azom-data" / "fixture.sqlite3").touch()
    assert _deploy(sb, "--python", sys.executable, "--execute").returncode == 0
    active = sb["root"] / "current"
    expected = active.resolve()
    assert (expected / ".azom-data").is_dir()
    assert not any((expected / ".azom-data").iterdir())
    pip = active / ".venv" / "bin" / "pip"
    assert subprocess.run([pip, "--version"], check=True, capture_output=True, text=True).stdout

    failed = _deploy(
        sb, "--sha", "bad5678", "--python", sys.executable, "--execute", FAKE_READY_SHA="wrong"
    )
    assert failed.returncode != 0
    assert active.resolve() == expected
    assert subprocess.run([pip, "--version"], check=True, capture_output=True, text=True).stdout


def test_deploy_refuses_broken_venv_unlinked_app_dir_and_untracked_files(sb: dict) -> None:
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")
    shared_env = sb["root"] / "shared" / ".env"
    shared_env.parent.mkdir(parents=True)
    shared_env.write_text("SECRET=1\n", encoding="utf-8")

    # 1. Non-symlink app_link directory -> refuses before backup
    bad_dir = sb["tmp"] / "regular_app_dir"
    bad_dir.mkdir()
    proc_dir = _deploy(sb, "--app-link", posix(BASH, bad_dir), "--execute")
    assert proc_dir.returncode != 0
    assert "symlänk" in proc_dir.stderr
    assert "backup-ran" not in _calls(sb)

    # 2. Failed import ecom_ops in .venv -> aborts BEFORE swapping current
    (sb["source"] / "skills" / "ecom_ops").mkdir(parents=True)
    (sb["source"] / "skills" / "ecom_ops" / "__init__.py").write_text("", encoding="utf-8")
    proc_venv = _deploy(
        sb,
        "--sha",
        "badvenv1",
        "--execute",
        FAKE_VENV_IMPORT_FAIL="1",
    )
    assert proc_venv.returncode != 0
    assert "Importverifiering" in proc_venv.stderr
    assert _link_name(sb) == "old0001"
    assert not (sb["root"] / "releases" / "badvenv1").exists()

    # 3. Git source checkout with untracked runtime file under skills/ -> refuses before backup
    if shutil.which("git"):
        git_src = sb["tmp"] / "git_source"
        git_src.mkdir()
        (git_src / "skills" / "ecom_ops").mkdir(parents=True)
        tracked = git_src / "app.py"
        tracked.write_text("print(1)\n", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=git_src, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=git_src, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=git_src, check=True, capture_output=True)
        subprocess.run(["git", "add", "app.py"], cwd=git_src, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=git_src, check=True, capture_output=True)
        (git_src / "skills" / "ecom_ops" / "untracked_mod.py").write_text("x = 1\n", encoding="utf-8")

        proc_untracked = run_script(
            "deploy.sh",
            [
                "--source",
                posix(BASH, git_src),
                "--sha",
                "gituntrk",
                "--root",
                posix(BASH, sb["root"]),
                "--health-timeout",
                "1",
                "--execute",
            ],
            env=sb["env"],
            fake_bin=sb["fake"],
        )
        assert proc_untracked.returncode != 0
        assert "ospårade filer" in proc_untracked.stderr


def test_deploy_strict_ready_json_and_bot_checks_trigger_auto_revert(sb: dict) -> None:
    first = sb["root"] / "releases" / "old0001"
    first.mkdir(parents=True)
    os.symlink(first, sb["root"] / "current")

    cases = [
        ("null_bot_sha", "relnull1", {"FAKE_BOT_SHA_NULL": "1"}),
        ("omitted_aligned", "relomit1", {"FAKE_OMIT_ALIGNED": "1"}),
        ("non_json_body", "relhtml1", {"FAKE_READY_RAW": "<html>200 ok</html>"}),
        ("stale_bot_ts", "relstal1", {"FAKE_BOT_STARTED_AT": "2020-01-01T00:00:00Z"}),
        ("bot_inactive", "relinac1", {"FAKE_INACTIVE_SVC": "azom-bot"}),
    ]
    for _label, sha, extra_env in cases:
        proc = _deploy(sb, "--sha", sha, "--execute", **extra_env)
        assert proc.returncode != 0, f"{sha} should trigger auto-revert"
        assert _link_name(sb) == "old0001"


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
