# Azom Ops Bridge (WordPress Companion Plugin)

**Version:** `2.1.0` (`schema_version: 2`)  
**Purpose:** Lightweight, fail-closed WordPress plugin providing real runtime health, capabilities, WooCommerce/performance/security/cron diagnostics, file tree & search, FSE/block theme inspection, multilingual translation lookup (WPML/Polylang/TranslatePress/Loco Translate), cache purge (global or targeted), Woo-aware maintenance mode, atomic snapshot/rollback, plugin lifecycle, SEO/redirect/batch operations, and bounded async jobs for `AzomOps-Agent`.

## Installation

1. Build the deterministic ZIP with `python bin/build-wp-bridge-plugin.py --out azom-ops-bridge.zip` (or download from Dashboard → Webbplatser → Ändringar & Återställning). The ZIP includes `manifest.json` (`version`, `schema_version`, `files_sha256`).
2. Upload & activate in WordPress Admin (`Plugins → Add New → Upload Plugin`).
3. Add a per-site 64-char secret (and optional IP CIDR allowlist) to `wp-config.php`:
   ```php
   define('AZOM_BRIDGE_SECRET', '<64-char-random-hex>');
   // Optional during zero-downtime key rotation:
   // define('AZOM_BRIDGE_SECRET_PREVIOUS', '<previous-64-char-hex>');
   define('AZOM_BRIDGE_ALLOWED_IPS', '<azom-agent-ip>/32');
   ```
4. Set `WP_BRIDGE_SECRET_<SITE_ID>` and `AZOM_WP_BRIDGE_ENABLED=1` on the Azom agent host.

## Key Rotation (`AZOM_BRIDGE_SECRET_PREVIOUS`)

1. Move the current secret to `AZOM_BRIDGE_SECRET_PREVIOUS` and set the new 64-char hex secret in `AZOM_BRIDGE_SECRET` in `wp-config.php`.
2. Both secrets (>= 32 chars) are accepted during rotation; responses include `X-Azom-Key-Slot: primary` or `secondary`, visible in **Tools → Azom Ops Bridge**.
3. Update `WP_BRIDGE_SECRET_<SITE_ID>` on the Azom host, verify `X-Azom-Key-Slot: primary`, then remove `AZOM_BRIDGE_SECRET_PREVIOUS` from `wp-config.php`.

## Vault Storage & Security

- Local snapshots and plugin backups are stored under `WP_CONTENT_DIR/azom-ops-vault/` (`snapshots/` and `plugin-backups/`) outside `uploads/`, protected by `.htaccess`, `web.config`, `index.php`, and `0700`/`0600` permissions (falling back to `uploads/` only if `WP_CONTENT_DIR` is not writable).
- Requests require HMAC-SHA256 (`TIMESTAMP\nNONCE\nMETHOD\nPATH?QUERY\nBODY_SHA256`), DB-backed nonce replay protection (`<prefix>azom_ops_nonces`), and IP-based sliding-window auth failure rate limiting (429).
- All diagnostic logs and file search excerpts scrub credentials, tokens, API keys, and PII.

## REST Endpoints (`azom-ops/v1`)

- **Health & Protocol:** `GET /health`, `GET /capabilities`, `POST /health/canary`, `GET /revisions`, `GET /translations`
- **Files, Theme & Snapshots:** `GET /snapshot`, `POST /apply`, `POST /rollback`, `GET /files/tree`, `POST /files/search`, `GET /theme/architecture`, `GET /theme/custom-styles`, `POST /theme/custom-styles`
- **Operations & Options:** `POST /cache/flush`, `POST /maintenance`, `POST /maintenance/gc`, `GET /options`, `POST /options/apply`
- **Plugin Lifecycle:** `GET /plugins/inventory`, `POST /plugins/update`, `POST /plugins/rollback`, `POST /plugins/autoupdate`, `POST /plugins/toggle`, `GET /plugins/diagnostics`
- **SEO & Redirects:** `GET /seo/overview`, `GET /seo/entities`, `POST /seo/meta`, `POST /seo/meta/batch`, `GET /seo/media`, `POST /seo/media`, `POST /seo/media/batch`, `GET /seo/redirects`, `POST /seo/redirects`, `GET /seo/diagnostics`
- **Diagnostics & Shop Intel (Zero-PII):** `GET /woo/config`, `GET /woo/diagnostics`, `GET /diagnostics/performance`, `GET /diagnostics/log-summary`, `GET /cron/status`, `GET /security/audit`, `GET /shop-intel/bundle`
- **Async Jobs:** `GET /jobs`, `POST /jobs`, `GET /jobs/<job_id>`
