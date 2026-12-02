"""Shared canonical constants, regex patterns, and enum sets for Azom SEO Studio."""

from __future__ import annotations

import re

SEO_AUDIT_ID_RE = re.compile(r"^seoa-[0-9a-f]{12}$")
SEO_FIX_ID_RE = re.compile(r"^seom-[0-9a-f]{12}$")
SEO_BATCH_ID_RE = re.compile(r"^seob-[0-9a-f]{12}$")
SEO_STRATEGY_ID_RE = re.compile(r"^seos-[0-9a-f]{12}$")
SEO_CAMPAIGN_ID_RE = re.compile(r"^seoc-[0-9a-f]{12}$")
SEO_LINK_PKG_ID_RE = re.compile(r"^seol-[0-9a-f]{12}$")
SEO_GOAL_RE = re.compile(r"^[a-z0-9_-]{1,48}$")

VALID_AUDIT_SCOPES: frozenset[str] = frozenset(
    {
        "site",
        "technical",
        "page",
        "product",
        "media",
        "links",
        "cannibalization",
        "gsc",
        "parity",
        "deep_crawl",
    }
)
VALID_BATCH_SCOPES: frozenset[str] = frozenset({"all", "media_alt", "seo_meta"})
VALID_FIX_TYPES: frozenset[str] = frozenset(
    {"seo_meta", "media_alt", "product_seo", "page_seo", "schema_jsonld"}
)
VALID_META_TARGET_TYPES: frozenset[str] = frozenset({"product", "page", "post", "media", "term"})
VALID_TARGET_TYPES: frozenset[str] = VALID_META_TARGET_TYPES | frozenset({"category", "site"})
VALID_MARKETS: frozenset[str] = frozenset({"no", "se", "dk"})

VALID_CAMPAIGN_TYPES: tuple[str, ...] = (
    "commercial",
    "seasonal",
    "product_launch",
    "content_hub",
    "technical_sprint",
    "category",
    "informational",
    "technical",
)

LINK_PACKAGE_STATUSES: tuple[str, ...] = (
    "draft",
    "ready_for_review",
    "approved_for_manual_order",
    "ordered_external",
    "delivered",
    "cancelled",
)
ALLOWED_LINK_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"ready_for_review", "cancelled"}),
    "ready_for_review": frozenset({"approved_for_manual_order", "draft", "cancelled"}),
    "approved_for_manual_order": frozenset({"ordered_external", "cancelled"}),
    "ordered_external": frozenset({"delivered", "cancelled"}),
    "delivered": frozenset(),
    "cancelled": frozenset(),
}
OSCAR_ONLY_LINK_STATUSES: frozenset[str] = frozenset(
    {"approved_for_manual_order", "ordered_external", "delivered", "cancelled"}
)
VALID_LINK_PACKAGE_MODES: frozenset[str] = frozenset(
    {"create", "verify", "cumulative", "vendors"}
)

ANCHOR_BUCKETS: tuple[str, ...] = (
    "brand",
    "naked_url",
    "generic",
    "partial_match",
    "exact_match",
)
VALID_ANCHOR_BUCKETS: frozenset[str] = frozenset(ANCHOR_BUCKETS)

VALID_VENDOR_GOALS: frozenset[str] = frozenset(
    {
        "organic_growth",
        "brand_launch_pr",
        "category_support",
        "product_launch",
        "authority_pr",
    }
)
VALID_EXPORT_FORMATS: frozenset[str] = frozenset({"md", "json", "csv"})
SEO_SEVERITY_ORDER: dict[str, int] = {"critical": 0, "high": 1, "medium": 2, "low": 3}

__all__ = [
    "ALLOWED_LINK_TRANSITIONS",
    "ANCHOR_BUCKETS",
    "LINK_PACKAGE_STATUSES",
    "OSCAR_ONLY_LINK_STATUSES",
    "SEO_AUDIT_ID_RE",
    "SEO_BATCH_ID_RE",
    "SEO_CAMPAIGN_ID_RE",
    "SEO_FIX_ID_RE",
    "SEO_GOAL_RE",
    "SEO_LINK_PKG_ID_RE",
    "SEO_SEVERITY_ORDER",
    "SEO_STRATEGY_ID_RE",
    "VALID_ANCHOR_BUCKETS",
    "VALID_AUDIT_SCOPES",
    "VALID_BATCH_SCOPES",
    "VALID_CAMPAIGN_TYPES",
    "VALID_EXPORT_FORMATS",
    "VALID_FIX_TYPES",
    "VALID_LINK_PACKAGE_MODES",
    "VALID_MARKETS",
    "VALID_META_TARGET_TYPES",
    "VALID_TARGET_TYPES",
    "VALID_VENDOR_GOALS",
]
