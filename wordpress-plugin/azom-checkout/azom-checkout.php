<?php
/**
 * Plugin Name: Azom – Kassa
 * Description: Kassadesign, svenska inställningar och kontroller för WooCommerce, Kustom Checkout och Klarna.
 * Version: 1.2.1
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 * WC tested up to: 11.4
 */
namespace Azom\Checkout;
defined('ABSPATH') || exit;
const VERSION='1.2.1';
const FILE=__FILE__;
const SLUG='azom-checkout';
const OPTION='azom_checkout_settings_v1';
require_once __DIR__.'/includes/settings.php';
require_once __DIR__.'/includes/kustom.php';
require_once __DIR__.'/includes/review.php';

function asset(string $name): string {
    return plugins_url('assets/'.$name,FILE);
}
add_action('before_woocommerce_init',static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables',FILE,true);
    }
});
if (is_admin()) require_once __DIR__.'/includes/admin.php';

function supported_page(): bool {
    if (!function_exists('WC') || !function_exists('wc_get_page_id')) return false;
    $page=get_post(wc_get_page_id('checkout'));
    if (!$page || $page->post_status!=='publish' || $page->post_password || has_block('woocommerce/checkout',$page)) return false;
    $assigned=get_page_template_slug($page);
    $file=$assigned ? locate_template($assigned) : locate_template('page-'.$page->post_name.'.php');
    return $file && basename($file)==='page-checkout.php' && is_readable($file)
        && str_contains((string)file_get_contents($file),'udesly_wc_webflow_checkout(');
}

function provider_return(): bool {
    foreach (['kco_confirm','kco_order_id','kco-external-payment','kco_wc_order_id','authorization_token','change_payment_method','pay_for_order','order-pay','order-received'] as $name) {
        if (isset($_GET[$name])) return true;
    }
    return isset($_GET['confirm']) || (function_exists('is_kco_confirmation') && is_kco_confirmation());
}

// Udesly also replaces WooCommerce's AJAX fragments when the page itself does not use Udesly.
function prepare_checkout(): void {
    require_once __DIR__.'/includes/checkout.php';
    prepare_templates();
}

function ajax_checkout(): void {
    if (!settings()['enabled'] || provider_return() || !supported_page()) return;
    if (str_ends_with(current_action(),'_coupon')) {
        $ref=wp_get_referer();
        if (!$ref || untrailingslashit((string)wp_parse_url($ref,PHP_URL_PATH))!==untrailingslashit((string)wp_parse_url(wc_get_checkout_url(),PHP_URL_PATH))) return;
    }
    prepare_checkout();
}
foreach (['update_order_review','checkout','apply_coupon','remove_coupon'] as $endpoint) {
    foreach (['wc_ajax_','wp_ajax_woocommerce_','wp_ajax_nopriv_woocommerce_'] as $prefix) {
        add_action($prefix.$endpoint,__NAMESPACE__.'\\ajax_checkout',0);
    }
}

add_filter('template_include',static function ($template) {
    if (!function_exists('WC') || !WC()->cart || !is_checkout() || !is_page(wc_get_page_id('checkout'))
        || is_wc_endpoint_url() || is_order_received_page() || wp_doing_ajax() || is_feed() || is_embed()
        || is_customize_preview() || provider_return() || !settings()['enabled'] || !supported_page()
        || realpath($template)!==realpath(locate_template('page-checkout.php'))
        || !shortcode_exists('woocommerce_checkout')) return $template;
    wc_nocache_headers();
    prepare_checkout();
    remove_action('wp_footer','custom_kco_paypal_logo_with_hover',10);
    remove_action('wp_head','azom_hide_kco_extra_fields_css',999);
    add_action('wp_enqueue_scripts',static function () {
        wp_enqueue_style('azom-checkout',asset('checkout.css'),[],VERSION);
        wp_enqueue_script('azom-checkout-sync',asset('sync.js'),['jquery'],VERSION,true);
    },100);
    return __DIR__.'/shell.php';
},980);
