<?php
/**
 * Plugin Name: Azom DK – Bilder och rörelse med reglage
 * Description: Responsiva bilder och mjukare navigering i Azoms danska Udesly-tema.
 * Version: 1.2.2
 * Requires at least: 6.9
 * Requires PHP: 8.1
 * WC tested up to: 11.4
 */

namespace AzomDK\StorefrontControls;

defined('ABSPATH') || exit;

const VERSION = '1.2.2';
const HANDLE = 'azom-dk-storefront';
const THEME = 'azom-no-woocommerce-26-1-5';

require_once __DIR__ . '/settings.php';

// Presentation only. No order data is read or written in either storage mode.
add_action('before_woocommerce_init', static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', __FILE__, true);
    }
});

// Only the audited Webflow export and the Danish shop pair have this markup.
function prepare(): void {
    if ((defined('AZOM_DK_STOREFRONT_DISABLED') && AZOM_DK_STOREFRONT_DISABLED)
        || is_admin() || wp_doing_ajax() || wp_is_json_request() || is_feed() || is_embed()
        || is_404() || isset($_GET['elementor-preview'])
        || is_trackback() || is_robots() || is_preview() || is_customize_preview()
        || ($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET' || get_template() !== THEME
        || !in_array(strtolower((string) wp_parse_url(home_url(), PHP_URL_HOST)),
            ['azom.dk', 'www.azom.dk', 'staging.azom.dk', 'azomdk.staging.intelliserve.se'], true)
        || is_page(['kasse', 'paypal-checkout', 'login', 'register', 'account', 'min-konto', 'password-reset', 'pakkesporing'])
        || (function_exists('is_checkout') && is_checkout())
        || (function_exists('is_account_page') && is_account_page())) {
        return;
    }

    // Keep wp-admin and the emergency off switch independent of the front-end files.
    require_once __DIR__ . '/images.php';
    $uploads = wp_get_upload_dir();
    $theme = get_template_directory_uri() . '/images/';
    $catalog = is_post_type_archive('product') || is_tax(['product_cat', 'product_tag']) || is_search();
    $images = new Images($theme, empty($uploads['error']) ? $uploads['baseurl'] . '/' : '', $catalog);
    add_action('wp_template_enhancement_output_buffer_started', [$images, 'collect']);
    add_filter('wp_template_enhancement_output_buffer', [$images, 'enhance'], 20);

    // The SEO plugin starts its own handler at 1001 when Elementor opts out
    // of Core's buffer. Another plugin can be above it on the PHP buffer stack.
    // Check the registered public template filter, not the top handler's name.
    add_action('wp_before_include_template', static function () use ($images) {
        if (did_action('wp_template_enhancement_output_buffer_started')
            || has_filter('wp_template_enhancement_output_buffer', 'AzomDK\Search\enhance') === false
            || has_filter('wp_should_output_buffer_template_for_enhancement', '__return_false') === false
            || !ob_get_level() || wp_should_output_buffer_template_for_enhancement()) {
            return;
        }
        if (ob_start([$images, 'enhance'])) $images->collect();
    }, 1002);

    // The SEO plugin registers its own local hero on wp at priority 2.
    if (amount('hero') && is_front_page() && get_queried_object_id() === 3918 && empty($uploads['error'])
        && has_action('wp_head', 'AzomDK\Search\hero_image') === false) {
        require_once __DIR__ . '/hero.php';
        prepare_hero($uploads);
    }
    add_action('wp_enqueue_scripts', static function () {
        wp_enqueue_style(HANDLE, plugins_url('assets/store.css', __FILE__), [], VERSION);
        if ($css = control_css()) wp_add_inline_style(HANDLE, $css);
        if (is_singular('product') || is_page('instruktioner')) {
            wp_enqueue_script(HANDLE, plugins_url('assets/photos.js', __FILE__), [], VERSION,
                ['strategy' => 'defer', 'in_footer' => true]);
        }
    }, 100);
    // Install the observer before layout. A blocked script leaves all backgrounds intact.
    add_action('wp_head', static function () {
        require __DIR__ . '/viewport.php';
    }, 2);
}

// During a side-by-side upgrade, never run two copies of the storefront filters.
add_action('wp', static function () {
    remove_action('wp', 'AzomDK\Storefront\prepare');
}, 9);
add_action('wp', __NAMESPACE__ . '\prepare');
