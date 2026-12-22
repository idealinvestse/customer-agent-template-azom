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

## Danish storefront images and motion

The [optional DK plugin](../wordpress-plugin/azom-site-azom-dk/README.md) targets the Danish shop and the `azom-no-woocommerce-26-1-5` export. It uses WordPress's template enhancement buffer and HTML API for image dimensions, responsive catalogue images, three legacy badge paths and selected Webflow effects. When Core buffering is disabled, it can join an existing `azom-dk-seo` buffer. The SEO plugin keeps control of the home page background when it already preloads one. Existing product, guide and cart scripts control selection, focus and commerce. The plugin skips checkout, account, admin, previews, 404 pages and non-GET requests. It does not read or write orders.

Version 1.2.1 expands **Settings → Bilder och rörelse** to 53 switches, 40 numeric sliders and a timing curve selector. Per-device duration and per-surface switches leave image settings independent. Existing 1.1 values are preserved on load. The dashboard offers scoped defaults, presets, search, 15 local animation previews and JSON export/import. Import is a draft until saved. The admin page alone enqueues panel.css and panel.js. Saving requires manage_options, a valid nonce and a current revision. One previous configuration is retained for undo. WordPress uses the installed directory azom-dk-motion-controls with entry file azom-site-azom-dk.php. See the [operator guide](../wordpress-plugin/azom-site-azom-dk/README.md) for rollback and package layout.

The plugin reuses validated WebP variants from the [product plugin](../wordpress-plugin/azom-produktsida/README.md) for catalogue cards. Existing WordPress candidates remain available if a copy is missing or the browser lacks support. No derivative is generated during a visit. Keep the 768 and 1,024 pixel variants when present. Stored file sizes can be stale after image optimization. Compare the served markup, selected files and encoded sizes on both standard and high density screens.

Run `python -m pytest -q -o addopts="" tests/wp/test_azom_storefront.py` from the repository root with `AZOM_USE_MOCK=1` and the local WordPress runtime. The [browser checks](../tests/wp/azom_storefront_browser.py) intercept every request and exercise motion preferences, loaded and failed images, and navigation. Follow the [current deployment policy](CURRENT_STATE.md) for Oscar's approval, backups and any required staging review. Deactivation or the `AZOM_DK_STOREFRONT_DISABLED` constant stops the presentation changes. Check for stale HTML caches after rollback.

## Azom Kassa

The [checkout plugin](../wordpress-plugin/azom-checkout/README.md) provides the Azom Udesly classic WooCommerce checkout with a Swedish **Kassa** dashboard, Danish and Norwegian copy, responsive order review, store checks and a simulated preview. Kustom Checkout is the primary integration. Separate opt-in filters support its visual options and Klarna Payments session colors. Payment credentials, activation, shipping, tax and order management stay with WooCommerce and the official extensions. Test transactions require a separate test shop. See the plugin guide for configuration, verification and rollback. Run `python -m pytest -q -o addopts="" tests/wp/test_azom_checkout.py` offline.

Azom Kassa listens for cart changes across tabs and refreshes the native WooCommerce review. The classic form includes a digest of the displayed items, coupons, shipping choices, currency and total. A changed review stops validation and requests fresh totals. A confirmed empty cart takes the shopper back to the cart. WooCommerce handles expired nonces. Embedded Kustom and express checkout keep their own submission paths. Retry only refreshes the review. The browser event test uses Node.js and jsdom.

The checkout dashboard lists outstanding store checks first. Its preview and language filters use draft values. Review individual changes in the unsaved count dialog and save all panels explicitly with the button or Ctrl/Cmd+S. The inline form uses the same capability, nonce, revision and validation checks as the full-page submission. A rejected request leaves local edits visible. Edits made during the request remain unsaved. Reset requires confirmation and the full form.

### Privacy in the Danish store

The checkout and registration links follow the selected WordPress page even when its slug changes. The Danish plugin suppresses links to empty, unpublished or protected policy pages. The exported Udesly registration form uses the WooCommerce registration message before its submit button. Check that the page contains readable text and confirm the links on both forms after changing it.

The [Danish privacy template](../wordpress-plugin/azom-dk-privacy/azom-dk-privacy.php) renders the published WordPress privacy page at `/privatlivspolitik/` when the Udesly theme would otherwise display the blog index. Edit the Danish content under **Sidor → Privatlivspolitik** and select it under **Inställningar → Integritet**. The plugin does not create legal text. The imported terms FAQ links to that page while the original PUL paragraph is present. If the theme or that paragraph changes, check the terms link again.

Use `[privacy_policy]` in both WooCommerce privacy messages. Verify the resulting links with a guest cart and on the registration form. Check the rendered text, since a published page and a valid URL alone do not guarantee that the theme displays its content. A passing dashboard check confirms the technical link only. The store owner verifies controller identity, processing, retention and any transfers.

The Danish privacy plugin also maps the two imported Udesly footer address variants to the office listed on [Azom Sweden's contact page](https://azom.se/pages/kontakt). When the office changes, update the WordPress privacy page and the footer mapping together. WooCommerce tax location, stock location and return instructions are independent of this public address.

## Azom Varukorg

The [cart plugin](../wordpress-plugin/azom-cart/README.md) replaces the cart section of the Azom Udesly `page-cart.php` template on the configured WooCommerce cart page. WordPress administrators use **Varukorg** to manage Danish and Norwegian copy, layout, quantity controls, coupons, mobile checkout links and product-specific accessories. **Minikorg** controls the separate header panel. WooCommerce owns the session, pricing, stock, discounts, shipping, tax and checkout. Disable the view to revert to the theme. Run `python -m pytest -q -o addopts="" tests/wp/test_azom_cart.py` for offline regression checks.

## AZOM Produktstudio for MEKEDE

The [standalone plugin](../wordpress-plugin/azom-mekede/azom-mekede.php) owns a Swedish WordPress admin screen and prepares Danish WooCommerce drafts. Start with the [Swedish operating guide](../wordpress-plugin/azom-mekede/README.md) for the catalogue, image review, account setup, limits and recovery. The site does not need the Python agent, its OAuth client, a bridge secret or a Woo REST key to run the plugin.

The inventory is keyed by numeric supplier page ID. The crawler accepts public MEKEDE categories, pagination and product links. Fetching is serialized and constrained by origin, path, robots rules, response size and backoff. Inventory stores image references. Preparing a product downloads selected originals and creates one hidden simple draft. Accessories and ambiguous categories require human selection. A subsequent source change creates a review task. The worker has no publication action.

The catalogue flags identical supplier titles across categories, ignoring letter case. The comparison view shows the current page and up to twelve other source IDs, including accessories that share a player's name. These links do not change the selected rows, merge products or set an AZOM model. A separate check highlights similar published WooCommerce titles.

Version 1.4.0 adds range-aware model year search, exact supplier ID lookup with `#`, per-site user shortlists and comparison of two to four arbitrary source pages. The [workbench](../wordpress-plugin/azom-mekede/includes/Workbench.php) groups matching titles once and reads draft signals in bounded chunks. List chips help an operator pick a task. Publication still requires a fresh inspection of the individual WooCommerce draft. Reinterpreting a stored title is a separate administrator action restricted to reviewed, untouched new players. Existing draft links, manual mappings and supplier observation dates are preserved.

The [price worksheet](../wordpress-plugin/azom-mekede/includes/Pricing.php) accepts up to 24 editable DKK drafts at a time. Pasted tabular data stays in the browser until preview. The server validates positive decimal prices and explicit nonnegative integer stock, then stores the review under the current site and user for 15 minutes. A separate signed confirmation consumes it before the first write. Each row is checked under its item lock and the WooCommerce transaction rechecks ownership, status and the reviewed hash. Cancellation and revision invalidate the original confirmation. A six-hour receipt records the latest batch per user, including any interrupted step. No batch can publish.

The Danish editor compares saved and current fields and writes only the selected changes. Replacing conflicting WooCommerce content requires a separate confirmation. Saving settings rotates a form revision so that an earlier unlock cannot reverse a later decision to return to drafts. The administrator can test model rules against the inventory and restrict automatic preparation by new arrivals, brands, mapped series and parsed fitment. The worker rechecks scope at the point of reservation. Pending AI groups can be stopped independently of discovery. Connection failures pause dependent work, and a missing selected original never authorizes switching the image reference.

The `azmk_` tables under the site's WordPress prefix hold inventory (`items`), durable work (`jobs`), reservations and estimated usage (`ledger`) and operator events (`events`). The recurring hooks are `azom_mekede_tick` and the optional `azom_mekede_discover`. A daily lightweight scan revisits new or renamed entries and entries at least a week old. Deactivation unschedules both hooks and retains data. Keep the plugin active to enforce the publication checks.

The plugin's own model router separates text and image generation. Text and vision can use an OpenAI project key, a directly connected ChatGPT session or a local Codex installation. Subscription text routes share a monthly job allowance, including reference photos in each attempt. The `image_auth` setting selects either the explicit image API with a USD reservation or the [native Codex image editor](https://learn.chatgpt.com/docs/image-generation?surface=cli) with the owner's ChatGPT connection. Existing installations retain their API selection until the owner changes it. Selecting Codex for both routes requires no project key. The `codex_image` ledger counts each reserved image attempt against separate daily and monthly limits, including failures, with zero API cost. OpenAI measures actual plan usage separately.

New billable requests are pinned to the selected models and credentials. Drain queued jobs before upgrading from 1.3.0 because older API jobs lack the new credential fingerprint and will fail closed. Collection of an already reserved Codex image checks its own account, model, receipt and ledger entry. A change to text billing alone does not discard that result. There is no schema change in 1.4.0.

The private [server component for azom.dk](../infrastructure/mekede-codex/README.md) runs [Codex App Server](https://learn.chatgpt.com/docs/app-server), which owns device authorization, credential storage, refresh and inference. WordPress never imports a Codex client ID, token or credential file. The signed local socket exposes connection management, structured Danish product drafts and a fixed one-photo edit. The WordPress AJAX action `azmk_codex` requires the designated owner, administrator and WooCommerce rights, HTTPS and a session nonce. A one-time device user code goes only to the requesting admin. It never enters the database. The initiating browser session must check back to finish the connection. Connecting never enables AI. Each connection gets a fresh profile identifier that invalidates stale forms and queued routes.

Before any product input is sent to Codex, the service requires an ephemeral thread with no inherited instructions or environments, a read-only sandbox and a matching OpenAI model. Text jobs disable all tools. The same [AICopy](../wordpress-plugin/azom-mekede/includes/AICopy.php) contract and validation apply to all text routes. Refresh the installed contract on changes to the prompt, output schema or reference count. The companion service and private runtime data are never bundled in the WordPress ZIP.

An image job launches a separate process with the native image tool enabled. The queue switches the same job to `image_wait` and keeps its one ledger reservation. Subsequent ticks check the result using the job handle, original route and model, without resending the photo. The broker retains one result in memory for up to one hour from submission. A missing result or changed profile never resubmits automatically. The image must come from exactly one native image event pair in the matching completed turn. Only a square PNG of 512–2048 pixels and at most 4 MiB can enter the normal JPEG sanitization and human cover review. A new proposal for an existing draft requires a separate approval before the cover changes.

The optional direct ChatGPT route via the [Windows helper](../wordpress-plugin/azom-mekede/login/START.txt) uses [dynamic registration with PKCE](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) and [self-hosted session transfer](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms). The WordPress administrator confirms the verified account before it can be selected. WordPress owns encrypted storage and refresh for that registration only. The [direct ChatGPT plan route](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) accepts image input with supported models and excludes image generation.

AI, automatic preparation, daily discovery and publication start disabled on a new installation. A user must explicitly set the relevant limits and enable model calls. No failed ChatGPT job switches to a paid API route. Retain the reservation after an uncertain API call. Review the provider's usage before any manual retry. Recheck the versioned price assumptions in [AI.php](../wordpress-plugin/azom-mekede/includes/AI.php) against the [OpenAI pricing table](https://developers.openai.com/api/docs/pricing) when updating the allowed models.

### Package and test offline

Run from the repository root in an isolated Python environment with the project's test dependencies. PHP CLI needs DOM, mbstring and OpenSSL for the offline fixtures. The helper uses the dependencies in its requirements file.

```bash
python -m pip install -r wordpress-plugin/azom-mekede/login/requirements.txt
python -m pytest -q -o addopts="" tests/mekede
python tests/mekede/build_plugin.py
```

The build produces a versioned PHP, CSS and JavaScript ZIP plus its SHA-256 under `dist/azom-mekede/`. The [WordPress integration test](../tests/mekede/test_wordpress.py) needs an explicitly disposable local WooCommerce installation with the `mkit_` prefix and external traffic blocked. Set `AZMK_TEST_BOOTSTRAP` to the isolated bootstrap described in the test. Without this opt-in only the offline suite runs. Never point it at a shop. Build the Windows utility separately using [build_login.py](../tests/mekede/build_login.py) on Windows x64 with Tk, PyInstaller and the pinned helper dependencies. The builder exercises the executable's offline self-check.

### WP-CLI

Run from the target WordPress root on an authorized installation with the plugin active. These examples inspect existing data without starting work.

```bash
wp azom-mekede status
wp azom-mekede inspect 3480
```

The first returns JSON counts, active settings and usage without credentials. The second requires an inventoried MEKEDE ID and returns its source hash and draft linkage. The following actions have separate effects.

| Command | Effect |
|---|---|
| `wp azom-mekede scan` | Queue a full inventory. Use `--new-only` for the lightweight pass or `--source=https://www.mekede.com/MN-X/3480.html` for a single source. |
| `wp --user=<administrator> azom-mekede scan --daily` | Start an inventory and enable daily discovery. |
| `wp azom-mekede work --limit=10 --seconds=30 --discovery-only` | Process only discovery jobs within a bounded slice. Removing the last flag also allows configured draft work and enabled model calls. |
| `wp --user=<editor> azom-mekede template 3480` | Queue a new, unlinked player as a hidden template draft. Requires Woo management, product editing and file upload privileges. |
| `wp --user=<administrator> azom-mekede brief < reviewed.json` | Queue one reviewed editorial draft for a new ID and matching source hash. The [editor](../wordpress-plugin/azom-mekede/includes/Editor.php) accepts up to 6 MiB of JSON on standard input, including an optional base64 image proposal. |

No CLI command in this plugin unlocks publication, enables AI or publishes a product. In the studio, manual release requires a separate administrator decision, a current revision, valid DKK price and stock, confirmed cover, configuration for a player, content checks and per-product sign-off. The publication guard applies only to products owned by this plugin. The broader agent's site operations and staging requirements remain unchanged.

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
