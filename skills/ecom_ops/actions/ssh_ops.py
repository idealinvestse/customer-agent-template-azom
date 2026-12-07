"""SSH/VPS maintenance actions with Oscar escalation for unsafe ops."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any

from ecom_ops.escalation import EscalationReason, EscalationService, Severity, default_escalation
from ecom_ops.integrations.ssh import SSHClient, SSHResult, resolve_ssh_target
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.security import (
    SecurityError,
    is_critical_ssh_command,
    is_ssh_allowlisted,
    redact_secrets,
    validate_site,
)
from ecom_ops.telemetry import Telemetry, default_telemetry


@dataclass(frozen=True)
class SSHOpsResult:
    ok: bool
    result: SSHResult | None
    message: str
    escalated: bool = False
    ticket_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "escalated": self.escalated,
            "ticket_id": self.ticket_id,
            "result": None
            if self.result is None
            else {
                "command": self.result.command,
                "exit_code": self.result.exit_code,
                "stdout": self.result.stdout,
                "stderr": self.result.stderr,
                "host": self.result.host,
            },
        }


class SSHOpsService:
    def __init__(
        self,
        client: SSHClient | None = None,
        *,
        host: str | None = None,
        telemetry: Telemetry | None = None,
        escalation: EscalationService | None = None,
    ) -> None:
        self._custom_client = client is not None
        self._explicit_host = (host or "").strip() or None
        self.host = host or os.environ.get("SSH_HOST", "")
        self.client = client or SSHClient(host=self.host)
        self.telemetry = telemetry or default_telemetry
        self.escalation = escalation or default_escalation

    def _client_for(self, site: str) -> tuple[SSHClient, str]:
        if self._custom_client:
            return self.client, self.client.host or self.host
        target = resolve_ssh_target(site=site, host=self._explicit_host)
        eff_host = target.get("host") or self.host
        raw_port = str(target.get("port") or "22").strip()
        port_num = int(raw_port) if raw_port.isdigit() else None
        cli = SSHClient(
            host=eff_host,
            user=target.get("user") or None,
            port=port_num,
            identity_file=target.get("identity_file") or None,
            known_hosts=target.get("known_hosts") or None,
        )
        return cli, eff_host

    def run(
        self,
        command: str,
        *,
        site: str = "azom",
        actor: Actor | str | None = None,
    ) -> SSHOpsResult:
        site = validate_site(site)
        actor_obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
        cmd = " ".join((command or "").strip().split())
        active_client, active_host = self._client_for(site)

        try:
            if not cmd:
                raise SecurityError("Empty SSH command")

            # Code-edit / destructive always escalate to Oscar
            if is_critical_ssh_command(cmd) and not is_ssh_allowlisted(cmd):
                require_permission(actor_obj, Permission.SSH_READ)  # even viewers can request
                command_digest = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
                reason = (
                    EscalationReason.CODE_EDIT
                    if any(x in cmd for x in ("sed -i", "vim", "nano", "tee", "git "))
                    else EscalationReason.SSH_UNSAFE
                )
                ticket = self.escalation.escalate(
                    reason=reason,
                    summary="SSH command is outside the read-only allowlist and was blocked.",
                    details={
                        "command_sha256": command_digest,
                        "host": active_host,
                        "site": site,
                        "actor": actor_obj.name,
                    },
                    severity=Severity.CRITICAL,
                )
                self.telemetry.record(
                    action="ssh_escalated",
                    site=site,
                    unit_type="ssh_cmds",
                    meta={"command_sha256": command_digest, "ticket_id": ticket.id},
                )
                return SSHOpsResult(
                    ok=False,
                    result=SSHResult(
                        command=cmd,
                        exit_code=126,
                        stdout="",
                        stderr="escalated to Oscar",
                        host=active_host,
                        escalated=True,
                        ticket_id=ticket.id,
                    ),
                    message=f"Escalated to {ticket.assignee}",
                    escalated=True,
                    ticket_id=ticket.id,
                )

            require_permission(actor_obj, Permission.SSH_READ)
            result = active_client.run_safe(cmd)
            if result.escalated:
                command_digest = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
                ticket = self.escalation.escalate(
                    reason=EscalationReason.SSH_UNSAFE,
                    summary=f"SSH blocked/escalated (sha256:{command_digest[:12]})",
                    details={
                        "command_sha256": command_digest,
                        "command_preview": redact_secrets(cmd)[:80],
                        "host": active_host,
                        "site": site,
                    },
                )
                return SSHOpsResult(
                    ok=False,
                    result=result,
                    message="Command blocked; escalated to Oscar",
                    escalated=True,
                    ticket_id=ticket.id,
                )

            self.telemetry.record(
                action="ssh_run",
                site=site,
                unit_type="ssh_cmds",
                meta={
                    "command": cmd,
                    "exit_code": result.exit_code,
                    "actor": actor_obj.name,
                },
            )
            return SSHOpsResult(
                ok=result.ok,
                result=result,
                message="SSH command executed" if result.ok else "SSH command failed",
            )
        except AccessDenied as exc:
            ticket = self.escalation.escalate_critical(
                f"SSH denied for {actor_obj.name}",
                details={
                    "error": str(exc),
                    "command_sha256": hashlib.sha256(cmd.encode("utf-8")).hexdigest(),
                    "site": site,
                },
            )
            return SSHOpsResult(
                ok=False,
                result=None,
                message=str(exc),
                escalated=True,
                ticket_id=ticket.id,
            )
        except SecurityError as exc:
            return SSHOpsResult(ok=False, result=None, message=str(exc))

    def health(
        self,
        *,
        site: str = "azom",
        actor: str | None = None,
        commands: tuple[str, ...] | None = None,
    ) -> list[SSHOpsResult]:
        cmds = commands or ("uptime", "df -h", "free -m", "hostname")
        return [self.run(cmd, site=site, actor=actor) for cmd in cmds]


def run_ssh_command(
    command: str,
    *,
    site: str = "azom",
    actor: str | None = None,
    host: str | None = None,
) -> SSHOpsResult:
    return SSHOpsService(host=host).run(command, site=site, actor=actor)
