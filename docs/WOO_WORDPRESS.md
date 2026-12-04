# WooCommerce and WordPress integrations (V2.1)

**Purpose:** Describe the shipped WooCommerce and WordPress client capabilities so agents do not re-discover gaps from old reviews.  
**Audience:** Developers and coding agents.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md), [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md), [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md).

**What you get:** The shop's own APIs as the source of truth: WooCommerce orders and shipment tracking, WordPress pages and posts, per market `se` / `no` / `dk`. Site review and theme edits are a separate surface in [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md). This client does not install themes or restore a site.

## Glossary

| Term | Meaning |
|------|---------|
| **WooCommerce REST** | Store API under `/wp-json/wc/v3/` authenticated with consumer key/secret. |
| **WordPress REST** | Content API under `/wp-json/wp/v2/` authenticated with Application Passwords. |
| **domain=** | Per-call market selector `se` \| `no` \| `dk` resolving `WOO_BASE_URL_*` / WP base. |
| **Shipment trackings** | Official Woo endpoint for tracking numbers — preferred over meta heuristics. |

## Code locations

| Piece | Path |
|-------|------|
| Woo client | `skills/ecom_ops/integrations/woocommerce.py` |
| WP client | `skills/ecom_ops/integrations/wordpress.py` |
| HTTP transport + retry | `RequestsTransport` in Woo integration module |
| Webhook receiver | `skills/ecom_ops/integrations/webhooks.py` |
| Order context / tracking | `skills/ecom_ops/order_context.py` (heuristic fallback remains) |
| Dashboard Woo webhook | `POST /webhooks/woo` |
| Probes | `infrastructure/dashboard/secret_probes.py` (`probe_wordpress`, Woo probes) |
| Site operations | `skills/ecom_ops/wp_ops/` — Phase 1–2 mock health, local backup manifests, and bounded read-only theme/plugin file access over pinned-key SFTP. Not this content client and not a general shell. See [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md). |

## Environment

```bash
WOO_BASE_URL=https://azom.se
WOO_CONSUMER_KEY=...
WOO_CONSUMER_SECRET=...
# Optional per-domain URLs and credentials:
# WOO_BASE_URL_SE= WOO_BASE_URL_NO= WOO_BASE_URL_DK=
# WOO_CONSUMER_KEY_SE= WOO_CONSUMER_SECRET_SE= ... (_NO, _DK, _FI)
# Isolated per-site Woo secret for staging mirrors (never falls back to prod):
# WOO_SECRET_AZOM_NO_STAGING=ck_...:cs_...

WP_USERNAME=...
WP_APP_PASSWORD=...
# WP_BASE_URL=   # optional; otherwise derived from Woo/convention
# Optional per-domain WP URL & credentials:
# WP_BASE_URL_SE= WP_USERNAME_SE= WP_APP_PASSWORD_SE= ... (_NO, _DK, _FI)

WOO_WEBHOOK_SECRET=...   # HMAC for POST /webhooks/woo (with bounded Delivery-ID dedup)
```

Create WP Application Passwords in wp-admin (example authorize URL pattern: `/wp-admin/authorize-application.php`).

## WooCommerce — shipped capabilities

### Core order/product (V1, still used)

- `get_order`, `list_orders`, `find_orders_by_email`
- `update_order_status`
- `get_product`, `list_products`, `update_product_description`
- `update_product` — allowlisted PUT: `name`, `description`, `short_description`, `regular_price`, `stock_quantity`, `stock_status`, `manage_stock`, `status`. Other keys, including `sku`, are dropped. HTTP transport uses `trust_env=False`, `allow_redirects=False`, pinned-DNS validation, and idempotent-only retries (`GET`/`HEAD`, plus `POST` `429` only — never `PUT`/`PATCH`/`DELETE` or `POST` `5xx`).

Auth: HTTP Basic with `WOO_CONSUMER_KEY` / `WOO_CONSUMER_SECRET`.  
Mock: `InMemoryWooTransport` when `AZOM_USE_MOCK=1`.

### V2.1 extensions (implemented)

1. **Shipment trackings** — `list_shipment_trackings` / `add_shipment_tracking` / `delete_shipment_tracking` on `/wc/v3/orders/{id}/shipment-trackings`. Order context prefers this; meta-key heuristic remains as fallback.
2. **Multi-site & staging isolation** — `client_from_env(domain="no|se|dk")` uses `woo_base_url_for_domain`; `woo_client_for_site()` resolves isolated `WOO_SECRET_<SITE_ID_UPPER>` (`ck_...:cs_...`) for paired staging sites (`azom-no-staging`, `mock-staging`) without falling back to production credentials. `resolve_order_context` / panel / `id_from_email` accept `domain=`.
3. **Transport** — `requests.Session` reuse; retry/backoff on 429/5xx; honor `Retry-After` and `RateLimit-Retry-After`; configurable timeout.
4. **Pagination** — `list_all_orders` / `list_all_products` iterators with bounded `max_pages`.
5. **More endpoints** — order notes, refunds, customers, coupons, reports, product variations, webhooks CRUD.
6. **System status** — `get_system_status()` → `WooSystemStatus` (Woo/WP versions, active plugins).
7. **Webhooks inbound** — `WebhookReceiver` verifies HMAC-SHA256, dispatches by topic/resource; route `POST /webhooks/woo`; secret `WOO_WEBHOOK_SECRET`.

## WordPress — shipped capabilities

`WordPressClient` covers `/wp-json/wp/v2/`:

| Resource | Client surface |
|----------|----------------|
| Posts | list / get / create / update / delete |
| Pages | list (`status=` supported) / get (`context=` supported) / create draft (`create_page`, cross-host `domain=` refused) / update (`title`, `content`, `status`). No delete from this client method |
| Revisions | `list_revisions("posts"|"pages", id)` (`/wp/v2/{posts|pages}/{id}/revisions`) |
| Media, users, comments | list |
| Settings | get / update. Telegram site identity writes only `title` and `description` |
| Themes | list (`stylesheet`, name, status). No switch, install, or file edit |
| Plugins | list; set status `active` or `inactive` only (`%2F` with Apache `/` fallback on 404). No install, update, or delete |
| Discovery | `discover_namespaces` |

Retry & resilience (`_http_transport.py` / `webhooks.py`): `Retry-After` capped at `30s`; non-idempotent `POST` only retries `429` (not `5xx`/timeouts); error strings scrub secrets; `WebhookReceiver` accepts unsigned WooCommerce `webhook_id=<digits>` activation pings. See [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) for the Change Vault snapshot capture on Woo/WP writes.

Auth: Application Passwords via `WP_USERNAME` + `WP_APP_PASSWORD` (alias `WORDPRESS_USERNAME` accepted).  
Factory: `wp_client_from_env(domain=)` for multi-site.  
No dedicated Woo “stock” client method — stock fields come from product payloads when present.

Secret redaction includes `WP_USERNAME`, `WP_APP_PASSWORD`, `WOO_WEBHOOK_SECRET`.  
Oscar probe: `probe_wordpress`.

## Do / Do not

**Do:**

- Prefer shipment-trackings API when reading tracking for case drafts.
- Pass `domain=` when the mailbox/market is NO or DK so the correct base URL is used.
- Treat webhook delivery failures seriously — Woo disables webhooks after repeated failures (see runbook `docs/runbooks/woo-webhook-disabled.md`).

**Do not:**

- Assume meta-only tracking extraction is the primary path.
- Put Woo/WP secrets in repo YAML — env / `AZOM_DATA_DIR/secrets.env` only.
- Call write endpoints (order status, product publish, product fields, page content) as Jonatan via Telegram. Jonatan lacks `PRODUCT_DESC_WRITE` and `WP_OPS_OPERATE`.
- Edit a product, page, post, site title, tagline, or plugin from Telegram without the confirm button. The chat stores the change in the session and waits for Ja.
- Turn a plugin on or off as Jonatan or the operator. Plugin on/off needs `WP_OPS_ADMIN` (Oscar).
- Install, update, delete, or switch a theme or plugin from Telegram. Those wait until a real backup exists.
- Turn on `AZOM_WP_FILES_SSH` to change a product, page, or post. Those edits go through WooCommerce and WordPress REST. Theme, plugin, MU-plugin, and `page_draft` / `product_edits` sandbox workspaces stay on the separate `wp_ops` path (`StagingPromotionService` 4-stage Staging Mirror → human sign-off → Oscar `wp promote`; live `staging.azom.no` provisioning remains an Oscar ops gate in [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md)). Legacy `fe-*` direct production deploy (`BackupNotVerified`) and `WpOpsService.restore` (`RestoreNotInMvp`) remain refused.

## Tests (evidence)

Primary modules (names may grow; re-run `pytest` for counts):

- `tests/test_woo_v21_extensions.py`
- `tests/test_wordpress_client.py`
- `tests/test_woo_webhooks.py`
- `tests/test_order_context_v21.py`

CI: Ruff + coverage ≥ 70% overall.

## Related

- Cases order enrichment: [`CASES.md`](CASES.md)
- Pilot webhook incidents: [`runbooks/woo-webhook-disabled.md`](runbooks/woo-webhook-disabled.md)
- Env contract: `.env.example`
