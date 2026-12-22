<?php
/**
 * Plugin Name: Azom – Varukorg
 * Description: Kundens varukorg med orderöversikt, tillbehör, hjälp och svenska inställningar.
 * Version: 1.1.0
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 * WC tested up to: 11.4
 */
namespace Azom\Cart;
defined('ABSPATH') || exit;

const VERSION = '1.1.0';
const FILE = __FILE__;
const OPTION = 'azom_cart_settings_v1';
const SLUG = 'azom-cart';
require_once __DIR__.'/includes/settings.php';

add_action('before_woocommerce_init', static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', FILE, true);
    }
});
if (is_admin()) {
    require_once __DIR__.'/includes/admin.php';
    return;
}

function asset(string $name): string {
    return plugins_url('assets/'.$name, FILE);
}

// Check the source before accepting a form, then check the rendered document again.
function cart_section(string $html): ?array {
    $start='<div class="top-1 cat-page">';
    $body='<div class="section-22 cart-page-1">';
    if (substr_count($html,$start)!==1 || substr_count($html,$body)!==1) return null;
    $from=strpos($html,$start);
    $cart=strpos($html,$body);
    if ($cart<=$from || !preg_match('~<div\b[^>]*\sclass="tag"[^>]*>~i',$html,$match,PREG_OFFSET_CAPTURE,$cart)) return null;
    $length=$match[0][1]-$from;
    if (preg_match('~<(?:footer|header|/body)\b~i',substr($html,$from,$length))) return null;
    return [$from,$length];
}

function supported(string $template): bool {
    return basename($template)==='page-cart.php' && is_readable($template)
        && cart_section((string)file_get_contents($template))!==null;
}

add_action('template_redirect', static function () {
    if (!function_exists('WC') || !WC()->cart || !is_cart() || is_checkout()
        || !is_page(wc_get_page_id('cart')) || wp_doing_ajax() || is_feed() || is_embed()
        || is_customize_preview() || post_password_required() || !settings()['enabled']) return;
    if (!supported((string)get_page_template())) return;
    require_once __DIR__.'/includes/actions.php';
    require_once __DIR__.'/includes/view.php';
    wc_nocache_headers();
    wc_maybe_define_constant('WOOCOMMERCE_CART', true);
    handle_request();
    add_filter('template_include', static function ($template) {
        if (!supported((string)$template)) return $template;
        $GLOBALS['azom_cart_template'] = $template;
        add_action('wp_enqueue_scripts', static function () {
            wp_enqueue_style('azom-cart',asset('cart.css'),[],VERSION);
            wp_enqueue_script('azom-cart',asset('cart.js'),[],VERSION,true);
        }, 99);
        return __DIR__.'/shell.php';
    }, 99);
}, 7); // Before WooCommerce clears removed items on a new page request.
