"""Strategy, campaign, link-package, vetted-vendor, and SEO autopilot mixin for ``SeoStudioService``."""

from __future__ import annotations

import math
from typing import Any

from ecom_ops.audit import log_action
from ecom_ops.rbac import AccessDenied
from ecom_ops.seo.constants import (
    ALLOWED_LINK_TRANSITIONS,
    LINK_PACKAGE_STATUSES,
    OSCAR_ONLY_LINK_STATUSES,
)
from ecom_ops.seo.models import normalize_market, utc_now_iso
from ecom_ops.seo.planner import (
    build_campaign,
    build_link_package,
    build_strategy,
    render_link_package_brief,
    validate_link_package_inputs,
)
from ecom_ops.seo.policy import (
    classify_anchor,
    evaluate_anchor_mix,
    evaluate_cumulative_anchor_mix,
    require_link_package_approve,
    require_link_package_draft,
    require_seo_propose,
    require_seo_read,
)
from ecom_ops.seo.research_bridge import (
    run_autonomous_seo_pipeline,
    vet_link_vendors_via_web,
)
from ecom_ops.seo.service_audits import _svc_attr
from ecom_ops.seo.technical import verify_backlink_placement
from ecom_ops.seo.vendors import (
    NORDIC_DISCLOSURE_CHECKLIST,
    disclosure_checklist_for_market,
    get_vendor,
    vet_vendor_candidate,
)
from ecom_ops.wp_ops.config import data_dir_path, is_mock_mode
from ecom_ops.wp_ops.locks import LockTimeout, hold_mutation_locks, hold_site


class SeoCampaignsMixin:
    """Strategies, campaigns, link packages, vetted link shops, and autopilot methods."""

    # --- Strategies ------------------------------------------------------- #

    def create_strategy(
        self,
        *,
        site_id: str,
        actor: str,
        title: str,
        market: str | None = None,
        focus_topics: list[str] | None = None,
        goals: str = "",
        research_brief_id: str | None = None,
        serp_research: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        recent_audits = self.store.list_audits(site_id=site.id, limit=1)
        latest_audit = recent_audits[0] if recent_audits else None
        gsc_qw = (latest_audit or {}).get("gsc_quick_wins") or None
        if not gsc_qw:
            _, gsc_qw = self._fetch_gsc_quick_wins_internal(site, market=mkt, days=28)

        strategy = _svc_attr("build_strategy", build_strategy)(
            site_id=site.id,
            actor=actor_obj.name,
            title=title,
            market=mkt,
            focus_topics=focus_topics,
            goals=goals,
            latest_audit=latest_audit,
            research_brief_id=research_brief_id,
            data_dir=self.data_dir,
            gsc_quick_wins=gsc_qw,
            serp_research=serp_research,
        )
        self.store.save_strategy(strategy)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_strategy_created",
            target=site.id,
            target_id=strategy["strategy_id"],
            details={"market": mkt, "title": strategy["title"]},
        )
        return {"ok": True, "strategy": strategy}

    def list_strategies(self, site_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.list_strategies(site_id=site_id, limit=limit)

    def get_strategy(self, strategy_id: str) -> dict[str, Any] | None:
        return self.store.get_strategy(strategy_id)

    # --- Campaigns -------------------------------------------------------- #

    def create_campaign(
        self,
        *,
        site_id: str,
        actor: str,
        name: str,
        market: str | None = None,
        strategy_id: str | None = None,
        target_keywords: list[str] | None = None,
        target_urls: list[str] | None = None,
        campaign_type: str = "commercial",
        objective: str = "",
        research_brief_id: str | None = None,
        serp_research: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actor_obj = _svc_attr("require_seo_propose", require_seo_propose)(actor)
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        recent_audits = self.store.list_audits(site_id=site.id, limit=1)
        gsc_qw = ((recent_audits[0] if recent_audits else None) or {}).get("gsc_quick_wins") or None
        if not gsc_qw:
            _, gsc_qw = self._fetch_gsc_quick_wins_internal(site, market=mkt, days=28)
        campaign = _svc_attr("build_campaign", build_campaign)(
            site_id=site.id,
            actor=actor_obj.name,
            name=name,
            market=mkt,
            strategy_id=strategy_id,
            target_keywords=target_keywords,
            target_urls=target_urls,
            campaign_type=campaign_type,
            objective=objective,
            research_brief_id=research_brief_id,
            data_dir=self.data_dir,
            gsc_quick_wins=gsc_qw,
            serp_research=serp_research,
        )
        self.store.save_campaign(campaign)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_campaign_created",
            target=site.id,
            target_id=campaign["campaign_id"],
            details={"market": mkt, "name": campaign["name"], "strategy_id": strategy_id},
        )
        return {"ok": True, "campaign": campaign}

    def list_campaigns(self, site_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.list_campaigns(site_id=site_id, limit=limit)

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        return self.store.get_campaign(campaign_id)

    # --- Link Packages (Länkpaket) ---------------------------------------- #

    def _compute_cumulative_anchor_mix_for_site(
        self,
        site_id: str,
        *,
        current_targets: list[dict[str, Any]] | None = None,
        exclude_package_id: str | None = None,
        market: str = "no",
        base_url: str = "",
    ) -> dict[str, Any]:
        all_pkgs = self.store.list_link_packages(site_id=site_id, limit=200)
        hist = [
            p
            for p in all_pkgs
            if p.get("package_id") != exclude_package_id
        ]
        return _svc_attr("evaluate_cumulative_anchor_mix", evaluate_cumulative_anchor_mix)(
            current_targets or [],
            hist,
            base_url=base_url,
            market=market,
        )

    def evaluate_site_cumulative_anchor_mix(
        self,
        site_id: str,
        *,
        include_package_id: str | None = None,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Evaluate cumulative anchor-text profile across all ordered/delivered packages (+ optional draft)."""
        _svc_attr("require_seo_read", require_seo_read)(actor)
        site = self._resolve_site(site_id)
        cur_targets: list[dict[str, Any]] = []
        mkt = (
            site.resolved_market()
            if hasattr(site, "resolved_market") and callable(site.resolved_market)
            else ""
        ) or "no"
        if include_package_id:
            inc = self.store.get_link_package(include_package_id)
            if inc is not None:
                cur_targets = list(inc.get("targets") or [])
                mkt = str(inc.get("market") or mkt)
        return self._compute_cumulative_anchor_mix_for_site(
            site.id,
            current_targets=cur_targets,
            exclude_package_id=include_package_id,
            market=mkt,
            base_url=site.canonical_url,
        )

    def create_link_package(
        self,
        *,
        site_id: str,
        actor: str,
        name: str,
        market: str | None = None,
        campaign_id: str | None = None,
        budget_sek: float = 15000.0,
        link_count: int = 6,
        targets: list[dict[str, Any]] | None = None,
        notes: str = "",
        recommended_vendors: list[dict[str, Any]] | None = None,
        selected_vendor_id: str | None = None,
        vendor_vetting_summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actor_obj = _svc_attr("require_link_package_draft", require_link_package_draft)(actor)
        budget, count = _svc_attr("validate_link_package_inputs", validate_link_package_inputs)(
            budget_sek, link_count
        )
        site = self._resolve_site(site_id, market=market)
        raw_mkt = str(market or "").strip().lower()
        if not raw_mkt and hasattr(site, "resolved_market") and callable(site.resolved_market):
            raw_mkt = str(site.resolved_market() or "").strip().lower()
        mkt = _svc_attr("normalize_market", normalize_market)(raw_mkt or "no")
        pkg = _svc_attr("build_link_package", build_link_package)(
            site_id=site.id,
            actor=actor_obj.name,
            name=name,
            market=mkt,
            campaign_id=campaign_id,
            budget_sek=budget,
            link_count=count,
            targets=targets,
            notes=notes,
            base_url=site.canonical_url,
            recommended_vendors=recommended_vendors,
            selected_vendor_id=selected_vendor_id,
            vendor_vetting_summary=vendor_vetting_summary,
        )
        cum_mix = self._compute_cumulative_anchor_mix_for_site(
            site.id,
            current_targets=list(pkg.get("targets") or []),
            exclude_package_id=pkg["package_id"],
            market=mkt,
            base_url=site.canonical_url,
        )
        pkg["cumulative_anchor_mix"] = cum_mix
        self.store.save_link_package(pkg)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_link_package_created",
            target=site.id,
            target_id=pkg["package_id"],
            details={
                "market": mkt,
                "budget_sek": pkg["budget_sek"],
                "link_count": pkg["link_count"],
                "guardrail_blocked": pkg["guardrail_blocked"],
            },
        )
        return {"ok": True, "package": pkg, "cumulative_anchor_mix": cum_mix}

    def list_link_packages(self, site_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.list_link_packages(site_id=site_id, limit=limit)

    def get_link_package(self, package_id: str) -> dict[str, Any] | None:
        pkg = self.store.get_link_package(package_id)
        if pkg is None:
            return None
        sid = str(pkg.get("site_id") or "")
        if sid:
            mkt = str(pkg.get("market") or "no")
            base_url = ""
            try:
                base_url = self._resolve_site(sid, market=mkt).canonical_url
            except ValueError:
                base_url = ""
            pkg["cumulative_anchor_mix"] = self._compute_cumulative_anchor_mix_for_site(
                sid,
                current_targets=list(pkg.get("targets") or []),
                exclude_package_id=package_id,
                market=mkt,
                base_url=base_url,
            )
        return pkg

    def update_link_package_draft(
        self,
        package_id: str,
        *,
        name: str | None = None,
        budget_sek: float | None = None,
        targets: list[dict[str, Any]] | None = None,
        notes: str | None = None,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Edit a link-package draft (only allowed when ``status == 'draft'``) and re-evaluate anchor mixes."""
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)

        try:
            actor_obj = _svc_attr("require_link_package_draft", require_link_package_draft)(actor)
        except access_denied_cls as exc:
            return {
                "ok": False,
                "link_package": None,
                "cumulative_anchor_mix": None,
                "error_class": "AccessDenied",
                "message": str(exc),
            }

        initial_pkg = self.store.get_link_package(package_id)
        if initial_pkg is None:
            return {
                "ok": False,
                "link_package": None,
                "cumulative_anchor_mix": None,
                "error_class": "PackageNotFound",
                "message": f"Länkpaket '{package_id}' hittades inte.",
            }

        lock_site_id = str(initial_pkg.get("site_id") or "default").strip().lower()
        lock_dir = (getattr(self, "data_dir", None) or data_dir_path()) / "locks"
        try:
            with (
                hold_mut_fn(f"site:{lock_site_id}", timeout=60.0, lock_dir=lock_dir),
                hold_site_fn(lock_site_id),
            ):
                pkg = self.store.get_link_package(package_id)
            if pkg is None:
                return {
                    "ok": False,
                    "link_package": None,
                    "cumulative_anchor_mix": None,
                    "error_class": "PackageNotFound",
                    "message": f"Länkpaket '{package_id}' hittades inte.",
                }
            if str(pkg.get("status") or "").lower() != "draft":
                return {
                    "ok": False,
                    "link_package": pkg,
                    "cumulative_anchor_mix": pkg.get("cumulative_anchor_mix"),
                    "error_class": "InvalidStatus",
                    "message": f"Endast utkast (draft) kan redigeras — nuvarande status är '{pkg.get('status')}'.",
                }

            mkt = _svc_attr("normalize_market", normalize_market)(str(pkg.get("market") or "no"))
            new_name = (
                " ".join(str(name).strip().split())
                if name is not None and str(name).strip()
                else str(pkg.get("name") or "")
            )
            new_notes = str(notes).strip() if notes is not None else str(pkg.get("notes") or "")
            raw_targets = targets if targets is not None else list(pkg.get("targets") or [])
            dict_targets = [r for r in raw_targets if isinstance(r, dict)]
            new_budget_raw = budget_sek if budget_sek is not None else float(pkg.get("budget_sek") or 15000.0)
            new_budget, new_count = _svc_attr(
                "validate_link_package_inputs", validate_link_package_inputs
            )(new_budget_raw, len(dict_targets))

            classify_fn = _svc_attr("classify_anchor", classify_anchor)
            avg_cost = round(new_budget / new_count, 2)
            total_weeks = max(4, min(12, math.ceil(new_count / 1.5) * 2))
            existing_targets = list(pkg.get("targets") or [])
            normalized_targets: list[dict[str, Any]] = []
            drip_buckets: dict[int, list[int]] = {}
            for idx, row in enumerate(dict_targets, start=1):
                prev = existing_targets[idx - 1] if idx - 1 < len(existing_targets) else {}
                t_url = str(row.get("target_url") or row.get("url") or "").strip()
                t_anchor = str(row.get("anchor_text") or row.get("anchor") or "").strip()
                t_kw = str(row.get("keyword") or row.get("primary_keyword") or prev.get("keyword") or "").strip()
                t_type = str(row.get("anchor_type") or "").strip().lower() or classify_fn(
                    t_anchor, target_url=t_url, keyword=t_kw, market=mkt
                )
                default_week = 1 if new_count <= 1 else 1 + math.floor(((idx - 1) / (new_count - 1)) * (total_weeks - 1))
                try:
                    raw_wk = row.get("target_week")
                    week = int(raw_wk) if raw_wk is not None and str(raw_wk).strip() != "" else default_week
                except (TypeError, ValueError):
                    week = default_week
                week = max(1, min(total_weeks, week))
                drip_buckets.setdefault(week, []).append(idx)
                item = {
                    **prev,
                    **row,
                    "index": idx,
                    "target_url": t_url,
                    "anchor_text": t_anchor,
                    "anchor_type": t_type,
                    "keyword": t_kw,
                    "target_week": week,
                    "estimated_cost_sek": avg_cost,
                }
                item.setdefault("article_angle", str(prev.get("article_angle") or "Redaktionell nordisk köpguide"))
                item.setdefault("min_dr", int(prev.get("min_dr") or 30))
                item.setdefault("language", str(prev.get("language") or {"no": "nb-NO", "se": "sv-SE", "dk": "da-DK"}[mkt]))
                item.setdefault("tld_preference", str(prev.get("tld_preference") or f".{mkt}"))
                item.setdefault("rel_guidance", str(prev.get("rel_guidance") or "dofollow"))
                item.setdefault("placement_type", str(prev.get("placement_type") or "editorial_guest_article"))
                normalized_targets.append(item)

            mix_report = _svc_attr("evaluate_anchor_mix", evaluate_anchor_mix)(
                normalized_targets,
                market=mkt,
                link_count=len(normalized_targets),
                notes=new_notes,
                name=new_name,
            )
            cum_mix = self._compute_cumulative_anchor_mix_for_site(
                lock_site_id,
                current_targets=normalized_targets,
                exclude_package_id=package_id,
                market=mkt,
            )

            now = _svc_attr("utc_now_iso", utc_now_iso)()
            pkg["name"] = new_name
            pkg["budget_sek"] = round(new_budget, 2)
            pkg["link_count"] = len(normalized_targets)
            pkg["targets"] = normalized_targets
            pkg["notes"] = new_notes
            pkg["anchor_mix"] = mix_report.to_dict()
            pkg["cumulative_anchor_mix"] = cum_mix
            pkg["guardrail_warnings"] = list(dict.fromkeys([*mix_report.warnings, *cum_mix.get("warnings", [])]))
            pkg["blocking_reasons"] = list(dict.fromkeys([*mix_report.blocking_reasons, *cum_mix.get("blocking_reasons", [])]))
            pkg["guardrail_blocked"] = bool(mix_report.guardrail_blocked or cum_mix.get("guardrail_blocked"))
            pkg["drip_plan"] = [
                {
                    "week": wk,
                    "links_scheduled": len(idxs),
                    "placement_indices": idxs,
                    "velocity_note": "Jämn, naturlig publiceringstakt utan länkspikar.",
                }
                for wk, idxs in sorted(drip_buckets.items())
            ]
            pkg["cost_breakdown"] = {
                "total_budget_sek": round(new_budget, 2),
                "link_count": len(normalized_targets),
                "avg_cost_per_link_sek": avg_cost,
                "currency": "SEK",
                "note": "Endast estimat och beställningsunderlag — inga automatiska köp eller betalningar utförs.",
            }
            pkg["updated_at"] = now
            history = list(pkg.get("history") or [])
            history.append(
                {
                    "from_status": "draft",
                    "to_status": "draft",
                    "actor": actor_obj.name,
                    "note": "Utkast uppdaterat i SEO Studio",
                    "at": now,
                }
            )
            pkg["history"] = history
            _fn, _ct, md_body = _svc_attr("render_link_package_brief", render_link_package_brief)(
                pkg, fmt="md"
            )
            pkg["brief_markdown"] = md_body

            if not self.store.compare_and_swap_link_package(
                package_id, expected_status="draft", new_pkg=pkg
            ):
                return {
                    "ok": False,
                    "link_package": self.store.get_link_package(package_id),
                    "cumulative_anchor_mix": cum_mix,
                    "error_class": "ConcurrentModification",
                    "message": "Länkpaketet ändrades samtidigt av en annan begäran.",
                }

            _svc_attr("log_action", log_action)(
                actor=actor_obj.name,
                action="seo_link_package_draft_updated",
                target=lock_site_id,
                target_id=package_id,
                success=True,
                details={"link_count": pkg["link_count"], "guardrail_blocked": pkg["guardrail_blocked"]},
            )
            return {
                "ok": True,
                "link_package": pkg,
                "package": pkg,
                "cumulative_anchor_mix": cum_mix,
            }
        except LockTimeout as exc:
            return {
                "ok": False,
                "link_package": None,
                "cumulative_anchor_mix": None,
                "error_class": "LockTimeout",
                "message": exc.message,
            }

    def record_link_delivery(
        self,
        package_id: str,
        *,
        target_index: int,
        published_url: str,
        published_at: str = "",
        actor: str = "oscar",
    ) -> dict[str, Any]:
        """Record a live published URL for a placement target (Oscar ``MARKETING_MUTATE`` ONLY)."""
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)

        try:
            actor_obj = _svc_attr("require_link_package_approve", require_link_package_approve)(actor)
        except access_denied_cls as exc:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "AccessDenied",
                "message": str(exc),
            }

        clean_url = str(published_url or "").strip()
        if not clean_url.startswith(("https://", "http://")):
            return {
                "ok": False,
                "link_package": None,
                "error_class": "InvalidUrl",
                "message": "published_url måste börja med https:// eller http://.",
            }

        initial = self.store.get_link_package(package_id)
        if initial is None:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "PackageNotFound",
                "message": f"Länkpaket '{package_id}' hittades inte.",
            }

        lock_site_id = str(initial.get("site_id") or "default").strip().lower()
        lock_dir = (getattr(self, "data_dir", None) or data_dir_path()) / "locks"
        try:
            with (
                hold_mut_fn(f"site:{lock_site_id}", timeout=60.0, lock_dir=lock_dir),
                hold_site_fn(lock_site_id),
            ):
                pkg = self.store.get_link_package(package_id)
            if pkg is None:
                return {
                    "ok": False,
                    "link_package": None,
                    "error_class": "PackageNotFound",
                    "message": f"Länkpaket '{package_id}' hittades inte.",
                }
            cur_status = str(pkg.get("status") or "draft").lower()
            idx_int = int(target_index)
            targets = list(pkg.get("targets") or [])
            matched_t: dict[str, Any] | None = None
            for t in targets:
                if int(t.get("index") or 0) == idx_int:
                    matched_t = t
                    break
            if matched_t is None:
                return {
                    "ok": False,
                    "link_package": pkg,
                    "error_class": "TargetNotFound",
                    "message": f"Placering #{idx_int} hittades inte i länkpaket '{package_id}'.",
                }

            now = _svc_attr("utc_now_iso", utc_now_iso)()
            matched_t["published_url"] = clean_url
            matched_t["published_at"] = str(published_at or "").strip() or now
            pkg["targets"] = targets
            pkg["updated_at"] = now
            history = list(pkg.get("history") or [])
            history.append(
                {
                    "from_status": cur_status,
                    "to_status": cur_status,
                    "actor": actor_obj.name,
                    "note": f"Leverans registrerad för placering #{idx_int}: {clean_url}",
                    "at": now,
                }
            )
            pkg["history"] = history
            if not self.store.compare_and_swap_link_package(
                package_id, expected_status=cur_status, new_pkg=pkg
            ):
                return {
                    "ok": False,
                    "link_package": self.store.get_link_package(package_id),
                    "error_class": "ConcurrentModification",
                    "message": "Länkpaketet ändrades samtidigt av en annan begäran — försök igen.",
                }
            _svc_attr("log_action", log_action)(
                actor=actor_obj.name,
                action="seo_link_delivery_recorded",
                target=lock_site_id,
                target_id=package_id,
                success=True,
                details={"target_index": idx_int, "published_url": clean_url},
            )
            return {"ok": True, "link_package": pkg, "package": pkg}
        except LockTimeout as exc:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "LockTimeout",
                "message": exc.message,
            }

    def verify_link_package(
        self,
        package_id: str,
        *,
        actor: str = "jonatan",
        fetcher: Any = None,
    ) -> dict[str, Any]:
        """Verify all targets in a link package that have a recorded ``published_url`` and persist report."""
        actor_obj = _svc_attr("require_seo_read", require_seo_read)(actor)
        pkg = self.store.get_link_package(package_id)
        if pkg is None:
            return {
                "ok": False,
                "package_id": package_id,
                "verified_count": 0,
                "issue_count": 0,
                "results": [],
                "error_class": "PackageNotFound",
                "message": f"Länkpaket '{package_id}' hittades inte.",
            }

        verify_fn = _svc_attr("verify_backlink_placement", verify_backlink_placement)
        mock = _svc_attr("is_mock_mode", is_mock_mode)()
        results: list[dict[str, Any]] = []
        verified_count = 0
        issue_count = 0
        targets = list(pkg.get("targets") or [])

        for t in targets:
            pub_url = str(t.get("published_url") or "").strip()
            if not pub_url:
                continue
            v = verify_fn(
                pub_url,
                expected_target_url=str(t.get("target_url") or ""),
                expected_anchor=str(t.get("anchor_text") or ""),
                fetcher=fetcher,
                use_mock=mock,
            )
            entry = {"target_index": int(t.get("index") or 0), **v}
            t["verification"] = entry
            results.append(entry)
            if v.get("verified"):
                verified_count += 1
            if v.get("issues"):
                issue_count += len(v["issues"])

        now = _svc_attr("utc_now_iso", utc_now_iso)()
        pkg["targets"] = targets
        pkg["verification"] = {
            "checked_at": now,
            "checked_by": actor_obj.name,
            "checked_count": len(results),
            "verified_count": verified_count,
            "issue_count": issue_count,
            "results": results,
        }
        pkg["updated_at"] = now
        self.store.save_link_package(pkg)
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_link_package_verified",
            target=str(pkg.get("site_id") or ""),
            target_id=package_id,
            success=True,
            details={"checked": len(results), "verified": verified_count, "issues": issue_count},
        )
        return {
            "ok": True,
            "package_id": package_id,
            "verified_count": verified_count,
            "issue_count": issue_count,
            "results": results,
        }

    def transition_link_package(
        self,
        *,
        package_id: str,
        actor: str,
        new_status: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Advance a link-package order brief through the strict HITL approval state machine."""
        link_statuses = _svc_attr("LINK_PACKAGE_STATUSES", LINK_PACKAGE_STATUSES)
        oscar_only = _svc_attr("_OSCAR_ONLY_LINK_STATUSES", OSCAR_ONLY_LINK_STATUSES)
        allowed_transitions = _svc_attr("_ALLOWED_LINK_TRANSITIONS", ALLOWED_LINK_TRANSITIONS)
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        log_fn = _svc_attr("log_action", log_action)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)

        target_status = str(new_status or "").strip().lower()
        if target_status not in link_statuses:
            return {
                "ok": False,
                "package": None,
                "error_class": "InvalidStatus",
                "message": f"Ogiltig status '{new_status}'. Tillåtna: {', '.join(link_statuses)}.",
            }

        try:
            if target_status in oscar_only:
                actor_obj = _svc_attr("require_link_package_approve", require_link_package_approve)(actor)
            else:
                actor_obj = _svc_attr("require_link_package_draft", require_link_package_draft)(actor)
        except access_denied_cls as exc:
            log_fn(
                actor=str(actor or "unknown"),
                action="seo_link_package_transition_denied",
                target="seo_link_package",
                target_id=package_id,
                success=False,
                details={"new_status": target_status, "reason": str(exc)},
            )
            return {
                "ok": False,
                "package": None,
                "error_class": "AccessDenied",
                "message": str(exc),
            }

        initial_pkg = self.store.get_link_package(package_id)
        if initial_pkg is None:
            return {
                "ok": False,
                "package": None,
                "error_class": "PackageNotFound",
                "message": f"Länkpaket '{package_id}' hittades inte.",
            }

        lock_site_id = str(initial_pkg.get("site_id") or "default").strip().lower()
        lock_dir = (getattr(self, "data_dir", None) or data_dir_path()) / "locks"
        try:
            with (
                hold_mut_fn(f"site:{lock_site_id}", timeout=60.0, lock_dir=lock_dir),
                hold_site_fn(lock_site_id),
            ):
                pkg = self.store.get_link_package(package_id)
            if pkg is None:
                return {
                    "ok": False,
                    "package": None,
                    "error_class": "PackageNotFound",
                    "message": f"Länkpaket '{package_id}' hittades inte.",
                }

            cur_status = str(pkg.get("status") or "draft").lower()
            allowed_next = allowed_transitions.get(cur_status, frozenset())
            if target_status not in allowed_next:
                return {
                    "ok": False,
                    "package": pkg,
                    "error_class": "InvalidTransition",
                    "message": f"Kan inte byta status från '{cur_status}' till '{target_status}'.",
                }

            if target_status in {"ready_for_review", "approved_for_manual_order"}:
                fresh_mix = _svc_attr("evaluate_anchor_mix", evaluate_anchor_mix)(
                    list(pkg.get("targets") or []),
                    market=str(pkg.get("market") or "no"),
                    link_count=len(pkg.get("targets") or []),
                    notes=str(pkg.get("notes") or ""),
                    name=str(pkg.get("name") or ""),
                )
                pkg["anchor_mix"] = fresh_mix.to_dict()
                pkg["guardrail_warnings"] = list(fresh_mix.warnings)
                pkg["guardrail_blocked"] = bool(fresh_mix.guardrail_blocked)
                pkg["blocking_reasons"] = list(fresh_mix.blocking_reasons)
                if fresh_mix.guardrail_blocked:
                    reasons = "; ".join(
                        pkg.get("blocking_reasons")
                        or ["Ankartext-mix eller anti-spam-guardrail bruten."]
                    )
                    log_fn(
                        actor=actor_obj.name,
                        action="seo_link_package_guardrail_blocked",
                        target=pkg["site_id"],
                        target_id=package_id,
                        success=False,
                        details={"new_status": target_status, "reasons": reasons},
                    )
                    return {
                        "ok": False,
                        "package": pkg,
                        "error_class": "GuardrailBlocked",
                        "message": f"Länkpaketet är blockerat av anti-spam/ankartext-guardrail: {reasons}",
                    }

            now = _svc_attr("utc_now_iso", utc_now_iso)()
            pkg["status"] = target_status
            pkg["updated_at"] = now
            history = list(pkg.get("history") or [])
            history.append(
                {
                    "from_status": cur_status,
                    "to_status": target_status,
                    "actor": actor_obj.name,
                    "note": str(note or "").strip(),
                    "at": now,
                }
            )
            pkg["history"] = history
            _fn, _ct, md_body = _svc_attr("render_link_package_brief", render_link_package_brief)(
                pkg, fmt="md"
            )
            pkg["brief_markdown"] = md_body
            if not self.store.compare_and_swap_link_package(
                package_id, expected_status=cur_status, new_pkg=pkg
            ):
                return {
                    "ok": False,
                    "package": self.store.get_link_package(package_id),
                    "error_class": "ConcurrentModification",
                    "message": "Länkpaketet ändrades samtidigt av en annan begäran — försök igen.",
                }

            log_fn(
                actor=actor_obj.name,
                action="seo_link_package_transition",
                target=pkg["site_id"],
                target_id=package_id,
                success=True,
                details={
                    "from_status": cur_status,
                    "to_status": target_status,
                    "note": str(note or "")[:160],
                },
            )
            return {
                "ok": True,
                "package": pkg,
                "error_class": "",
                "message": f"Status uppdaterad: {cur_status} -> {target_status}.",
            }
        except LockTimeout as exc:
            return {
                "ok": False,
                "package": None,
                "error_class": "LockTimeout",
                "message": exc.message,
            }

    def export_link_package(
        self,
        package_id: str,
        *,
        fmt: str = "md",
        actor: str | None = None,
    ) -> tuple[str, str, str]:
        """Export a link-package supplier brief as ``(filename, content_type, body)``."""
        if actor is not None:
            _svc_attr("require_seo_read", require_seo_read)(actor)
        pkg = self.store.get_link_package(package_id)
        if pkg is None:
            raise KeyError(f"Link package not found: {package_id}")
        return _svc_attr("render_link_package_brief", render_link_package_brief)(pkg, fmt=fmt)

    # --- Vetted Nordic Link-Shop Selector & Autonomous SEO Autopilot ---- #

    def vet_link_vendors(
        self,
        *,
        market: str | None = None,
        budget_sek: float = 15000.0,
        link_count: int = 6,
        goal: str = "organic_growth",
        include_web_research: bool = True,
        actor: str = "jonatan",
        brand_url_generic_pct: float = 70.0,
        anchor_guardrail_blocked: bool = False,
    ) -> dict[str, Any]:
        """Vet and rank top 2–3 white-hat Nordic SEO link shops (read-only; zero purchases)."""
        actor_obj = _svc_attr("require_seo_read", require_seo_read)(actor)
        budget, count = _svc_attr("validate_link_package_inputs", validate_link_package_inputs)(
            budget_sek, link_count
        )
        mkt = _svc_attr("normalize_market", normalize_market)(market or "no")
        res = _svc_attr("vet_link_vendors_via_web", vet_link_vendors_via_web)(
            mkt,
            actor=actor_obj.name,
            budget_sek=budget,
            link_count=count,
            goal=goal,
            brand_url_generic_pct=brand_url_generic_pct,
            anchor_guardrail_blocked=anchor_guardrail_blocked,
            include_web_research=include_web_research,
            data_dir=self.data_dir,
        )
        _svc_attr("log_action", log_action)(
            actor=actor_obj.name,
            action="seo_link_vendors_vetted",
            target=mkt,
            details={
                "budget_sek": budget,
                "link_count": count,
                "selected_vendor_id": res.get("selected_vendor_id"),
                "recommended_tier": res.get("recommended_tier"),
                "web_vetting_used": res.get("web_vetting_used"),
            },
        )
        return res

    def select_link_package_vendor(
        self,
        package_id: str,
        *,
        vendor_id: str,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Select a vetted white-hat link shop on a ``draft`` link package (refuses non-draft & rejected shops)."""
        access_denied_cls = _svc_attr("AccessDenied", AccessDenied)
        hold_site_fn = _svc_attr("hold_site", hold_site)
        hold_mut_fn = _svc_attr("hold_mutation_locks", hold_mutation_locks)

        try:
            actor_obj = _svc_attr("require_link_package_draft", require_link_package_draft)(actor)
        except access_denied_cls as exc:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "AccessDenied",
                "message": str(exc),
            }

        initial_pkg = self.store.get_link_package(package_id)
        if initial_pkg is None:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "PackageNotFound",
                "message": f"Länkpaket '{package_id}' hittades inte.",
            }

        lock_site_id = str(initial_pkg.get("site_id") or "default").strip().lower()
        lock_dir = (getattr(self, "data_dir", None) or data_dir_path()) / "locks"
        try:
            with (
                hold_mut_fn(f"site:{lock_site_id}", timeout=60.0, lock_dir=lock_dir),
                hold_site_fn(lock_site_id),
            ):
                pkg = self.store.get_link_package(package_id)
            if pkg is None:
                return {
                    "ok": False,
                    "link_package": None,
                    "error_class": "PackageNotFound",
                    "message": f"Länkpaket '{package_id}' hittades inte.",
                }
            if str(pkg.get("status") or "").lower() != "draft":
                return {
                    "ok": False,
                    "link_package": pkg,
                    "error_class": "InvalidStatus",
                    "message": (
                        f"Leverantör kan endast ändras i status 'draft' — nuvarande status är '{pkg.get('status')}'."
                    ),
                }

            mkt = _svc_attr("normalize_market", normalize_market)(str(pkg.get("market") or "no"))
            clean_vid = str(vendor_id or "").strip().lower()
            curated = _svc_attr("get_vendor", get_vendor)(clean_vid)
            existing_recs = [v for v in (pkg.get("recommended_vendors") or []) if isinstance(v, dict)]
            rec_match = next(
                (v for v in existing_recs if str(v.get("vendor_id") or "").strip().lower() == clean_vid),
                None,
            )
            if curated is None and rec_match is None:
                return {
                    "ok": False,
                    "link_package": pkg,
                    "error_class": "VendorNotFound",
                    "message": f"Okänd eller ej granskad länkleverantör: '{vendor_id}'.",
                }

            vet_target = curated if curated is not None else rec_match
            vet = _svc_attr("vet_vendor_candidate", vet_vendor_candidate)(vet_target, market=mkt)
            if vet["hard_reject"] or not vet["eligible"]:
                return {
                    "ok": False,
                    "link_package": pkg,
                    "error_class": "VendorRejected",
                    "message": (
                        f"Leverantören '{vendor_id}' är inte godkänd av anti-PBN-granskningen: "
                        f"{'; '.join(vet.get('hard_reject_reasons') or ['poäng < 70'])}"
                    ),
                }

            resolved_vid = str(vet["vendor_id"])
            if not any(str(v.get("vendor_id") or "").lower() == resolved_vid for v in existing_recs):
                # Populate recommended_vendors with matched candidates including this vetted shop
                matched = _svc_attr("vet_link_vendors_via_web", vet_link_vendors_via_web)(
                    mkt,
                    actor=actor_obj.name,
                    budget_sek=float(pkg.get("budget_sek") or 15000.0),
                    link_count=int(pkg.get("link_count") or 6),
                    include_web_research=False,
                    data_dir=self.data_dir,
                )
                cands = list(matched.get("candidates") or [])
                if not any(str(v.get("vendor_id") or "").lower() == resolved_vid for v in cands) and curated is not None:
                    cands.append(
                        {
                            "vendor_id": curated.vendor_id,
                            "name": curated.name,
                            "domain": curated.domain,
                            "url": curated.url,
                            "business_model": curated.business_model,
                            "rank": len(cands) + 1,
                            "rank_score": float(vet["vetting_score"]),
                            "fit_score": float(vet["vetting_score"]),
                            "vetting_score": vet["vetting_score"],
                            "vetting_status": vet["vetting_status"],
                            "estimated_unit_sek_range": list(curated.typical_price_per_link_sek),
                            "guarantee_months": curated.guarantee_months,
                            "order_workflow_notes": curated.order_workflow_notes,
                            "provenance": "curated_catalog",
                        }
                    )
                disclosure = _svc_attr("NORDIC_DISCLOSURE_CHECKLIST", NORDIC_DISCLOSURE_CHECKLIST)
                fallback_checklist = (
                    disclosure[mkt]
                    if mkt in disclosure
                    else disclosure_checklist_for_market(mkt)
                )
                pkg["recommended_vendors"] = cands
                pkg["vendor_vetting_summary"] = {
                    **(pkg.get("vendor_vetting_summary") or {}),
                    "recommended_tier": matched.get("recommended_tier", ""),
                    "disclosure_checklist": list(
                        matched.get("disclosure_checklist") or fallback_checklist
                    ),
                }

            now = _svc_attr("utc_now_iso", utc_now_iso)()
            pkg["selected_vendor_id"] = resolved_vid
            pkg["updated_at"] = now
            history = list(pkg.get("history") or [])
            history.append(
                {
                    "from_status": "draft",
                    "to_status": "draft",
                    "actor": actor_obj.name,
                    "note": f"Valde granskad länkleverantör: {vet['name']} ({resolved_vid})",
                    "at": now,
                }
            )
            pkg["history"] = history
            _fn, _ct, md_body = _svc_attr("render_link_package_brief", render_link_package_brief)(
                pkg, fmt="md"
            )
            pkg["brief_markdown"] = md_body

            if not self.store.compare_and_swap_link_package(
                package_id, expected_status="draft", new_pkg=pkg
            ):
                return {
                    "ok": False,
                    "link_package": self.store.get_link_package(package_id),
                    "error_class": "ConcurrentModification",
                    "message": "Länkpaketet ändrades samtidigt av en annan begäran.",
                }

            _svc_attr("log_action", log_action)(
                actor=actor_obj.name,
                action="seo_link_package_vendor_selected",
                target=lock_site_id,
                target_id=package_id,
                success=True,
                details={"vendor_id": resolved_vid, "vetting_score": vet["vetting_score"]},
            )
            return {"ok": True, "link_package": pkg, "package": pkg}
        except LockTimeout as exc:
            return {
                "ok": False,
                "link_package": None,
                "error_class": "LockTimeout",
                "message": exc.message,
            }

    def run_seo_autopilot(
        self,
        site_id: str,
        *,
        topic: str = "",
        market: str | None = None,
        budget_sek: float = 15000.0,
        link_count: int = 6,
        include_web_research: bool = True,
        include_vendor_vetting: bool = True,
        include_batch_fixes: bool = False,
        start_deep_research: bool = False,
        actor: str = "jonatan",
    ) -> dict[str, Any]:
        """Run the end-to-end autonomous SEO pipeline (strictly HITL; zero silent writes or purchases)."""
        return _svc_attr("run_autonomous_seo_pipeline", run_autonomous_seo_pipeline)(
            self,
            site_id=site_id,
            actor=actor,
            market=market,
            topic=topic,
            budget_sek=budget_sek,
            link_count=link_count,
            include_web_research=include_web_research,
            include_vendor_vetting=include_vendor_vetting,
            include_batch_fixes=include_batch_fixes,
            start_deep_research=start_deep_research,
        )


__all__ = ["SeoCampaignsMixin"]
