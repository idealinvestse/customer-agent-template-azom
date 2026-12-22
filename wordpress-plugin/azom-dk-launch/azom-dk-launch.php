<?php
/**
 * Plugin Name: AZOM DK – Butiksuppgifter
 * Description: Bolag, adress och kontroller inför lansering under WooCommerce → Danmark.
 * Version: 1.0.2
 * Requires PHP: 8.1
 * Requires at least: 6.9
 * Requires Plugins: woocommerce
 * WC requires at least: 10.0
 * WC tested up to: 11.4
 */
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

const VERSION = '1.0.2';
const FILE = __FILE__;
const SLUG = 'azom-dk-launch';
const PROFILE = 'azom_dk_business_profile';
const DRAFT = 'azom_dk_business_draft';
const INVOICE = 'wpo_wcpdf_settings_general';
const FORM = 'azom_dk_save_business';

function dk_site(): bool {
    return in_array(strtolower((string) wp_parse_url(home_url('/'), PHP_URL_HOST)),
        ['azom.dk', 'www.azom.dk', 'staging.azom.dk'], true);
}

function can_edit(): bool {
    return dk_site() && current_user_can('manage_options') && current_user_can('manage_woocommerce');
}

add_action('before_woocommerce_init', static function (): void {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', FILE, true);
    }
});

// GLA takes its one tracking decision during plugins_loaded, before late callbacks.
// Register the filter while loading this file so plugin order cannot enable a copied tag.
add_filter('woocommerce_gla_disable_gtag_tracking', static function ($disabled) {
    return $disabled || (dk_site() && !get_option('gla_mc_setup_completed_at'));
});

function register(): void {
    if (!dk_site() || !function_exists('WC')) {
        return;
    }
    require_once __DIR__ . '/profile.php';
    require_once __DIR__ . '/identity.php';
    require_once __DIR__ . '/store.php';
    if (is_admin()) {
        require_once __DIR__ . '/admin.php';
        add_action('admin_menu', __NAMESPACE__ . '\menu', 90);
        add_action('wp_dashboard_setup', __NAMESPACE__ . '\dashboard');
        add_filter('plugin_action_links_' . plugin_basename(FILE), __NAMESPACE__ . '\plugin_links');
        return;
    }
    require_once __DIR__ . '/consent.php';
    add_action('wp', __NAMESPACE__ . '\consent_hooks', 9);
    add_filter('azom_dk_store_contact_lines', __NAMESPACE__ . '\footer_lines');
    add_filter('gettext_azom-no-woocommerce', __NAMESPACE__ . '\identity_translation', 150, 2);
    add_filter('aioseo_schema_output', __NAMESPACE__ . '\store_schema', 2100);
}

if (did_action('plugins_loaded')) {
    register();
} else {
    add_action('plugins_loaded', __NAMESPACE__ . '\register', 45);
}
