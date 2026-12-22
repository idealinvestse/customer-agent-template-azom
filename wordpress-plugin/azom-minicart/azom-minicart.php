<?php
/**
 * Plugin Name: Azom – Minikorg
 * Description: Gemensam sidopanel för WooCommerce med svenska inställningar och kundtexter på danska och norska.
 * Version: 1.1.1
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 */
namespace Azom\MiniCart;

defined('ABSPATH') || exit;
const VERSION = '1.1.1';
const OPTION = 'azom_minicart_v1';

require_once __DIR__ . '/includes/settings.php';
require_once __DIR__ . '/includes/admin.php';

add_action('before_woocommerce_init', static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', __FILE__, true);
    }
});

function asset(string $file): string {
    return plugins_url('assets/' . $file, __FILE__);
}

// Ordinary product forms may redirect. Only mark an actual successful addition.
add_action('woocommerce_add_to_cart', static function () {
    if (is_admin() || wp_doing_ajax() || (defined('REST_REQUEST') && REST_REQUEST)
        || empty($_REQUEST['add-to-cart']) || !WC()->session) return;
    $s = settings();
    if ($s['enabled'] && $s['auto']) WC()->session->set('azmc_added', time());
}, 20, 0);

add_action('wp', static function () {
    if (is_admin() || is_feed() || is_embed() || wp_doing_ajax() || is_customize_preview()
        || !function_exists('WC') || !WC()->cart || isset($_GET['fkcart-preview'])) return;
    $s = settings();
    if (!$s['enabled']) return;

    // Leave the FunnelKit checkout, orders, admin and AJAX handlers intact.
    add_filter('fkcart_is_cart_enabled', '__return_false', PHP_INT_MAX);
    add_action('wp_enqueue_scripts', static function () {
        wp_enqueue_style('azom-minicart', asset('cart.css'), [], VERSION);
        wp_enqueue_script('azom-minicart', asset('cart.js'), ['jquery'], VERSION, true);
        if (is_product()) wp_enqueue_script('wc-add-to-cart-variation');
    }, 90);
    add_action('wp_footer', __NAMESPACE__ . '\\render', 8);
});

function render(): void {
    static $done = false;
    if ($done || !WC()->cart) return;
    $done = true;
    $s = settings();
    $lang = $s['lang'];
    $labels = copy_for($s, $lang);
    $last = WC()->session ? (int) WC()->session->get('azmc_added', 0) : 0;
    if ($last) WC()->session->__unset('azmc_added');
    $locked = is_checkout() || is_cart() || is_wc_endpoint_url('order-pay') || is_wc_endpoint_url('order-received');
    $config = [
        'api' => rest_url('wc/store/v1/cart'),
        'checkout' => wc_get_checkout_url(),
        'cart' => wc_get_cart_url(),
        'shop' => wc_get_page_permalink('shop'),
        'cartPage' => is_cart(),
        'checkoutPage' => is_checkout() && !is_wc_endpoint_url('order-received'),
        'readOnly' => $locked,
        'auto' => !$locked && $s['auto'],
        'justAdded' => !$locked && $s['auto'] && $last > time() - 45 && !WC()->cart->is_empty(),
        'lang' => $lang,
        'labels' => $labels,
        'count' => WC()->cart->get_cart_contents_count(),
        'hash' => WC()->cart->is_empty() ? '' : WC()->cart->get_cart_hash(),
        'includeTax' => !wc_tax_enabled() || WC()->cart->display_prices_including_tax(),
        'options' => array_intersect_key($s, toggles() + ['position'=>true,'side'=>true,'style'=>true]),
        'coupons' => wc_coupons_enabled() && $s['coupon'],
    ];
    $css = '--azmc-width:' . $s['width'] . 'px;--azmc-action:' . $s['color'] . ';--azmc-on:' . contrast($s['color']);
    $icon = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4h3l3.2 12h10.6l2.5-8H6.1"/><circle cx="10" cy="20" r="1.2"/><circle cx="18" cy="20" r="1.2"/></svg>';
    $image = '/images/icons8-buy.svg';
    ?>
    <script type="application/json" id="azmc-data"><?= wp_json_encode($config, JSON_HEX_TAG|JSON_HEX_APOS|JSON_HEX_AMP|JSON_HEX_QUOT) ?></script>
    <a id="azmc-open" class="azmc-floating" href="<?= esc_url($config['cart']) ?>" lang="<?= esc_attr($lang) ?>" aria-label="<?= esc_attr($labels['title']) ?>">
        <?= $icon ?><span id="azmc-count" aria-hidden="true" <?= !$config['count'] && !$s['zero'] ? 'hidden' : '' ?>><?= (int)$config['count'] ?></span>
    </a>
    <dialog id="azmc" lang="<?= esc_attr($lang) ?>" aria-labelledby="azmc-title" data-side="<?= esc_attr($s['side']) ?>" data-style="<?= esc_attr($s['style']) ?>" style="<?= esc_attr($css) ?>">
        <div class="azmc-top">
            <?= $icon ?><h2 id="azmc-title"><?= esc_html($labels['title']) ?></h2>
            <button type="button" class="azmc-close" data-az="close" aria-label="<?= esc_attr($labels['close']) ?>" autofocus>
                <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="m6 6 12 12M18 6 6 18"/></svg>
            </button>
        </div>
        <div id="azmc-status" role="status" aria-live="polite" aria-atomic="true"></div>
        <div id="azmc-error" role="alert" hidden></div>
        <div id="azmc-body"></div>
        <div id="azmc-foot"></div>
        <template id="azmc-empty-icon">
        <?php if (is_file(get_stylesheet_directory() . $image)): ?>
            <img src="<?= esc_url(get_stylesheet_directory_uri() . $image) ?>" width="64" height="64" alt="">
        <?php else: echo $icon; endif; ?>
        </template>
    </dialog>
    <?php
}
