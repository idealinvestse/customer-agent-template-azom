<?php
/**
 * Plugin Name: Azom Ops Bridge
 * Plugin URI:  https://azom.no
 * Description: Authenticated, fail-closed health, capabilities, diagnostics, file discovery, multilingual, cache, snapshot, plugin lifecycle, SEO/batch/redirect, async job, and atomic rollback bridge for AzomOps-Agent.
 * Version:     2.0.0
 * Requires at least: 6.4
 * Requires PHP: 8.1
 * Author:      Azom Ops
 * License:     GPL-2.0-or-later
 * Text Domain: azom-ops-bridge
 * WC requires at least: 8.0
 * WC tested up to: 9.6
 */

if (!defined('ABSPATH')) {
    exit;
}

define('AZOM_OPS_BRIDGE_VERSION', '2.0.0');
define('AZOM_OPS_BRIDGE_DIR', plugin_dir_path(__FILE__));

require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-auth.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-health.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-translations.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-snapshots.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-ops.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-plugins.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-seo.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-diagnostics.php';
require_once AZOM_OPS_BRIDGE_DIR . 'includes/class-jobs.php';

register_activation_hook(__FILE__, [Azom_Ops_Bridge_Auth::class, 'install_table']);

add_action('before_woocommerce_init', static function (): void {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', __FILE__, true);
    }
});

// Exempt /wp-json/azom-ops/v1/* from third-party "Disable REST API" / Force Login gates;
// every route still fails closed inside Azom_Ops_Bridge_Auth::verify_request().
add_filter('rest_authentication_errors', static function ($result) {
    if (Azom_Ops_Bridge_Auth::is_bridge_request_path() && is_wp_error($result)) {
        return null;
    }
    return $result;
}, PHP_INT_MAX);

add_filter('rest_pre_dispatch', [Azom_Ops_Bridge_Ops::class, 'maybe_block_rest_maintenance'], 10, 3);
add_action('init', [Azom_Ops_Bridge_Ops::class, 'maybe_block_ajax_maintenance'], 0);
add_action('template_redirect', [Azom_Ops_Bridge_Ops::class, 'maybe_render_maintenance'], 0);

add_filter('rest_post_dispatch', static function ($result, $server, $request) {
    unset($server);
    if (!($request instanceof WP_REST_Request)) {
        return $result;
    }
    $route = (string) $request->get_route();
    if ($route !== '/azom-ops/v1' && strpos($route, '/azom-ops/v1/') !== 0) {
        return $result;
    }

    $slot = Azom_Ops_Bridge_Auth::get_last_key_slot();
    $status = 500;
    $change_id = '';
    $raw_change = $request->get_param('change_id');
    if (is_string($raw_change) && $raw_change !== '') {
        $change_id = $raw_change;
    }

    if ($result instanceof WP_REST_Response) {
        if ($slot !== '') {
            $result->header('X-Azom-Key-Slot', $slot);
        }
        $status = (int) $result->get_status();
        if ($change_id === '') {
            $data = $result->get_data();
            if (is_array($data) && isset($data['change_id']) && is_string($data['change_id'])) {
                $change_id = $data['change_id'];
            }
        }
    } elseif (is_wp_error($result)) {
        $err_data = $result->get_error_data();
        if (is_array($err_data) && isset($err_data['status']) && is_numeric($err_data['status'])) {
            $status = (int) $err_data['status'];
        }
    }

    Azom_Ops_Bridge_Auth::record_audit_event(
        $route,
        (string) $request->get_method(),
        $status,
        $change_id,
        $slot
    );

    return $result;
}, 10, 3);

add_action('azom_ops_run_job', [Azom_Ops_Bridge_Jobs::class, 'execute_scheduled_job'], 10, 1);

add_action('rest_api_init', static function (): void {
    $namespace = 'azom-ops/v1';

    register_rest_route($namespace, '/health', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Health::class, 'handle_health'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/capabilities', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Health::class, 'handle_capabilities'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/health/canary', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_canary_probe'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/revisions', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Health::class, 'handle_revisions'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/translations', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Translations::class, 'handle_translations'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/snapshot', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_get_snapshot'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/apply', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_apply'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/rollback', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_rollback'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/files/tree', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_files_tree'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/files/search', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_files_search'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/theme/architecture', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_theme_architecture'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/theme/custom-styles', [
        [
            'methods'             => WP_REST_Server::READABLE,
            'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_get_custom_styles'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
        [
            'methods'             => WP_REST_Server::CREATABLE,
            'callback'            => [Azom_Ops_Bridge_Snapshots::class, 'handle_apply_custom_styles'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
    ]);

    register_rest_route($namespace, '/cache/flush', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_cache_flush'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/maintenance', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_maintenance'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/maintenance/gc', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_vault_gc'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/options', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_options_get'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/options/apply', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Ops::class, 'handle_options_apply'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/inventory', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_inventory'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/update', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_update'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/rollback', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_rollback'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/autoupdate', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_autoupdate'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/toggle', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_toggle'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/plugins/diagnostics', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Plugins::class, 'handle_diagnostics'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/overview', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_overview'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/entities', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_entities'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/meta', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_update_meta'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/meta/batch', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_batch_update_meta'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/media', [
        [
            'methods'             => WP_REST_Server::READABLE,
            'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_media_inventory'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
        [
            'methods'             => WP_REST_Server::CREATABLE,
            'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_update_media'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
    ]);

    register_rest_route($namespace, '/seo/media/batch', [
        'methods'             => WP_REST_Server::CREATABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_batch_update_media'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/seo/redirects', [
        [
            'methods'             => WP_REST_Server::READABLE,
            'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_get_redirects'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
        [
            'methods'             => WP_REST_Server::CREATABLE,
            'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_apply_redirects'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
    ]);

    register_rest_route($namespace, '/seo/diagnostics', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Seo::class, 'handle_seo_diagnostics'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/woo/config', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_woo_config'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/woo/diagnostics', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_woo_diagnostics'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/diagnostics/performance', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_performance'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/diagnostics/log-summary', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_log_summary'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/cron/status', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_cron_status'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/security/audit', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_security_audit'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/shop-intel/bundle', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Diagnostics::class, 'handle_shop_intel_bundle'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);

    register_rest_route($namespace, '/jobs', [
        [
            'methods'             => WP_REST_Server::READABLE,
            'callback'            => [Azom_Ops_Bridge_Jobs::class, 'handle_list_jobs'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
        [
            'methods'             => WP_REST_Server::CREATABLE,
            'callback'            => [Azom_Ops_Bridge_Jobs::class, 'handle_create_job'],
            'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
        ],
    ]);

    register_rest_route($namespace, '/jobs/(?P<job_id>[a-zA-Z0-9_-]+)', [
        'methods'             => WP_REST_Server::READABLE,
        'callback'            => [Azom_Ops_Bridge_Jobs::class, 'handle_get_job'],
        'permission_callback' => [Azom_Ops_Bridge_Auth::class, 'verify_request'],
    ]);
});

add_action('admin_menu', static function (): void {
    add_management_page(
        'Azom Ops Bridge',
        'Azom Ops Bridge',
        'manage_options',
        'azom-ops-bridge',
        static function (): void {
            if (!current_user_can('manage_options')) {
                wp_die(esc_html__('Access denied.', 'azom-ops-bridge'));
            }
            $secret_ok = Azom_Ops_Bridge_Auth::is_secret_configured();
            $prev_ok = Azom_Ops_Bridge_Auth::is_previous_secret_configured();
            $ips = defined('AZOM_BRIDGE_ALLOWED_IPS') ? (string) AZOM_BRIDGE_ALLOWED_IPS : '';
            $schema_version = Azom_Ops_Bridge_Health::SCHEMA_VERSION;
            $vault_in_uploads = Azom_Ops_Bridge_Snapshots::is_vault_in_uploads();
            $snapshot_dir = Azom_Ops_Bridge_Snapshots::snapshot_dir();
            $audit_rows = Azom_Ops_Bridge_Auth::get_audit_log(20);

            echo '<div class="wrap"><h1>Azom Ops Bridge (' . esc_html(AZOM_OPS_BRIDGE_VERSION) . ')</h1>';
            echo '<p><strong>Schema Version:</strong> ' . esc_html((string) $schema_version) . '</p>';
            echo '<p><strong>HMAC Secret (<code>AZOM_BRIDGE_SECRET</code>):</strong> ' . ($secret_ok ? 'Configured (&gt;=32 chars)' : 'MISSING or too short (fail-closed)') . '</p>';
            echo '<p><strong>Key Rotation (<code>AZOM_BRIDGE_SECRET_PREVIOUS</code>):</strong> ' . ($prev_ok ? 'Active (dual-secret rotation enabled)' : 'Inactive (single primary secret)') . '</p>';
            echo '<p><strong>IP Allowlist:</strong> ' . ($ips !== '' ? esc_html($ips) : 'Not set (HMAC + DB nonce + IP rate limit)') . '</p>';
            echo '<p><strong>Vault Storage:</strong> <code>' . esc_html($snapshot_dir) . '</code> — ';
            if ($vault_in_uploads) {
                echo '<span style="color:#b32d2e;font-weight:bold;">WARNING: vault_in_uploads=true (wp-content was not writable; ensure Nginx/Apache blocks direct access to uploads/azom-ops-snapshots)</span>';
            } else {
                echo 'Isolated outside <code>uploads/</code> (OK)';
            }
            echo '</p>';

            echo '<h2>wp-config.php configuration</h2>';
            echo '<pre>define(\'AZOM_BRIDGE_SECRET\', \'&lt;64-char-random-hex&gt;\');' . "\n";
            echo '// Optional during zero-downtime key rotation:' . "\n";
            echo '// define(\'AZOM_BRIDGE_SECRET_PREVIOUS\', \'&lt;previous-64-char-random-hex&gt;\');' . "\n";
            echo 'define(\'AZOM_BRIDGE_ALLOWED_IPS\', \'&lt;azom-agent-ipv4&gt;/32\');</pre>';

            echo '<h2>Recent Bridge Audit Log (Scrubbed)</h2>';
            if (empty($audit_rows)) {
                echo '<p>No audit events recorded yet.</p>';
            } else {
                echo '<table class="widefat striped"><thead><tr>';
                echo '<th>Time (UTC)</th><th>Method</th><th>Route</th><th>Status</th><th>Key Slot</th><th>Change ID</th>';
                echo '</tr></thead><tbody>';
                foreach ($audit_rows as $row) {
                    $ts = isset($row['ts']) ? (string) $row['ts'] : '';
                    $method = isset($row['method']) ? (string) $row['method'] : '';
                    $route = isset($row['route']) ? (string) $row['route'] : '';
                    $status = isset($row['status']) ? (string) $row['status'] : '';
                    $slot = isset($row['key_slot']) ? (string) $row['key_slot'] : '';
                    $cid = isset($row['change_id']) ? (string) $row['change_id'] : '';
                    echo '<tr>';
                    echo '<td>' . esc_html($ts) . '</td>';
                    echo '<td><code>' . esc_html($method) . '</code></td>';
                    echo '<td><code>' . esc_html($route) . '</code></td>';
                    echo '<td>' . esc_html($status) . '</td>';
                    echo '<td>' . esc_html($slot !== '' ? $slot : '-') . '</td>';
                    echo '<td><code>' . esc_html($cid !== '' ? $cid : '-') . '</code></td>';
                    echo '</tr>';
                }
                echo '</tbody></table>';
            }
            echo '</div>';
        }
    );
});
