"""Azom Danish (da-DK) Localization, Translation Memory & QA Engine (Phase 3)."""

from __future__ import annotations

from ecom_ops.i18n.applier import ProductionWriteRefused, StagingTranslationApplier
from ecom_ops.i18n.asset_scanner import (
    export_manifest_csv,
    scan_directory_assets,
    scan_media_records,
)
from ecom_ops.i18n.budget import I18nBudgetTracker
from ecom_ops.i18n.config import (
    GlossaryPack,
    LocalizationConfig,
    MarketPack,
    i18n_kill_active,
    i18n_live_enabled,
    load_glossary,
    load_legal_template,
    load_localization_config,
    load_market_pack,
    select_glossary_for_text,
)
from ecom_ops.i18n.critic import CriticResult, evaluate_with_critic
from ecom_ops.i18n.discover import DiscoveryManifest, SiteDiscoveryEngine
from ecom_ops.i18n.eval_harness import run_i18n_eval
from ecom_ops.i18n.extractors import (
    DANISH_PLURAL_FORMS,
    ElementorSegment,
    HtmlSegment,
    PoEntry,
    check_html_tag_parity,
    extract_elementor_segments,
    extract_html_segments,
    extract_placeholders,
    mask_placeholders,
    parse_po_file,
    reassemble_elementor_segments,
    reassemble_html_segments,
    render_po_file,
    unmask_placeholders,
    verify_placeholders,
)
from ecom_ops.i18n.orchestrator import SiteLocalizationOrchestrator
from ecom_ops.i18n.pacer import TokenBucketPacer
from ecom_ops.i18n.pricing import (
    LocalizedPriceResult,
    apply_psychological_rounding,
    convert_nok_to_dkk,
    format_dkk_display,
    localize_product_pricing,
)
from ecom_ops.i18n.service import (
    LocalizationService,
    classify_legal_template,
    mock_translate_nb_to_da,
)
from ecom_ops.i18n.store import I18nStore, canonical_sha256, compute_tm_key, new_i18n_id
from ecom_ops.i18n.validators import ValidationResult, extract_spec_tokens, validate_translation
from ecom_ops.i18n.verifier import SiteReadinessReport, StagingLocalizationVerifier

__all__ = [
    "CriticResult",
    "DANISH_PLURAL_FORMS",
    "DiscoveryManifest",
    "ElementorSegment",
    "GlossaryPack",
    "HtmlSegment",
    "I18nBudgetTracker",
    "I18nStore",
    "LocalizationConfig",
    "LocalizationService",
    "LocalizedPriceResult",
    "MarketPack",
    "PoEntry",
    "ProductionWriteRefused",
    "SiteDiscoveryEngine",
    "SiteLocalizationOrchestrator",
    "SiteReadinessReport",
    "StagingLocalizationVerifier",
    "StagingTranslationApplier",
    "TokenBucketPacer",
    "ValidationResult",
    "apply_psychological_rounding",
    "canonical_sha256",
    "check_html_tag_parity",
    "classify_legal_template",
    "compute_tm_key",
    "convert_nok_to_dkk",
    "evaluate_with_critic",
    "export_manifest_csv",
    "extract_elementor_segments",
    "extract_html_segments",
    "extract_placeholders",
    "extract_spec_tokens",
    "format_dkk_display",
    "i18n_kill_active",
    "i18n_live_enabled",
    "load_glossary",
    "load_legal_template",
    "load_localization_config",
    "load_market_pack",
    "localize_product_pricing",
    "mask_placeholders",
    "mock_translate_nb_to_da",
    "new_i18n_id",
    "parse_po_file",
    "reassemble_elementor_segments",
    "reassemble_html_segments",
    "render_po_file",
    "run_i18n_eval",
    "scan_directory_assets",
    "scan_media_records",
    "select_glossary_for_text",
    "unmask_placeholders",
    "validate_translation",
    "verify_placeholders",
]
