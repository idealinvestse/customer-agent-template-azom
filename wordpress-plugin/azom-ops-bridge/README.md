# Azom Ops Bridge (WordPress Companion Plugin)

**Version:** `2.2.0` (`schema_version: 2`, **12** PHP files / **14** plugin files total, **43** REST route paths / **47** method handlers)  
**Purpose:** Lightweight, fail-closed WordPress plugin providing real runtime health, capabilities, staging mirror safety & file manifest parity, page upsert, WooCommerce/performance/security/cron diagnostics, file tree & search, FSE/block theme inspection, multilingual translation lookup (WPML/Polylang/TranslatePress/Loco Translate), cache purge (global or targeted), Woo-aware maintenance mode, atomic snapshot/rollback, plugin lifecycle, SEO/redirect/batch operations, and bounded async jobs for `AzomOps-Agent`.  
**Audience:** Oscar (admin), WordPress operators, and coding agents.  
**Read this first:** [`../../docs/WP_LIVE_BRIDGE_ARCHITECTURE.md`](../../docs/WP_LIVE_BRIDGE_ARCHITECTURE.md), [`../../docs/WORDPRESS_OPS.md`](../../docs/WORDPRESS_OPS.md), [`../../docs/runbooks/wp-ops-staging-mirror.md`](../../docs/runbooks/wp-ops-staging-mirror.md).

## Installation

1. Build the deterministic ZIP with `python bin/build-wp-bridge-plugin.py --out azom-ops-bridge.zip` (or download from Dashboard → Webbplatser → Ändringar & Återställning). The ZIP includes `manifest.json` (`version`, `schema_version`, `files_sha256`).
2. Upload & activate in WordPress Admin (`Plugins → Add New → Upload Plugin`).
3. Add a per-site 64-char secret (and optional IP CIDR allowlist) to `wp-config.php`:
   ```php
   define('AZOM_BRIDGE_SECRET', '<64-char-random-hex>');
   // Optional during zero-downtime key rotation:
   // define('AZOM_BRIDGE_SECRET_PREVIOUS', '<previous-64-char-hex>');
   // Optional environment pin for staging mirrors ('staging' | 'production'):
   // define('AZOM_BRIDGE_ENV', 'staging');
   // Optional vault directory outside webroot:
   // define('AZOM_OPS_VAULT_DIR', '/var/azom-ops-vault');
   define('AZOM_BRIDGE_ALLOWED_IPS', '<azom-agent-ip>/32');
   ```
4. Set `WP_BRIDGE_SECRET_<SITE_ID>` and `AZOM_WP_BRIDGE_ENABLED=1` on the Azom agent host.
5. For staging mirrors, pair with the standalone MU-plugin [`../azom-staging-guard/azom-staging-guard.php`](../azom-staging-guard/azom-staging-guard.php) (`v1.0.0`), which activates strictly when `wp_get_environment_type() === 'staging'` (or `AZOM_STAGING_GUARD_FORCE`) to sink outbound mail, pause WooCommerce webhooks, strip live payment gateways, and enforce `noindex`.

## Key Rotation (`AZOM_BRIDGE_SECRET_PREVIOUS`)

1. Move the current secret to `AZOM_BRIDGE_SECRET_PREVIOUS` and set the new 64-char hex secret in `AZOM_BRIDGE_SECRET` in `wp-config.php`.
2. Both secrets (>= 32 chars) are accepted during rotation; responses include `X-Azom-Key-Slot: primary` or `secondary`, visible in **Tools → Azom Ops Bridge**.
3. Update `WP_BRIDGE_SECRET_<SITE_ID>` on the Azom host, verify `X-Azom-Key-Slot: primary`, then remove `AZOM_BRIDGE_SECRET_PREVIOUS` from `wp-config.php`.

## Vault Storage & Security

- Local snapshots and plugin backups prefer `AZOM_OPS_VAULT_DIR` or `dirname(ABSPATH)/azom-ops-vault/` outside the webroot when writable, falling back to `WP_CONTENT_DIR/azom-ops-vault/` (`snapshots/` and `plugin-backups/`) protected by `.htaccess`, `web.config`, `index.php`, and `0700`/`0600` permissions (and `uploads/` only if `WP_CONTENT_DIR` is not writable).
- Requests require HMAC-SHA256 (`TIMESTAMP\nNONCE\nMETHOD\nPATH?QUERY\nBODY_SHA256`), DB-backed nonce replay protection (`<prefix>azom_ops_nonces`), and IP-based sliding-window auth failure rate limiting (429).
- `GET /health` and `GET /capabilities` report `home_host`, `wp_environment_type`, `bridge_env`, `vault_in_uploads`, `vault_outside_webroot`, and `opcache_restricted`; live Python bridge calls verify `home_host` parity fail-closed (`BridgeHostMismatch`).
- All diagnostic logs and file search excerpts scrub credentials, tokens, API keys, and PII.

## Plugin File Inventory (12 PHP files / 14 total)

- Root: `azom-ops-bridge.php` (entrypoint), `uninstall.php`, `README.md`, `readme.txt`
- `includes/`: `class-auth.php`, `class-diagnostics.php`, `class-health.php`, `class-jobs.php`, `class-ops.php`, `class-plugins.php`, `class-seo.php`, `class-snapshots.php`, `class-staging.php`, `class-translations.php`

## REST Endpoints (`azom-ops/v1` — 43 paths / 47 handlers)

- **Health & Protocol:** `GET /health`, `GET /capabilities`, `POST /health/canary`, `GET /revisions`, `GET /translations`
- **Staging Mirror & Promotion (`includes/class-staging.php`):** `GET /staging/safety`, `GET /files/manifest`, `POST /pages/upsert`
- **Files, Theme & Snapshots:** `GET /snapshot`, `POST /apply`, `POST /rollback`, `GET /files/tree`, `POST /files/search`, `GET /theme/architecture`, `GET /theme/custom-styles`, `POST /theme/custom-styles`
- **Operations & Options:** `POST /cache/flush`, `POST /maintenance`, `POST /maintenance/gc`, `GET /options`, `POST /options/apply`
- **Plugin Lifecycle:** `GET /plugins/inventory`, `POST /plugins/update`, `POST /plugins/rollback`, `POST /plugins/autoupdate`, `POST /plugins/toggle`, `GET /plugins/diagnostics`
- **SEO & Redirects:** `GET /seo/overview`, `GET /seo/entities`, `POST /seo/meta`, `POST /seo/meta/batch`, `GET /seo/media`, `POST /seo/media`, `POST /seo/media/batch`, `GET /seo/redirects`, `POST /seo/redirects`, `GET /seo/diagnostics`
- **Diagnostics & Shop Intel (Zero-PII):** `GET /woo/config`, `GET /woo/diagnostics`, `GET /diagnostics/performance`, `GET /diagnostics/log-summary`, `GET /cron/status`, `GET /security/audit`, `GET /shop-intel/bundle`
- **Async Jobs:** `GET /jobs`, `POST /jobs`, `GET /jobs/<job_id>`
