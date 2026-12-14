<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Health {
    public const SCHEMA_VERSION = 2;

    public static function capabilities_list(): array {
        return [
            'async_jobs',
            'cache_flush_scoped',
            'canary_probe',
            'cron_status',
            'custom_styles',
            'dual_secret_rotation',
            'etag_conditional',
            'files_manifest',
            'files_search',
            'files_tree',
            'i18n_catalog',
            'i18n_elementor',
            'i18n_elementor_list',
            'i18n_packs',
            'i18n_site_strings',
            'log_summary',
            'maintenance_woo_block',
            'options_allowlist',
            'pages_read',
            'pages_upsert',
            'performance_diagnostics',
            'plugin_lifecycle',
            'products_conditional_update',
            'security_audit',
            'seo_batch',
            'seo_diagnostics',
            'seo_redirects',
            'shop_intel_bundle',
            'snapshots',
            'staging_order_confirmation_test',
            'staging_safety',
            'theme_architecture',
            'translations',
            'vault_gc',
            'woo_config',
            'woo_diagnostics',
        ];
    }

    public static function limits_map(): array {
        return [
            'max_apply_files'         => 50,
            'max_apply_total_bytes'   => 1048576,
            'max_file_bytes'          => 65536,
            'max_snapshot_read_bytes' => 1048576,
            'max_manifest_files'      => 500,
            'max_tree_entries'        => 500,
            'max_tree_depth'          => 4,
            'max_search_matches'      => 100,
            'max_canary_paths'        => 6,
            'max_cache_flush_items'   => 20,
            'max_seo_batch_items'     => 50,
            'max_i18n_catalog_bytes'  => 524288,
            'max_i18n_elementor_patches' => 200,
            'max_autoupdate_changes'  => 100,
            'max_jobs'                => 30,
            'max_audit_log_entries'   => 100,
            'rate_limit_failures'     => 30,
            'rate_limit_window_sec'   => 300,
        ];
    }

    public static function build_health_payload(): array {
        global $wp_version;
        if (!function_exists('get_plugins') || !function_exists('get_mu_plugins') || !function_exists('get_dropins')) {
            require_once ABSPATH . 'wp-admin/includes/plugin.php';
        }

        $theme = wp_get_theme();
        $parent = $theme->parent();
        $active_plugins = (array) get_option('active_plugins', []);
        if (is_multisite()) {
            $network_plugins = array_keys((array) get_site_option('active_sitewide_plugins', []));
            $active_plugins = array_values(array_unique(array_merge($active_plugins, $network_plugins)));
        }
        $all_plugins = function_exists('get_plugins') ? get_plugins() : [];
        $plugins_out = [];
        foreach ($active_plugins as $slug) {
            $meta = isset($all_plugins[$slug]) && is_array($all_plugins[$slug]) ? $all_plugins[$slug] : [];
            $plugins_out[] = [
                'plugin'  => (string) $slug,
                'name'    => (string) ($meta['Name'] ?? $slug),
                'version' => (string) ($meta['Version'] ?? ''),
            ];
        }

        $woo_version = defined('WC_VERSION') ? (string) WC_VERSION : '';
        $hpos_enabled = false;
        if (class_exists(\Automattic\WooCommerce\Utilities\OrderUtil::class)
            && method_exists(\Automattic\WooCommerce\Utilities\OrderUtil::class, 'custom_orders_table_usage_is_enabled')) {
            $hpos_enabled = (bool) \Automattic\WooCommerce\Utilities\OrderUtil::custom_orders_table_usage_is_enabled();
        }

        $cache_plugins = self::detect_cache_plugins($active_plugins);
        $multilingual  = Azom_Ops_Bridge_Translations::detect_provider();
        $maintenance_active = Azom_Ops_Bridge_Ops::is_maintenance_active();

        $restrict_api = trim((string) ini_get('opcache.restrict_api'));
        $opcache_restricted = false;
        if ($restrict_api !== '') {
            $norm_base = rtrim(str_replace('\\', '/', $restrict_api), '/');
            $norm_file = str_replace('\\', '/', __FILE__);
            $allowed_by_restrict = ($norm_file === $norm_base || strpos($norm_file, $norm_base . '/') === 0);
            $opcache_restricted = !$allowed_by_restrict;
        }
        $opcache_enabled = false;
        if (function_exists('opcache_get_status') && !$opcache_restricted) {
            $opcache_enabled = @opcache_get_status(false) !== false;
        }

        $mu_plugins_count = function_exists('get_mu_plugins') ? count((array) get_mu_plugins()) : 0;
        $dropins_count = function_exists('get_dropins') ? count((array) get_dropins()) : 0;
        $paused_count = function_exists('wp_get_paused_plugins') ? count((array) wp_get_paused_plugins()) : 0;
        $vault_in_uploads = (
            class_exists('Azom_Ops_Bridge_Snapshots')
            && method_exists(Azom_Ops_Bridge_Snapshots::class, 'is_vault_in_uploads')
        ) ? (bool) Azom_Ops_Bridge_Snapshots::is_vault_in_uploads() : true;
        $vault_outside_webroot = (
            class_exists('Azom_Ops_Bridge_Snapshots')
            && method_exists(Azom_Ops_Bridge_Snapshots::class, 'is_vault_outside_webroot')
        ) ? (bool) Azom_Ops_Bridge_Snapshots::is_vault_outside_webroot() : false;

        $home_url_str = (string) home_url();
        $home_host = strtolower((string) (wp_parse_url($home_url_str, PHP_URL_HOST) ?: ''));
        $wp_environment_type = function_exists('wp_get_environment_type')
            ? (string) wp_get_environment_type()
            : 'production';
        $bridge_env = defined('AZOM_BRIDGE_ENV') ? (string) AZOM_BRIDGE_ENV : '';

        return [
            'ok'                   => true,
            'bridge_version'       => AZOM_OPS_BRIDGE_VERSION,
            'schema_version'       => self::SCHEMA_VERSION,
            'capabilities'         => self::capabilities_list(),
            'limits'               => self::limits_map(),
            'wp_environment_type'  => $wp_environment_type,
            'bridge_env'           => $bridge_env,
            'home_host'            => $home_host,
            'wordpress_version'    => (string) ($wp_version ?? ''),
            'php_version'          => PHP_VERSION,
            'woocommerce_version'  => $woo_version,
            'hpos_enabled'         => $hpos_enabled,
            'theme'                => [
                'stylesheet' => (string) $theme->get_stylesheet(),
                'template'   => (string) $theme->get_template(),
                'name'       => (string) $theme->get('Name'),
                'version'    => (string) $theme->get('Version'),
                'is_child'   => $parent instanceof WP_Theme,
                'parent'     => $parent instanceof WP_Theme ? (string) $parent->get_stylesheet() : '',
                'is_block'   => function_exists('wp_is_block_theme') ? (bool) wp_is_block_theme() : false,
            ],
            'active_plugins'       => $plugins_out,
            'mu_plugins_count'     => $mu_plugins_count,
            'dropins_count'        => $dropins_count,
            'paused_plugins_count' => $paused_count,
            'cache_plugins'        => $cache_plugins,
            'multilingual'         => $multilingual,
            'maintenance_active'    => $maintenance_active,
            'vault_in_uploads'      => $vault_in_uploads,
            'vault_outside_webroot' => $vault_outside_webroot,
            'opcache_enabled'       => $opcache_enabled,
            'opcache_restricted'    => $opcache_restricted,
            'zip_archive_available' => class_exists('ZipArchive'),
            'memory_limit'          => (string) ini_get('memory_limit'),
            'site_url'              => (string) site_url(),
            'home_url'              => $home_url_str,
            'rest_url'              => function_exists('rest_url') ? (string) rest_url('azom-ops/v1/') : '',
        ];
    }

    public static function handle_health(WP_REST_Request $request): WP_REST_Response {
        return self::maybe_etag_response($request, self::build_health_payload());
    }

    public static function handle_capabilities(WP_REST_Request $request): WP_REST_Response {
        $payload = [
            'ok'             => true,
            'bridge_version' => AZOM_OPS_BRIDGE_VERSION,
            'schema_version' => self::SCHEMA_VERSION,
            'capabilities'   => self::capabilities_list(),
            'limits'         => self::limits_map(),
        ];
        return self::maybe_etag_response($request, $payload);
    }

    public static function maybe_etag_response(WP_REST_Request $request, array $payload): WP_REST_Response {
        $json = wp_json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $etag = '"' . hash('sha256', is_string($json) ? $json : '') . '"';
        $if_none_match = trim((string) $request->get_header('If-None-Match'));

        if ($if_none_match !== '') {
            $candidates = array_map('trim', explode(',', $if_none_match));
            foreach ($candidates as $candidate) {
                if (stripos($candidate, 'W/') === 0) {
                    $candidate = trim(substr($candidate, 2));
                }
                if ($candidate === '*' || hash_equals($etag, $candidate)) {
                    $resp = new WP_REST_Response(null, 304);
                    $resp->header('ETag', $etag);
                    $resp->header('Cache-Control', 'private, max-age=0, must-revalidate');
                    return $resp;
                }
            }
        }

        $resp = new WP_REST_Response($payload, 200);
        $resp->header('ETag', $etag);
        $resp->header('Cache-Control', 'private, max-age=0, must-revalidate');
        return $resp;
    }

    public static function handle_revisions(WP_REST_Request $request): WP_REST_Response {
        $post_id = absint($request->get_param('post_id'));
        if ($post_id <= 0) {
            return new WP_REST_Response([
                'ok'        => true,
                'post_id'   => 0,
                'revisions' => [],
                'snapshots' => Azom_Ops_Bridge_Snapshots::list_local_snapshots(),
            ], 200);
        }
        $revs = wp_get_post_revisions($post_id, ['posts_per_page' => 20]);
        $items = [];
        foreach ($revs as $rev) {
            $items[] = [
                'id'           => (int) $rev->ID,
                'parent'       => (int) $rev->post_parent,
                'author'       => (int) $rev->post_author,
                'modified_gmt' => (string) $rev->post_modified_gmt,
                'title'        => (string) $rev->post_title,
            ];
        }
        return new WP_REST_Response([
            'ok'        => true,
            'post_id'   => $post_id,
            'revisions' => $items,
            'snapshots' => Azom_Ops_Bridge_Snapshots::list_local_snapshots(),
        ], 200);
    }

    private static function detect_cache_plugins(array $active_plugins): array {
        $known = [
            'litespeed-cache' => 'litespeed',
            'wp-rocket'       => 'wp_rocket',
            'w3-total-cache'  => 'w3tc',
            'wp-super-cache'  => 'wp_super_cache',
            'sg-cachepress'   => 'sg_optimizer',
            'autoptimize'     => 'autoptimize',
            'redis-cache'     => 'redis_object_cache',
        ];
        $found = [];
        foreach ($active_plugins as $slug) {
            $dir = strtok((string) $slug, '/');
            if (isset($known[$dir])) {
                $found[] = $known[$dir];
            }
        }
        return array_values(array_unique($found));
    }
}
