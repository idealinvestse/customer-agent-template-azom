=== Azom Ops Bridge ===
Contributors: azomops
Tags: operations, woocommerce, health, seo, diagnostics, rollback
Requires at least: 6.4
Tested up to: 6.7
Requires PHP: 8.1
Stable tag: 2.0.0
License: GPLv2 or later

Authenticated health, capabilities, diagnostics, file discovery, multilingual, cache, snapshot, plugin lifecycle, SEO/batch/redirect, async job, and rollback bridge for AzomOps-Agent.

== Description ==

Azom Ops Bridge (`azom-ops/v1`, `schema_version: 2`) provides a fail-closed HMAC-SHA256 authenticated control plane for WordPress and WooCommerce sites managed by AzomOps-Agent.

Key features in 2.0.0:
* Dual-secret zero-downtime key rotation (`AZOM_BRIDGE_SECRET` + `AZOM_BRIDGE_SECRET_PREVIOUS`) with `X-Azom-Key-Slot` header and scrubbed wp-admin audit log.
* Vault storage moved outside `uploads/` to `wp-content/azom-ops-vault/` with garbage collection (`POST /maintenance/gc`).
* Read-only file tree/search, FSE/`theme.json` architecture, and safe custom-styles snapshots (`GET /files/tree`, `POST /files/search`, `GET /theme/architecture`, `GET/POST /theme/custom-styles`).
* Allowlisted WP/Woo options (`GET /options`, `POST /options/apply`), targeted cache purges, canary probes (`POST /health/canary`), and WooCommerce REST/AJAX maintenance enforcement.
* Batch SEO metadata & media updates (`POST /seo/meta/batch`, `POST /seo/media/batch`), redirect management (`GET/POST /seo/redirects`), and SEO diagnostics (`GET /seo/diagnostics`).
* Zero-PII WooCommerce, performance, log-summary, cron, security audit, and Shop Intel bundle endpoints (`/woo/config`, `/woo/diagnostics`, `/diagnostics/performance`, `/diagnostics/log-summary`, `/cron/status`, `/security/audit`, `/shop-intel/bundle`).
* Bounded async job runner (`/jobs`, `/jobs/<job_id>`).

== Changelog ==

= 2.0.0 =
* Schema version 2, capability negotiation (`GET /capabilities`), dual-secret rotation (`AZOM_BRIDGE_SECRET_PREVIOUS`), IP rate limiting, scrubbed audit log, vault relocation outside `uploads/`, diagnostics suite, batch SEO, redirects, file tree/search, allowlisted options, and async jobs.

= 1.2.0 =
* Added SEO overview, entity inspection, metadata updates, and media alt/caption updates.
