---
name: wordpress-page-builder
description: >
  End-to-end playbook for designing, authoring, populating with real catalog
  products and synthetic zero-PII order/customer fixtures, and visually
  previewing brand-new WordPress pages and WooCommerce templates (thank-you /
  order-received, landing, campaign, comparison, upsell, and FAQ/guide pages)
  inside isolated wr-* workspaces without touching live or staging.
version: "3.0.0"
---

# WordPress and WooCommerce page builder

**Purpose:** Enable AzomOps to design, build, populate with real catalog products plus strictly synthetic zero-PII example data, and visually verify any net-new WordPress page or WooCommerce template inside an isolated `wr-*` workspace wrapped in the live site's real header, navigation, footer, and theme CSS.  
**Audience:** Coding agents and the OpenClaw chat agent (`Messenger` and `Telegram`) operating on registered sites.  
**Read this first:** `AGENTS.md`, `SOUL.md`, `docs/WP_SKILL_GUARDRAILS.md`, `skills/ecom-ops/SKILL.md`, `skills/web-research/SKILL.md`, `skills/change-verification/SKILL.md`, `skills/wordpress-ui-iteration/SKILL.md`, `skills/wordpress-theme-dev/SKILL.md`, `docs/WORDPRESS_OPS.md`.

## Supported page archetypes

Follow this same four-stage workflow uniformly for any net-new page or template request:

- **Thank-you / WooCommerce `order-received`:** Dynamically resolved via `wp_resolve_render_context` and `wc_inspect_checkout_flow` → `templates/order-confirmation.html` (`wp_workspace_block_template` in FSE themes), `woocommerce/checkout/thankyou.php` (classic PHP override preserving executable `do_action('woocommerce_thankyou', $order->get_id())`), and `wp_workspace_hook_extension(preset="thankyou_sections")`. Standalone `page_draft.json` (`page_type="thankyou"`) stays a non-colliding prototype (`target_mode="create_new"` or `"review_copy"`) and must not masquerade as live checkout order-received.
- **Landing & campaign pages:** Seasonal/product landing pages (`page_type="landing"` or `"campaign"`), `page-<slug>.php`, or Gutenberg/HTML draft blueprints.
- **Product comparison, upsell & guide pages:** Post-purchase cross-sell showcases (`page_type="upsell"`), spec comparisons (`"comparison"`), and FAQ/installation guides (`"faq"` / `"custom"`).

## Four-stage `wr-*` workflow

### Stage 1 — Live shell, page, and theme grounding (read-only)

1. Resolve `site_id` (`/wp use <site-id>` or `wp_list_sites`).
2. Emit `<tool_call>` directly (or batch 2–4 independent read-only calls via `<tool_calls>[...]</tool_calls>`). Inspect the live **public** homepage or shop shell (`/` or `/butik/`) with `wp_fetch_page_html(selector=..., include_styles=...)` / `wp_inspect_element` / `wp_theme_overview` to extract real fonts, colors, typography (`theme.json`), header/footer layout, and button classes; follow `suggested_selectors` / `hint` / `recovery_tool` on empty or failed reads.
3. Discover existing site pages and help/setup guides (such as `/setup-guide/` or installation pages) in one call via `wp_list_pages(site_id=..., search=..., post_type=...)` and `wp_get_page(site_id=..., page_id=... | slug=...)` instead of grepping theme PHP files.
4. **Optional UX & technical research (`skills/web-research/SKILL.md`):** For thank-you, landing, campaign, or comparison pages where external UX patterns or WooCommerce 9.x/10.x hooks help, call `web_search(profile="design_inspiration")` + optional `web_fetch_extract` (or read an existing `res-*` brief with `web_research_get`), keeping strictly within the 16-call / 60s loop's web sub-budget (max **3** web searches, **2** web fetches, **18s** web time, **>= 8s** remaining wall time; zero PII).
5. **URL & path guard:** Never pass blocked WooCommerce paths (`/checkout`, `/kasse`, `/cart`, `/handlekurv`, `/my-account`, `/min-konto`), uncreated slugs (`/tack`, `/kampanj`), or local dashboard URLs (`/wp/<site>/reviews/wr-.../preview`) to `wp_fetch_page_html`.

### Stage 2 — Real catalog products + synthetic zero-PII fixtures

1. **Real catalog facts:** Call `wp_list_products` (use short 1–3 keyword `search` queries or follow its empty-search/length `hint`) / `wp_get_product` (returning verified `image_url`, `currency`, `permalink`, `upsell_ids`, and `cross_sell_ids`) to populate authentic product names, SKUs, prices, images, and cross-sells. Never invent product specs, compatibility, or prices.
2. **Deterministic zero-PII sample context:** Call `wp_build_sample_data(site_id=..., scenario=..., product_ids=..., product_count=..., guide_search=..., currency=...)` (`scenario` in `"thankyou"`, `"landing"`, `"campaign"`, `"comparison"`, `"upsell"`, `"custom"`). Its internal product/guide lookups run concurrently in bounded threads (`ThreadPoolExecutor(max_workers=4)`), pairing real catalog products and matched site guides with strictly synthetic order/customer data (`order_number: "AZ-TEST-1042"`, `customer_name: "Test Kund"`, `customer_email: "test@example.invalid"`, `shipping_address: "Exempelgatan 1, 0150 Oslo"`, `contains_real_pii: false`, `synthetic_data: true`).
3. **Hard zero-PII ban:** Never fetch real customer orders or embed real customer names, emails, addresses, or phone numbers in `page_draft.json`, PHP templates, CSS, or preview screenshots. Non-synthetic email domains (anything outside `.invalid`, `.example`, `@example.com`, `@example.org`, or `@example.net`) are rejected by `wp_workspace_page_draft`.

### Stage 3 — Dual-artifact authoring inside `wr-*`

1. Open an isolated workspace (`wp_open_review_workspace`), or branch an existing one with `wp_workspace_fork` (using a shared non-empty `variant_group` when producing 2–3 layout proposals so variants coexist without superseding each other). If a `res-*` brief informed the design, link it via `wp_workspace_attach_research(plan_id=..., research_id=...)` — snapshots live outside `work/` so `work_sha256` and staging HITL stay unchanged, and `wp_workspace_fork` inherits `research_ids` across variants.
2. **Author the safe visual preview or product edit (`wp_workspace_page_draft` / `wp_workspace_product_edit`):**
   - Save sanitized `work/page_draft.json` (`slug`, `title`, `page_type`, `target_mode` defaulting to `create_new` so existing published pages are never clobbered without `update_existing` + `expected_before_sha256` drift locking, or `review_copy` for non-colliding `-review-<suffix>` drafts, `body_html` ≤ 48 KB, `page_css` ≤ 24 KB, `shell_path` defaulting to `"/"`, optional `template_file`, `focus_selector`, and `synthetic_context`).
   - For WooCommerce product pages (`wc_inspect_product_layout`), separate product data & commercial pricing (`regular_price`/`sale_price` in `wp_workspace_product_edit`) from visual UI labels (`button_text`, `badge_text`, `replacements`, `display_price_text`) backed by scoped hooks (`wp_workspace_hook_extension` with mandatory 5-level `scope`: `single_product`, `product_variation`, `selected_products`, `product_category`, or `global`), verify isolation against control products (`wc_runtime_test_product`, `wp_verify_change_scope`), and verify complete deploy coverage with `wp_verify_deploy_coverage`.
   - All modified/created `.css` files in `work/` (e.g., `style.css` or `css/thankyou.css`) are automatically injected alongside `page_css`.
   - `sanitize_page_draft_html` strips `<script>`, `<iframe>`, `<object>`, `<embed>`, `<form action=...>`, `on*`, and `javascript:`, and blocks external image hotlinking (`allowed_hosts` restricts `<img>` `src` strictly to the site host or allowlisted catalog product URLs returned by `wp_list_products` / `wp_get_product`, plus relative `/...` paths).
3. **Author deployable dynamic templates & hooks when applicable (`wp_workspace_block_template` / `wp_workspace_hook_extension` / `wp_workspace_create_file` / `wp_workspace_patch_file`):**
   - For dynamic WooCommerce order-confirmation or product layouts, inspect hooks/builders (`wp_inspect_page_builder`, `wc_inspect_checkout_flow`, `wc_inspect_active_hooks`), generate validated FSE block markup (`wp_workspace_block_template`) or ABSPATH+HPOS-safe mutation-free PHP modules (`wp_workspace_hook_extension`), test synthetic fixtures in the isolated PHP CLI runtime & 6-viewport Chrome CDP audit (`wc_build_order_fixture` + `wc_render_order_confirmation` + `wc_test_purchase_flow` / `wc_runtime_render_confirmation` / `wp_browser_interact` / `wp_browser_console` / `wp_visual_regression`), and verify acceptance criteria, deploy parity, and independent staging/prod readback (`wp_verify_acceptance_criteria`, `wp_verify_deploy_coverage`, `wp_compare_rendered_changes`). Keep `woocommerce/checkout/thankyou.php` clean with an executable `do_action('woocommerce_thankyou', $order->get_id())`, and use `wp_runtime_diagnose` / `wp_runtime_reset` to recover on runtime or layout failures.

### Stage 4 — Standalone live-shell preview and visual verification

1. Run `wp_workspace_static_checks(plan_id=...)`.
2. Run `wp_preview_page(plan_id=..., focus_selector=..., focus_text=...)`. Because `work/page_draft.json` is present, `build_overlay_html()` automatically runs in **standalone live-shell mode** (`preview_kind="standalone_page"`): it wraps the new page inside the site's cached live `<head>`/CSS/`<header>`/`<footer>` from `shell_path`, skips pointless homepage `live-*.png` captures, renders desktop (`1280x800`) + mobile (`390x844`) + focus screenshots (plus `compare-desktop.png` when comparing `variant_group` siblings side-by-side via `ReviewPlans.build_variant_comparison()`), runs `visual_health` checks, and generates the interactive preview URL (`"SANDBOX · NY SIDA (EXEMPELDATA)"`).
3. Inspect `wp_inspect_element(plan_id=...)` and `visual_health` across **both** desktop and mobile (`broken_images`, `background_icon_overlap_risk`, `horizontal_overflow`, `small_tap_target`). Fix any layout or image issues before presenting screenshots (`compare-desktop.png`, `preview-desktop.png`, `preview-mobile.png`, `focus-*`) to the user.
4. **Never fall back to `/`:** Never present an unmodified homepage screenshot as a new-page preview. Always state clearly that the preview runs in **sandbox** with **syntetisk exempeldata** and is not published on the live site.

## Clarification vs. anchored follow-up

- On an open-ended first request (e.g. `"designa en tacksida på azom.no"`), pre-clarify runs under the `read_only_only` rail: read-only discovery (`PARALLEL_SAFE_TOOLS`) is allowed, while mutating/workspace tools fail with `ClarificationRequired` (zero `calls` budget debit). Emit at most one concise `<clarify>` (`mode="options"`) if layout/architecture scope is genuinely open (for example WooCommerce `order-received` template override vs. standalone post-purchase page + guide strategy). Skip `<clarify>` when the user already gave concrete page requirements.
- Once the initial new-page `wr-*` preview exists (`has_active_wp_review=True`), skip `<clarify>` on follow-up refinements or render commands (e.g., `"byt produktkort"`, `"gör den kompaktare på mobil"`, `"rendera och visa screenshots"`) and continue via `wp_workspace_fork` / `wp_workspace_page_draft` + `wp_preview_page`.

## Hard HITL, risk, and RBAC boundaries

See `docs/WP_SKILL_GUARDRAILS.md` for full shared budgets, untrusted-bytes rules, and URL/zero-PII guardrails.

- Neither free text nor `clarify:*` ever creates a published WordPress page, activates a template, or writes live files.
- **Mandatory 4-stage Staging Mirror & Promotion Pipeline (never push straight to prod):** Every `wr-*` workspace (including `work/page_draft.json`, theme templates, and `product_edits`) targeting a production site MUST follow `wp_playbook(topic="staging_mirror_and_promotion")`: (1) pass `wp_workspace_static_checks` + `wp_workspace_run_checks` and inspect `wp_staging_status` (verifying `noindex`, mail sink, payment sandbox, paused webhooks); (2) Oscar deploys the sandbox page to the paired staging mirror (`staging.azom.no`) via Bot button `wpreview:stg_push:wr-...`, Dashboard `/deploy-staging`, or CLI `wp staging-deploy` for real live-page previewing; (3) Jonatan or Oscar tests the rendered page on staging and records hash-pinned sign-off for exact `work_sha256` (`wpreview:stg_ok:wr-...`, Dashboard `/staging-approve`, or `wp staging-approve`); (4) Oscar promotes the verified `work_sha256` to production (`azom.no`) via Dashboard `/promote-prod` or CLI `wp promote` (creating `status="draft"` on production by default unless `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1`, with Change Vault snapshot and canary auto-rollback). Direct `wpreview:push_draft:wr-...` / `/push-draft` to a paired production site is refused without staging approval.
- **Risk classification:** Pure `work/page_draft.json` + safe `.css` landing/guide drafts remain `"low"` risk; any workspace modifying or creating checkout/order-confirmation templates (`woocommerce/checkout/thankyou.php`, `wc-order-confirmation.php`) remains `"high"` risk and escalates to Oscar.
- Never claim a sandbox page draft or template can be pushed straight to live production; always explain the staging-mirror review and promotion flow clearly.
