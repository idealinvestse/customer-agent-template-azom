"""4-stage WordPress Staging Mirror & Production Promotion Engine.

Enforces the fail-closed lifecycle:
    Sandbox (wr-*) -> Paired Staging Mirror -> Human Sign-Off -> Production Promotion

All HTTP traffic stays strictly inside ``ecom_ops.integrations`` (Bridge, WP REST,
WooCommerce REST). Staging mirrors use isolated credentials and safety verification
(``GET /azom-ops/v1/staging/safety``) so production secrets and hosts are never mixed.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ecom_ops import clock as wall_clock
from ecom_ops.audit import log_action
from ecom_ops.integrations.wp.bridge_client import (
    BridgeError,
    BridgeHostMismatch,
    WpBridgeClient,
    bridge_client_for_site,
    bridge_enabled,
    bridge_secret_env_name,
    resolve_bridge_secret,
)
from ecom_ops.rbac import AccessDenied, Permission, require_permission, resolve_actor
from ecom_ops.runtime_env import (
    allow_prod_page_publish,
    env_flag,
    staging_deploy_enabled,
    staging_first_required,
    staging_safety_required,
)
from ecom_ops.security import transliterate_nordic_slug
from ecom_ops.wp_ops.change_ledger import ChangeLedger, record_high_risk_pre_backup
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.deploy_orchestrator import DeployOrchestrator, live_deploy_enabled
from ecom_ops.wp_ops.file_policy import is_safe_pure_css_file
from ecom_ops.wp_ops.html_sanitize import sanitize_page_draft_html
from ecom_ops.wp_ops.locks import LockTimeout
from ecom_ops.wp_ops.models import (
    Site,
    WpOpsResult,
    fail_result,
    ok_result,
    resolve_site_canary_paths,
)
from ecom_ops.wp_ops.pii import contains_real_pii
from ecom_ops.wp_ops.registry import (
    load_sites,
    paired_production_site,
    paired_staging_site,
    site_by_id,
)
from ecom_ops.wp_ops.review.plans import ReviewPlans
from ecom_ops.wp_ops.review.preview_coordinator import _load_page_draft, _load_product_edits
from ecom_ops.wp_ops.review.store import (
    _SANDBOX_ONLY_FILES,
    _STAGING_TTL,
    _TERMINAL,
    _diff_ops,
    check_staging_approval,
    effective_expires_at,
    public_plan,
)
from ecom_ops.wp_ops.review.workspace_io import ReviewError, workspace_root, write_manifest

_PRICE_NUM_RE = re.compile(r"\d+(?:[.,]\d{1,2})?")
_ALLOWED_PAGE_STATUSES = frozenset({"draft", "publish", "private"})
_PROMOTION_LOCK_TIMEOUT_S = 120.0
_PARTIAL_BLOCKED = "blocked"
_LOG = logging.getLogger(__name__)
_PARTIAL_RESOLVED = "resolved"
_EXEC_LOCKS: dict[str, threading.Lock] = {}
_EXEC_LOCK_GUARD = threading.Lock()


def _exec_lock(key: str) -> threading.Lock:
    with _EXEC_LOCK_GUARD:
        lock = _EXEC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _EXEC_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _hold_promotion_locks(*keys: str) -> Iterator[None]:
    """Acquire outer promotion execution locks in deterministic order (never nests inside PlanStore locks)."""
    ordered = sorted({k for k in keys if k})
    acquired: list[threading.Lock] = []
    deadline = time.monotonic() + _PROMOTION_LOCK_TIMEOUT_S
    try:
        for key in ordered:
            lock = _exec_lock(key)
            if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise LockTimeout()
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()


def _lock_timeout_guard(fn: Callable[..., WpOpsResult]) -> Callable[..., WpOpsResult]:
    """Turn a busy-lock ``LockTimeout`` into a classified (``unavailable``) failed result."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> WpOpsResult:
        try:
            return fn(*args, **kwargs)
        except LockTimeout as exc:
            return fail_result("LockTimeout", exc.message, executed=False, error_kind=exc.error_class)

    return wrapper


def _attach_partial_state(
    res: WpOpsResult,
    applied_change_ids: list[str],
    *,
    live_calls: bool,
) -> WpOpsResult:
    data = dict(res.data or {})
    data["partial_applied_change_ids"] = list(applied_change_ids)
    if applied_change_ids:
        data["executed"] = True
        data["applied_change_ids"] = list(applied_change_ids)
    if live_calls:
        data["live_calls"] = True
    return WpOpsResult(False, res.message, data)


def _promotion_partial_block(plan: dict[str, Any], *, plan_id: str, site_id: str) -> WpOpsResult | None:
    """Fail closed while a ``promotion_partial`` marker exists that no human resolved.

    Any unknown, malformed or legacy marker value counts as blocked.
    """
    if "promotion_partial" not in plan or plan.get("promotion_partial") is None:
        return None
    marker = plan.get("promotion_partial")
    if isinstance(marker, dict) and marker.get("state") == _PARTIAL_RESOLVED:
        return None
    return fail_result(
        "PromotionPartialBlocked",
        "Planen har en delvis genomförd produktionspromovering. Jonatan eller Oscar måste granska "
        "produktionssajten och lösa spärren manuellt innan ny promovering.",
        executed=False,
        plan_id=plan_id,
        site_id=site_id,
        promotion_partial=True,
    )


def _normalize_price(raw: Any) -> str:
    text = str(raw or "").strip().replace(" ", "").replace("\u00a0", "")
    match = _PRICE_NUM_RE.search(text)
    if not match:
        return ""
    return match.group(0).replace(",", ".")


def _extract_woo_product_updates(raw_edits: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize ``work/product_edits.json`` into a list of WooCommerce update specs."""
    rows: list[dict[str, Any]] = []
    if isinstance(raw_edits.get("products"), list):
        candidates = [item for item in raw_edits["products"] if isinstance(item, dict)]
    else:
        candidates = [raw_edits]
    for item in candidates:
        fields: dict[str, Any] = {}
        if item.get("name") is not None:
            fields["name"] = str(item["name"])
        elif item.get("title") is not None:
            fields["name"] = str(item["title"])
        if item.get("description") is not None:
            fields["description"] = str(item["description"])
        if item.get("short_description") is not None:
            fields["short_description"] = str(item["short_description"])
        if item.get("regular_price") is not None:
            norm = _normalize_price(item["regular_price"])
            if norm:
                fields["regular_price"] = norm
        elif item.get("price") is not None:
            norm = _normalize_price(item["price"])
            if norm:
                fields["regular_price"] = norm
        if item.get("stock_quantity") is not None:
            raw_qty = item["stock_quantity"]
            if isinstance(raw_qty, bool):
                raise ValueError("stock_quantity must be an integer")
            qty = int(raw_qty)
            if qty < 0 or qty > 999999:
                raise ValueError("stock_quantity out of range")
            fields["stock_quantity"] = qty
        if item.get("stock_status") is not None:
            fields["stock_status"] = str(item["stock_status"])
        if item.get("status") is not None:
            fields["status"] = str(item["status"])
        if item.get("slug") is not None:
            fields["slug"] = str(item["slug"])
        if not fields:
            continue
        rows.append(
            {
                "product_id": item.get("product_id"),
                "product_path": str(item.get("product_path") or ""),
                "fields": fields,
            }
        )
    return rows


def _validate_product_edits(
    raw_edits: dict[str, Any],
) -> tuple[list[dict[str, Any]] | None, WpOpsResult | None]:
    """Validate PII and parse WooCommerce product updates before any remote mutation."""
    if contains_real_pii(raw_edits):
        return None, fail_result(
            "RealPiiRefused",
            "Produktändringarna innehåller riktig kunddata/PII och nekas.",
            executed=False,
        )
    try:
        specs = _extract_woo_product_updates(raw_edits)
    except (ValueError, TypeError):
        return None, fail_result(
            "InvalidProductEdits",
            "product_edits.json innehåller ogiltiga fältvärden (t.ex. stock_quantity måste vara ett heltal).",
            executed=False,
        )
    if not specs:
        return None, fail_result(
            "InvalidProductEdits",
            "product_edits.json innehåller inga tillåtna WooCommerce-fält.",
            executed=False,
        )
    return specs, None


def _prepare_sanitized_page_draft(
    draft: dict[str, Any], target_site: Site
) -> tuple[dict[str, str] | None, WpOpsResult | None]:
    """Validate, sanitize HTML/CSS, and verify zero real PII for ``work/page_draft.json``."""
    from ecom_ops.integrations.wp_live_preview import _STATIC_ASSET_HOSTS, _allowed_site_hosts

    title = " ".join(str(draft.get("title") or "").split()).strip()[:200]
    slug = transliterate_nordic_slug(
        str(draft.get("slug") or ""),
        max_len=199,
        allow_slash=True,
        allow_underscore=True,
    )
    raw_body = str(draft.get("body_html") or "")
    page_css = str(draft.get("page_css") or "")
    page_template = str(draft.get("page_template") or "").strip()[:120]
    synthetic_ctx = (
        draft.get("synthetic_context") if isinstance(draft.get("synthetic_context"), dict) else {}
    )

    if not title or not raw_body.strip():
        return None, fail_result(
            "InvalidDraft",
            "page_draft.json saknar titel eller innehåll.",
            executed=False,
        )
    if page_css.strip() and not is_safe_pure_css_file("page-draft.css", page_css):
        return None, fail_result(
            "UnsafeCssRefused",
            "page_css innehåller otillåten CSS.",
            executed=False,
        )

    parsed_site = urlparse(str(target_site.canonical_url or ""))
    site_host = (parsed_site.hostname or "").strip().lower().rstrip(".")
    allowed_hosts = (
        (_allowed_site_hosts(site_host) | _STATIC_ASSET_HOSTS)
        if site_host
        else _STATIC_ASSET_HOSTS
    )
    sanitized_body = sanitize_page_draft_html(raw_body, allowed_hosts=allowed_hosts)
    if not sanitized_body.strip():
        return None, fail_result("InvalidDraft", "Sanerat sidutkast är tomt.", executed=False)

    if any(
        contains_real_pii(field)
        for field in (title, raw_body, sanitized_body, page_css, synthetic_ctx)
    ):
        return None, fail_result(
            "RealPiiRefused",
            "Sidutkastet innehåller riktig kunddata/PII och nekas.",
            executed=False,
        )

    safe_css = re.sub(r"</style", r"<\/style", page_css.strip(), flags=re.IGNORECASE)
    style_block = f"<style>\n{safe_css}\n</style>\n" if safe_css else ""
    gutenberg_html = f"<!-- wp:html -->\n{style_block}{sanitized_body}\n<!-- /wp:html -->"
    gutenberg_body_only = f"<!-- wp:html -->\n{sanitized_body}\n<!-- /wp:html -->"
    return {
        "title": title,
        "slug": slug,
        "page_css": page_css.strip(),
        "page_template": page_template,
        "sanitized_body": sanitized_body,
        "gutenberg_html": gutenberg_html,
        "gutenberg_body_only": gutenberg_body_only,
    }, None


def _compute_manifest_parity(
    prod_manifest: dict[str, Any], staging_manifest: dict[str, Any]
) -> dict[str, Any]:
    prod_files = prod_manifest.get("files") if isinstance(prod_manifest.get("files"), dict) else {}
    stg_files = (
        staging_manifest.get("files") if isinstance(staging_manifest.get("files"), dict) else {}
    )
    prod_keys = set(prod_files.keys())
    stg_keys = set(stg_files.keys())
    only_in_prod = sorted(prod_keys - stg_keys)
    only_in_stg = sorted(stg_keys - prod_keys)
    changed = sorted(k for k in (prod_keys & stg_keys) if prod_files[k] != stg_files[k])
    return {
        "in_sync": not (only_in_prod or only_in_stg or changed),
        "prod_count": len(prod_files),
        "staging_count": len(stg_files),
        "only_in_production": only_in_prod,
        "only_in_staging": only_in_stg,
        "changed_files": changed,
        "truncated": bool(prod_manifest.get("truncated") or staging_manifest.get("truncated")),
    }


def _staging_unprovisioned_details(
    staging_site: Site,
) -> tuple[str, list[str], list[str], str]:
    """Return ``(reason, missing_env, missing_flags, swedish_message)`` for an unprovisioned mirror."""
    expected_env = bridge_secret_env_name(staging_site.id)
    stg_url = str(staging_site.canonical_url or "").strip()
    target_label = f"{staging_site.id} ({stg_url})" if stg_url else staging_site.id
    _sec_name, sec_val = resolve_bridge_secret(staging_site)
    missing_env = [expected_env] if len(sec_val) < 32 else []
    if not bridge_enabled():
        return (
            "bridge_disabled",
            missing_env,
            ["AZOM_WP_BRIDGE_ENABLED"],
            (
                f"Staging-kopian {target_label} är inte provisionerad för live-deploy: "
                "Companion Bridge är avstängd (kräver AZOM_WP_BRIDGE_ENABLED=1"
                + (f" och {expected_env}" if missing_env else "")
                + " i servermiljön)."
            ),
        )
    return (
        f"missing_staging_bridge_secret:{expected_env}",
        missing_env or [expected_env],
        [],
        (
            f"Staging-kopian {target_label} är inte provisionerad för live-deploy: "
            f"Bridge-hemlighet {expected_env} (>= 32 tecken) saknas i serverns .env "
            "(och kontrollera att DNS/TLS + azom-staging-guard är uppsatta)."
        ),
    )


class StagingPromotionService:
    """Orchestrates Staging Mirror status, deploy, human review sign-off, and prod promotion."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        bridge_factory: Callable[[Site], Any] | None = None,
        deploy_transport_factory: Callable[[Site], Any] | None = None,
        wp_client_factory: Callable[[Site], Any] | None = None,
        woo_client_factory: Callable[[Site], Any] | None = None,
        files_factory: Callable[[Site], Any] | None = None,
    ) -> None:
        self.data_dir = data_dir_path(data_dir)
        self.registry_path = registry_path
        self.clock = clock or (lambda: wall_clock.now())
        self.bridge_factory = bridge_factory
        self.deploy_transport_factory = deploy_transport_factory
        self.wp_client_factory = wp_client_factory
        self.woo_client_factory = woo_client_factory
        self.files_factory = files_factory
        self.plans = ReviewPlans(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
            transport_factory=self.files_factory,
        )
        self.orchestrator = DeployOrchestrator(
            data_dir=self.data_dir,
            registry_path=self.registry_path,
            clock=self.clock,
        )
        self.ledger = ChangeLedger(data_dir=self.data_dir)

    def _now(self) -> datetime:
        current = self.clock()
        return current.replace(tzinfo=UTC) if current.tzinfo is None else current

    def _fail_partial(
        self,
        site_id: str,
        plan_id: str,
        res: WpOpsResult,
        change_ids: list[str],
        *,
        live_calls: bool,
        actor: str,
        locked_plan: dict[str, Any] | None = None,
    ) -> WpOpsResult:
        """Fail a promotion; persist ``promotion_partial`` when production was already written."""
        failed = _attach_partial_state(res, change_ids, live_calls=live_calls)
        data = dict(failed.data or {})
        if not (change_ids or data.get("executed") is True):
            return failed
        marker = {
            "state": _PARTIAL_BLOCKED,
            "error_class": str(data.get("error_class") or "PromotionFailed"),
            "change_ids": list(change_ids),
            "failed_at": self._now().isoformat(),
            "failed_by": actor,
        }
        persisted = True
        try:
            if locked_plan is not None:
                self._store_partial(site_id, plan_id, locked_plan, marker)
            else:
                with self.plans._locks(site_id, plan_id):
                    plan = self.plans._row(site_id, plan_id)
                    if plan is None:
                        persisted = False
                    else:
                        self._store_partial(site_id, plan_id, plan, marker)
        except (OSError, ValueError, ReviewError):
            persisted = False
        data.update(promotion_partial=True, partial_persisted=persisted, partial_change_ids=list(change_ids))
        log_action(
            actor=actor,
            action="wp_production_promote",
            target="wp_sites",
            target_id=site_id,
            success=False,
            details={
                "plan_id": plan_id,
                "error_class": marker["error_class"],
                "promotion_partial": True,
                "change_ids": list(change_ids),
            },
        )
        message = (
            f"{failed.message} Produktionen är delvis ändrad — planen är spärrad tills människa har "
            "granskat och löst den."
        )
        return WpOpsResult(False, message, data)

    def _store_partial(self, site_id: str, plan_id: str, plan: dict[str, Any], marker: dict[str, Any]) -> None:
        plan["promotion_partial"] = marker
        self.plans._replace(plan)
        write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

    def resolve_promotion_partial(
        self, site_id: str, plan_id: str, *, actor: str, note: str
    ) -> WpOpsResult:
        """Human-only (Oscar, ``WP_OPS_ADMIN``) release of a ``promotion_partial`` block."""
        human, denied = self._require_human_reviewer(
            actor,
            action="wp_promotion_partial_resolve",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=True,
        )
        if denied is not None or human is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)
        clean_note = str(note or "").strip()
        if not clean_note:
            return fail_result(
                "NoteRequired",
                "En notering om hur produktionen kontrollerats krävs för att lösa spärren.",
                executed=False,
            )
        with self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            marker = plan.get("promotion_partial")
            if marker is None or (isinstance(marker, dict) and marker.get("state") == _PARTIAL_RESOLVED):
                return fail_result(
                    "NoPartialPromotion", "Planen har ingen aktiv promoteringsspärr.", executed=False
                )
            resolved = dict(marker) if isinstance(marker, dict) else {}
            resolved.update(
                state=_PARTIAL_RESOLVED,
                resolved_by=human,
                resolved_at=self._now().isoformat(),
                resolution_note=clean_note[:500],
            )
            self._store_partial(site_id, plan_id, plan, resolved)
        log_action(
            actor=human,
            action="wp_promotion_partial_resolve",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={"plan_id": plan_id},
        )
        return ok_result("Promoteringsspärren är löst av människa.", plan_id=plan_id, site_id=site_id)

    def _require(self, actor: str, *perms: Permission, action: str) -> WpOpsResult | None:
        try:
            resolved = resolve_actor(actor)
            for perm in perms:
                require_permission(resolved, perm)
        except AccessDenied as exc:
            log_action(
                actor=actor,
                action=action,
                target="wp_sites",
                target_id=None,
                success=False,
                details={"error_class": "AccessDenied"},
            )
            return fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        return None

    def _require_human_reviewer(
        self,
        actor: str,
        *,
        action: str,
        site_id: str,
        plan_id: str,
        require_admin: bool = False,
    ) -> tuple[str | None, WpOpsResult | None]:
        """Enforce non-empty human reviewer (never blank, never ``agent``, never ``operator``)."""
        clean_actor = str(actor or "").strip()
        if not clean_actor:
            log_action(
                actor="agent",
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={
                    "plan_id": plan_id,
                    "error_class": "AgentCannotSelfApproveStaging",
                    "reason": "empty_actor",
                },
            )
            return None, fail_result(
                "AgentCannotSelfApproveStaging",
                "Tom eller saknad aktör kan aldrig godkänna eller avvisa staging-granskning — Jonatan eller Oscar måste granska manuellt.",
                executed=False,
                plan_id=plan_id,
                site_id=site_id,
            )
        try:
            resolved = resolve_actor(clean_actor)
        except AccessDenied as exc:
            log_action(
                actor=clean_actor,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AccessDenied"},
            )
            return None, fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        if resolved.name.strip().lower() == "agent" or resolved.role.strip().lower() == "operator":
            log_action(
                actor=resolved.name,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AgentCannotSelfApproveStaging"},
            )
            return None, fail_result(
                "AgentCannotSelfApproveStaging",
                "Agenten kan aldrig godkänna eller avvisa mänsklig staging-granskning — Jonatan eller Oscar måste granska manuellt.",
                executed=False,
                plan_id=plan_id,
                site_id=site_id,
            )
        try:
            require_permission(resolved, Permission.WP_OPS_READ)
            if require_admin:
                require_permission(resolved, Permission.WP_OPS_ADMIN)
        except AccessDenied as exc:
            log_action(
                actor=resolved.name,
                action=action,
                target="wp_sites",
                target_id=site_id,
                success=False,
                details={"plan_id": plan_id, "error_class": "AccessDenied"},
            )
            return None, fail_result("AccessDenied", str(exc) or "Saknar behörighet.", executed=False)
        return resolved.name, None

    def _resolve_pair(self, site_id: str) -> tuple[Site | None, Site | None, Site | None, WpOpsResult | None]:
        try:
            sites = load_sites(self.registry_path, data_dir=self.data_dir)
        except ValueError as exc:
            return None, None, None, fail_result("ConfigInvalid", str(exc), executed=False)
        site = site_by_id(sites, site_id)
        if site is None:
            return None, None, None, fail_result("UnknownSite", "Okänd webbplats.", executed=False, site_id=site_id)
        if site.environment == "production":
            return site, site, paired_staging_site(sites, site.id), None
        return site, paired_production_site(sites, site.id), site, None

    def _bridge_for(self, site: Site, override: Any = None) -> WpBridgeClient | None:
        if override is not None:
            return override
        if self.bridge_factory is not None:
            return self.bridge_factory(site)
        if is_mock_mode() or bridge_enabled():
            return bridge_client_for_site(site)
        return None

    def _deploy_transport_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            return override
        if self.deploy_transport_factory is not None:
            return self.deploy_transport_factory(site)
        return None

    def _wp_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            return override
        if self.wp_client_factory is not None:
            return self.wp_client_factory(site)
        if is_mock_mode():
            from ecom_ops.integrations import wp_client_from_env

            return wp_client_from_env(base_url=str(site.canonical_url), use_mock=True)
        from ecom_ops.integrations.wp.component_reads import wp_client_for_site

        return wp_client_for_site(site, fallback_to_env=(site.environment != "staging"))

    def _woo_for(self, site: Site, override: Any = None) -> Any:
        if override is not None:
            return override
        if self.woo_client_factory is not None:
            return self.woo_client_factory(site)
        from ecom_ops.integrations.wp.component_reads import woo_client_for_site

        return woo_client_for_site(
            site,
            use_mock=is_mock_mode(),
            fallback_to_env=(site.environment != "staging"),
        )

    def _resolve_product_id(self, woo: Any, spec: dict[str, Any]) -> str:
        pid = spec.get("product_id")
        if pid is not None and str(pid).strip():
            return str(pid).strip()
        path = str(spec.get("product_path") or "").strip().strip("/")
        slug = path.rsplit("/", 1)[-1] if path else ""
        if slug:
            try:
                rows = woo.list_products(per_page=20, slug=slug)
            except TypeError:
                rows = woo.list_products(per_page=20, search=slug)
            for prod in rows:
                if isinstance(prod, dict) and str(prod.get("slug") or "").lower() == slug.lower():
                    return str(prod.get("id") or "")
        return ""

    def _apply_page_draft(
        self,
        *,
        target_site: Site,
        plan_id: str,
        plan_site_id: str,
        draft_data: dict[str, str],
        status: str,
        actor: str,
        existing_page_id: int | None,
        allow_prod_publish_flag: bool,
        category: str,
        parent_change_id: str | None,
        bridge_client: WpBridgeClient | None,
        wp_client: Any,
    ) -> tuple[dict[str, Any] | None, WpOpsResult | None]:
        req_id = f"pg-{uuid.uuid4().hex[:10]}"
        if bridge_client is not None:
            try:
                res = bridge_client.pages_upsert(
                    slug=draft_data["slug"],
                    title=draft_data["title"],
                    content=draft_data["gutenberg_body_only"],
                    page_css=draft_data["page_css"],
                    status=status,
                    page_id=existing_page_id,
                    page_template=draft_data["page_template"],
                    allow_prod_publish=allow_prod_publish_flag,
                    dry_run=False,
                    change_id=req_id,
                )
            except BridgeHostMismatch as exc:
                return None, fail_result(
                    "BridgeHostMismatch",
                    str(exc)[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            except BridgeError as exc:
                return None, fail_result(
                    exc.error_code or "BridgePageUpsertFailed",
                    str(exc)[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            except Exception as exc:
                return None, fail_result(
                    "BridgePageUpsertFailed",
                    f"Kunde inte skapa/uppdatera sida via Bridge: {type(exc).__name__}",
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            if not isinstance(res, dict) or not res.get("ok"):
                return None, fail_result(
                    str((res or {}).get("error_code") or "BridgePageUpsertFailed"),
                    str((res or {}).get("error") or "Bridge page upsert misslyckades.")[:180],
                    executed=False,
                    live_calls=bridge_client.is_live,
                )
            page_id = int(res.get("page_id") or existing_page_id or 0)
            if "created" in res:
                created_flag = bool(res["created"])
            else:
                created_flag = str(res.get("action") or "").strip().lower() == "create"
            before_obj = res.get("before") if isinstance(res.get("before"), dict) else None
            page_url = str(res.get("url") or f"{target_site.canonical_url.rstrip('/')}/{res.get('slug') or draft_data['slug']}/")
            edit_url = str(
                res.get("edit_url")
                or (f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit" if page_id else "")
            )
            page_info = {
                "id": page_id,
                "slug": str(res.get("slug") or draft_data["slug"]),
                "title": str(res.get("title") or draft_data["title"]),
                "content": draft_data["gutenberg_body_only"],
                "page_css": draft_data["page_css"],
                "page_template": draft_data["page_template"],
                "status": str(res.get("status") or status),
                "url": page_url,
                "link": page_url,
                "edit_url": edit_url,
                "transport": "bridge",
                "canary_ok": bool(res.get("canary_ok", True)),
                "canary_results": list(res.get("canary_results") or []),
                "live_calls": bool(bridge_client.is_live),
            }
            if created_flag:
                before_data: dict[str, Any] = {
                    "exists": False,
                    "id": page_id,
                    "before_sha256": str(res.get("before_sha256") or ""),
                }
            else:
                before_data = {
                    "exists": True,
                    "id": int(
                        (before_obj or {}).get("page_id")
                        or (before_obj or {}).get("id")
                        or existing_page_id
                        or page_id
                    ),
                    "before_sha256": str(res.get("before_sha256") or ""),
                }
                if before_obj is not None:
                    before_data.update(
                        {
                            "slug": str(before_obj.get("slug") or before_obj.get("post_name") or ""),
                            "title": str(before_obj.get("title") or before_obj.get("post_title") or ""),
                            "content": str(
                                before_obj.get("content")
                                if before_obj.get("content") is not None
                                else (before_obj.get("post_content") or "")
                            ),
                            "status": str(
                                before_obj.get("status") or before_obj.get("post_status") or "draft"
                            ),
                            "page_css": str(before_obj.get("page_css") or ""),
                            "page_template": str(before_obj.get("page_template") or ""),
                        }
                    )
            change_row = self.ledger.record_change(
                site_id=target_site.id,
                environment=target_site.environment,
                category=category,
                transport="bridge",
                actor=actor,
                summary=f"Sida '{page_info['title']}' ({page_info['status']}) på {target_site.id}",
                target_ref=f"{category}:{page_id}",
                before_data=before_data,
                after_data=dict(page_info),
                parent_change_id=parent_change_id,
                metadata={
                    "plan_id": plan_id,
                    "plan_site_id": plan_site_id,
                    "item_id": str(page_id),
                    "slug": page_info["slug"],
                    "status": page_info["status"],
                },
            )
            page_info["change_id"] = str(change_row["change_id"])
            return page_info, None

        # Fallback: WordPress REST client
        wp = self._wp_for(target_site, override=wp_client)
        if wp is None:
            return None, fail_result(
                "WpClientUnavailable",
                f"Ingen WordPress-klient (Bridge eller {target_site.secret_ref}) tillgänglig för {target_site.id}.",
                executed=False,
            )
        live_calls = not is_mock_mode()
        rest_before: dict[str, Any] = {"exists": False}
        try:
            if existing_page_id and existing_page_id > 0:
                prev_page: Any = None
                if hasattr(wp, "get_page"):
                    try:
                        prev_page = wp.get_page(existing_page_id, context="edit")
                    except TypeError:
                        prev_page = wp.get_page(existing_page_id)
                    except Exception:
                        prev_page = None
                if prev_page is not None:
                    def _pget(obj: Any, attr: str, default: str = "") -> str:
                        val = obj.get(attr, default) if isinstance(obj, dict) else getattr(obj, attr, default)
                        if isinstance(val, dict):
                            return str(val.get("raw") if val.get("raw") is not None else val.get("rendered", default))
                        return str(val if val is not None else default)

                    rest_before = {
                        "exists": True,
                        "id": existing_page_id,
                        "slug": _pget(prev_page, "slug"),
                        "title": _pget(prev_page, "title"),
                        "content": _pget(prev_page, "content"),
                        "status": _pget(prev_page, "status", "draft"),
                        "page_template": _pget(prev_page, "template") or _pget(prev_page, "page_template"),
                    }
                else:
                    rest_before = {"exists": True, "id": existing_page_id}
                updated = wp.update_page(
                    existing_page_id,
                    title=draft_data["title"],
                    content=draft_data["gutenberg_html"],
                    slug=draft_data["slug"] or None,
                    status=status,
                    page_template=draft_data["page_template"] or None,
                    max_content_len=131_072,
                )
                page_id = int(updated.id)
                res_slug = draft_data["slug"] or f"page-{page_id}"
                page_url = str(updated.link or f"{target_site.canonical_url.rstrip('/')}/{res_slug}/")
                edit_url = f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit"
                created_flag = False
            else:
                created = wp.create_page(
                    title=draft_data["title"],
                    content=draft_data["gutenberg_html"],
                    slug=draft_data["slug"],
                    status="draft",
                )
                page_id = int(created.get("id") or 0)
                res_slug = str(created.get("slug") or draft_data["slug"])
                page_url = str(created.get("link") or f"{target_site.canonical_url.rstrip('/')}/{res_slug}/")
                edit_url = str(
                    created.get("edit_url")
                    or f"{target_site.canonical_url.rstrip('/')}/wp-admin/post.php?post={page_id}&action=edit"
                )
                if (status != "draft" or draft_data["page_template"]) and page_id > 0:
                    updated = wp.update_page(
                        page_id,
                        status=status if status != "draft" else None,
                        page_template=draft_data["page_template"] or None,
                    )
                    if getattr(updated, "link", ""):
                        page_url = str(updated.link)
                created_flag = True
                rest_before = {"exists": False, "id": page_id}
        except Exception as exc:
            return None, fail_result(
                "PageUpsertFailed",
                f"Kunde inte skapa/uppdatera sida via WordPress REST: {type(exc).__name__}",
                executed=False,
                live_calls=live_calls,
            )

        page_info = {
            "id": page_id,
            "slug": res_slug,
            "title": draft_data["title"],
            "content": draft_data["gutenberg_html"],
            "page_template": draft_data["page_template"],
            "status": status,
            "url": page_url,
            "link": page_url,
            "edit_url": edit_url,
            "transport": "wp_rest",
            "canary_ok": True,
            "canary_results": [],
            "live_calls": live_calls,
        }
        change_row = self.ledger.record_change(
            site_id=target_site.id,
            environment=target_site.environment,
            category=category,
            transport="wp_rest",
            actor=actor,
            summary=f"Sida '{page_info['title']}' ({status}) på {target_site.id}",
            target_ref=f"{category}:{page_id}",
            before_data=rest_before,
            after_data=dict(page_info),
            parent_change_id=parent_change_id,
            metadata={
                "plan_id": plan_id,
                "plan_site_id": plan_site_id,
                "item_id": str(page_id),
                "slug": res_slug,
                "status": status,
            },
        )
        page_info["change_id"] = str(change_row["change_id"])
        return page_info, None

    def _apply_product_edits(
        self,
        *,
        target_site: Site,
        plan_id: str,
        plan_site_id: str,
        raw_edits: dict[str, Any],
        actor: str,
        category: str,
        parent_change_id: str | None,
        woo_client: Any,
        specs: list[dict[str, Any]] | None = None,
        resolved_woo: Any = None,
    ) -> tuple[list[dict[str, Any]], WpOpsResult | None]:
        if specs is None:
            specs, val_err = _validate_product_edits(raw_edits)
            if val_err is not None or specs is None:
                return [], val_err or fail_result(
                    "InvalidProductEdits",
                    "product_edits.json innehåller inga tillåtna WooCommerce-fält.",
                    executed=False,
                )
        woo = resolved_woo if resolved_woo is not None else self._woo_for(target_site, override=woo_client)
        if woo is None:
            return [], fail_result(
                "StagingWooCredentialsMissing" if target_site.environment == "staging" else "WooCredentialsMissing",
                f"WooCommerce-klient saknar isolerade nycklar för {target_site.id} (WOO_SECRET_*).",
                executed=False,
                site_id=target_site.id,
            )
        live_calls = not is_mock_mode()
        applied_rows: list[dict[str, Any]] = []
        for spec in specs:
            pid = self._resolve_product_id(woo, spec)
            if not pid:
                return applied_rows, fail_result(
                    "ProductNotFound",
                    f"Kunde inte hitta produkt-ID för {spec.get('product_path') or 'produktändring'}.",
                    executed=bool(applied_rows),
                    live_calls=live_calls,
                )
            try:
                before_prod = woo.get_product(pid)
                after_prod = woo.update_product(pid, spec["fields"])
            except Exception as exc:
                return applied_rows, fail_result(
                    "ProductUpdateFailed",
                    f"WooCommerce-produktuppdatering misslyckades: {type(exc).__name__}",
                    executed=bool(applied_rows),
                    live_calls=live_calls,
                )
            before_subset = {
                k: before_prod.get(k) for k in spec["fields"] if isinstance(before_prod, dict)
            }
            after_subset = {
                k: after_prod.get(k) for k in spec["fields"] if isinstance(after_prod, dict)
            }
            change_row = self.ledger.record_change(
                site_id=target_site.id,
                environment=target_site.environment,
                category=category,
                transport="woo_rest",
                actor=actor,
                summary=f"Produkt #{pid} uppdaterad på {target_site.id} ({', '.join(sorted(spec['fields']))})",
                target_ref=f"product:{pid}",
                before_data={"id": pid, **before_subset},
                after_data={"id": pid, **after_subset},
                parent_change_id=parent_change_id,
                metadata={
                    "plan_id": plan_id,
                    "plan_site_id": plan_site_id,
                    "product_id": pid,
                    "fields": sorted(spec["fields"].keys()),
                },
            )
            applied_rows.append(
                {
                    "product_id": pid,
                    "change_id": str(change_row["change_id"]),
                    "fields": sorted(spec["fields"].keys()),
                    "live_calls": live_calls,
                }
            )
        return applied_rows, None

    # ------------------------------------------------------------------ #
    # Public 4-Stage API
    # ------------------------------------------------------------------ #

    def staging_preflight(
        self,
        site_id: str,
        *,
        bridge_client: WpBridgeClient | None = None,
    ) -> dict[str, Any]:
        """Zero-HTTP deterministic local readiness check for bot/dashboard staging push buttons."""
        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            err_cls = str((err.data or {}).get("error_class") or "UnknownSite") if err else "UnknownSite"
            return {
                "can_push": False,
                "site_id": str(site_id or ""),
                "paired": False,
                "production_site_id": "",
                "staging_site_id": "",
                "staging_url": "",
                "mock_mode": is_mock_mode(),
                "staging_deploy_enabled": staging_deploy_enabled(),
                "staging_bridge_configured": False,
                "staging_mirror_state": "unknown",
                "unprovisioned_reason": "",
                "missing_flags": [],
                "missing_env": [],
                "blocker_code": err_cls,
                "summary_sv": str(err.message if err else "Okänd webbplats."),
            }

        mock_mode = is_mock_mode()
        deploy_kill = env_flag("AZOM_WP_DEPLOY_KILL")
        stg_deploy_on = staging_deploy_enabled()
        safety_req = staging_safety_required()
        target_staging = site if site.environment == "staging" else staging_site
        paired = bool(prod_site is not None and staging_site is not None)
        stg_bc = (
            self._bridge_for(target_staging, override=bridge_client)
            if target_staging is not None
            else None
        )
        staging_bridge_configured = bool(stg_bc is not None and (mock_mode or stg_bc.is_live))

        missing_flags: list[str] = []
        missing_env: list[str] = []
        unprovisioned_reason = ""
        blocker_code = ""
        summary_sv = ""
        can_push = False

        if deploy_kill:
            staging_mirror_state = "kill_switch"
            blocker_code = "DeployKillSwitchActive"
            summary_sv = "Nödstopp (AZOM_WP_DEPLOY_KILL=1) är aktivt."
        elif target_staging is None:
            staging_mirror_state = "unpaired"
            blocker_code = "StagingMirrorNotConfigured"
            summary_sv = f"Webbplatsen {site.id} saknar kopplad staging-kopia (staging_site_id)."
        elif mock_mode:
            staging_mirror_state = "mock" if paired else ("mock" if site.environment == "staging" else "unpaired")
            can_push = True
        else:
            if not stg_deploy_on:
                missing_flags.append("AZOM_WP_STAGING_DEPLOY_ENABLED")
            u_msg = ""
            if stg_bc is None:
                unprovisioned_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(
                    target_staging
                )
                for flag_name in u_flags:
                    if flag_name not in missing_flags:
                        missing_flags.append(flag_name)
                for env_name in u_env:
                    if env_name not in missing_env:
                        missing_env.append(env_name)
                staging_mirror_state = "unprovisioned"
            else:
                staging_mirror_state = "configured"

            if not stg_deploy_on:
                blocker_code = "StagingDeployDisabled"
                if stg_bc is None:
                    summary_sv = (
                        "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1) "
                        f"och staging-kopian {target_staging.id} är ej provisionerad ({unprovisioned_reason})."
                    )
                else:
                    summary_sv = (
                        "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön)."
                    )
            elif stg_bc is None and safety_req:
                blocker_code = "StagingUnprovisioned"
                summary_sv = u_msg
            elif stg_bc is None:
                blocker_code = "StagingUnprovisioned"
                summary_sv = u_msg
            else:
                can_push = True

        return {
            "can_push": can_push,
            "site_id": site.id,
            "paired": paired,
            "production_site_id": prod_site.id if prod_site is not None else "",
            "staging_site_id": target_staging.id if target_staging is not None else "",
            "staging_url": str(target_staging.canonical_url or "") if target_staging is not None else "",
            "mock_mode": mock_mode,
            "staging_deploy_enabled": stg_deploy_on,
            "staging_bridge_configured": staging_bridge_configured,
            "staging_mirror_state": staging_mirror_state,
            "unprovisioned_reason": unprovisioned_reason,
            "missing_flags": missing_flags,
            "missing_env": missing_env,
            "blocker_code": blocker_code,
            "summary_sv": summary_sv,
        }

    def staging_status(
        self,
        site_id: str,
        *,
        actor: str,
        component_kind: str = "",
        component_slug: str = "",
        bridge_client: WpBridgeClient | None = None,
        prod_bridge_client: WpBridgeClient | None = None,
    ) -> WpOpsResult:
        """Inspect paired staging mirror safety, optional component parity, and pending plans."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_staging_status")
        if denied is not None:
            return denied

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)

        mock_mode = is_mock_mode()
        live_calls = False
        safety_payload: dict[str, Any] | None = None
        safety_error = ""
        prod_bc = (
            self._bridge_for(prod_site, override=prod_bridge_client)
            if prod_site is not None
            else None
        )
        stg_bc = (
            self._bridge_for(staging_site, override=bridge_client)
            if staging_site is not None
            else None
        )
        prod_bridge_configured = bool(prod_bc is not None and (mock_mode or prod_bc.is_live))
        staging_bridge_configured = bool(stg_bc is not None and (mock_mode or stg_bc.is_live))

        if staging_site is not None and stg_bc is not None:
            live_calls = live_calls or bool(stg_bc.is_live)
            try:
                safety_payload = stg_bc.staging_safety()
            except BridgeHostMismatch as exc:
                safety_error = "BridgeHostMismatch"
                safety_payload = {
                    "ok": False,
                    "safe_for_staging_deploy": False,
                    "blocking_reasons": ["bridge_host_mismatch"],
                    "error": str(exc)[:180],
                }
            except Exception as exc:
                safety_error = getattr(exc, "error_code", "") or type(exc).__name__
                safety_payload = {
                    "ok": False,
                    "safe_for_staging_deploy": False,
                    "blocking_reasons": ["bridge_safety_unavailable"],
                    "error": str(exc)[:180],
                }

        parity: dict[str, Any] | None = None
        clean_kind = str(component_kind or "").strip().lower()
        clean_slug = str(component_slug or "").strip()
        if clean_kind and clean_slug and prod_site is not None and staging_site is not None:
            if prod_bc is not None and stg_bc is not None:
                live_calls = live_calls or bool(prod_bc.is_live or stg_bc.is_live)
                try:
                    p_man = prod_bc.files_manifest(kind=clean_kind, slug=clean_slug)
                    s_man = stg_bc.files_manifest(kind=clean_kind, slug=clean_slug)
                    parity = {
                        "kind": clean_kind,
                        "slug": clean_slug,
                        **_compute_manifest_parity(p_man, s_man),
                    }
                except Exception as exc:
                    parity = {
                        "kind": clean_kind,
                        "slug": clean_slug,
                        "in_sync": None,
                        "error": str(exc)[:160],
                    }

        paired = bool(prod_site is not None and staging_site is not None)
        unprovisioned_reason = ""
        missing_env: list[str] = []
        missing_flags: list[str] = []
        if not mock_mode and not staging_deploy_enabled():
            missing_flags.append("AZOM_WP_STAGING_DEPLOY_ENABLED")
        if mock_mode:
            staging_mirror_state = "mock" if paired else "unpaired"
        elif not paired or staging_site is None:
            staging_mirror_state = "unpaired"
        elif stg_bc is None:
            staging_mirror_state = "unprovisioned"
            unprovisioned_reason, u_env, u_flags, _u_msg = _staging_unprovisioned_details(
                staging_site
            )
            missing_env.extend(u_env)
            for flag_name in u_flags:
                if flag_name not in missing_flags:
                    missing_flags.append(flag_name)
        elif isinstance(safety_payload, dict) and safety_payload.get("safe_for_staging_deploy") is True:
            staging_mirror_state = "live_ready"
        else:
            staging_mirror_state = "live_blocked"

        provenance = "mock" if mock_mode else ("live" if live_calls else "config")

        relevant_ids = {s.id for s in (site, prod_site, staging_site) if s is not None}
        all_plans = self.plans._load()
        pending_review: list[dict[str, Any]] = []
        ready_promote: list[dict[str, Any]] = []
        recent_deployed_raw: list[dict[str, Any]] = []
        for raw in all_plans:
            if str(raw.get("site_id") or "") not in relevant_ids:
                continue
            if raw.get("superseded_by"):
                continue
            st = str(raw.get("status") or "")
            if st == "staging_deployed":
                pending_review.append(public_plan(raw))
            elif st == "staging_approved":
                ready_promote.append(public_plan(raw))
            elif st == "deployed":
                recent_deployed_raw.append(public_plan(raw))

        recent_deployed_raw.sort(
            key=lambda row: str(
                (row.get("production_promotion") or {}).get("promoted_at")
                or row.get("created_at")
                or ""
            ),
            reverse=True,
        )
        recent_deployed = recent_deployed_raw[:5]

        return ok_result(
            "Staging-status hämtad.",
            site_id=site.id,
            environment=site.environment,
            paired=paired,
            production_site_id=prod_site.id if prod_site is not None else "",
            production_url=prod_site.canonical_url if prod_site is not None else "",
            staging_site_id=staging_site.id if staging_site is not None else "",
            staging_url=staging_site.canonical_url if staging_site is not None else "",
            staging_bridge_configured=staging_bridge_configured,
            prod_bridge_configured=prod_bridge_configured,
            staging_mirror_state=staging_mirror_state,
            unprovisioned_reason=unprovisioned_reason,
            missing_env=missing_env,
            missing_flags=missing_flags,
            provenance=provenance,
            staging_safety=safety_payload,
            safety_error=safety_error,
            parity=parity,
            pending_staging_review=pending_review,
            ready_for_promotion=ready_promote,
            recent_deployed=recent_deployed,
            gates={
                "mock_mode": mock_mode,
                "staging_first_required": staging_first_required(),
                "staging_deploy_enabled": staging_deploy_enabled(),
                "staging_safety_required": staging_safety_required(),
                "live_deploy_enabled": live_deploy_enabled(),
                "allow_prod_page_publish": allow_prod_page_publish(),
                "deploy_kill_active": env_flag("AZOM_WP_DEPLOY_KILL"),
            },
            live_calls=live_calls,
        )

    @_lock_timeout_guard
    def deploy_to_staging(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        page_status: str = "publish",
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
    ) -> WpOpsResult:
        """Deploy sandbox ``wr-*`` artifacts (code, page draft, product edits) to paired staging."""
        if env_flag("AZOM_WP_DEPLOY_KILL"):
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )

        denied = self._require(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_staging_deploy"
        )
        if denied is not None:
            return denied

        clean_page_status = str(page_status or "publish").strip().lower()
        if clean_page_status not in _ALLOWED_PAGE_STATUSES:
            return fail_result(
                "InvalidPageStatus",
                f"Ogiltig sidstatus för staging: {page_status!r}",
                executed=False,
            )

        site, _prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        target_staging = site if site.environment == "staging" else staging_site
        if target_staging is None:
            return fail_result(
                "StagingMirrorNotConfigured",
                f"Webbplatsen {site.id} saknar kopplad staging-kopia (staging_site_id).",
                executed=False,
                site_id=site.id,
                plan_id=plan_id,
            )

        if not is_mock_mode() and not staging_deploy_enabled():
            return fail_result(
                "StagingDeployDisabled",
                "Live staging-deploy är avstängd (kräver AZOM_WP_STAGING_DEPLOY_ENABLED=1 i processmiljön).",
                executed=False,
                live_calls=False,
                site_id=site.id,
                staging_site_id=target_staging.id,
                staging_url=str(target_staging.canonical_url or ""),
                missing_flags=["AZOM_WP_STAGING_DEPLOY_ENABLED"],
            )

        stg_bc = self._bridge_for(target_staging, override=bridge_client)
        if not is_mock_mode() and stg_bc is None and (staging_safety_required() or transport_mode == "bridge"):
            u_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(target_staging)
            return fail_result(
                "StagingUnprovisioned",
                u_msg,
                executed=False,
                live_calls=False,
                site_id=site.id,
                staging_site_id=target_staging.id,
                staging_url=str(target_staging.canonical_url or ""),
                staging_mirror_state="unprovisioned",
                unprovisioned_reason=u_reason,
                missing_env=u_env,
                missing_flags=u_flags,
                blocking_reasons=[u_reason],
            )

        with _hold_promotion_locks(
            f"plan:{site_id}:{plan_id}",
            f"site:{site_id}",
            f"site:{target_staging.id}",
        ):
            # Pre-validate plan state, hashes, evidence, risk, and detect sandbox artifacts under lock.
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                blocked = self.plans._gate(plan, base_sha256, work_sha256)
                if blocked is not None:
                    return blocked
                status_val = str(plan.get("status") or "")
                if status_val in _TERMINAL or plan.get("superseded_by"):
                    return fail_result(
                        "PlanNotDeployable",
                        "Planen är ersatt eller avslutad och kan inte skickas till staging.",
                        executed=False,
                        status=status_val,
                    )
                if status_val not in {"tests_passed", "staged", "staging_deployed"}:
                    return fail_result(
                        "TestsNotPassed",
                        "Kontrollerna måste passera (tests_passed) innan staging-deploy.",
                        executed=False,
                        plan_id=plan_id,
                        status=status_val,
                    )
                evidence = self.plans._require_current_evidence(plan)
                if evidence is not None:
                    return evidence
                is_high_risk = str(plan.get("risk") or "").lower() == "high"
                plan_kind = str(plan.get("kind") or "")
                plan_slug = str(plan.get("slug") or "")
                try:
                    root = workspace_root(self.data_dir, site_id, plan_id)
                except ReviewError as exc:
                    return fail_result(exc.error_class, exc.error_class, executed=False)

                code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
                page_draft = _load_page_draft(root / "work")
                product_edits = _load_product_edits(root / "work")
                if not code_ops and page_draft is None and product_edits is None:
                    return fail_result(
                        "NoChange",
                        "Arbetsytan saknar deployerbara kodfiler, sidutkast eller produktändringar.",
                        executed=False,
                        plan_id=plan_id,
                    )

                existing_staging_page_id: int | None = None
                prev_sd = plan.get("staging_deploy")
                if isinstance(prev_sd, dict) and prev_sd.get("staging_page_id"):
                    existing_staging_page_id = int(prev_sd["staging_page_id"])
                else:
                    for hist in reversed(list(plan.get("staging_history") or [])):
                        h_sd = hist.get("staging_deploy") if isinstance(hist, dict) else None
                        if isinstance(h_sd, dict) and h_sd.get("staging_page_id"):
                            existing_staging_page_id = int(h_sd["staging_page_id"])
                            break

            # Pre-validate ALL artifacts BEFORE mutating any remote system!
            sanitized_page: dict[str, str] | None = None
            if page_draft is not None:
                sanitized_page, draft_err = _prepare_sanitized_page_draft(page_draft, target_staging)
                if draft_err is not None:
                    return draft_err

            product_specs: list[dict[str, Any]] | None = None
            resolved_woo: Any = None
            if product_edits is not None:
                product_specs, prod_val_err = _validate_product_edits(product_edits)
                if prod_val_err is not None:
                    return prod_val_err
                resolved_woo = self._woo_for(target_staging, override=woo_client)
                if resolved_woo is None:
                    return fail_result(
                        "StagingWooCredentialsMissing",
                        f"WooCommerce-klient saknar isolerade nycklar för {target_staging.id} (WOO_SECRET_*).",
                        executed=False,
                        site_id=target_staging.id,
                    )

            # Validate staging safety gate BEFORE mutating staging!
            safety_verified = False
            safety_live_called = False
            if staging_safety_required():
                if stg_bc is None:
                    if not is_mock_mode():
                        u_reason, u_env, u_flags, u_msg = _staging_unprovisioned_details(
                            target_staging
                        )
                        return fail_result(
                            "StagingUnprovisioned",
                            u_msg,
                            executed=False,
                            live_calls=False,
                            site_id=site.id,
                            staging_site_id=target_staging.id,
                            staging_url=str(target_staging.canonical_url or ""),
                            staging_mirror_state="unprovisioned",
                            unprovisioned_reason=u_reason,
                            missing_env=u_env,
                            missing_flags=u_flags,
                            blocking_reasons=[u_reason],
                        )
                else:
                    safety_live_called = bool(stg_bc.is_live)
                    try:
                        safety = stg_bc.staging_safety()
                    except BridgeHostMismatch as exc:
                        return fail_result(
                            "BridgeHostMismatch",
                            str(exc)[:180],
                            executed=False,
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    except BridgeError as exc:
                        err_code = str(exc.error_code or f"http_{exc.status}" or "bridge_error")[:60]
                        is_transport = exc.status == 0 or err_code == "transport_error"
                        reasons = (
                            ["bridge_safety_unavailable", err_code]
                            if is_transport
                            else ["bridge_safety_error", err_code]
                        )
                        detail_suffix = (
                            f" ({err_code}: {target_staging.canonical_url} ej nåbar via Bridge/DNS)"
                            if is_transport and target_staging.canonical_url
                            else f" ({err_code})"
                        )
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-säkerhetskontroll misslyckades{detail_suffix}.",
                            executed=False,
                            blocking_reasons=reasons,
                            staging_site_id=target_staging.id,
                            staging_url=str(target_staging.canonical_url or ""),
                            live_calls=stg_bc.is_live,
                        )
                    except Exception as exc:
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-säkerhetskontroll misslyckades ({type(exc).__name__}).",
                            executed=False,
                            blocking_reasons=["bridge_safety_error"],
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    if not isinstance(safety, dict) or safety.get("safe_for_staging_deploy") is not True:
                        reasons = list((safety or {}).get("blocking_reasons") or ["staging_safety_failed"])
                        return fail_result(
                            "StagingUnsafe",
                            f"Staging-kopian {target_staging.id} saknar nödvändiga skydd: {', '.join(reasons)}",
                            executed=False,
                            blocking_reasons=reasons,
                            staging_safety=safety,
                            staging_site_id=target_staging.id,
                            live_calls=stg_bc.is_live,
                        )
                    safety_verified = True

            hr_backup_id = ""
            if is_high_risk:
                hr_backup_id = self._record_high_risk_backup(
                    target_site=target_staging,
                    operation="deploy_to_staging",
                    plan_id=plan_id,
                    plan_kind=plan_kind,
                    plan_slug=plan_slug,
                    root=root,
                    code_ops=code_ops,
                    page_draft=sanitized_page,
                    product_edits=product_specs,
                    transport=transport_mode,
                    actor=actor,
                    metadata={
                        "source_site_id": site_id,
                        "base_sha256": base_sha256,
                        "work_sha256": work_sha256,
                    },
                )

            artifact_kinds: list[str] = []
            change_ids: list[str] = []
            primary_transport = ""
            canary_ok = True
            canary_results: list[dict[str, Any]] = []
            live_calls = safety_live_called
            staging_page_id: int | None = existing_staging_page_id
            staging_page_url = ""
            staging_page_status = ""

            # 1. Code files via DeployOrchestrator targeting target_staging
            if code_ops:
                dt_override = self._deploy_transport_for(target_staging, override=deploy_transport)
                code_res = self.orchestrator.deploy_workspace(
                    site_id,
                    plan_id,
                    actor=actor,
                    base_sha256=base_sha256,
                    work_sha256=work_sha256,
                    transport_mode=transport_mode,
                    bridge_client=stg_bc if transport_mode in {"auto", "bridge"} else None,
                    deploy_transport=dt_override,
                    health_check_fn=health_check_fn,
                    canary_paths=canary_paths,
                    target_site_override=target_staging,
                    category_override="staging_deploy",
                    update_plan_status=False,
                    extra_metadata={
                        "source_site_id": site_id,
                        "staging_site_id": target_staging.id,
                        "stage": "staging_deploy",
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": hr_backup_id,
                    },
                )
                if not code_res.ok:
                    return _attach_partial_state(code_res, change_ids, live_calls=live_calls)
                cdata = code_res.data or {}
                artifact_kinds.append("code")
                if cdata.get("change_id"):
                    change_ids.append(str(cdata["change_id"]))
                primary_transport = str(cdata.get("transport") or "bridge")
                canary_results = list(cdata.get("canary_results") or [])
                live_calls = live_calls or bool(cdata.get("live_calls"))

            # 2. work/page_draft.json -> upsert on staging (default status="publish" so humans can view live URL)
            if sanitized_page is not None:
                page_info, page_err = self._apply_page_draft(
                    target_site=target_staging,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    draft_data=sanitized_page,
                    status=clean_page_status,
                    actor=actor,
                    existing_page_id=existing_staging_page_id,
                    allow_prod_publish_flag=False,
                    category="staging_page_deploy",
                    parent_change_id=None,
                    bridge_client=stg_bc if wp_client is None else None,
                    wp_client=wp_client,
                )
                if page_err is not None or page_info is None:
                    return _attach_partial_state(
                        page_err or fail_result("PageUpsertFailed", "Kunde inte skicka sida till staging."),
                        change_ids,
                        live_calls=live_calls,
                    )
                artifact_kinds.append("page_draft")
                change_ids.append(str(page_info["change_id"]))
                if not primary_transport:
                    primary_transport = str(page_info["transport"])
                staging_page_id = int(page_info["id"])
                staging_page_url = str(page_info["url"])
                staging_page_status = str(page_info["status"])
                canary_ok = canary_ok and bool(page_info.get("canary_ok", True))
                if page_info.get("canary_results"):
                    canary_results.extend(list(page_info["canary_results"]))
                live_calls = live_calls or bool(page_info.get("live_calls"))

            # 3. work/product_edits.json -> apply on staging via strictly isolated woo_client_for_site
            product_results: list[dict[str, Any]] = []
            if product_edits is not None:
                prod_rows, prod_err = self._apply_product_edits(
                    target_site=target_staging,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    raw_edits=product_edits,
                    actor=actor,
                    category="staging_product_deploy",
                    parent_change_id=None,
                    woo_client=woo_client,
                    specs=product_specs,
                    resolved_woo=resolved_woo,
                )
                for row in prod_rows:
                    change_ids.append(str(row["change_id"]))
                    live_calls = live_calls or bool(row.get("live_calls"))
                if prod_err is not None:
                    return _attach_partial_state(prod_err, change_ids, live_calls=live_calls)
                artifact_kinds.append("product_edits")
                product_results = prod_rows
                if not primary_transport:
                    primary_transport = "woo_rest"

            primary_change_id = change_ids[0] if change_ids else ""
            preview_url = staging_page_url or target_staging.canonical_url
            now = self._now()
            staging_record = {
                "staging_site_id": target_staging.id,
                "work_sha256": work_sha256,
                "base_sha256": base_sha256,
                "change_id": primary_change_id,
                "change_ids": change_ids,
                "transport": primary_transport,
                "deployed_by": actor,
                "deployed_at": now.isoformat(),
                "preview_url": preview_url,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
                "artifact_kinds": artifact_kinds,
                "staging_page_id": staging_page_id,
                "staging_page_url": staging_page_url,
                "staging_page_status": staging_page_status,
                "safety_verified": safety_verified,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_backup_id,
            }

            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return _attach_partial_state(
                        fail_result("UnknownPlan", "Okänd plan.", executed=False),
                        change_ids,
                        live_calls=live_calls,
                    )
                if (
                    str(plan.get("work_sha256") or "") != work_sha256
                    or plan.get("superseded_by")
                    or str(plan.get("status") or "") in _TERMINAL
                ):
                    return _attach_partial_state(
                        fail_result(
                            "DigestMismatch",
                            "Arbetsytan ändrades under staging-deploy.",
                            executed=False,
                        ),
                        change_ids,
                        live_calls=live_calls,
                    )
                prev_sd_commit = plan.get("staging_deploy")
                if isinstance(prev_sd_commit, dict):
                    history = list(plan.get("staging_history") or [])
                    history.append(
                        {
                            "archived_at": now.isoformat(),
                            "reason": "redeployed_to_staging",
                            "staging_deploy": prev_sd_commit,
                            "staging_approval": plan.get("staging_approval"),
                        }
                    )
                    plan["staging_history"] = history[-20:]
                plan["staging_deploy"] = staging_record
                plan["staging_approval"] = None
                plan["status"] = "staging_deployed"
                plan["expires_at"] = (now + _STAGING_TTL).isoformat()
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=actor,
            action="wp_staging_deploy",
            target="wp_sites",
            target_id=target_staging.id,
            success=True,
            details={
                "source_site_id": site_id,
                "staging_site_id": target_staging.id,
                "plan_id": plan_id,
                "change_id": primary_change_id,
                "change_ids": change_ids,
                "work_sha256": work_sha256,
                "artifact_kinds": artifact_kinds,
                "transport": primary_transport,
                "canary_ok": canary_ok,
                "safety_verified": safety_verified,
                "live_calls": live_calls,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_backup_id,
            },
        )
        stg_msg = (
            f"Deployad till staging-kopian {target_staging.id} ({', '.join(artifact_kinds)}). "
            "Väntar på mänsklig granskning."
        )
        if is_high_risk and hr_backup_id:
            stg_msg += f" Varning (hög risk): extra förhandsbackup {hr_backup_id}."
        return ok_result(
            stg_msg,
            plan_id=plan_id,
            site_id=site_id,
            staging_site_id=target_staging.id,
            status="staging_deployed",
            staging_deploy=staging_record,
            change_id=primary_change_id,
            change_ids=change_ids,
            preview_url=preview_url,
            staging_page_url=staging_page_url,
            product_results=product_results,
            executed=True,
            live_calls=live_calls,
            high_risk_warning=is_high_risk,
            high_risk_backup_change_id=hr_backup_id,
        )

    @_lock_timeout_guard
    def approve_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
    ) -> WpOpsResult:
        """Record human sign-off (Jonatan or Oscar) after inspecting staging mirror."""
        human_actor, denied = self._require_human_reviewer(
            actor,
            action="wp_staging_approve",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=False,
        )
        if denied is not None or human_actor is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)

        clean_note = " ".join(str(note or "").split())[:500]
        with _hold_promotion_locks(f"plan:{site_id}:{plan_id}"), self.plans._locks(site_id, plan_id):
            plan = self.plans._row(site_id, plan_id)
            if plan is None:
                return fail_result("UnknownPlan", "Okänd plan.", executed=False)
            blocked = self.plans._fresh(plan)
            if blocked is not None:
                return blocked
            if str(plan.get("status") or "") != "staging_deployed":
                return fail_result(
                    "StagingNotDeployed",
                    "Planen måste ha status 'staging_deployed' innan den kan godkännas.",
                    executed=False,
                    plan_id=plan_id,
                    status=plan.get("status"),
                )
            sd = plan.get("staging_deploy")
            if not isinstance(sd, dict):
                return fail_result(
                    "StagingNotDeployed",
                    "Planen saknar staging_deploy-post.",
                    executed=False,
                    plan_id=plan_id,
                )
            if (
                str(sd.get("work_sha256") or "") != work_sha256
                or str(plan.get("work_sha256") or "") != work_sha256
            ):
                return fail_result(
                    "DigestMismatch",
                    "Revisionens work_sha256 matchar inte det som deployats på staging.",
                    executed=False,
                    plan_id=plan_id,
                )
            if sd.get("canary_ok") is not True:
                return fail_result(
                    "StagingCanaryFailed",
                    "Kanarieproben på staging misslyckades — planen kan inte godkännas.",
                    executed=False,
                    plan_id=plan_id,
                )

            now = self._now()
            approval_record = {
                "staging_site_id": str(sd.get("staging_site_id") or ""),
                "staging_change_id": str(sd.get("change_id") or ""),
                "work_sha256": work_sha256,
                "approved_by": human_actor,
                "approved_at": now.isoformat(),
                "note": clean_note,
            }
            plan["staging_approval"] = approval_record
            plan["status"] = "staging_approved"
            plan["expires_at"] = (now + _STAGING_TTL).isoformat()
            self.plans._replace(plan)
            write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=human_actor,
            action="wp_staging_approve",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={
                "plan_id": plan_id,
                "staging_site_id": approval_record["staging_site_id"],
                "staging_change_id": approval_record["staging_change_id"],
                "work_sha256": work_sha256,
                "approved_by": human_actor,
                "has_note": bool(clean_note),
            },
        )
        return ok_result(
            f"Staging-granskning godkänd av {human_actor}. Redo för Oscars promovering till produktion.",
            plan_id=plan_id,
            site_id=site_id,
            status="staging_approved",
            staging_approval=approval_record,
            executed=False,
            live_calls=False,
        )

    @_lock_timeout_guard
    def reject_staging_review(
        self,
        site_id: str,
        plan_id: str,
        *,
        work_sha256: str,
        actor: str,
        note: str = "",
        rollback: bool = False,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
    ) -> WpOpsResult:
        """Reject a staging deployment (Jonatan or Oscar) with optional Oscar staging rollback."""
        human_actor, denied = self._require_human_reviewer(
            actor,
            action="wp_staging_reject",
            site_id=site_id,
            plan_id=plan_id,
            require_admin=bool(rollback),
        )
        if denied is not None or human_actor is None:
            return denied or fail_result("AccessDenied", "Saknar behörighet.", executed=False)

        clean_note = " ".join(str(note or "").split())[:500]
        staging_site_id = ""
        staging_change_id = ""
        staging_change_ids: list[str] = []

        with _hold_promotion_locks(f"plan:{site_id}:{plan_id}"):
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                blocked = self.plans._fresh(plan)
                if blocked is not None:
                    return blocked
                st = str(plan.get("status") or "")
                if st not in {"staging_deployed", "staging_approved"}:
                    return fail_result(
                        "StagingNotDeployed",
                        "Planen ligger inte i staging-granskning.",
                        executed=False,
                        plan_id=plan_id,
                        status=st,
                    )
                if str(plan.get("work_sha256") or "") != work_sha256:
                    return fail_result(
                        "DigestMismatch",
                        "Revisionens work_sha256 matchar inte planen.",
                        executed=False,
                        plan_id=plan_id,
                    )
                sd = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else None
                if sd is not None:
                    staging_site_id = str(sd.get("staging_site_id") or "")
                    staging_change_id = str(sd.get("change_id") or "")
                    raw_cids = sd.get("change_ids")
                    if isinstance(raw_cids, list):
                        staging_change_ids = [str(c) for c in raw_cids if str(c).strip()]
                    if not staging_change_ids and staging_change_id:
                        staging_change_ids = [staging_change_id]

            rollback_result: dict[str, Any] | None = None
            rollback_results: list[dict[str, Any]] = []
            if rollback and staging_site_id and staging_change_ids:
                from ecom_ops.wp_ops.rollback_service import ChangeRollbackService

                rb_svc = ChangeRollbackService(data_dir=self.data_dir, registry_path=self.registry_path)
                stg_site_obj = site_by_id(
                    load_sites(self.registry_path, data_dir=self.data_dir), staging_site_id
                )
                resolved_bc = (
                    self._bridge_for(stg_site_obj, override=bridge_client)
                    if stg_site_obj is not None and (bridge_client is not None or self.bridge_factory is not None)
                    else bridge_client
                )
                resolved_wp = (
                    self._wp_for(stg_site_obj, override=wp_client)
                    if stg_site_obj is not None and (wp_client is not None or self.wp_client_factory is not None)
                    else wp_client
                )
                resolved_woo = (
                    self._woo_for(stg_site_obj, override=woo_client)
                    if stg_site_obj is not None and (woo_client is not None or self.woo_client_factory is not None)
                    else woo_client
                )
                for cid in reversed(staging_change_ids):
                    rec = self.ledger.get_change(staging_site_id, cid)
                    if rec is None:
                        return fail_result(
                            "UnknownChange",
                            f"Staging-ändring {cid} hittades inte i ChangeLedger.",
                            executed=bool(rollback_results),
                            partial_rollback_results=rollback_results,
                        )
                    if rec.get("status") == "rolled_back" or rec.get("rolled_back_by"):
                        rollback_results.append(
                            {
                                "change_id": cid,
                                "already_rolled_back": True,
                                "rollback_change_id": str(rec.get("rolled_back_by") or ""),
                                "live_calls": False,
                            }
                        )
                        continue
                    rb_res = rb_svc.execute_rollback(
                        staging_site_id,
                        cid,
                        actor=human_actor,
                        expected_before_sha256=str(rec["before_sha256"]),
                        bridge_client=resolved_bc,
                        deploy_transport=deploy_transport,
                        wp_client=resolved_wp,
                        woo_client=resolved_woo,
                    )
                    if not rb_res.ok:
                        if rollback_results:
                            err_data = dict(rb_res.data or {})
                            err_data["executed"] = True
                            err_data["partial_rollback_results"] = rollback_results
                            return WpOpsResult(False, rb_res.message, err_data)
                        return rb_res
                    rb_data = dict(rb_res.data or {})
                    rollback_results.append(rb_data)
                rollback_result = next(
                    (r for r in rollback_results if not r.get("already_rolled_back")),
                    rollback_results[0] if rollback_results else None,
                )
            rolled_back_executed = any(not r.get("already_rolled_back") for r in rollback_results)

            now = self._now()
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                prev_sd = plan.get("staging_deploy")
                prev_sa = plan.get("staging_approval")
                history = list(plan.get("staging_history") or [])
                history.append(
                    {
                        "rejected_at": now.isoformat(),
                        "rejected_by": human_actor,
                        "reason": "staging_rejected",
                        "note": clean_note,
                        "rolled_back": rolled_back_executed,
                        "rollback_change_id": (rollback_result or {}).get("rollback_change_id", ""),
                        "rollback_change_ids": [
                            str(r.get("rollback_change_id") or "")
                            for r in rollback_results
                            if r.get("rollback_change_id")
                        ],
                        "staging_deploy": prev_sd,
                        "staging_approval": prev_sa,
                    }
                )
                plan["staging_history"] = history[-20:]
                comments = list(plan.get("comments") or [])
                comment_text = f"[Staging avvisad] {clean_note}" if clean_note else "[Staging avvisad]"
                comments.append({"actor": human_actor, "at": now.isoformat(), "text": comment_text[:500]})
                plan["comments"] = comments
                plan["staging_deploy"] = None
                plan["staging_approval"] = None
                plan["status"] = "tests_passed"
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=human_actor,
            action="wp_staging_reject",
            target="wp_sites",
            target_id=site_id,
            success=True,
            details={
                "plan_id": plan_id,
                "staging_site_id": staging_site_id,
                "staging_change_id": staging_change_id,
                "rolled_back": rolled_back_executed,
                "has_note": bool(clean_note),
            },
        )
        return ok_result(
            "Staging-ändring avvisad och återförd till 'tests_passed'.",
            plan_id=plan_id,
            site_id=site_id,
            status="tests_passed",
            rolled_back=rolled_back_executed,
            rollback=rollback_result,
            rollbacks=rollback_results,
            executed=rolled_back_executed,
            live_calls=any(bool(r.get("live_calls")) for r in rollback_results),
        )

    @_lock_timeout_guard
    def promote_to_production(
        self,
        site_id: str,
        plan_id: str,
        *,
        base_sha256: str,
        work_sha256: str,
        actor: str,
        transport_mode: str = "auto",
        publish_page: bool = False,
        bridge_client: WpBridgeClient | None = None,
        deploy_transport: Any = None,
        wp_client: Any = None,
        woo_client: Any = None,
        health_check_fn: Any = None,
        canary_paths: list[str] | None = None,
    ) -> WpOpsResult:
        """Promote a staging-deployed & human-approved ``wr-*`` to paired production (Oscar-only)."""
        if env_flag("AZOM_WP_DEPLOY_KILL"):
            return fail_result(
                "DeployKillSwitchActive",
                "Nödstopp (AZOM_WP_DEPLOY_KILL) är aktivt.",
                executed=False,
            )

        denied = self._require(
            actor, Permission.WP_OPS_ADMIN, Permission.CODE_EDIT, action="wp_production_promote"
        )
        if denied is not None:
            return denied

        if not is_mock_mode() and not live_deploy_enabled():
            return fail_result(
                "LiveDeployDisabled",
                "Live-deploy är avstängd (kräver AZOM_WP_LIVE_DEPLOY_ENABLED=1 i processmiljön).",
                executed=False,
                live_calls=False,
            )

        site, prod_site, staging_site, err = self._resolve_pair(site_id)
        if err is not None or site is None:
            return err or fail_result("UnknownSite", "Okänd webbplats.", executed=False)
        if site.environment != "production" or prod_site is None:
            return fail_result(
                "ProductionSiteRequired",
                f"Målet {site.id} är inte en produktionssajt.",
                executed=False,
                site_id=site.id,
            )
        if staging_site is None or not prod_site.staging_site_id:
            return fail_result(
                "StagingMirrorNotConfigured",
                f"Produktionssajten {prod_site.id} saknar kopplad staging-kopia (staging_site_id).",
                executed=False,
                site_id=prod_site.id,
            )

        target_page_status = "draft"
        if publish_page:
            if not allow_prod_page_publish():
                return fail_result(
                    "ProdPagePublishDisabled",
                    "Direkt sidpublicering i produktion kräver AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 i processmiljön.",
                    executed=False,
                    site_id=prod_site.id,
                    plan_id=plan_id,
                )
            target_page_status = "publish"

        with _hold_promotion_locks(
            f"plan:{site_id}:{plan_id}",
            f"site:{prod_site.id}",
            f"site:{staging_site.id}",
        ):
            # Strict staging-approval validation under lock before any production write.
            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return fail_result("UnknownPlan", "Okänd plan.", executed=False)
                partial_block = _promotion_partial_block(plan, plan_id=plan_id, site_id=prod_site.id)
                if partial_block is not None:
                    return partial_block
                blocked = self.plans._gate(plan, base_sha256, work_sha256)
                if blocked is not None:
                    return blocked
                evidence = self.plans._require_current_evidence(plan)
                if evidence is not None:
                    return evidence
                is_high_risk = str(plan.get("risk") or "").lower() == "high"
                plan_kind = str(plan.get("kind") or "")
                plan_slug = str(plan.get("slug") or "")
                gate_err = check_staging_approval(
                    plan,
                    expected_staging_site_id=staging_site.id,
                    work_sha256=work_sha256,
                )
                if gate_err is not None:
                    return fail_result(
                        gate_err[0],
                        gate_err[1],
                        executed=False,
                        plan_id=plan_id,
                        site_id=prod_site.id,
                        staging_site_id=staging_site.id,
                        status=plan.get("status"),
                    )
                sd = dict(plan["staging_deploy"])
                sa = dict(plan["staging_approval"])
                try:
                    root = workspace_root(self.data_dir, site_id, plan_id)
                except ReviewError as exc:
                    return fail_result(exc.error_class, exc.error_class, executed=False)
                code_ops = [e for e in _diff_ops(root) if e[1] not in _SANDBOX_ONLY_FILES]
                page_draft = _load_page_draft(root / "work")
                product_edits = _load_product_edits(root / "work")
                if not code_ops and page_draft is None and product_edits is None:
                    return fail_result("NoChange", "Inga deployerbara ändringar i planen.", executed=False)
                existing_prod_page_id: int | None = None
                existing_dp = plan.get("draft_page")
                if isinstance(existing_dp, dict) and existing_dp.get("id"):
                    existing_prod_page_id = int(existing_dp["id"])

            # Pre-validate ALL artifacts BEFORE mutating production!
            sanitized_page: dict[str, str] | None = None
            if page_draft is not None:
                sanitized_page, draft_err = _prepare_sanitized_page_draft(page_draft, prod_site)
                if draft_err is not None:
                    return draft_err

            product_specs: list[dict[str, Any]] | None = None
            resolved_woo: Any = None
            if product_edits is not None:
                product_specs, prod_val_err = _validate_product_edits(product_edits)
                if prod_val_err is not None:
                    return prod_val_err
                resolved_woo = self._woo_for(prod_site, override=woo_client)
                if resolved_woo is None:
                    return fail_result(
                        "WooCredentialsMissing",
                        f"WooCommerce-klient saknar nycklar för {prod_site.id} (WOO_SECRET_*).",
                        executed=False,
                        site_id=prod_site.id,
                    )

            staging_change_id = str(sd["change_id"])
            approved_by = str(sa["approved_by"])
            prod_bc = self._bridge_for(prod_site, override=bridge_client)

            # Live host pinning check before any production Bridge writes.
            health_live_called = False
            if not is_mock_mode() and prod_bc is not None and prod_bc.is_live:
                health_live_called = True
                try:
                    try:
                        prod_bc.health(require_host=True)
                    except TypeError:
                        prod_bc.health()
                except BridgeHostMismatch as exc:
                    return fail_result(
                        "BridgeHostMismatch",
                        str(exc)[:180],
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )
                except BridgeError as exc:
                    err_code = str(exc.error_code or "BridgeHealthCheckFailed")[:60]
                    return fail_result(
                        err_code,
                        f"Kunde inte verifiera produktionssajtens Bridge-värd ({err_code}).",
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )
                except Exception as exc:
                    return fail_result(
                        "BridgeHealthCheckFailed",
                        f"Kunde inte verifiera produktionssajtens Bridge-värd ({type(exc).__name__}).",
                        executed=False,
                        site_id=prod_site.id,
                        live_calls=True,
                    )

            artifact_kinds: list[str] = []
            prod_change_ids: list[str] = []
            primary_transport = ""
            canary_ok = True
            canary_results: list[dict[str, Any]] = []
            live_calls = health_live_called
            prod_page_id: int | None = existing_prod_page_id
            prod_page_url = ""
            prod_page_status = ""
            draft_page_record: dict[str, Any] | None = None

            hr_prod_backup_id = ""
            if is_high_risk:
                hr_prod_backup_id = self._record_high_risk_backup(
                    target_site=prod_site,
                    operation="promote_to_prod",
                    plan_id=plan_id,
                    plan_kind=plan_kind,
                    plan_slug=plan_slug,
                    root=root,
                    code_ops=code_ops,
                    page_draft=sanitized_page,
                    product_edits=product_specs,
                    transport=transport_mode,
                    actor=actor,
                    metadata={
                        "staging_site_id": staging_site.id,
                        "staging_change_id": staging_change_id,
                        "base_sha256": base_sha256,
                        "work_sha256": work_sha256,
                    },
                )

            # 1. Code files via DeployOrchestrator targeting production (verifies prod drift vs base_sha256)
            if code_ops:
                dt_override = self._deploy_transport_for(prod_site, override=deploy_transport)
                code_res = self.orchestrator.deploy_workspace(
                    site_id,
                    plan_id,
                    actor=actor,
                    base_sha256=base_sha256,
                    work_sha256=work_sha256,
                    transport_mode=transport_mode,
                    bridge_client=prod_bc if transport_mode in {"auto", "bridge"} else None,
                    deploy_transport=dt_override,
                    health_check_fn=health_check_fn,
                    canary_paths=canary_paths,
                    parent_change_id=staging_change_id,
                    update_plan_status=False,
                    extra_metadata={
                        "promoted_from_staging_site_id": staging_site.id,
                        "staging_change_id": staging_change_id,
                        "staging_approved_by": approved_by,
                        "stage": "production_promote",
                        "high_risk_warning": is_high_risk,
                        "high_risk_backup_change_id": hr_prod_backup_id,
                    },
                )
                if not code_res.ok:
                    return self._fail_partial(
                        site_id, plan_id, code_res, prod_change_ids, live_calls=live_calls, actor=actor
                    )
                cdata = code_res.data or {}
                artifact_kinds.append("code")
                if cdata.get("change_id"):
                    prod_change_ids.append(str(cdata["change_id"]))
                primary_transport = str(cdata.get("transport") or "bridge")
                canary_results = list(cdata.get("canary_results") or [])
                live_calls = live_calls or bool(cdata.get("live_calls"))

            # 2. work/page_draft.json -> prod upsert (defaults strictly to draft!)
            if sanitized_page is not None:
                page_info, page_err = self._apply_page_draft(
                    target_site=prod_site,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    draft_data=sanitized_page,
                    status=target_page_status,
                    actor=actor,
                    existing_page_id=existing_prod_page_id,
                    allow_prod_publish_flag=(target_page_status == "publish"),
                    category="page_draft",
                    parent_change_id=staging_change_id,
                    bridge_client=prod_bc if wp_client is None else None,
                    wp_client=wp_client,
                )
                if page_err is not None or page_info is None:
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        page_err or fail_result("PageUpsertFailed", "Kunde inte skicka sida till produktion."),
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                    )
                artifact_kinds.append("page_draft")
                prod_change_ids.append(str(page_info["change_id"]))
                if not primary_transport:
                    primary_transport = str(page_info["transport"])
                prod_page_id = int(page_info["id"])
                prod_page_url = str(page_info["url"])
                prod_page_status = str(page_info["status"])
                canary_ok = canary_ok and bool(page_info.get("canary_ok", True))
                if page_info.get("canary_results"):
                    canary_results.extend(list(page_info["canary_results"]))
                live_calls = live_calls or bool(page_info.get("live_calls"))
                draft_page_record = {
                    "id": prod_page_id,
                    "slug": str(page_info["slug"]),
                    "title": str(page_info["title"]),
                    "status": prod_page_status,
                    "link": prod_page_url,
                    "edit_url": str(page_info["edit_url"]),
                    "pushed_at": self._now().isoformat(),
                    "pushed_by": actor,
                }

            # 3. work/product_edits.json -> prod WooCommerce update linked to staging_change_id
            product_results: list[dict[str, Any]] = []
            if product_edits is not None:
                prod_rows, prod_err = self._apply_product_edits(
                    target_site=prod_site,
                    plan_id=plan_id,
                    plan_site_id=site_id,
                    raw_edits=product_edits,
                    actor=actor,
                    category="product",
                    parent_change_id=staging_change_id,
                    woo_client=woo_client,
                    specs=product_specs,
                    resolved_woo=resolved_woo,
                )
                for row in prod_rows:
                    prod_change_ids.append(str(row["change_id"]))
                    live_calls = live_calls or bool(row.get("live_calls"))
                if prod_err is not None:
                    return self._fail_partial(
                        site_id, plan_id, prod_err, prod_change_ids, live_calls=live_calls, actor=actor
                    )
                artifact_kinds.append("product_edits")
                product_results = prod_rows
                if not primary_transport:
                    primary_transport = "woo_rest"

            now = self._now()
            primary_prod_change_id = prod_change_ids[0] if prod_change_ids else ""
            prod_host = (urlparse(str(prod_site.canonical_url or "")).hostname or "").strip().lower()
            stg_host = (urlparse(str(staging_site.canonical_url or "")).hostname or "").strip().lower()
            shared_backup_host = bool(prod_host and stg_host and prod_host == stg_host)
            shared_backup_domain_warning = bool(
                sanitized_page is not None
                and shared_backup_host
                and target_page_status == "draft"
                and str(sd.get("staging_page_status") or "").strip().lower() == "publish"
            )
            promotion_record = {
                "production_site_id": prod_site.id,
                "staging_site_id": staging_site.id,
                "staging_change_id": staging_change_id,
                "staging_approved_by": approved_by,
                "staging_approved_at": str(sa.get("approved_at") or ""),
                "change_id": primary_prod_change_id,
                "change_ids": prod_change_ids,
                "work_sha256": work_sha256,
                "base_sha256": base_sha256,
                "transport": primary_transport,
                "promoted_by": actor,
                "promoted_at": now.isoformat(),
                "artifact_kinds": artifact_kinds,
                "canary_ok": canary_ok,
                "canary_results": canary_results,
                "prod_page_id": prod_page_id,
                "prod_page_url": prod_page_url,
                "prod_page_status": prod_page_status,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_prod_backup_id,
                "shared_backup_domain_warning": shared_backup_domain_warning,
            }

            with self.plans._locks(site_id, plan_id):
                plan = self.plans._row(site_id, plan_id)
                if plan is None:
                    return _attach_partial_state(
                        fail_result("UnknownPlan", "Okänd plan.", executed=False),
                        prod_change_ids,
                        live_calls=live_calls,
                    )
                final_err: WpOpsResult | None = None
                if (
                    str(plan.get("status") or "") != "staging_approved"
                    or str(plan.get("work_sha256") or "") != work_sha256
                    or plan.get("superseded_by")
                ):
                    final_err = fail_result(
                        "StagingApprovalRequired",
                        "Planens status ändrades under produktionspromoveringen.",
                        executed=False,
                        plan_id=plan_id,
                        site_id=prod_site.id,
                        status=plan.get("status"),
                    )
                else:
                    final_gate = check_staging_approval(
                        plan,
                        expected_staging_site_id=staging_site.id,
                        work_sha256=work_sha256,
                    )
                    expires_at = effective_expires_at(plan)
                    if final_gate is not None:
                        final_err = fail_result(
                            final_gate[0],
                            final_gate[1],
                            executed=False,
                            plan_id=plan_id,
                            site_id=prod_site.id,
                            status=plan.get("status"),
                        )
                    elif expires_at is not None and self._now() >= expires_at:
                        final_err = fail_result(
                            "Expired",
                            "Staging-godkännandet löpte ut under produktionspromoveringen.",
                            executed=False,
                            plan_id=plan_id,
                            site_id=prod_site.id,
                            status=plan.get("status"),
                        )
                if final_err is not None:
                    return self._fail_partial(
                        site_id,
                        plan_id,
                        final_err,
                        prod_change_ids,
                        live_calls=live_calls,
                        actor=actor,
                        locked_plan=plan,
                    )
                plan["production_promotion"] = promotion_record
                if draft_page_record is not None:
                    plan["draft_page"] = draft_page_record
                plan["status"] = "deployed"
                self.plans._replace(plan)
                write_manifest(workspace_root(self.data_dir, site_id, plan_id), plan)

        log_action(
            actor=actor,
            action="wp_production_promote",
            target="wp_sites",
            target_id=prod_site.id,
            success=True,
            details={
                "production_site_id": prod_site.id,
                "staging_site_id": staging_site.id,
                "plan_id": plan_id,
                "staging_change_id": staging_change_id,
                "change_id": primary_prod_change_id,
                "change_ids": prod_change_ids,
                "staging_approved_by": approved_by,
                "work_sha256": work_sha256,
                "artifact_kinds": artifact_kinds,
                "transport": primary_transport,
                "prod_page_status": prod_page_status,
                "live_calls": live_calls,
                "high_risk_warning": is_high_risk,
                "high_risk_backup_change_id": hr_prod_backup_id,
                "shared_backup_domain_warning": shared_backup_domain_warning,
            },
        )
        prod_msg = f"Promoverad till produktion {prod_site.id} ({', '.join(artifact_kinds)}, snapshot {primary_prod_change_id})."
        if is_high_risk and hr_prod_backup_id:
            prod_msg += f" Varning (hög risk): extra förhandsbackup {hr_prod_backup_id}."
        if shared_backup_domain_warning:
            prod_msg += (
                " OBS: produktion och staging delar backupdomän — sidan uppdaterades som "
                "status='draft' på samma instans (aktivera AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1 för att publicera vid promovering)."
            )
        return ok_result(
            prod_msg,
            plan_id=plan_id,
            site_id=prod_site.id,
            staging_site_id=staging_site.id,
            status="deployed",
            production_promotion=promotion_record,
            change_id=primary_prod_change_id,
            change_ids=prod_change_ids,
            prod_page_url=prod_page_url,
            prod_page_status=prod_page_status,
            product_results=product_results,
            executed=True,
            live_calls=live_calls,
            high_risk_warning=is_high_risk,
            high_risk_backup_change_id=hr_prod_backup_id,
            shared_backup_domain_warning=shared_backup_domain_warning,
        )

    def _record_high_risk_backup(
        self,
        *,
        target_site: Site,
        operation: str,
        plan_id: str,
        plan_kind: str,
        plan_slug: str,
        root: Path,
        code_ops: list[tuple[str, str, bytes | None, bool]],
        page_draft: dict[str, Any] | None,
        product_edits: list[dict[str, Any]] | None,
        transport: str,
        actor: str,
        metadata: dict[str, Any],
    ) -> str:
        """Record an immutable pre-execution backup snapshot before a high-risk deploy/promote."""
        file_entries: list[dict[str, Any]] | None = None
        before_files: dict[str, bytes] | None = None
        before_data: dict[str, Any] | None = None
        if code_ops:
            file_entries = []
            before_files = {}
            for op, rel, _new_bytes, _in_base in code_ops:
                mapped_op = "deleted" if op == "delete" else "updated"
                base_file = root / "base" / rel
                if base_file.is_file():
                    before_files[rel] = base_file.read_bytes()
                elif op != "delete":
                    mapped_op = "created"
                file_entries.append({"path": rel, "op": mapped_op})
        else:
            before_data = {
                "plan_id": plan_id,
                "target_site_id": target_site.id,
                "page_draft_slug": str((page_draft or {}).get("slug") or ""),
                "product_edits_count": len(product_edits or []),
            }
        row = record_high_risk_pre_backup(
            self.ledger,
            site_id=target_site.id,
            environment=target_site.environment,
            transport=str(transport or "auto"),
            actor=actor,
            operation=operation,
            plan_id=plan_id,
            target_ref=f"{plan_kind}/{plan_slug}" if plan_slug else "workspace",
            file_entries=file_entries,
            before_files=before_files,
            before_data=before_data,
            metadata=metadata,
        )
        return str(row["change_id"])

    def verify_deployment(
        self,
        site_id: str,
        plan_id: str,
        *,
        target: str = "auto",
        actor: str,
        bridge_client: Any = None,
    ) -> WpOpsResult:
        """Read-only post-deploy verification (Bridge health, canary funnel, HTTP page check, ledger)."""
        denied = self._require(actor, Permission.WP_OPS_READ, action="wp_verify_deployment")
        if denied is not None:
            return denied

        clean_pid = str(plan_id or "").strip()
        plan = self.plans.get(clean_pid, site_id=site_id) or self.plans.get(clean_pid)
        if not isinstance(plan, dict):
            return fail_result(
                "UnknownPlan",
                f"Okänd granskningsplan: {clean_pid}.",
                executed=False,
                plan_id=clean_pid,
                site_id=site_id,
            )
        owner_site_id = str(plan.get("site_id") or site_id or "").strip()
        site, prod_site, stg_site, pair_err = self._resolve_pair(owner_site_id)
        if pair_err is not None or site is None:
            return pair_err or fail_result("UnknownSite", "Okänd webbplats.", executed=False, site_id=owner_site_id)

        raw_target = str(target or "auto").strip().lower()
        plan_status = str(plan.get("status") or "").strip().lower()
        prod_prom = plan.get("production_promotion") if isinstance(plan.get("production_promotion"), dict) else {}
        stg_dep = plan.get("staging_deploy") if isinstance(plan.get("staging_deploy"), dict) else {}
        if raw_target == "auto":
            if plan_status == "deployed" or bool(prod_prom):
                resolved_target = "production"
            elif bool(stg_dep) or plan_status in {"staging_deployed", "staging_approved"}:
                resolved_target = "staging"
            else:
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte deployad till staging eller produktion (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
        elif raw_target in {"production", "prod"}:
            if not prod_prom and plan_status != "deployed":
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte promoverad till produktion (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
            resolved_target = "production"
        elif raw_target in {"staging", "stg"}:
            if not stg_dep and plan_status not in {"staging_deployed", "staging_approved"}:
                return fail_result(
                    "NotDeployedYet",
                    f"Planen {clean_pid} är ännu inte deployad till staging (status={plan_status or '-'}).",
                    executed=False,
                    plan_id=clean_pid,
                    site_id=owner_site_id,
                    status=plan_status,
                )
            resolved_target = "staging"
        else:
            return fail_result(
                "InvalidToolArguments",
                f"Ogiltigt mål '{target}' för verify_deployment.",
                executed=False,
                plan_id=clean_pid,
                site_id=owner_site_id,
            )

        if resolved_target == "production":
            target_site = prod_site or site
            deploy_meta = prod_prom
            change_id = str(deploy_meta.get("change_id") or "")
            page_url = str(deploy_meta.get("prod_page_url") or "")
            page_status = str(deploy_meta.get("prod_page_status") or "")
            shared_warn = bool(deploy_meta.get("shared_backup_domain_warning"))
        else:
            target_site = stg_site or site
            deploy_meta = stg_dep
            change_id = str(deploy_meta.get("change_id") or "")
            page_url = str(deploy_meta.get("staging_page_url") or deploy_meta.get("preview_url") or "")
            page_status = str(deploy_meta.get("staging_page_status") or "")
            shared_warn = False
        artifact_kinds = [str(k) for k in (deploy_meta.get("artifact_kinds") or []) if str(k).strip()]

        issues: list[str] = []
        warnings: list[str] = []

        snapshot_recorded = False
        if change_id:
            try:
                ledger_row = self.ledger.get_change(target_site.id, change_id) or self.ledger.get_change(
                    owner_site_id, change_id
                )
                snapshot_recorded = isinstance(ledger_row, dict)
            except Exception as exc:
                _LOG.debug("Ledger lookup failed during verify_deployment: %s", type(exc).__name__)
        if not change_id or not snapshot_recorded:
            warnings.append("Ingen verifierad rollback-snapshot hittades i Change Vault.")

        is_standalone = False
        try:
            ws = workspace_root(self.data_dir, owner_site_id, clean_pid)
            pd_data = _load_page_draft(ws)
            if isinstance(pd_data, dict):
                changed_paths = {
                    p.name
                    for p in (ws / "work").rglob("*")
                    if p.is_file()
                }
                is_standalone = changed_paths == {"page_draft.json"}
        except Exception as exc:
            _LOG.debug("Workspace page_draft inspection skipped: %s", type(exc).__name__)

        if shared_warn:
            warnings.append(
                "Produktion och staging delar backupdomän — kontrollera aktiv mall/sida separat."
            )

        bridge_ok: bool | None = None
        home_host = ""
        wp_version = str(target_site.wordpress_version or "")
        woo_version = str(target_site.woo_version or "")
        php_version = str(target_site.php_version or "")
        resolved_canaries = resolve_site_canary_paths(target_site)
        canary_paths_used: list[str] = list(resolved_canaries)
        canary_passed = 0
        canary_total = 0
        canary_failures: list[str] = []
        cache_flushed_and_retried = False
        max_latency_ms = 0
        live_calls = not is_mock_mode()

        bc = self._bridge_for(target_site, bridge_client)
        if bc is not None:
            t0 = time.monotonic()
            try:
                h_res = bc.health()
                bridge_ok = bool(isinstance(h_res, dict) and h_res.get("ok") is True)
                if isinstance(h_res, dict):
                    home_host = str(h_res.get("home_host") or urlparse(target_site.canonical_url).hostname or "")
                    wp_version = str(
                        h_res.get("wordpress_version") or h_res.get("wp_version") or wp_version
                    )
                    woo_version = str(
                        h_res.get("woocommerce_version") or h_res.get("woo_version") or woo_version
                    )
                    php_version = str(h_res.get("php_version") or php_version)
                if bridge_ok is False:
                    issues.append("Bridge /health svarade inte OK.")
            except (BridgeError, BridgeHostMismatch, Exception) as exc:
                bridge_ok = False
                issues.append(f"Bridge /health fel: {type(exc).__name__}")
            max_latency_ms = max(max_latency_ms, int((time.monotonic() - t0) * 1000))

            def _run_canaries() -> tuple[int, int, list[str], list[str], list[str]]:
                c_res = bc.canary_probe(canary_paths=canary_paths_used)
                rows = list(c_res.get("canary_results") or []) if isinstance(c_res, dict) else []
                passed = 0
                failures: list[str] = []
                c_issues: list[str] = []
                c_warnings: list[str] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    c_path = str(row.get("path") or "/")
                    c_status = int(row.get("status") or 0)
                    c_ok = bool(row.get("ok"))
                    c_fatal = bool(row.get("fatal_detected"))
                    if c_ok and not c_fatal and 200 <= c_status < 400:
                        passed += 1
                    else:
                        label = f"{c_path} ({c_status}{' fatal' if c_fatal else ''})"
                        failures.append(label)
                        if c_fatal or c_status >= 500 or c_status == 0:
                            c_issues.append(f"Kanarie fel på {label}.")
                        else:
                            c_warnings.append(f"Kanarie avvikelse på {label}.")
                return passed, len(rows), failures, c_issues, c_warnings

            t1 = time.monotonic()
            try:
                canary_passed, canary_total, canary_failures, c_issues, c_warnings = _run_canaries()
                if canary_total > 0 and canary_passed < canary_total and callable(getattr(bc, "flush_cache", None)):
                    try:
                        bc.flush_cache(scope="all")
                        cache_flushed_and_retried = True
                        r_pass, r_tot, r_fail, r_iss, r_warn = _run_canaries()
                        canary_passed = r_pass
                        canary_total = r_tot
                        canary_failures = r_fail
                        c_issues = r_iss
                        c_warnings = r_warn
                    except (BridgeError, BridgeHostMismatch, Exception) as flush_exc:
                        _LOG.debug(
                            "Post-deploy auto cache flush/reprobe skipped for %s: %s",
                            target_site.id,
                            type(flush_exc).__name__,
                        )
                issues.extend(c_issues)
                warnings.extend(c_warnings)
            except (BridgeError, BridgeHostMismatch, Exception) as exc:
                warnings.append(f"Kanarie-probe ej körbar: {type(exc).__name__}")
            max_latency_ms = max(max_latency_ms, int((time.monotonic() - t1) * 1000))
        else:
            warnings.append("Bridge ej aktiverad/konfigurerad för målsajten.")

        page_http_status: int | None = None
        page_check_status = "none"
        marker_found: bool | None = None
        if page_url:
            if page_status == "draft":
                page_check_status = "draft_requires_login"
                warnings.append(
                    "Sidan ligger som utkast (status=draft) — kräver WP-inloggning för att visas publikt."
                )
            elif is_mock_mode():
                page_http_status = 200
                page_check_status = "ok"
            else:
                expected_host = (urlparse(target_site.canonical_url).hostname or "").strip().lower()
                target_parsed = urlparse(page_url)
                actual_host = (target_parsed.hostname or "").strip().lower()
                if target_parsed.scheme not in {"http", "https"} or not actual_host or (
                    expected_host and actual_host != expected_host
                ):
                    page_check_status = "host_mismatch"
                    warnings.append(
                        f"Sid-URL värd ({actual_host or '-'}) matchar inte {expected_host or target_site.id}."
                    )
                elif bc is None:
                    page_check_status = "bridge_unavailable"
                else:
                    raw_path = target_parsed.path or "/"
                    if not raw_path.startswith("/"):
                        raw_path = f"/{raw_path}"
                    page_path: str | None = raw_path
                    if target_parsed.query and raw_path == "/":
                        pd_meta = plan.get("page_draft") if isinstance(plan.get("page_draft"), dict) else {}
                        pd_slug = str(pd_meta.get("slug") or "").strip().strip("/")
                        if pd_slug and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", pd_slug):
                            page_path = f"/{pd_slug}/"
                        else:
                            page_path = None
                            page_check_status = "query_url_skipped"
                    elif not re.fullmatch(
                        r"/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?)?", raw_path
                    ):
                        page_path = None
                        page_check_status = "unprobeable_path"

                    if page_path is not None:
                        t2 = time.monotonic()
                        try:
                            p_res = bc.canary_probe(canary_paths=[page_path])
                            p_rows = (
                                list(p_res.get("canary_results") or [])
                                if isinstance(p_res, dict)
                                else []
                            )
                            p_row = p_rows[0] if p_rows and isinstance(p_rows[0], dict) else {}
                            p_status = int(p_row.get("status") or 0)
                            p_ok = bool(p_row.get("ok"))
                            p_fatal = bool(p_row.get("fatal_detected"))
                            page_http_status = p_status if p_status > 0 else None
                            if p_fatal:
                                page_check_status = "fatal_error"
                                issues.append("PHP fatal error upptäcktes på publicerad sida.")
                            elif p_ok and 200 <= p_status < 400:
                                page_check_status = "ok"
                            else:
                                page_check_status = f"http_{p_status}" if p_status else "fetch_error"
                                target_msg = (
                                    f"Publicerad sida svarade HTTP {p_status}."
                                    if p_status
                                    else "Kunde inte verifiera sid-URL via Bridge."
                                )
                                if p_status >= 400 or p_status == 0:
                                    issues.append(target_msg)
                                else:
                                    warnings.append(target_msg)
                        except (BridgeError, BridgeHostMismatch, Exception) as exc:
                            page_check_status = "fetch_error"
                            warnings.append(
                                f"Kunde inte verifiera sid-URL via Bridge: {type(exc).__name__}"
                            )
                        max_latency_ms = max(max_latency_ms, int((time.monotonic() - t2) * 1000))

        verdict = "failed" if issues else ("warn" if warnings else "passed")
        verified_at = self._now().isoformat()
        ver_summary = {
            "verdict": verdict,
            "target": resolved_target,
            "target_site_id": target_site.id,
            "bridge_ok": bridge_ok,
            "canary_passed": canary_passed,
            "canary_total": canary_total,
            "cache_flushed_and_retried": cache_flushed_and_retried,
            "page_status": page_status,
            "page_http_status": page_http_status,
            "page_check_status": page_check_status,
            "change_id": change_id,
            "snapshot_recorded": snapshot_recorded,
            "verified_at": verified_at,
            "verified_by": str(actor or ""),
        }
        try:
            fresh_plan = self.plans.get(clean_pid, site_id=owner_site_id)
            if isinstance(fresh_plan, dict):
                fresh_plan["last_post_deploy_verification"] = ver_summary
                self.plans._replace(fresh_plan)
                write_manifest(workspace_root(self.data_dir, owner_site_id, clean_pid), fresh_plan)
        except Exception as exc:
            _LOG.debug("Failed persisting last_post_deploy_verification: %s", type(exc).__name__)

        log_action(
            actor=actor,
            action="wp_verify_deployment",
            target="wp_sites",
            target_id=target_site.id,
            success=(verdict != "failed"),
            details={
                "plan_id": clean_pid,
                "target": resolved_target,
                "verdict": verdict,
                "canary_paths": canary_paths_used,
                "canary_passed": canary_passed,
                "canary_total": canary_total,
                "cache_flushed_and_retried": cache_flushed_and_retried,
                "page_http_status": page_http_status,
            },
        )
        msg = (
            f"Verifiering ({resolved_target} · {target_site.id}): {verdict}"
            + (f", kanarie {canary_passed}/{canary_total}" if canary_total else "")
            + (f", HTTP {page_http_status}" if page_http_status is not None else "")
            + "."
        )
        return WpOpsResult(
            ok=(verdict != "failed"),
            message=msg,
            data={
                "ok": verdict != "failed",
                "verdict": verdict,
                "target": resolved_target,
                "target_site_id": target_site.id,
                "plan_id": clean_pid,
                "site_id": owner_site_id,
                "plan_status": plan_status,
                "change_id": change_id,
                "snapshot_recorded": snapshot_recorded,
                "artifact_kinds": artifact_kinds,
                "bridge_ok": bridge_ok,
                "home_host": home_host,
                "wp_version": wp_version,
                "woo_version": woo_version,
                "php_version": php_version,
                "canary_paths": canary_paths_used,
                "canary_passed": canary_passed,
                "canary_total": canary_total,
                "canary_failures": canary_failures,
                "cache_flushed_and_retried": cache_flushed_and_retried,
                "max_latency_ms": max_latency_ms,
                "page_url": page_url,
                "page_status": page_status,
                "page_http_status": page_http_status,
                "page_check_status": page_check_status,
                "marker_found": marker_found,
                "is_standalone_page_draft": is_standalone,
                "issues": issues,
                "warnings": warnings,
                "verified_at": verified_at,
                "verified_by": str(actor or ""),
                "live_calls": live_calls,
            },
        )


__all__ = ["StagingPromotionService"]
