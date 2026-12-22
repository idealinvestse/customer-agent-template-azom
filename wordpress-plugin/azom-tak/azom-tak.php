<?php
/**
 * Plugin Name: Azom DK — Tak for din ordre
 * Description: Anpassa orderbekräftelsen på danska eller norska i menyn Tacksida.
 * Version: 1.2.0
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 */
namespace AzomDK\Tak;

defined('ABSPATH') || exit;

const VERSION = '1.2.0';
require_once __DIR__.'/settings.php';
require_once __DIR__.'/view.php';
if (is_admin()) require_once __DIR__.'/admin.php';

add_action('before_woocommerce_init', static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', __FILE__, true);
    }
});

add_action('wp', static function () {
    if (!function_exists('is_order_received_page') || !is_order_received_page()
        || !get_query_var('order-received') || get_query_var('order-pay')
        || is_admin() || wp_doing_ajax() || is_feed()) {
        return;
    }
    // WooCommerce must validate key, customer and guest email before exposing a receipt.
    remove_filter('template_include', ['Udesly\WC\WC', 'udesly_redirect_order_confirmation'], 99);
    nocache_headers();
    header('X-Robots-Tag: noindex, nofollow, noarchive', true);
    header('Referrer-Policy: no-referrer', true);
    add_filter('template_include', static fn($original) => __DIR__.'/shell.php', 999);
    add_action('wp_enqueue_scripts', static function () {
        wp_enqueue_style('azom-dk-tak', plugins_url('tak.css', __FILE__), [], VERSION);
        wp_enqueue_script('azom-dk-print', plugins_url('print.js', __FILE__), [], VERSION, true);
    }, 99);
});

function marketing_allowed($order): bool {
    if (!$order->is_paid() || !$order->has_status(['processing','completed'])
        || wp_get_environment_type() !== 'production'
        || wp_parse_url(home_url(), PHP_URL_HOST) !== 'azom.dk') {
        return false;
    }
    $raw = $_COOKIE['cookieyes-consent'] ?? '';
    if (!is_string($raw)) return false;
    $choices = explode(',', rawurldecode($raw));
    return in_array('consent:yes', $choices, true)
        && in_array('advertisement:yes', $choices, true)
        && (!function_exists('wp_has_consent') || wp_has_consent('marketing'));
}

function receipt_hooks($order): void {
    static $done = [];
    $id = $order->get_id();
    if (isset($done[$id])) return;
    $done[$id] = true;
    $allowed = marketing_allowed($order);
    // Keep payment and fulfillment callbacks even when advertising is declined.
    $removed = [];
    foreach (['woocommerce_before_thankyou', 'woocommerce_thankyou'] as $hook) {
    foreach (($GLOBALS['wp_filter'][$hook]->callbacks ?? []) as $priority => $callbacks) {
        foreach ($callbacks as $callback) {
            $fn = $callback['function'];
            $meta = is_array($fn) && $fn[0] instanceof \WC_Facebookcommerce_EventsTracker
                && $fn[1] === 'inject_purchase_event';
            $owner = $fn instanceof \Closure ? (new \ReflectionFunction($fn))->getClosureThis()
                : (is_array($fn) ? $fn[0] : null);
            $google = $owner instanceof \Automattic\WooCommerce\GoogleListingsAndAds\Google\GlobalSiteTag;
            $sitekit = $owner instanceof \Google\Site_Kit\Core\Conversion_Tracking\Conversion_Event_Providers\WooCommerce;
            // Only Google for WooCommerce owns Google purchase on this endpoint.
            if ($sitekit || (($meta || $google) && !$allowed)) {
                remove_action($hook, $fn, $priority);
                $removed[] = [$hook, $fn, $priority, $callback['accepted_args']];
            }
        }
    }
    }
    try {
        do_action('woocommerce_before_thankyou', $id);
        do_action('woocommerce_thankyou_'.$order->get_payment_method(), $id);
        do_action('woocommerce_thankyou', $id);
    } finally {
        foreach ($removed as [$hook, $fn, $priority, $args]) add_action($hook, $fn, $priority, $args);
    }
}
