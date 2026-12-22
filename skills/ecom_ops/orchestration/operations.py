"""Aggregate project evidence from existing local business records.

Never instantiate a service or store here. Those constructors may initialize
storage, migrate schemas, or start network clients. Case records, poll results
and marketing suggestions belong to the whole project. Catalog observations
have their own site and mock/live provenance. Research stays actor-scoped.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime

from ecom_ops.ops_status import poll_stale_threshold_sec
from ecom_ops.rbac import Permission

from .capabilities import Capability, Context, Evidence, read_object, read_text, readonly


def _count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 1_000_000:
        raise ValueError("invalid_count")
    return value


def read_support(ctx: Context) -> Evidence:
    with readonly(ctx.base / "cases.db") as db:
        active, escalated, drafts, sending = db.execute(
            """
            SELECT count(*) FILTER (WHERE status != 'sending'),
                   count(*) FILTER (WHERE status = 'escalated'),
                   count(*) FILTER (WHERE status != 'sending' AND trim(coalesce(draft_reply,'')) = ''),
                   count(*) FILTER (WHERE status = 'sending')
            FROM cases WHERE status IN ('open','escalated','sending')
            """
        ).fetchone()
    text = f"Kundservice i projektet. Aktiva ärenden {active}, eskalerade {escalated}, utan svarsutkast {drafts}."
    if sending:
        return Evidence(
            "warning",
            text + f" Pågående utskick {sending}. Kontrollera leveransen före nya försök.",
        )
    if escalated or drafts:
        return Evidence("warning", text + " Prioritera eskaleringar och granska svar före utskick.")
    return Evidence("info" if active else "ok", text)


def read_mail(ctx: Context) -> Evidence:
    marker = read_object(read_text(ctx.base / "last_case_poll.json", 128 * 1024))
    ok = marker.get("ok")
    partial = marker.get("partial", False)
    stamp = marker.get("polled_at")
    if type(ok) is not bool or type(partial) is not bool or not isinstance(stamp, str):
        raise ValueError("invalid_poll")
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        raise ValueError("invalid_poll") from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - when).total_seconds()
    if age < 0:
        raise ValueError("invalid_poll")
    errors = _count(marker.get("errors"))
    created = _count(marker.get("created"))
    text = f"Senaste e-posthämtningen i projektet. Nya ärenden {created}, fel {errors}."
    if not ok or partial or errors:
        return Evidence("warning", text + " Kontrollera berörda inkorgar och inloggningar.")
    if age > poll_stale_threshold_sec():
        return Evidence("warning", text + " Uppgiften är för gammal. Kontrollera schemaläggningen.")
    return Evidence("ok", text)


def read_orders(ctx: Context) -> Evidence:
    # WooCommerce remains the source of truth for individual orders. This
    # measures unanswered customer demand, not orders sold or dispatched.
    with readonly(ctx.base / "cases.db") as db:
        total, shipping, unlinked, delayed, invalid = db.execute(
            """
            WITH pending AS (
                SELECT category, trim(coalesce(order_id,'')) = '' AS unlinked,
                       julianday(coalesce(latest_inbound_at,created_at)) AS received
                FROM cases
                WHERE status IN ('open','escalated') AND category IN ('order_status','shipping')
            )
            SELECT count(*), count(*) FILTER (WHERE category='shipping'),
                   count(*) FILTER (WHERE unlinked),
                   count(*) FILTER (WHERE received <= julianday('now') - 1),
                   count(*) FILTER (WHERE received IS NULL)
            FROM pending
            """
        ).fetchone()
    if invalid:
        raise ValueError("invalid_order_time")
    text = (
        f"Projektets öppna order- och leveransärenden {total}. "
        f"Leveransfrågor {shipping}, utan orderreferens {unlinked}, väntetid på minst ett dygn {delayed}. "
        "Kontrollera aktuell status i WooCommerce."
    )
    return Evidence("warning" if unlinked or delayed else "info" if total else "ok", text)


def read_catalog(ctx: Context) -> Evidence:
    # Choose the newest catalog run for each site. A later security-only
    # collection has no catalog and must not hide an earlier observation.
    with readonly(ctx.base / "shop_intel.sqlite3") as db:
        rows = db.execute(
            """
            WITH snapshots AS (
                SELECT status, created_at, json_extract(payload_json, '$.dossier.catalog_pricing') AS catalog,
                       row_number() OVER (PARTITION BY site_id ORDER BY julianday(created_at) DESC, rowid DESC) AS seq
                FROM intel_runs
                WHERE provenance = ? AND (? IS NULL OR site_id = ?)
                  AND json_type(payload_json, '$.dossier.catalog_pricing') IS NOT NULL
            )
            SELECT status, CAST(julianday('now') - julianday(created_at) AS INTEGER),
                   catalog -> '$.product_count', catalog -> '$.pricing.zero_price_count',
                   catalog -> '$.stock_health.outofstock', catalog -> '$.catalog_gaps.missing_description'
            FROM snapshots WHERE seq = 1
            """,
            (ctx.mode, ctx.site_id, ctx.site_id),
        )
        sites = products = prices = sold_out = missing_copy = partial = oldest = 0
        for status, days, *values in rows:
            oldest = max(oldest, _count(days))
            if status not in ("completed", "partial") or None in values:
                raise ValueError("invalid_catalog")
            size, zero, out, missing = (_count(json.loads(v)) for v in values)
            if max(zero, out, missing) > size:
                raise ValueError("invalid_catalog")
            sites += 1
            products += size
            prices += zero
            sold_out += out
            missing_copy += missing
            partial += int(status == "partial")
    if not products:
        return Evidence("unknown", "Produktunderlag saknas. Kontrollera senaste butiksanalysen.")
    text = (
        f"Senaste sparade analys per butik. Butiker {sites}, produktposter {products}. "
        f"Äldsta underlaget är {oldest} dygn gammalt. "
        f"Publicerade utan positivt pris {prices}, slutsålda {sold_out}, utan beskrivning {missing_copy}."
    )
    if partial:
        text += " Underlaget är delvis ofullständigt."
    if prices or sold_out or missing_copy or partial:
        return Evidence("warning", text + " Bekräfta uppgifterna i WooCommerce.")
    return Evidence("info", text)


def read_marketing(ctx: Context) -> Evidence:
    statuses: Counter[str] = Counter()
    seen: set[str] = set()
    for line in read_text(ctx.base / "marketing_suggests.jsonl", 8 * 1024 * 1024).splitlines():
        if not line.strip():
            continue
        row = read_object(line)
        key, status = row.get("id"), row.get("status")
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError("invalid_suggestion")
        if status not in ("open", "approved", "denied", "applied", "failed"):
            raise ValueError("invalid_suggestion_status")
        seen.add(key)
        statuses[status] += 1
    text = (
        f"Projektets marknadsföringskö. Öppna förslag {statuses['open']}, "
        f"godkända {statuses['approved']}, misslyckade {statuses['failed']}."
    )
    if statuses["failed"]:
        return Evidence("warning", text + " Undersök tidigare fel före nya försök.")
    if statuses["open"] or statuses["approved"]:
        return Evidence("info", text + " Granska underlaget i marknadsföringsvyn.")
    return Evidence("ok", text)


def read_research(ctx: Context) -> Evidence:
    from ecom_ops.research.models import EvidenceStatus, ResearchJob
    from ecom_ops.research.store import authorize_research_access

    active = failed = incomplete = grounded = simulated = 0
    with readonly(ctx.base / "research_jobs.sqlite3") as db:
        rows = db.execute(
            """
            SELECT coalesce(nullif(target_ref,''),json_extract(spec_json,'$.target_ref')),
                   status, evidence_status
            FROM research_jobs WHERE actor=?
            """,
            (ctx.actor,),
        )
        for target, status, evidence in rows:
            if target is not None and not isinstance(target, str):
                raise ValueError("invalid_research_target")
            # An owner's private WP research still requires current WP permissions.
            job = ResearchJob(research_id="", actor=ctx.actor, target_ref=target)
            if not authorize_research_access(ctx.actor, job, "list"):
                continue
            if status in (
                "queued",
                "planning",
                "searching",
                "fetching",
                "evaluating",
                "synthesizing",
                "running",
            ):
                active += 1
            elif status == "failed":
                failed += 1
            elif status == "completed" and evidence == EvidenceStatus.GROUNDED:
                grounded += 1
            elif status == "completed" and evidence == EvidenceStatus.MOCK:
                simulated += 1
            elif status in ("partial", "completed"):
                incomplete += 1
            elif status != "cancelled":
                raise ValueError("invalid_research_status")
    text = (
        f"Dina researchjobb. Pågående {active}, med källstöd {grounded}, "
        f"simulerade {simulated}, med begränsat underlag {incomplete}, misslyckade {failed}."
    )
    if failed or incomplete:
        return Evidence("warning", text + " Granska källor och luckor före beslut.")
    return Evidence("info", text)


CAPABILITIES = (
    Capability("support", "Kundservice", (Permission.CASE_REPLY,), read_support),
    Capability("mail", "E-posthämtning", (Permission.MAIL_READ,), read_mail),
    Capability("orders", "Order- och leveransärenden", (Permission.CASE_REPLY,), read_orders),
    Capability("catalog", "Produktkatalog", (Permission.WP_OPS_READ,), read_catalog),
    Capability("marketing", "Marknadsföring", (Permission.MARKETING_READ,), read_marketing),
    Capability(
        "research", "Research", (Permission.WEB_SEARCH, Permission.RESEARCH_RUN), read_research
    ),
)
