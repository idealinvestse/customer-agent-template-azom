<?php
/**
 * Plugin Name: AZOM DK – Søgning og købsguide
 * Description: Dansk søgemetadata, katalog, produktdata og købsguide for AZOMs WooCommerce-butik med All in One SEO.
 * Version: 1.2.3
 * Requires PHP: 8.1
 * Requires at least: 6.9
 * Text Domain: azom-dk-seo
 */
namespace AzomDK\Search;
defined('ABSPATH') || exit;

const VERSION = '1.2.3';

require_once __DIR__ . '/scope.php';
require_once __DIR__ . '/store-search.php';
require_once __DIR__ . '/storefront.php';
require_once __DIR__ . '/content.php';
require_once __DIR__ . '/schema.php';
require_once __DIR__ . '/buyer.php';
require_once __DIR__ . '/about.php';
require_once __DIR__ . '/markup.php';
require_once __DIR__ . '/catalog-health.php';

function register(): void {
    if (!in_array(strtolower((string) wp_parse_url(home_url(), PHP_URL_HOST)), ['azom.dk', 'www.azom.dk', 'staging.azom.dk', 'azomdk.staging.intelliserve.se'], true)
        || !function_exists('wc_get_product')) {
        return;
    }
    // Product feed jobs can run in cron, REST or the admin. Keep them separate from page rendering.
    add_filter('ctxfeed_product_should_include', __NAMESPACE__ . '\ctx_include', 100, 3);
    add_filter('woocommerce_gla_product_query_args', __NAMESPACE__ . '\google_candidates', 100);
    if (is_admin()) {
        add_action('admin_menu', __NAMESPACE__ . '\add_health_menu', 90);
        return;
    }
    if (!function_exists('aioseo') || wp_doing_ajax() || wp_doing_cron() || (defined('XMLRPC_REQUEST') && XMLRPC_REQUEST)) {
        return;
    }
    // Register discovery rules before AIOSEO assembles the sitemap, independently of the theme.
    add_filter('aioseo_sitemap_exclude_posts', __NAMESPACE__ . '\excluded_posts', 80);
    add_filter('aioseo_sitemap_term', __NAMESPACE__ . '\sitemap_term', 80, 3);
    add_filter('aioseo_sitemap_terms', __NAMESPACE__ . '\sitemap_terms', 80);
    add_filter('aioseo_sitemap_indexes', __NAMESPACE__ . '\sitemap_indexes', 80);
    add_filter('aioseo_sitemap_post', __NAMESPACE__ . '\sitemap_entry', 80, 3);
    add_filter('aioseo_sitemap_posts', __NAMESPACE__ . '\sitemap_posts', 80, 2);
    add_filter('aioseo_sitemap_rss', __NAMESPACE__ . '\sitemap_posts', 80);
    add_action('pre_get_posts', __NAMESPACE__ . '\public_lists', 90);
    add_action('template_redirect', __NAMESPACE__ . '\previous_radio_page', 5);
    add_filter('woocommerce_related_products', __NAMESPACE__ . '\related', 90);
    add_action('wp', __NAMESPACE__ . '\frontend', 2);
}
function frontend(): void {
    if (!public_request() || is_feed() || is_embed() || is_trackback() || is_robots() || is_preview()
        || is_customize_preview() || is_404() || (defined('DOING_AUTOSAVE') && DOING_AUTOSAVE)) {
        return;
    }

    $state = context();
    if ($state['private'] && !headers_sent()) {
        header('X-Robots-Tag: noindex, nofollow, nosnippet', false);
    }
    add_filter('aioseo_robots_meta', __NAMESPACE__ . '\robots', 2000);
    add_filter('aioseo_canonical_url', __NAMESPACE__ . '\canonical', 2000);
    add_filter('aioseo_schema_output', __NAMESPACE__ . '\graph', 2000);
    add_filter('aioseo_title', __NAMESPACE__ . '\title', 2000);
    add_filter('aioseo_description', __NAMESPACE__ . '\description', 2000);
    add_filter('aioseo_facebook_tags', __NAMESPACE__ . '\facebook', 2000);
    add_filter('aioseo_twitter_tags', __NAMESPACE__ . '\twitter', 2000);
    add_filter('woocommerce_structured_data_product', __NAMESPACE__ . '\product_schema', 2000, 2);
    add_filter('woocommerce_structured_data_type_for_page', __NAMESPACE__ . '\schema_types', 2000);
    // Only the audited Danish Udesly export has these templates.
    if (get_template() !== 'azom-no-woocommerce-26-1-5' || ($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET') {
        return;
    }
    if ($state['private']) {
        // The shared footer also appears on payment pages. Leave all other markup untouched.
        register_html_filter(__NAMESPACE__ . '\payment_support');
        return;
    }
    add_action('wp_enqueue_scripts', static function () use ($state) {
        wp_enqueue_style('azom-dk-search', plugins_url('assets/search.css', __FILE__), [], VERSION);
        wp_enqueue_script('azom-dk-navigation', plugins_url('assets/navigation.js', __FILE__), [], VERSION, ['in_footer'=>true, 'strategy'=>'defer']);
        if ($state['buyer']) {
            wp_enqueue_style('azom-dk-buyer', plugins_url('assets/buyer.css', __FILE__), ['azom-dk-search'], VERSION);
        }
    }, 120);
    if (is_front_page()) {
        add_action('wp_head', __NAMESPACE__ . '\hero_image', 2);
    }
    register_html_filter(__NAMESPACE__ . '\enhance');
}

function register_html_filter(callable $filter): void {
    if (!isset($_GET['elementor-preview']) && !is_customize_preview()) {
        add_filter('wp_template_enhancement_output_buffer', $filter, 110);
        add_action('wp_before_include_template', static function () use ($filter) {
            // Elementor disables the core buffer globally on this installation. Keep its policy;
            // use a local HTML handler only while the matching storefront template is rendering.
            if (!did_action('wp_template_enhancement_output_buffer_started')
                && has_filter('wp_should_output_buffer_template_for_enhancement', '__return_false') !== false
                && !wp_should_output_buffer_template_for_enhancement()) {
                ob_start($filter);
            }
        }, 1001);
    }
}
if (did_action('plugins_loaded')) {
    register();
} else {
    add_action('plugins_loaded', __NAMESPACE__ . '\register', 40);
}
