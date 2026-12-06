=== Azom Ops Bridge ===
Contributors: azomops
Tags: operations, woocommerce, health, seo, diagnostics, rollback
Requires at least: 6.4
Tested up to: 6.7
Requires PHP: 8.1
Stable tag: 2.3.0
License: GPLv2 or later

Authenticated health, capabilities, diagnostics, file discovery, multilingual, cache, snapshot, plugin lifecycle, SEO/batch/redirect, staging safety, page upsert, async job, and rollback bridge for AzomOps-Agent.

== Description ==

Azom Ops Bridge (`azom-ops/v1`, `schema_version: 2`) provides a fail-closed HMAC-SHA256 authenticated control plane for WordPress and WooCommerce sites managed by AzomOps-Agent.

Key features in 2.3.0:
* New `i18n` localization control plane (`includes/class-i18n.php`, capabilities `i18n_elementor`, `i18n_site_strings`, `i18n_packs`, `i18n_catalog`) with 8 HMAC-authenticated routes and vault-backed rollback via `POST /rollback`.
* Safe Elementor `_elementor_data` text/HTML extraction & patching (`GET /i18n/elementor`, `POST /i18n/elementor/apply`) with SHA-256 drift detection (`409 stale_digest`), `wp_kses_post`/`sanitize_text_field` sanitization, and Elementor CSS cache invalidation.
* Allowlisted site-string extraction & patching (`GET /i18n/site-strings`, `POST /i18n/site-strings/apply`) for classic/FSE menus, widgets, non-secret `theme_mods_*`, FSE templates, and WooCommerce email strings.
* Pure-PHP language pack inspection/installation (`GET /i18n/packs`, `POST /i18n/packs/install`) via `Language_Pack_Upgrader` and gettext catalog management (`GET /i18n/catalog`, `POST /i18n/catalog/apply`) compiling `.po` -> `.mo` + WP 6.5+ `.l10n.php` + validated Jed `.json` without shell execution.

Key features in 2.2.0:
* Environment & host identity fields in `GET /health` (`wp_environment_type`, `bridge_env`, `home_host`) and new capabilities `staging_safety`, `files_manifest`, and `pages_upsert`.
* Zero-PII `GET /staging/safety` endpoint checking staging environment flags, `blog_public=0` noindex, outbound mail sink, live WooCommerce payment gateways, active webhooks, `azom-staging-guard` presence, and sync metadata.
* Fast `GET /files/manifest` SHA-256 text-file manifest endpoint (up to 500 files, skipping `vendor`, `node_modules`, `.git`, `cache`, `uploads`, and symlinks) for prod-vs-staging parity checks.
* Vault-backed `POST /pages/upsert` endpoint with drift detection (`expected_before_sha256`), `dry_run`, fail-closed non-staging publish guard (`allow_prod_publish`), `_azom_page_css` (`wp_head` sanitized output), and `_wp_page_template` support.

Key features in 2.1.0:
* Request-scoped intra-dispatch auth memoization (prevents WordPress core `rest_send_allow_header()` replay false-positives) and persistent non-autoloaded option mirror for IP rate-limiting across Redis cache flushes.
* Vault hardening above `ABSPATH` (`AZOM_OPS_VAULT_DIR` or parent directory outside webroot when writable) with concrete static-file public exposure probes (`snapshots/*.json`, `plugin-backups/*.zip`, `.htaccess`, `web.config`).
* Atomic `.apply.lock` flock / option locking for concurrent `/apply`, `1 MiB` snapshot reads (`max_snapshot_read_bytes: 1048576`), and `opcache_restricted` warning parity across plugin updates/rollbacks.
* Live stack compatibility: FunnelKit (`funnel-builder`, `funnel-builder-pro`, `cart-for-woocommerce`), Klarna, Elementor (`_elementor_data` SEO extraction + checkout markers), AIOSEO 5.x (`aioseo_redirects`, `schema` JSON, safe `_aioseo_keywords`), `loco-translate` detection, Woo shipping method settings + tax rate percentages + allowed countries, and Wordfence/UpdraftPlus/WP Mail SMTP read-only stack telemetry.
* Automated fallback option redirects on `template_redirect` (`azom_ops_seo_redirects`) and fixed plugin backup slug parsing.

Key features in 2.0.0:
* Dual-secret zero-downtime key rotation (`AZOM_BRIDGE_SECRET` + `AZOM_BRIDGE_SECRET_PREVIOUS`) with `X-Azom-Key-Slot` header and scrubbed wp-admin audit log.
* Vault storage moved outside `uploads/` to `wp-content/azom-ops-vault/` with garbage collection (`POST /maintenance/gc`).
* Read-only file tree/search, FSE/`theme.json` architecture, and safe custom-styles snapshots (`GET /files/tree`, `POST /files/search`, `GET /theme/architecture`, `GET/POST /theme/custom-styles`).
* Allowlisted WP/Woo options (`GET /options`, `POST /options/apply`), targeted cache purges, canary probes (`POST /health/canary`), and WooCommerce REST/AJAX maintenance enforcement.
* Batch SEO metadata & media updates (`POST /seo/meta/batch`, `POST /seo/media/batch`), redirect management (`GET/POST /seo/redirects`), and SEO diagnostics (`GET /seo/diagnostics`).
* Zero-PII WooCommerce, performance, log-summary, cron, security audit, and Shop Intel bundle endpoints (`/woo/config`, `/woo/diagnostics`, `/diagnostics/performance`, `/diagnostics/log-summary`, `/cron/status`, `/security/audit`, `/shop-intel/bundle`).
* Bounded async job runner (`/jobs`, `/jobs/<job_id>`).

== Installation ==

1. In WordPress admin, open **Plugins -> Add New -> Upload Plugin**, select `azom-ops-bridge.zip` (or upload a newer version to upgrade an existing install), and click **Install Now** followed by **Activate Plugin** (or **Replace current with uploaded** when upgrading).
2. Open **Tools -> Azom Ops Bridge** (or click **Inställningar & Status** directly from the Plugins list) to verify your REST health URL (`wp-json/azom-ops/v1/health`), WordPress/PHP/WooCommerce/HPOS readiness, `ZipArchive` & `OPcache` status, and vault directory writability.
3. Add the fail-closed configuration constants shown on **Tools -> Azom Ops Bridge** to `wp-config.php` above `/* That's all, stop editing! */`:
   * `AZOM_BRIDGE_SECRET` (required, minimum 32 characters; 64-character random hex recommended).
   * `AZOM_BRIDGE_SECRET_PREVIOUS` (optional, for zero-downtime dual-secret key rotation).
   * `AZOM_BRIDGE_ALLOWED_IPS` (recommended, comma-separated IPv4/IPv6 addresses or CIDR ranges for your AzomOps-Agent host).
4. Refresh **Tools -> Azom Ops Bridge** to confirm `AZOM_BRIDGE_SECRET` shows as configured and the vault path is writable outside `uploads/`.

== Changelog ==

= 2.3.0 =
* Added `includes/class-i18n.php` with 8 authenticated i18n REST routes (Elementor, site strings, language packs, and pure-PHP gettext `.po` -> `.mo`/`.l10n.php`/Jed `.json` compilation) plus vault rollback support.

= 2.0.0 =
* Schema version 2, capability negotiation (`GET /capabilities`), dual-secret rotation (`AZOM_BRIDGE_SECRET_PREVIOUS`), IP rate limiting, scrubbed audit log, vault relocation outside `uploads/`, diagnostics suite, batch SEO, redirects, file tree/search, allowlisted options, and async jobs.

= 1.2.0 =
* Added SEO overview, entity inspection, metadata updates, and media alt/caption updates.
