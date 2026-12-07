"""SSH / VPS operations with allowlist and critical escalation hooks."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ecom_ops.runtime_env import env_flag
from ecom_ops.security import (
    SSH_ALLOWLIST,
    SecurityError,
    is_critical_ssh_command,
    is_ssh_allowlisted,
)


@dataclass(frozen=True)
class SSHResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    host: str
    escalated: bool = False
    ticket_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.escalated


class SSHRunner(Protocol):
    def run(
        self,
        host: str,
        command: str,
        *,
        timeout: int = 30,
        user: str | None = None,
        port: int | None = None,
        identity_file: str | None = None,
        known_hosts: str | None = None,
    ) -> SSHResult: ...


def _site_env_suffix(site: str | None) -> str:
    raw = str(site or "").strip().upper()
    if not raw:
        return ""
    return re.sub(r"[^A-Z0-9]+", "_", raw).strip("_")


def resolve_ssh_target(
    *,
    site: str | None = None,
    host: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, str]:
    """Resolve per-site SSH target settings, falling back safely to global env defaults."""
    clean_site = str(site or "").strip()
    suffix = _site_env_suffix(clean_site)

    def _pick(env_prefix: str, default: str = "") -> str:
        if suffix:
            site_val = os.environ.get(f"{env_prefix}_{suffix}", "").strip()
            if site_val:
                return site_val
        return os.environ.get(env_prefix, default).strip()

    resolved_host = str(host or "").strip()
    if not resolved_host and suffix:
        resolved_host = os.environ.get(f"SSH_HOST_{suffix}", "").strip()

    overlay_row: dict[str, object] = {}
    if clean_site:
        try:
            from ecom_ops.wp_ops.ssh_settings import load_overlay

            overlay_row = dict(load_overlay(data_dir).get(clean_site) or {})
        except (ImportError, OSError, ValueError):
            overlay_row = {}

    if not resolved_host and isinstance(overlay_row.get("ssh_host"), str):
        resolved_host = str(overlay_row["ssh_host"]).strip()
    if not resolved_host and clean_site:
        try:
            from ecom_ops.wp_ops.registry import load_sites, site_by_id

            reg_site = site_by_id(load_sites(), clean_site)
            if reg_site and str(reg_site.ssh_host or "").strip():
                resolved_host = str(reg_site.ssh_host).strip()
        except (ImportError, OSError, ValueError):
            pass
    if not resolved_host:
        resolved_host = os.environ.get("SSH_HOST", "").strip()

    resolved_user = _pick("SSH_USER")
    resolved_port = _pick("SSH_PORT", "22") or "22"
    resolved_known_hosts = _pick("SSH_KNOWN_HOSTS")

    resolved_identity = ""
    if suffix:
        resolved_identity = os.environ.get(f"SSH_IDENTITY_FILE_{suffix}", "").strip()
    if not resolved_identity and clean_site and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", clean_site, re.I):
        try:
            from ecom_ops.wp_ops.config import data_dir_path

            candidate = data_dir_path(data_dir).resolve() / "ssh-health-keys" / clean_site
            if candidate.is_file():
                resolved_identity = str(candidate)
        except (ImportError, OSError, ValueError):
            pass
    if not resolved_identity:
        resolved_identity = os.environ.get("SSH_IDENTITY_FILE", "").strip()

    return {
        "site": clean_site,
        "host": resolved_host,
        "user": resolved_user,
        "port": resolved_port,
        "identity_file": resolved_identity,
        "known_hosts": resolved_known_hosts,
    }


class LocalMockSSHRunner:
    """Deterministic runner for tests / dry-run pilot."""

    def __init__(self) -> None:
        self.history: list[tuple[str, str]] = []

    def run(self, host: str, command: str, *, timeout: int = 30) -> SSHResult:
        self.history.append((host, command))
        if not is_ssh_allowlisted(command):
            return SSHResult(
                command=command,
                exit_code=126,
                stdout="",
                stderr="blocked: not allowlisted",
                host=host,
            )
        # Fake healthy outputs
        outputs = {
            "uptime": " 12:00:01 up 10 days,  3:21,  1 user,  load average: 0.10, 0.05, 0.01",
            "df -h": "Filesystem      Size  Used Avail Use% Mounted on\n/dev/sda1        40G   12G   26G  32% /",
            "free -m": "Mem:  7942  2100  4200",
            "whoami": "azom-agent",
            "hostname": host,
            "uname -a": "Linux azom 6.1.0 x86_64",
        }
        stdout = outputs.get(command, f"ok: {command}")
        return SSHResult(
            command=command,
            exit_code=0,
            stdout=stdout,
            stderr="",
            host=host,
        )


class SubprocessSSHRunner:
    """Fail-closed SSH for exact allowlisted health commands only."""

    def run(
        self,
        host: str,
        command: str,
        *,
        timeout: int = 30,
        user: str | None = None,
        port: int | None = None,
        identity_file: str | None = None,
        known_hosts: str | None = None,
    ) -> SSHResult:
        cmd = " ".join(str(command or "").strip().split())
        if not is_ssh_allowlisted(cmd):
            return _ssh_refused(host, cmd, "SSH command is not allowlisted.")
        if not env_flag("AZOM_SSH_READ_ENABLED"):
            return _ssh_refused(host, cmd, "Live SSH reads are disabled.")

        eff_user = (user if user is not None else os.environ.get("SSH_USER", "")).strip()
        eff_port = str(port if port is not None else os.environ.get("SSH_PORT", "22")).strip()
        port_number = int(eff_port) if re.fullmatch(r"[0-9]{1,5}", eff_port) else 0
        key = _safe_ssh_file(
            identity_file if identity_file is not None else os.environ.get("SSH_IDENTITY_FILE", ""),
            private=True,
        )
        known_hosts_path = _safe_ssh_file(
            known_hosts if known_hosts is not None else os.environ.get("SSH_KNOWN_HOSTS", ""),
            private=False,
        )
        if (
            not _safe_ssh_host(host)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", eff_user)
            or eff_user.casefold() == "root"
            or not eff_user.casefold().endswith("-ssh-reader")
            or not 1 <= port_number <= 65535
            or key is None
            or known_hosts_path is None
            or not _has_exact_host_pin(known_hosts_path, host, port_number)
        ):
            return _ssh_refused(host, cmd, "SSH requires a pinned host, dedicated non-root user, key, and known_hosts file.")
        if timeout < 1 or timeout > 30:
            return _ssh_refused(host, cmd, "SSH timeout is outside the allowed range.")

        target = f"{eff_user}@{host}"
        ssh_cmd = [
            "ssh",
            "-F",
            os.devnull,
            "-o",
            "BatchMode=yes",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={known_hosts_path}",
            "-o",
            f"GlobalKnownHostsFile={os.devnull}",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "RequestTTY=no",
            "-o",
            "ConnectTimeout=10",
            "-p",
            eff_port,
            "-i",
            str(key),
            target,
            cmd,
        ]
        try:
            proc = subprocess.run(
                ssh_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return SSHResult(
                command=command,
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                host=host,
            )
        except subprocess.TimeoutExpired:
            return SSHResult(
                command=command,
                exit_code=124,
                stdout="",
                stderr="ssh timeout",
                host=host,
            )
        except OSError:
            return SSHResult(
                command=command,
                exit_code=127,
                stdout="",
                stderr="ssh execution failed",
                host=host,
            )


def _safe_ssh_host(value: str) -> bool:
    host = str(value or "").strip().rstrip(".")
    if not host or len(host) > 253 or host.startswith("-") or any(ch.isspace() for ch in host):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    return re.fullmatch(rf"{label}(?:\.{label})*", host) is not None


def _safe_ssh_file(value: str, *, private: bool) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        return None
    try:
        attrs = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(attrs.st_mode) or stat.S_ISLNK(attrs.st_mode):
        return None
    if os.name != "nt":
        mode = stat.S_IMODE(attrs.st_mode)
        if private and mode & 0o077:
            return None
        if not private and mode & 0o022:
            return None
    return path


_ALLOWED_KNOWN_HOST_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ssh-rsa",
    }
)


def _has_exact_host_pin(path: Path, host: str, port: int) -> bool:
    expected = host if port == 22 else f"[{host}]:{port}"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    matched_pins: list[list[str]] = []
    for line in lines:
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        fields = raw.split()
        if len(fields) < 3:
            return False
        hosts_field, key_type = fields[0], fields[1]
        if (
            hosts_field.startswith("@")
            or hosts_field.startswith("|1|")
            or any(ch in hosts_field for ch in "*?!")
            or key_type not in _ALLOWED_KNOWN_HOST_KEY_TYPES
        ):
            return False
        host_tokens = [tok.strip() for tok in hosts_field.split(",") if tok.strip()]
        if not host_tokens:
            return False
        if expected in host_tokens:
            matched_pins.append(fields[1:3])
    return bool(matched_pins)


def _ssh_refused(host: str, command: str, reason: str) -> SSHResult:
    return SSHResult(
        command=command,
        exit_code=126,
        stdout="",
        stderr=reason,
        host=str(host or "")[:253],
    )


class SSHClient:
    def __init__(
        self,
        *,
        host: str,
        runner: SSHRunner | None = None,
        user: str | None = None,
        port: int | None = None,
        identity_file: str | None = None,
        known_hosts: str | None = None,
    ) -> None:
        self.host = host
        self.user = user
        self.port = port
        self.identity_file = identity_file
        self.known_hosts = known_hosts
        if runner is not None:
            self.runner = runner
        elif os.environ.get("AZOM_USE_MOCK", "").lower() in {"1", "true", "yes"}:
            self.runner = LocalMockSSHRunner()
        else:
            self.runner = SubprocessSSHRunner()

    def run_safe(self, command: str, *, timeout: int = 30) -> SSHResult:
        cmd = " ".join(command.strip().split())
        if not cmd:
            raise SecurityError("SSH command must not be empty")
        if timeout < 1 or timeout > 30:
            raise SecurityError("SSH timeout is outside the allowed range")
        # Reject shell metacharacters that enable chaining
        if any(ch in cmd for ch in [";", "&&", "||", "|", "`", "$(", "\n"]):
            raise SecurityError("SSH command chaining/metacharacters are not allowed")

        if is_critical_ssh_command(cmd) or not is_ssh_allowlisted(cmd):
            return SSHResult(
                command=cmd,
                exit_code=126,
                stdout="",
                stderr="command requires escalation to Oscar",
                host=self.host,
                escalated=True,
            )
        if isinstance(self.runner, SubprocessSSHRunner):
            return self.runner.run(
                self.host,
                cmd,
                timeout=timeout,
                user=self.user,
                port=self.port,
                identity_file=self.identity_file,
                known_hosts=self.known_hosts,
            )
        return self.runner.run(self.host, cmd, timeout=timeout)

    def health_checks(self) -> list[SSHResult]:
        results = []
        for cmd in sorted(SSH_ALLOWLIST):
            # Keep pilot checks tight
            if cmd in {"uptime", "df -h", "free -m", "hostname"}:
                results.append(self.run_safe(cmd))
        return results


def quote_arg(value: str) -> str:
    return shlex.quote(value)
