# AZOM DK search and buying guide

**Purpose**  
Maintain the Danish storefront's search results, public catalogue, structured data and WordPress product review screen.

**Audience**  
WordPress maintainers and store operators.

**Read this first**  
[Current state](../../docs/CURRENT_STATE.md) · [WooCommerce and WordPress](../../docs/WOO_WORDPRESS.md) · [WordPress operations](../../docs/WORDPRESS_OPS.md)

## Runtime

Version 1.2.3 uses WooCommerce, All in One SEO, PHP 8.1+ with mbstring, and WordPress 6.9+. The visual layer targets the Danish installation of `azom-no-woocommerce-26-1-5`. The guide images are shared with `azom-instruktioner`. The active hostname must be `azom.dk`, `www.azom.dk` or `staging.azom.dk`. Check host and environment indexing policy separately. Only the canonical production host can lift a default pagination restriction when the site already allows indexing.

The exported registration form uses WooCommerce’s registration privacy text and the selected WordPress policy. Verify the link inside the form after theme updates. Delivery copy reflects free home delivery in Denmark. Check the home page, contact FAQ and terms when the shipping zone changes.

The imported Danish delivery and contact answers reflect free home delivery throughout Denmark, with no minimum purchase or remote-area charge. The payment answer defers to the actual checkout. The footer replaces the mismatched imported address with the brand until the [Danish store profile](../azom-dk-launch/README.md) supplies verified lines through `azom_dk_store_contact_lines`. The footer escapes each line.

## Editorial workflow

1. Open [Produkter → SEO og produktdata](https://azom.dk/wp-admin/edit.php?post_type=product&page=azom-dk-seo). This read-only screen requires both `manage_woocommerce` and `edit_products`. It lists published storefront products the current user can edit. Search by model or SKU and use the issue filters. Orders, customer details and external account IDs stay out of the report.
2. Set the correct main photograph, brand and verified SKU in WooCommerce. Check every sellable variation. Use the product editor for stock and price. WooCommerce remains the source of offer data. Provide explicit search titles and descriptions in AIOSEO when needed.
3. An unreviewed item falls back to its live title and cleaned excerpt. The review flag also appears after a change to the title, excerpt or description. Review the rendered result and update `data/products.php` for bespoke copy. The first field is the first 20 lowercase hexadecimal characters of SHA-256 over the raw title, excerpt and body, separated by one LF each. Check the product's actual model, years, equipment and safety information before refreshing a signature. A manual AIOSEO value takes precedence over the generated field, except for the exact audited legacy homepage defaults.
4. Maintain category introductions, questions and related links in `data/categories.php`. A new category uses its name and description. An empty tag archive is excluded from discovery until an editor gives it useful content. Recheck the sitemap after changes to terms.
5. The buying guide uses the published `/afspillere/` placeholder only while its signature and slug match. The About section is bound to the reviewed export and keeps the original testimonials. The delivery help only appears for the unchanged broken tracking shortcode while its handler is absent. If the theme, original page, shortcode, or contact plugin changes, review those paths again.
6. Until the store owner confirms Danish support hours, show one [Kundeservice](https://azom.dk/contact/#azc-form-heading) link in the footer contact column, including on payment pages. The About and Contact pages point to the same form. Keep hours out of structured data. Check the original template strings and the form heading after any theme or contact plugin change.

## Danish search and support

- The main search lists published WooCommerce products. An empty search lists the public catalogue. An exact SKU selects its product or the parent of the matching variation and respects visibility, availability settings and other restrictions. Standalone search pages stay out of the index. Page links retain the query and shop filters and omit tracking parameters.
- While product 6717 has a sales hold, the direct page and installation help remain available. Exclude it from shop lists, related products and search results. The old seventh radio page temporarily redirects to page six only on a matching 404 with the audited page size and term count. A valid seventh page always takes precedence. Remove the exception after the catalogue grows or the hold is lifted.
- A new or edited product keeps the installation link. Restore reviewed text only after checking the product signature. For the shared navigation, verify Enter, Space, Escape and focus after opening. On the terms page, check the nine original answers and the direct links to the privacy and shipping sections. On the recovery form, verify the CAPTCHA image, field, hidden controls and submit order. No customer form needs to be sent for these checks.
- The Danish theme has a separate header fix in search.php, archive-product.php, taxonomy-product_cat.php, taxonomy-product_tag.php and single-product.php. Keep the nav02_email link addressed to info@azom.dk. Udesly’s email sharing helper expects a current post and reads its title and excerpt even on empty archives. Recheck that one link after a theme export. Preserve the actual sharing buttons. Back up these files separately from the plugin and restore only the matching header change if needed.

## Discovery and integrations

- `scope.php` controls the public lists, taxonomy archives, canonical links and AIOSEO sitemaps. Keep the historical order IDs private. For a new special order, set WooCommerce catalogue visibility to hidden. Verify its exclusion from the shop, search, recommendations and exports. A direct payment URL still works. Protect confidential material with access controls even if a robots directive is present.
- `schema.php` uses the WooCommerce offer and one breadcrumb trail. Unsourced identifiers, ratings and placeholder images must stay out of product data. Recheck a changed gallery against the product itself.
- `markup.php` and `about.php` make targeted template edits. Links next to reviews only change when the current product or its WordPress slug history matches. Visible text and server-rendered metadata can differ from raw fields in the editor.
- `catalog-health.php` limits the audited CTX Feed and Google for WooCommerce selection paths. Other integration paths, manual exports and previously synced records need their own checks. Verify the Google account, country, currency, product identifiers and channel visibility before any synchronization. The plugin never submits a feed, changes external accounts or schedules a job.
- The release date in the sitemap represents the content revision on 2026-12-18. Preserve later modification dates. Update it only for meaningful changes to the corresponding pages.

## Verification and rollback

Run `python -m pytest tests/wp/test_azom_dk_seo.py --no-cov` with PHP CLI and mbstring available. Lint all PHP files. In a WordPress validation environment check the homepage, shop, page two, one category, a radio, an accessory, an unavailable product, a special payment link, instructions, contact, terms, about, delivery help, the four XML maps and RSS. Check the review screen as a shop manager and as a guest. Recheck the rendered HTML after changes to AIOSEO, WooCommerce or the theme.

Prefer restoring the last verified plugin files if a change fails. Deactivating `azom-dk-seo` removes its discovery filters and can put payment links, blank pages and duplicate archives back in the catalogue and sitemaps. Keep independent protections in place before deactivation. The image corrections, quarantined legacy feed files and disabled Norwegian feed job have separate private backups. Deactivation does not restore those changes. Do not copy the Norwegian export into a public directory.
