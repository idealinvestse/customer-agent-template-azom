"""SiteLocalizationOrchestrator: autonomous, iterative, goal-directed total-site translation loop."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ecom_ops.i18n.applier import StagingTranslationApplier
from ecom_ops.i18n.discover import DiscoveryManifest, SiteDiscoveryEngine
from ecom_ops.i18n.service import LocalizationService
from ecom_ops.i18n.store import I18nStore
from ecom_ops.i18n.verifier import SiteReadinessReport, StagingLocalizationVerifier
from ecom_ops.seo.market_map import MarketSyncMap
from ecom_ops.wp_ops.change_ledger import ChangeLedger


class SiteLocalizationOrchestrator:
    """Drives Discover -> Plan -> Translate/Self-Repair -> Apply to Staging -> Verify -> Converge."""

    def __init__(
        self,
        *,
        discovery: SiteDiscoveryEngine | None = None,
        service: LocalizationService | None = None,
        applier: StagingTranslationApplier | None = None,
        verifier: StagingLocalizationVerifier | None = None,
        store: I18nStore | None = None,
        market_map: MarketSyncMap | None = None,
        ledger: ChangeLedger | None = None,
        woo_client: Any = None,
        wp_client: Any = None,
        bridge_client: Any = None,
        seo_service: Any = None,
        data_dir: Path | None = None,
        registry_path: Path | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.store = store or (service.store if service is not None else I18nStore(data_dir=data_dir))
        self.market_map = market_map or MarketSyncMap(data_dir=data_dir)
        self.ledger = ledger or ChangeLedger(data_dir=data_dir)
        self.service = service or LocalizationService(store=self.store, data_dir=data_dir)
        self.discovery = discovery or SiteDiscoveryEngine(
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            market_map=self.market_map,
            data_dir=data_dir,
        )
        self.applier = applier or StagingTranslationApplier(
            store=self.store,
            market_map=self.market_map,
            ledger=self.ledger,
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            seo_service=seo_service,
            data_dir=data_dir,
            registry_path=registry_path,
        )
        self.verifier = verifier or StagingLocalizationVerifier(
            woo_client=woo_client,
            wp_client=wp_client,
            bridge_client=bridge_client,
            glossary=self.service.glossary,
            market_pack=self.service.market_pack,
        )

    @staticmethod
    def _match_next_wave_item_ids(
        all_items: list[dict[str, Any]],
        next_wave_items: list[dict[str, Any]],
    ) -> list[str]:
        by_triple: dict[tuple[str, str, str], str] = {}
        by_pair: dict[tuple[str, str], list[str]] = {}
        for it in all_items:
            iid = str(it.get("item_id") or "")
            if not iid or int(it.get("human_locked") or 0) == 1:
                continue
            et = str(it.get("entity_type") or "")
            eid = str(it.get("source_entity_id") or "")
            fp = str(it.get("field_path") or "")
            by_triple[(et, eid, fp)] = iid
            by_pair.setdefault((et, eid), []).append(iid)

        matched: list[str] = []
        for nw in next_wave_items:
            et = str(nw.get("entity_type") or "")
            eid = str(nw.get("source_entity_id") or "")
            fp = str(nw.get("field_path") or "")
            iid = by_triple.get((et, eid, fp))
            if iid:
                matched.append(iid)
            elif (et, eid) in by_pair:
                matched.extend(by_pair[(et, eid)])
        # Also include any explicitly failed/needs_review non-locked items
        for it in all_items:
            if int(it.get("human_locked") or 0) == 1:
                continue
            if str(it.get("status") or "") in {"failed", "rejected"}:
                matched.append(str(it["item_id"]))
        return list(dict.fromkeys(matched))

    def run_autonomous(
        self,
        source_site_id: str,
        target_site_id: str,
        *,
        actor: str = "oscar",
        mode: str = "full",
        apply_to_staging: bool = False,
        max_waves: int = 3,
        target_readiness_score: float = 95.0,
        max_items: int | None = None,
        budget_cap_usd: float | None = None,
        target_site: Any = None,
        source_host: str = "azom.no",
        target_host: str = "",
        rendered_pages: dict[str, dict[str, Any] | str] | None = None,
        legal_replacements: dict[str, str] | None = None,
        include_needs_review_on_staging: bool = False,
        apply_packs: bool = False,
        propose_redirects: bool = True,
        waves: Iterable[int] | None = None,
    ) -> dict[str, Any]:
        """Run an autonomous, iterative, goal-directed total-site localization up to ``max_waves``."""
        # If staging apply is requested, validate the staging-only safety gate UP FRONT before spending tokens!
        if apply_to_staging:
            self.applier._resolve_and_verify_staging(target_site_id, target_site=target_site)
            self.applier._enforce_write_gates(dry_run=False)

        # ------------------------------------------------------------------ #
        # WAVE 0: Full or incremental surface discovery + job planning
        # ------------------------------------------------------------------ #
        manifest: DiscoveryManifest = self.discovery.discover_site(
            source_site_id,
            target_site_id,
            mode=mode,
            waves=waves,
        )
        plan_res = self.service.plan(
            source_site_id=source_site_id,
            target_site_id=target_site_id,
            items=manifest.items,
            mode=mode,
            actor=actor,
            budget_cap_usd=budget_cap_usd,
        )
        if not plan_res.get("ok"):
            return {"ok": False, "status": "plan_failed", "plan": plan_res}

        job = plan_res["job"]
        job_id = str(job["job_id"])
        effective_cap = float(job["budget_cap_usd"])

        self.store.record_wave(
            job_id=job_id,
            wave_number=0,
            stage="discover_and_plan",
            status="completed",
            coverage_pct=0.0,
            defect_count=0,
            readiness_score=0.0,
            unresolved_links=0,
            summary={
                "planned_items": plan_res.get("planned_items", 0),
                "surface_counts": manifest.surface_counts,
                "seeded_mappings": manifest.seeded_mappings,
                "skipped_locked": manifest.skipped_locked,
            },
        )

        # ------------------------------------------------------------------ #
        # WAVES 1..max_waves: Translate -> Link Rewrite -> Staging Apply -> Verify -> Repair
        # ------------------------------------------------------------------ #
        max_w = max(1, int(max_waves))
        waves_executed = 0
        prev_defect_count: int | None = None
        paused_for_budget = False
        stalled = False
        last_apply: dict[str, Any] = {}
        last_report: SiteReadinessReport | None = None

        for wave_num in range(1, max_w + 1):
            waves_executed = wave_num

            # Budget check before starting wave
            can_spend, budget_reason = self.service.budget.can_spend(
                job_id=job_id, job_cap_usd=effective_cap
            )
            if not can_spend:
                paused_for_budget = True
                self.store.update_job_status(
                    job_id, status="paused_budget", error_message=budget_reason
                )
                self.store.record_wave(
                    job_id=job_id,
                    wave_number=wave_num,
                    stage="budget_gate",
                    status="paused_budget",
                    summary={"reason": budget_reason},
                )
                break

            run_res = self.service.run(
                job_id=job_id,
                actor=actor,
                max_items=max_items,
                legal_replacements=legal_replacements,
            )
            if not run_res.get("ok"):
                return {
                    "ok": False,
                    "status": "run_failed",
                    "job_id": job_id,
                    "wave": wave_num,
                    "error": run_res.get("error", "run_failed"),
                    "run": run_res,
                }
            if run_res.get("paused_for_budget"):
                paused_for_budget = True
                self.store.record_wave(
                    job_id=job_id,
                    wave_number=wave_num,
                    stage="translate",
                    status="paused_budget",
                    summary={"processed": run_res.get("processed", 0)},
                )
                break

            apply_failed = False
            if apply_to_staging:
                last_apply = self.applier.apply_job(
                    job_id,
                    actor=actor,
                    target_site=target_site,
                    source_host=source_host,
                    target_host=target_host,
                    include_needs_review=include_needs_review_on_staging,
                    dry_run=False,
                    apply_packs=bool(apply_packs and wave_num == 1),
                    propose_redirects=propose_redirects,
                )
            else:
                last_apply = {
                    "ok": True,
                    "dry_run": True,
                    "applied_counts": {},
                    "change_ids": [],
                    "unresolved_source_links": [],
                }

            if apply_to_staging and (
                not last_apply.get("ok") or list(last_apply.get("errors") or [])
            ):
                apply_failed = True

            all_items = self.store.list_items(job_id)
            last_report = self.verifier.verify_site(
                target_site_id,
                rendered_pages=rendered_pages,
                unresolved_links=list(last_apply.get("unresolved_source_links") or []),
                target_readiness_score=target_readiness_score,
                job_items=all_items,
                scan_live_surfaces=apply_to_staging,
            )

            self.store.record_wave(
                job_id=job_id,
                wave_number=wave_num,
                stage="translate_apply_verify" if apply_to_staging else "translate_verify_dry_run",
                status="converged" if (last_report.converged and not apply_failed) else "needs_repair",
                coverage_pct=last_report.coverage_pct,
                defect_count=last_report.defect_count,
                readiness_score=last_report.readiness_score,
                unresolved_links=len(last_apply.get("unresolved_source_links") or []),
                summary={
                    "processed": run_res.get("processed", 0),
                    "applied_counts": last_apply.get("applied_counts", {}),
                    "defect_breakdown": last_report.defect_breakdown,
                },
            )

            if apply_failed:
                break

            if last_report.converged:
                break

            # Stagnation circuit breaker: stop if defects did not strictly decrease
            if prev_defect_count is not None and last_report.defect_count >= prev_defect_count:
                stalled = True
                break

            prev_defect_count = last_report.defect_count
            if wave_num >= max_w:
                break

            # Prepare targeted Wave N+1 repair for failing items only
            target_item_ids = self._match_next_wave_item_ids(all_items, last_report.next_wave_items)
            diag_snippets: list[str] = []
            for nw in last_report.next_wave_items[:15]:
                diag_snippets.append(
                    f"{nw['entity_type']}:{nw['source_entity_id']}:{nw['field_path']}={','.join(nw['diagnostics'][:4])}"
                )
            guidance = (
                f"Wave {wave_num + 1} repair — fix residual staging verification leaks: "
                + "; ".join(diag_snippets)
            )
            req = self.service.requeue_flagged(
                job_id=job_id,
                item_ids=target_item_ids if target_item_ids else None,
                extra_guidance=guidance,
                actor=actor,
            )
            if not req.get("ok") or int(req.get("requeued_count") or 0) == 0:
                stalled = True
                break

        # Determine honest terminal status (CompletionPolicy): a run may only
        # be reported ready for human sign-off when the apply succeeded, the
        # verification was complete with real coverage and zero defects, and
        # no human reviews are pending.
        pending_reviews = len(self.store.list_reviews(job_id, decision="pending"))
        apply_ok = bool(last_apply.get("ok", True)) and not list(last_apply.get("errors") or [])
        verification_complete = bool(
            last_report is not None
            and last_report.verification_complete
            and last_report.total_checked > 0
        )
        ready_for_signoff = bool(
            apply_to_staging
            and apply_ok
            and verification_complete
            and last_report is not None
            and last_report.defect_count == 0
            and last_report.converged
            and pending_reviews == 0
        )
        if paused_for_budget:
            final_status = "paused_budget"
        elif apply_to_staging and not apply_ok:
            applied_any = bool(last_apply.get("applied_counts"))
            final_status = "partially_applied" if applied_any else "apply_failed"
        elif stalled:
            final_status = "stalled_needs_human"
        elif ready_for_signoff:
            final_status = "converged_awaiting_human_signoff"
        elif last_report is not None and last_report.converged and not apply_to_staging:
            final_status = "completed_dry_run"
        elif apply_to_staging and not verification_complete:
            final_status = "verification_incomplete"
        elif pending_reviews > 0 or (last_report is not None and last_report.defect_count > 0):
            final_status = "awaiting_human_review"
        elif apply_to_staging:
            final_status = "verification_failed"
        else:
            final_status = "completed_dry_run"

        return {
            "ok": final_status
            in {"converged_awaiting_human_signoff", "completed_dry_run", "awaiting_human_review"},
            "status": final_status,
            "job_id": job_id,
            "source_site_id": source_site_id,
            "target_site_id": target_site_id,
            "mode": mode,
            "apply_to_staging": apply_to_staging,
            "waves_executed": waves_executed,
            "waves": self.store.list_waves(job_id),
            "readiness_report": last_report.to_dict() if last_report is not None else {},
            "apply_summary": last_apply,
            "discovery_summary": {
                "total_items": len(manifest.items),
                "surface_counts": manifest.surface_counts,
                "seeded_mappings": manifest.seeded_mappings,
                "skipped_locked": manifest.skipped_locked,
                "skipped_unchanged": manifest.skipped_unchanged,
                "language_pack_status": manifest.language_pack_status,
                "warnings": manifest.warnings,
            },
            "asset_manifest": manifest.asset_manifest,
            "hardcoded_php_candidates": manifest.hardcoded_php_candidates,
            "pending_reviews": pending_reviews,
            "budget": self.service.budget.status(job_id=job_id, job_cap_usd=effective_cap),
        }
