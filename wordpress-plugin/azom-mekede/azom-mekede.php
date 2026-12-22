<?php
/**
 * Plugin Name: AZOM · MEKEDE produktstudio
 * Description: Hitta nya spelare, förbered danska produktutkast och granska varje publicering i WooCommerce.
 * Version: 1.4.0
 * Requires PHP: 8.1
 * Requires at least: 6.5
 * Requires Plugins: woocommerce
 * Author: Azom
 */
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

const VERSION = '1.4.0';
const FILE = __FILE__;
const MENU = 'azom-mekede';
const HOOK = 'azom_mekede_tick';
const DAILY = 'azom_mekede_discover';
const ROOT_URL = 'https://www.mekede.com/';

foreach (['Store', 'Settings', 'Source', 'Fetch', 'Media', 'AI', 'Identity', 'Connection', 'Pairing', 'Codex', 'Woo',
    'Budget', 'Catalogue', 'Studio', 'Worker', 'Editor', 'Workbench', 'Pricing'] as $module) {
    require_once __DIR__ . '/includes/' . $module . '.php';
}
Woo::hooks();
add_action('transition_post_status', [Studio::class, 'reopened'], 50, 3);
add_action('before_woocommerce_init', static function (): void {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', FILE, true);
    }
});
register_activation_hook(FILE, static function (bool $network = false): void {
    if ($network || !class_exists(\DOMDocument::class) || !extension_loaded('mbstring')) {
        wp_die('Aktivera tillägget på en enskild webbplats med DOM och mbstring.');
    }
    Store::install();
    Worker::schedule();
});
register_deactivation_hook(FILE, static function (): void {
    wp_clear_scheduled_hook(HOOK);
    wp_clear_scheduled_hook(DAILY);
});
add_filter('cron_schedules', [Worker::class, 'interval']);
add_action(HOOK, [Worker::class, 'cron']);
add_action(DAILY, [Worker::class, 'daily']);
add_action('wp_ajax_azmk_connect', [Pairing::class, 'admin']);
add_action('wp_ajax_azmk_codex', [Codex::class, 'admin']);
add_action('admin_post_nopriv_azmk_pair', [Pairing::class, 'receiver']);
add_action('admin_post_azmk_pair', [Pairing::class, 'receiver']);
add_action('plugins_loaded', static function (): void {
    if (get_option('azmk_schema') !== Store::SCHEMA) {
        Store::install();
    }
    if (is_admin()) {
        require_once __DIR__ . '/includes/Admin.php';
        require_once __DIR__ . '/includes/Views.php';
        Admin::hooks();
    }
    if (defined('WP_CLI') && WP_CLI) {
        require_once __DIR__ . '/includes/Command.php';
        \WP_CLI::add_command('azom-mekede', Command::class);
    }
});
