"""Shared helpers for running bin/*.sh under temp dirs with fake binaries."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def find_working_bash() -> str | None:
    """Return a bash that can execute commands (skips uninitialized WSL stubs)."""
    candidates: list[str] = []
    if os.name == "nt":
        for git_bash in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(git_bash).is_file():
                candidates.append(git_bash)
    which_bash = shutil.which("bash")
    if which_bash and which_bash not in candidates:
        candidates.append(which_bash)
    for candidate in candidates:
        try:
            proc = subprocess.run(
                [candidate, "-c", "echo ok"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip() == "ok":
            return candidate
    return None


BASH = find_working_bash()


def posix(bash: str, path: Path) -> str:
    """Translate a host path into the POSIX path expected by the chosen bash."""
    if os.name != "nt":
        return str(path)
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":", 1)[1]
    if "system32" in bash.lower() or "windowsapps" in bash.lower():
        return f"/mnt/{drive}{tail}"
    return f"/{drive}{tail}"


def write_fake(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / name
    target.write_bytes(("#!/usr/bin/env bash\n" + body).replace("\r\n", "\n").encode())
    target.chmod(0o755)


def run_script(
    script: str,
    args: list[str],
    *,
    env: dict[str, str],
    fake_bin: Path | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    full_env = dict(os.environ)
    full_env.update(env)
    script_path = posix(BASH, REPO_ROOT / "bin" / script)
    prefix = ""
    if fake_bin is not None:
        # Prepend inside bash: Git-for-Windows bash puts its own /usr/bin first otherwise.
        full_env["_FAKE_BIN"] = posix(BASH, fake_bin)
        prefix = 'PATH="$_FAKE_BIN:$PATH"; '
    return subprocess.run(
        [BASH, "-c", prefix + 'exec bash "$0" "$@"', script_path, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=full_env,
        timeout=timeout,
        check=False,
    )
