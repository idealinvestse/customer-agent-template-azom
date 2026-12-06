"""Order status update action (WooCommerce)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ecom_ops.escalation import EscalationService, default_escalation
from ecom_ops.integrations.woocommerce import WooCommerceClient, WooOrder, client_from_env
from ecom_ops.rbac import AccessDenied, Actor, Permission, require_permission, resolve_actor
from ecom_ops.security import SecurityError, validate_order_id, validate_order_status, validate_site
from ecom_ops.telemetry import Telemetry, default_telemetry


@dataclass(frozen=True)
class OrderStatusResult:
    ok: bool
    order: WooOrder | None
    previous_status: str | None
    new_status: str | None
    message: str
    escalated: bool = False
    ticket_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "order_id": self.order.id if self.order else None,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "message": self.message,
            "escalated": self.escalated,
            "ticket_id": self.ticket_id,
        }


class OrderStatusService:
    def __init__(
        self,
        woo: WooCommerceClient | None = None,
        *,
        telemetry: Telemetry | None = None,
        escalation: EscalationService | None = None,
    ) -> None:
        self._woo_injected = woo is not None
        self.woo = woo or client_from_env(use_mock=None)
        self.telemetry = telemetry or default_telemetry
        self.escalation = escalation or default_escalation

    def update(
        self,
        *,
        order_id: str | int,
        status: str,
        site: str = "azom",
        actor: Actor | str | None = None,
        note: str | None = None,
        domain: str | None = None,
    ) -> OrderStatusResult:
        from ecom_ops.order_context import woo_domain_from_market

        site = validate_site(site)
        actor_obj = actor if isinstance(actor, Actor) else resolve_actor(actor)
        eff_domain = domain or woo_domain_from_market(site)
        if not eff_domain and site.startswith(("azom-", "azom_")):
            cand = site[5:]
            if cand in {"se", "no", "dk", "fi"}:
                eff_domain = cand
        woo = self.woo
        if (domain or (eff_domain and not self._woo_injected)) and getattr(woo, "domain", None) != eff_domain:
            woo = client_from_env(use_mock=None, domain=eff_domain)

        try:
            require_permission(actor_obj, Permission.ORDER_STATUS_UPDATE)
            oid = validate_order_id(order_id)
            new_status = validate_order_status(status)

            current = woo.get_order(oid)
            if current.status == new_status:
                self.telemetry.record(
                    action="order_status_noop",
                    site=site,
                    meta={"order_id": oid, "status": new_status, "domain": eff_domain},
                )
                return OrderStatusResult(
                    ok=True,
                    order=current,
                    previous_status=current.status,
                    new_status=new_status,
                    message=f"Order {oid} already {new_status}",
                )

            updated = woo.update_order_status(oid, new_status)
            from ecom_ops.wp_ops.change_ledger import resolve_ledger_site_id, safe_record_change
            from ecom_ops.wp_ops.config import is_mock_mode

            safe_record_change(
                site_id=resolve_ledger_site_id(domain=eff_domain),
                environment="staging" if is_mock_mode() else "production",
                category="order",
                transport="woo_rest",
                actor=actor_obj.name,
                summary=f"Order {oid}: {current.status} → {updated.status}",
                target_ref=f"order:{oid}",
                before_data={"status": current.status},
                after_data={"status": updated.status},
                metadata={"order_id": oid, "domain": eff_domain or ""},
            )
            self.telemetry.record(
                action="order_status_update",
                site=site,
                meta={
                    "order_id": oid,
                    "from": current.status,
                    "to": new_status,
                    "actor": actor_obj.name,
                    "note": note,
                    "domain": eff_domain,
                },
            )
            return OrderStatusResult(
                ok=True,
                order=updated,
                previous_status=current.status,
                new_status=updated.status,
                message=f"Order {oid}: {current.status} -> {updated.status}",
            )
        except AccessDenied as exc:
            ticket = self.escalation.escalate_critical(
                f"Order status denied for {actor_obj.name}",
                details={"order_id": str(order_id), "error": str(exc), "site": site},
            )
            return OrderStatusResult(
                ok=False,
                order=None,
                previous_status=None,
                new_status=None,
                message=str(exc),
                escalated=True,
                ticket_id=ticket.id,
            )
        except SecurityError as exc:
            return OrderStatusResult(
                ok=False,
                order=None,
                previous_status=None,
                new_status=None,
                message=str(exc),
            )
        except Exception as exc:  # network / API
            ticket = self.escalation.escalate_critical(
                f"Order status failed for order {order_id}",
                details={"error": str(exc), "site": site},
            )
            return OrderStatusResult(
                ok=False,
                order=None,
                previous_status=None,
                new_status=None,
                message=f"Failed: {exc}",
                escalated=True,
                ticket_id=ticket.id,
            )


def update_order_status(
    order_id: str | int,
    status: str,
    *,
    site: str = "azom",
    actor: str | None = None,
) -> OrderStatusResult:
    return OrderStatusService().update(
        order_id=order_id, status=status, site=site, actor=actor
    )
