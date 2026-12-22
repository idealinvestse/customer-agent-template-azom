"""Read existing local operational records without constructing a service or opening a provider.

Only counts and fixed conclusions leave these readers. Historical records contain no reliable
mock/live discriminator, so no result here is a connectivity check or a release decision.
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime, timedelta

from ecom_ops.rbac import Permission

from .capabilities import Capability, Context, Evidence, read_object, read_text, readonly


def read_seo(ctx: Context) -> Evidence:
    """One current record per site and audit scope, as a fresh audit supersedes its predecessor."""
    try:
        with readonly(ctx.base / "seo_studio.sqlite3") as db:
            total, low, worst, invalid = db.execute(
                """
                WITH ranked AS (
                    SELECT score, ROW_NUMBER() OVER (
                        PARTITION BY site_id, scope ORDER BY created_at DESC, rowid DESC
                    ) AS ranking
                    FROM seo_audits WHERE (? IS NULL OR site_id=?)
                )
                SELECT COUNT(*), COUNT(*) FILTER (WHERE score < 70), MIN(score),
                       COUNT(*) FILTER (WHERE typeof(score) != 'integer' OR score NOT BETWEEN 0 AND 100)
                FROM ranked WHERE ranking=1
                """,
                (ctx.site_id, ctx.site_id),
            ).fetchone()
    except FileNotFoundError:
        total = 0
    if not total:
        return Evidence("unknown", "Sparade SEO-resultat saknas. Kör en SEO-granskning.")
    if invalid:
        raise ValueError("invalid_score")
    # D and F in seo.policy.score_to_grade.
    return Evidence(
        "warning" if low else "info",
        f"Senaste SEO-granskning per sajt och område. Antal {total}, lägsta poäng {worst} av 100. "
        f"{low} under 70 poäng. Börja med lägst poäng.",
    )


def read_localization(ctx: Context) -> Evidence:
    """Count current items, since job-level counters may lag manual review decisions."""
    try:
        with readonly(ctx.base / "i18n_jobs.sqlite3") as db:
            jobs, blocked, review, failed, uncertain = db.execute(
                """
                SELECT COUNT(DISTINCT j.job_id),
                       COUNT(DISTINCT CASE WHEN j.status IN ('failed','partial','paused_budget')
                                           THEN j.job_id END),
                       COUNT(*) FILTER (WHERE i.status IN ('needs_review','rejected')),
                       COUNT(*) FILTER (WHERE i.status='failed'),
                       COUNT(*) FILTER (WHERE i.status='outcome_unknown')
                FROM i18n_jobs j LEFT JOIN i18n_items i ON i.job_id=j.job_id
                WHERE (? IS NULL OR j.source_site_id=? OR j.target_site_id=?)
                """,
                (ctx.site_id,) * 3,
            ).fetchone()
    except FileNotFoundError:
        jobs = 0
    if not jobs:
        return Evidence("unknown", "Inga sparade lokaliseringsjobb. Kontrollera valda marknader.")
    level = "critical" if uncertain else "warning" if blocked or failed or review else "info"
    advice = (
        "Kontrollera utfallet i testmiljön före nya försök."
        if uncertain
        else "Följ upp avvikelser i språkgranskningen."
        if level == "warning"
        else "Verifiera språket i testmiljön före publicering."
    )
    return Evidence(
        level,
        f"Lokaliseringsjobb {jobs}, avbrutna eller ofullständiga {blocked}. "
        f"Texter att granska {review}, misslyckade {failed}, okänt utfall {uncertain}. {advice}",
    )


def read_development(ctx: Context) -> Evidence:
    """Read the atomic plan snapshot without any plan-store expiry or mutation hooks."""
    from ecom_ops.wp_ops.review.store import effective_expires_at

    try:
        plans = read_object(read_text(ctx.base / "wp_review_plans.json", 8 * 1024 * 1024)).get(
            "plans"
        )
    except FileNotFoundError:
        plans = []
    if not isinstance(plans, list):
        raise ValueError("invalid_plans")
    now = datetime.now(UTC)
    total = failed = staged = unverified = 0
    for plan in plans:
        if (
            not isinstance(plan, dict)
            or not isinstance(plan.get("site_id"), str)
            or not plan["site_id"]
        ):
            raise ValueError("invalid_plan")
        if ctx.site_id is not None and plan["site_id"] != ctx.site_id:
            continue
        status = plan.get("status")
        if not isinstance(status, str) or not status:
            raise ValueError("invalid_status")
        expires = effective_expires_at(plan)
        if status in {
            "expired",
            "rejected",
            "denied",
            "rolled_back",
            "not_resumable",
            "fork_not_approved",
        } or (expires and expires <= now):
            continue
        total += 1
        failed += status in {"tests_failed", "checks_incomplete", "sandbox_expired"}
        staged += status == "staging_deployed"
        unverified += status == "deploy_verification_failed"
    if not total:
        return Evidence("unknown", "Inga aktuella granskningsplaner för WordPress hittades.")
    level = "critical" if unverified else "warning" if failed else "info"
    advice = (
        "Be Oscar kontrollera produktionsutfallet."
        if unverified
        else "Granska tester och ändringsförslag före beslut."
    )
    return Evidence(
        level,
        f"WordPress-planer {total}. Tester med luckor eller fel {failed}, väntar på granskning i testmiljön {staged}, "
        f"misslyckad verifiering efter driftsättning {unverified}. {advice}",
    )


def read_runtime(ctx: Context) -> Evidence:
    """Use only the timestamps and HTTP class of the bounded runtime error ring."""
    try:
        lines = read_text(ctx.base / "runtime_errors.jsonl", 1024 * 1024).splitlines()
    except FileNotFoundError:
        lines = []
    if not lines:
        return Evidence("unknown", "Sparad fellogg saknas. Kontrollera driftvyn hos Oscar.")
    count = server = 0
    now = datetime.now(UTC)
    for line in lines:
        entry = read_object(line)
        timestamp = entry.get("ts")
        if not isinstance(timestamp, str):
            raise ValueError("invalid_time")
        try:
            dt = datetime.fromisoformat(timestamp)
        except ValueError:
            raise ValueError("invalid_time") from None
        if not dt.tzinfo or dt > now + timedelta(minutes=5):
            raise ValueError("invalid_time")
        if dt < now - timedelta(hours=24):
            continue
        code = entry.get("status_code")
        if code is not None and type(code) is not int:
            raise ValueError("invalid_status")
        count += 1
        server += code is not None and 500 <= code < 600
    return Evidence(
        "warning" if count else "info",
        f"Sparade driftfel från senaste dygnet {count}, varav serverfel {server}. "
        "Felloggen rymmer högst 200 poster. Kontrollera driftvyn vid avvikelser.",
    )


def read_channels(ctx: Context) -> Evidence:
    """Count ambiguous deliveries separately using the same rules as runtime_health."""
    queues = (
        (
            "telegram_jobs.sqlite3",
            """
            SELECT COUNT(*) FILTER (WHERE state IN ('queued','running')),
                   COUNT(*) FILTER (WHERE state='failed'),
                   COUNT(*) FILTER (WHERE state='needs_reconciliation')
            FROM bot_jobs""",
        ),
        (
            "messenger_jobs.sqlite3",
            """
            SELECT COUNT(*) FILTER (WHERE status IN ('pending','running')),
                   COUNT(*) FILTER (WHERE status='failed'),
                   COUNT(*) FILTER (WHERE status='failed' AND phase IN ('legacy','handling','replying'))
            FROM messenger_jobs""",
        ),
    )
    loaded = active = failed = uncertain = 0
    for filename, query in queues:
        try:
            with readonly(ctx.base / filename) as db:
                pending, errors, ambiguous = db.execute(query).fetchone()
        except FileNotFoundError:
            continue
        loaded += 1
        active += pending
        failed += errors
        uncertain += ambiguous
    if not loaded:
        return Evidence("unknown", "Ködata saknas från både Telegram och Messenger.")
    advice = (
        "Stäm av osäkra jobb med Oscar före omkörning."
        if uncertain
        else "Kontrollera leveranser i driftvyn."
    )
    level = (
        "critical" if uncertain else "warning" if failed else "unknown" if loaded < 2 else "info"
    )
    return Evidence(
        level,
        f"Telegram och Messenger. Underlag från {loaded} av 2 köer. "
        f"Pågående eller väntande jobb {active}, misslyckade {failed}, kräver avstämning {uncertain}. {advice}",
    )


def read_models(ctx: Context) -> Evidence:
    """Inspect persisted circuit breaker state without making a probe or opening credentials."""
    try:
        entries = read_object(read_text(ctx.base / "model_router_health.json", 1024 * 1024)).get(
            "entries"
        )
    except FileNotFoundError:
        return Evidence("unknown", "Sparad status för modellroutern saknas. Kontrollera modellvyn.")
    if not isinstance(entries, dict):
        raise ValueError("invalid_entries")
    blocked = auth = pending = 0
    now = time.time()
    for entry in entries.values():
        if not isinstance(entry, dict):
            raise ValueError("invalid_breaker")
        state = entry.get("state", "closed")
        if state == "closed":
            continue
        until = entry.get("cooldown_until")
        if (
            state not in ("open", "open_auth", "half_open")
            or type(until) not in (int, float)
            or not math.isfinite(until)
        ):
            raise ValueError("invalid_breaker")
        if until > now:
            blocked += 1
            auth += state == "open_auth"
        else:
            pending += 1
    advice = (
        "Be Oscar kontrollera inloggningen." if auth else "Verifiera tillgänglighet i modellvyn."
    )
    return Evidence(
        "warning" if blocked else "info",
        f"Sparade spärrar för modellvägar och modeller {blocked}, varav inloggningsfel {auth}. "
        f"Avvaktar nytt test {pending}. {advice}",
    )


def read_safety(ctx: Context) -> Evidence:
    """No proposal payloads, change targets or snapshot contents are read."""
    try:
        with readonly(ctx.base / "wp_change_ledger.sqlite3") as db:
            uncertain, missing = db.execute(
                """
                SELECT COUNT(*) FILTER (WHERE status IN (
                           'write_outcome_unknown','prepared','rollback_outcome_unknown',
                           'rollback_unverified','rollback_verification_failed')),
                       COUNT(*) FILTER (WHERE snapshot_verified != 1)
                FROM wp_changes WHERE (? IS NULL OR site_id=?)
                """,
                (ctx.site_id, ctx.site_id),
            ).fetchone()
    except FileNotFoundError:
        ledger = "Underlag från ändringsloggen saknas."
        level = "unknown"
    else:
        ledger = (
            f"Oklara ändringar eller återställningar {uncertain}, obekräftade kopior {missing}."
        )
        level = "critical" if uncertain else "warning" if missing else "info"
    loaded = proposals = 0
    for name in ("telegram_jobs.sqlite3", "messenger_proposals.sqlite3"):
        try:
            with readonly(ctx.base / name) as db:
                proposals += db.execute(
                    """SELECT COUNT(*) FROM bot_proposals
                       WHERE state='open' AND (expires_at IS NULL OR expires_at>?)
                       AND (? IS NULL OR site_id=?)""",
                    (time.time(), ctx.site_id, ctx.site_id),
                ).fetchone()[0]
        except FileNotFoundError:
            continue
        loaded += 1
    if loaded < 2 and level == "info":
        level = "unknown"
    return Evidence(
        level,
        f"{ledger} Öppna förslag {proposals} i {loaded} av 2 kanaler. "
        "Kontrollera utfallet och inhämta uttryckligt godkännande före åtgärd.",
    )


_WP = (Permission.WP_OPS_READ,)
_ADMIN = (Permission.ADMIN,)
CAPABILITIES = (
    Capability("seo", "Sökmotoroptimering", _WP, read_seo),
    Capability("localization", "Lokalisering", _WP, read_localization),
    Capability("development", "Utveckling och testmiljö", _WP, read_development),
    Capability("runtime", "Driftfel", _ADMIN, read_runtime),
    Capability("channels", "Telegram och Messenger", _ADMIN, read_channels),
    Capability("models", "Modellrouter", _ADMIN, read_models),
    Capability("safety", "Ändringar och godkännanden", _ADMIN, read_safety),
)
