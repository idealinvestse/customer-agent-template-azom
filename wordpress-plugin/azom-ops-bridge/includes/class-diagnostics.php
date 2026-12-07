<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Diagnostics {
    private const MAX_LOG_TAIL_BYTES = 16384;
    private const MAX_LOG_SUMMARY_BYTES = 65536;
    private const CORE_CHECKSUM_TRANSIENT = 'azom_ops_core_checksums_v1';
    private const CORE_CHECKSUM_TTL = 21600; // 6 hours
    private const MFA_PLUGIN_SLUGS = [
        'two-factor',
        'wordfence',
        'wp-2fa',
        'google-authenticator',
        'miniorange-2-factor-authentication',
        'ithemes-security',
        'better-wp-security',
        'solid-security',
        'duo-wordpress',
    ];

    public static function handle_woo_config(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        return new WP_REST_Response(self::build_woo_config_payload(), 200);
    }

    public static function handle_woo_diagnostics(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $woo_active = defined('WC_VERSION') || class_exists('WooCommerce');

        // 1. Scrubbed tail (<= 16 KiB) of newest wc-logs/fatal-errors-*.log
        $fatal_log = self::read_newest_wc_fatal_log_tail();

        // 2. Woo essential pages verification
        $essential_pages = self::inspect_woo_essential_pages();

        // 3. SSL & currency check
        $home_url = (string) home_url('/');
        $site_url = (string) site_url('/');
        $currency = (string) get_option('woocommerce_currency', '');
        $ssl_and_currency = [
            'is_ssl'              => function_exists('is_ssl') ? (bool) is_ssl() : false,
            'home_is_https'       => strpos(strtolower($home_url), 'https://') === 0,
            'site_is_https'       => strpos(strtolower($site_url), 'https://') === 0,
            'force_ssl_checkout'  => get_option('woocommerce_force_ssl_checkout', 'no') === 'yes',
            'currency'            => $currency,
            'currency_configured' => preg_match('/^[A-Z]{3}$/', $currency) === 1,
        ];
        $ssl_and_currency['ok'] = $ssl_and_currency['home_is_https'] && $ssl_and_currency['currency_configured'];

        $stack_mailer = [
            'wp_mail_smtp_active' => defined('WPMS_PLUGIN_VER') || class_exists('WPMailSMTP\\Core'),
            'mailer'              => '',
        ];
        $wpms_raw = get_option('wp_mail_smtp', []);
        if (is_array($wpms_raw) && isset($wpms_raw['mail']['mailer']) && is_string($wpms_raw['mail']['mailer'])) {
            $stack_mailer['mailer'] = sanitize_key($wpms_raw['mail']['mailer']);
        }

        return new WP_REST_Response([
            'ok'                 => true,
            'woocommerce_active' => $woo_active,
            'fatal_error_log'    => $fatal_log,
            'essential_pages'    => $essential_pages,
            'ssl_and_currency'   => $ssl_and_currency,
            'mail_transport'     => $stack_mailer,
        ], 200);
    }

    public static function handle_performance(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        return new WP_REST_Response(self::build_performance_payload(), 200);
    }

    public static function handle_cron_status(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $now = time();
        $cron_array = function_exists('_get_cron_array') ? _get_cron_array() : get_option('cron', []);
        if (!is_array($cron_array)) {
            $cron_array = [];
        }

        $all_events = [];
        $overdue_count = 0;
        foreach ($cron_array as $timestamp => $hooks) {
            if (!is_numeric($timestamp) || !is_array($hooks)) {
                continue;
            }
            $ts = (int) $timestamp;
            foreach ($hooks as $hook => $instances) {
                if (!is_array($instances)) {
                    continue;
                }
                foreach ($instances as $sig => $event) {
                    unset($sig);
                    $is_overdue = $ts < $now;
                    if ($is_overdue) {
                        $overdue_count++;
                    }
                    $schedule = is_array($event) && !empty($event['schedule']) ? (string) $event['schedule'] : 'single';
                    $all_events[] = [
                        'hook'            => (string) $hook,
                        'timestamp'       => $ts,
                        'next_run_gmt'    => gmdate('Y-m-d\TH:i:s\Z', $ts),
                        'recurrence'      => $schedule,
                        'overdue_seconds' => $is_overdue ? ($now - $ts) : 0,
                        'callbacks'       => self::inspect_hook_callback_names((string) $hook),
                    ];
                }
            }
        }

        usort($all_events, static function (array $a, array $b): int {
            return (int) $a['timestamp'] <=> (int) $b['timestamp'];
        });
        $next_events = array_map(static function (array $ev): array {
            unset($ev['timestamp']);
            return $ev;
        }, array_slice($all_events, 0, 50));

        return new WP_REST_Response([
            'ok'                => true,
            'disable_wp_cron'   => defined('DISABLE_WP_CRON') && (bool) DISABLE_WP_CRON,
            'alternate_wp_cron' => defined('ALTERNATE_WP_CRON') && (bool) ALTERNATE_WP_CRON,
            'cron_lock_timeout' => defined('WP_CRON_LOCK_TIMEOUT') ? (int) WP_CRON_LOCK_TIMEOUT : 60,
            'total_events'      => count($all_events),
            'overdue_count'     => $overdue_count,
            'events'            => $next_events,
        ], 200);
    }

    public static function handle_security_audit(WP_REST_Request $request): WP_REST_Response {
        $raw_cs = $request->get_param('include_checksums');
        $include_checksums = in_array(strtolower(trim((string) ($raw_cs ?? ''))), ['1', 'true', 'yes'], true);
        return new WP_REST_Response(self::build_security_audit_payload($include_checksums), 200);
    }

    public static function handle_log_summary(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $sources = [];
        $by_severity = [
            'fatal'      => 0,
            'parse'      => 0,
            'error'      => 0,
            'warning'    => 0,
            'notice'     => 0,
            'deprecated' => 0,
            'other'      => 0,
        ];
        $components = [];
        $total_entries = 0;

        $log_files = [];
        $debug_path = self::resolve_debug_log_path();
        if ($debug_path !== '') {
            $log_files[] = ['source' => 'debug.log', 'path' => $debug_path];
        }
        $wc_fatal_path = self::find_newest_wc_fatal_log_path();
        if ($wc_fatal_path !== '') {
            $log_files[] = ['source' => basename($wc_fatal_path), 'path' => $wc_fatal_path];
        }

        foreach ($log_files as $lf) {
            $path = $lf['path'];
            $size = @filesize($path);
            if ($size === false || $size <= 0) {
                continue;
            }
            $raw = self::read_tail_bytes($path, self::MAX_LOG_SUMMARY_BYTES);
            if ($raw === '') {
                continue;
            }
            $lines = preg_split("/\r\n|\n|\r/", trim($raw));
            if (!is_array($lines)) {
                continue;
            }
            $sources[] = [
                'file_name'     => (string) $lf['source'],
                'bytes_total'   => (int) $size,
                'lines_scanned' => count($lines),
            ];

            foreach ($lines as $line) {
                $clean = trim(self::scrub_text((string) $line));
                if ($clean === '') {
                    continue;
                }
                $total_entries++;
                $sev = self::classify_log_severity($clean);
                $by_severity[$sev] = ($by_severity[$sev] ?? 0) + 1;

                $comp = self::classify_log_component($clean);
                if (!isset($components[$comp])) {
                    $components[$comp] = [
                        'component'  => $comp,
                        'total'      => 0,
                        'severities' => [],
                        'sample'     => substr($clean, 0, 220),
                    ];
                }
                $components[$comp]['total']++;
                $components[$comp]['severities'][$sev] = ($components[$comp]['severities'][$sev] ?? 0) + 1;
            }
        }

        $comp_list = array_values($components);
        usort($comp_list, static function (array $a, array $b): int {
            return (int) $b['total'] <=> (int) $a['total'];
        });

        return new WP_REST_Response([
            'ok'            => true,
            'sources'       => $sources,
            'total_entries' => $total_entries,
            'by_severity'   => $by_severity,
            'by_component'  => array_slice($comp_list, 0, 20),
        ], 200);
    }

    public static function handle_shop_intel_bundle(WP_REST_Request $request): WP_REST_Response {
        $health = class_exists('Azom_Ops_Bridge_Health') && method_exists(Azom_Ops_Bridge_Health::class, 'build_health_payload')
            ? Azom_Ops_Bridge_Health::build_health_payload()
            : ['ok' => false, 'error' => 'Health class unavailable'];

        $woo_config = self::build_woo_config_payload();

        $theme_arch = [];
        if (class_exists('Azom_Ops_Bridge_Snapshots') && method_exists(Azom_Ops_Bridge_Snapshots::class, 'handle_theme_architecture')) {
            try {
                $res = Azom_Ops_Bridge_Snapshots::handle_theme_architecture($request);
                $theme_arch = ($res instanceof WP_REST_Response) ? $res->get_data() : [];
            } catch (\Throwable $e) {
                $theme_arch = ['ok' => false, 'error' => self::scrub_text($e->getMessage())];
            }
        } else {
            $theme = wp_get_theme();
            $parent = $theme->parent();
            $theme_arch = [
                'ok'         => true,
                'stylesheet' => (string) $theme->get_stylesheet(),
                'template'   => (string) $theme->get_template(),
                'name'       => (string) $theme->get('Name'),
                'version'    => (string) $theme->get('Version'),
                'is_child'   => $parent instanceof WP_Theme,
                'parent'     => $parent instanceof WP_Theme ? (string) $parent->get_stylesheet() : '',
                'is_block'   => function_exists('wp_is_block_theme') ? (bool) wp_is_block_theme() : false,
            ];
        }

        $plugins_summary = [];
        if (class_exists('Azom_Ops_Bridge_Plugins') && method_exists(Azom_Ops_Bridge_Plugins::class, 'handle_inventory')) {
            try {
                $sub_req = new WP_REST_Request('GET', '/azom-ops/v1/plugins/inventory');
                $sub_req->set_query_params(['include_updates' => '0']);
                $res = Azom_Ops_Bridge_Plugins::handle_inventory($sub_req);
                $pdata = ($res instanceof WP_REST_Response) ? $res->get_data() : [];
                $plist = is_array($pdata['plugins'] ?? null) ? $pdata['plugins'] : [];
                $active_cnt = 0;
                foreach ($plist as $pl) {
                    if (is_array($pl) && !empty($pl['active'])) {
                        $active_cnt++;
                    }
                }
                $plugins_summary = [
                    'ok'               => !empty($pdata['ok']),
                    'total'            => count($plist),
                    'active'           => $active_cnt,
                    'mu_plugins_count' => is_array($pdata['mu_plugins'] ?? null) ? count($pdata['mu_plugins']) : 0,
                    'dropins_count'    => is_array($pdata['dropins'] ?? null) ? count($pdata['dropins']) : 0,
                    'plugins'          => $plist,
                    'mu_plugins'       => is_array($pdata['mu_plugins'] ?? null) ? $pdata['mu_plugins'] : [],
                    'dropins'          => is_array($pdata['dropins'] ?? null) ? $pdata['dropins'] : [],
                    'constants'        => is_array($pdata['constants'] ?? null) ? $pdata['constants'] : [],
                ];
            } catch (\Throwable $e) {
                $plugins_summary = ['ok' => false, 'error' => self::scrub_text($e->getMessage())];
            }
        }

        $security_audit = self::build_security_audit_payload(false);
        $performance = self::build_performance_payload();

        $seo_overview = [];
        if (class_exists('Azom_Ops_Bridge_Seo') && method_exists(Azom_Ops_Bridge_Seo::class, 'handle_overview')) {
            try {
                $res = Azom_Ops_Bridge_Seo::handle_overview($request);
                $seo_overview = ($res instanceof WP_REST_Response) ? $res->get_data() : [];
            } catch (\Throwable $e) {
                $seo_overview = ['ok' => false, 'error' => self::scrub_text($e->getMessage())];
            }
        }

        return new WP_REST_Response([
            'ok'                 => true,
            'generated_gmt'      => gmdate('Y-m-d\TH:i:s\Z'),
            'health'             => $health,
            'woo_config'         => $woo_config,
            'theme_architecture' => $theme_arch,
            'plugins'            => $plugins_summary,
            'security_audit'     => $security_audit,
            'performance'        => $performance,
            'seo_overview'       => $seo_overview,
        ], 200);
    }

    private static function build_woo_config_payload(): array {
        global $wpdb;
        $woo_active = defined('WC_VERSION') || class_exists('WooCommerce');
        if (!$woo_active) {
            return [
                'ok'                 => true,
                'woocommerce_active' => false,
                'settings_summary'   => [],
                'shipping_zones'     => [],
                'payment_gateways'   => [],
                'tax_classes'        => [],
                'webhooks'           => [],
                'hpos'               => ['enabled' => false],
                'action_scheduler'   => ['available' => false, 'counts' => [], 'top_failing_hooks' => []],
            ];
        }

        $permalinks_raw = get_option('woocommerce_permalinks', []);
        $permalinks = [];
        if (is_array($permalinks_raw)) {
            foreach (['product_base', 'category_base', 'tag_base', 'attribute_base'] as $pk) {
                $permalinks[$pk] = (string) ($permalinks_raw[$pk] ?? '');
            }
        }

        $specific_countries = get_option('woocommerce_specific_allowed_countries', []);
        if (!is_array($specific_countries)) {
            $specific_countries = [];
        }
        $settings_summary = [
            'wc_version'                 => defined('WC_VERSION') ? (string) WC_VERSION : '',
            'currency'                   => (string) get_option('woocommerce_currency', ''),
            'currency_pos'               => (string) get_option('woocommerce_currency_pos', ''),
            'price_num_decimals'         => (int) get_option('woocommerce_price_num_decimals', 2),
            'default_country'            => (string) get_option('woocommerce_default_country', ''),
            'allowed_countries'          => (string) get_option('woocommerce_allowed_countries', 'all'),
            'specific_allowed_countries' => array_values(array_map('strval', $specific_countries)),
            'calc_taxes'                 => get_option('woocommerce_calc_taxes', 'no') === 'yes',
            'prices_include_tax'         => get_option('woocommerce_prices_include_tax', 'no') === 'yes',
            'tax_based_on'               => (string) get_option('woocommerce_tax_based_on', ''),
            'enable_guest_checkout'      => get_option('woocommerce_enable_guest_checkout', 'no') === 'yes',
            'manage_stock'               => get_option('woocommerce_manage_stock', 'no') === 'yes',
            'notify_low_stock_amount'    => (int) get_option('woocommerce_notify_low_stock_amount', 2),
            'force_ssl_checkout'         => get_option('woocommerce_force_ssl_checkout', 'no') === 'yes',
            'weight_unit'                => (string) get_option('woocommerce_weight_unit', ''),
            'dimension_unit'             => (string) get_option('woocommerce_dimension_unit', ''),
            'permalinks'                 => $permalinks,
        ];

        // Shipping zones + methods (no sensitive method settings)
        $zones_out = [];
        if (class_exists('WC_Shipping_Zones')) {
            $raw_zones = WC_Shipping_Zones::get_zones();
            foreach ((array) $raw_zones as $zdata) {
                if (!is_array($zdata)) {
                    continue;
                }
                $zones_out[] = self::format_shipping_zone_array($zdata);
            }
            $rest_world = WC_Shipping_Zones::get_zone(0);
            if (is_object($rest_world) && method_exists($rest_world, 'get_data')) {
                $rw_data = $rest_world->get_data();
                $rw_data['zone_id'] = 0;
                $rw_data['shipping_methods'] = method_exists($rest_world, 'get_shipping_methods')
                    ? $rest_world->get_shipping_methods()
                    : [];
                $zones_out[] = self::format_shipping_zone_array($rw_data);
            }
        }

        // Payment gateways (IDs/titles/features ONLY, never API keys or settings)
        $gateways_out = [];
        if (function_exists('WC') && WC() && method_exists(WC(), 'payment_gateways')) {
            $pg_mgr = WC()->payment_gateways();
            if (is_object($pg_mgr) && method_exists($pg_mgr, 'payment_gateways')) {
                foreach ((array) $pg_mgr->payment_gateways() as $gw) {
                    if (!is_object($gw)) {
                        continue;
                    }
                    $supports = isset($gw->supports) && is_array($gw->supports)
                        ? array_values(array_map('strval', $gw->supports))
                        : [];
                    $gateways_out[] = [
                        'id'           => (string) ($gw->id ?? ''),
                        'title'        => (string) ($gw->title ?? ''),
                        'method_title' => (string) ($gw->method_title ?? ''),
                        'enabled'      => ((string) ($gw->enabled ?? 'no')) === 'yes',
                        'has_fields'   => !empty($gw->has_fields),
                        'supports'     => $supports,
                    ];
                }
            }
        }

        // Tax classes + aggregate rate counts & rates
        $tax_classes = [];
        $rate_counts = [];
        $rate_percents = [];
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        $tax_table = $prefix . 'woocommerce_tax_rates';
        if (isset($wpdb) && method_exists($wpdb, 'get_var') && (string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $tax_table)) === $tax_table) {
            $rows = (array) $wpdb->get_results(
                "SELECT tax_rate_class, COUNT(*) AS cnt, MAX(CAST(tax_rate AS DECIMAL(10,4))) AS max_rate FROM `{$tax_table}` GROUP BY tax_rate_class",
                ARRAY_A
            );
            foreach ($rows as $row) {
                $cls_slug = (string) ($row['tax_rate_class'] ?? '');
                $rate_counts[$cls_slug] = (int) ($row['cnt'] ?? 0);
                if (isset($row['max_rate']) && is_numeric($row['max_rate'])) {
                    $rate_percents[$cls_slug] = round((float) $row['max_rate'], 4);
                }
            }
        }
        $tax_classes[] = [
            'name'         => 'Standard',
            'slug'         => '',
            'rate_count'   => $rate_counts[''] ?? 0,
            'rate_percent' => $rate_percents[''] ?? null,
        ];
        if (class_exists('WC_Tax') && method_exists('WC_Tax', 'get_tax_classes')) {
            foreach ((array) \WC_Tax::get_tax_classes() as $tc_name) {
                $slug = sanitize_title((string) $tc_name);
                $tax_classes[] = [
                    'name'         => (string) $tc_name,
                    'slug'         => $slug,
                    'rate_count'   => $rate_counts[$slug] ?? 0,
                    'rate_percent' => $rate_percents[$slug] ?? null,
                ];
            }
        }

        // Webhooks (delivery host only, NEVER secret or user_id)
        $webhooks_out = [];
        $wh_table = $prefix . 'wc_webhooks';
        if (isset($wpdb) && method_exists($wpdb, 'get_var') && (string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $wh_table)) === $wh_table) {
            $wh_rows = (array) $wpdb->get_results(
                "SELECT webhook_id, name, status, topic, delivery_url, api_version, failure_count FROM `{$wh_table}` ORDER BY webhook_id ASC LIMIT 100",
                ARRAY_A
            );
            foreach ($wh_rows as $wh) {
                $raw_url = (string) ($wh['delivery_url'] ?? '');
                $webhooks_out[] = [
                    'webhook_id'      => (int) ($wh['webhook_id'] ?? 0),
                    'name'            => (string) ($wh['name'] ?? ''),
                    'status'          => (string) ($wh['status'] ?? ''),
                    'topic'           => (string) ($wh['topic'] ?? ''),
                    'delivery_scheme' => (string) (wp_parse_url($raw_url, PHP_URL_SCHEME) ?: ''),
                    'delivery_host'   => (string) (wp_parse_url($raw_url, PHP_URL_HOST) ?: ''),
                    'api_version'     => (int) ($wh['api_version'] ?? 0),
                    'failure_count'   => (int) ($wh['failure_count'] ?? 0),
                ];
            }
        }

        // HPOS status + order-table sync aggregate counts (zero order IDs or PII)
        $hpos_enabled = false;
        if (class_exists(\Automattic\WooCommerce\Utilities\OrderUtil::class)
            && method_exists(\Automattic\WooCommerce\Utilities\OrderUtil::class, 'custom_orders_table_usage_is_enabled')) {
            $hpos_enabled = (bool) \Automattic\WooCommerce\Utilities\OrderUtil::custom_orders_table_usage_is_enabled();
        }
        $data_sync_enabled = get_option('woocommerce_custom_orders_table_data_sync_enabled', 'no') === 'yes';
        $wc_orders_table = $prefix . 'wc_orders';
        $wc_orders_count = 0;
        if (isset($wpdb) && method_exists($wpdb, 'get_var') && (string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $wc_orders_table)) === $wc_orders_table) {
            $wc_orders_count = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wc_orders_table}` WHERE type = 'shop_order'");
        }
        $legacy_orders_count = 0;
        if (isset($wpdb) && isset($wpdb->posts)) {
            $legacy_orders_count = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wpdb->posts}` WHERE post_type = 'shop_order'");
        }
        $pending_sync_count = null;
        if (class_exists(\Automattic\WooCommerce\Internal\DataStores\Orders\DataSynchronizer::class)
            && function_exists('wc_get_container')) {
            try {
                $sync = wc_get_container()->get(\Automattic\WooCommerce\Internal\DataStores\Orders\DataSynchronizer::class);
                if (is_object($sync) && method_exists($sync, 'get_total_pending_count')) {
                    $pending_sync_count = (int) $sync->get_total_pending_count();
                }
            } catch (\Throwable $e) {
                $pending_sync_count = null;
            }
        }

        // Action Scheduler queue counts + top failing hooks (zero args)
        $as_table = $prefix . 'actionscheduler_actions';
        $as_available = false;
        $as_counts = [
            'pending'     => 0,
            'in-progress' => 0,
            'failed'      => 0,
            'complete'    => 0,
            'canceled'    => 0,
        ];
        $top_failing_hooks = [];
        if (isset($wpdb) && method_exists($wpdb, 'get_var') && (string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $as_table)) === $as_table) {
            $as_available = true;
            $status_rows = (array) $wpdb->get_results("SELECT status, COUNT(*) AS cnt FROM `{$as_table}` GROUP BY status", ARRAY_A);
            foreach ($status_rows as $sr) {
                $st = (string) ($sr['status'] ?? '');
                if ($st !== '') {
                    $as_counts[$st] = (int) ($sr['cnt'] ?? 0);
                }
            }
            $fail_rows = (array) $wpdb->get_results(
                "SELECT hook, COUNT(*) AS cnt FROM `{$as_table}` WHERE status = 'failed' GROUP BY hook ORDER BY cnt DESC LIMIT 10",
                ARRAY_A
            );
            foreach ($fail_rows as $fr) {
                $top_failing_hooks[] = [
                    'hook'  => (string) ($fr['hook'] ?? ''),
                    'count' => (int) ($fr['cnt'] ?? 0),
                ];
            }
        }

        $checkout_flow = self::build_checkout_flow_payload($gateways_out);

        return [
            'ok'                 => true,
            'woocommerce_active' => true,
            'settings_summary'   => $settings_summary,
            'shipping_zones'     => $zones_out,
            'payment_gateways'   => $gateways_out,
            'checkout_flow'      => $checkout_flow,
            'tax_classes'        => $tax_classes,
            'webhooks'           => $webhooks_out,
            'hpos'               => [
                'enabled'             => $hpos_enabled,
                'data_sync_enabled'   => $data_sync_enabled,
                'wc_orders_count'     => $wc_orders_count,
                'legacy_orders_count' => $legacy_orders_count,
                'pending_sync_count'  => $pending_sync_count,
            ],
            'action_scheduler'   => [
                'available'         => $as_available,
                'counts'            => $as_counts,
                'top_failing_hooks' => $top_failing_hooks,
            ],
        ];
    }

    /**
     * Collect zero-PII WooCommerce checkout / thank-you / tracking wiring metadata.
     *
     * @param array<int, array<string, mixed>> $gateways_out
     * @return array<string, mixed>
     */
    private static function build_checkout_flow_payload(array $gateways_out): array {
        global $wpdb, $wp_filter;

        $checkout_page_id = (int) get_option('woocommerce_checkout_page_id', 0);
        $checkout_slug = '';
        $checkout_template = '';
        $checkout_has_blocks = false;
        if ($checkout_page_id > 0 && function_exists('get_post')) {
            $checkout_post = get_post($checkout_page_id);
            if (is_object($checkout_post)) {
                $checkout_slug = (string) ($checkout_post->post_name ?? '');
                $content = (string) ($checkout_post->post_content ?? '');
                if ($content !== '' && strpos($content, 'wp:woocommerce/checkout') !== false) {
                    $checkout_has_blocks = true;
                }
            }
            if (function_exists('get_page_template_slug')) {
                $checkout_template = (string) get_page_template_slug($checkout_page_id);
            }
        }
        $order_received_endpoint = (string) get_option('woocommerce_checkout_order_received_endpoint', 'order-received');

        $enabled_gateway_ids = [];
        foreach ($gateways_out as $gw) {
            if (is_array($gw) && !empty($gw['enabled']) && !empty($gw['id'])) {
                $enabled_gateway_ids[] = (string) $gw['id'];
            }
        }
        $klarna_active = class_exists('KCO') || in_array('kco', $enabled_gateway_ids, true);

        $funnel_builder_active = class_exists('WFFN_Core') || defined('WFFN_VERSION');
        $funnel_thankyou_pages = [];
        if (isset($wpdb) && isset($wpdb->posts) && method_exists($wpdb, 'get_results')) {
            $ty_rows = (array) $wpdb->get_results(
                "SELECT ID, post_name, post_title, post_status FROM `{$wpdb->posts}` "
                . "WHERE post_type IN ('wffn_ty', 'wfty_thankyou') "
                . "AND post_status IN ('publish', 'draft', 'private') "
                . "ORDER BY ID DESC LIMIT 10",
                ARRAY_A
            );
            foreach ($ty_rows as $row) {
                $funnel_thankyou_pages[] = [
                    'id'     => (int) ($row['ID'] ?? 0),
                    'slug'   => (string) ($row['post_name'] ?? ''),
                    'title'  => (string) ($row['post_title'] ?? ''),
                    'status' => (string) ($row['post_status'] ?? ''),
                ];
            }
        }

        $thankyou_hooks = [];
        $hook_names = ['woocommerce_thankyou', 'woocommerce_thankyou_kco'];
        if (is_array($wp_filter)) {
            foreach ($hook_names as $hook_name) {
                if (!isset($wp_filter[$hook_name])) {
                    continue;
                }
                $hook_obj = $wp_filter[$hook_name];
                $callbacks_by_prio = is_object($hook_obj) && isset($hook_obj->callbacks) && is_array($hook_obj->callbacks)
                    ? $hook_obj->callbacks
                    : (is_array($hook_obj) ? $hook_obj : []);
                foreach ($callbacks_by_prio as $prio => $entries) {
                    if (!is_array($entries)) {
                        continue;
                    }
                    foreach ($entries as $entry) {
                        if (count($thankyou_hooks) >= 25) {
                            break 3;
                        }
                        if (!is_array($entry) || !isset($entry['function'])) {
                            continue;
                        }
                        $fn = $entry['function'];
                        $cb_label = 'closure';
                        if (is_string($fn)) {
                            $cb_label = $fn;
                        } elseif (is_array($fn) && count($fn) >= 2) {
                            $target = is_object($fn[0]) ? get_class($fn[0]) : (string) $fn[0];
                            $method = (string) $fn[1];
                            $cb_label = $target . '::' . $method;
                        } elseif (is_object($fn) && !($fn instanceof \Closure)) {
                            $cb_label = get_class($fn) . '::__invoke';
                        }
                        $thankyou_hooks[] = [
                            'hook'     => $hook_name,
                            'priority' => (int) $prio,
                            'callback' => substr($cb_label, 0, 120),
                        ];
                    }
                }
            }
        }

        $known_tracking_slugs = [
            'gtm4wp',
            'duracelltomi-google-tag-manager',
            'pixelyoursite',
            'facebook-for-woocommerce',
            'official-facebook-pixel',
            'google-listings-and-ads',
            'complianz',
            'cookiebot',
            'cookie-law-info',
            'cookieyes',
            'wp-consent-api',
            'funnel-builder',
            'klarna-checkout-for-woocommerce',
        ];
        $tracking_plugins = [];
        $active_plugins = get_option('active_plugins', []);
        if (is_array($active_plugins)) {
            foreach ($active_plugins as $plugin_file) {
                $pf = (string) $plugin_file;
                $slug = strpos($pf, '/') !== false ? (string) strtok($pf, '/') : $pf;
                $matched = false;
                foreach ($known_tracking_slugs as $known) {
                    if ($slug === $known || strpos($slug, $known) !== false) {
                        $matched = true;
                        break;
                    }
                }
                if ($matched) {
                    $tracking_plugins[] = [
                        'slug'        => $slug,
                        'plugin_file' => $pf,
                        'active'      => true,
                    ];
                }
            }
        }

        return [
            'checkout_page_id'            => $checkout_page_id,
            'checkout_page_slug'          => $checkout_slug,
            'checkout_page_template'      => $checkout_template,
            'checkout_has_blocks'         => $checkout_has_blocks,
            'order_received_endpoint'     => $order_received_endpoint,
            'klarna_checkout_active'      => $klarna_active,
            'funnel_builder_active'       => $funnel_builder_active,
            'funnel_builder_thankyou_pages' => $funnel_thankyou_pages,
            'thankyou_hooks'              => $thankyou_hooks,
            'tracking_plugins'            => $tracking_plugins,
        ];
    }

    private static function format_shipping_zone_array(array $zdata): array {
        $locations = [];
        foreach ((array) ($zdata['zone_locations'] ?? []) as $loc) {
            if (!is_object($loc) && !is_array($loc)) {
                continue;
            }
            $type = is_object($loc) ? (string) ($loc->type ?? '') : (string) ($loc['type'] ?? '');
            $code = is_object($loc) ? (string) ($loc->code ?? '') : (string) ($loc['code'] ?? '');
            $locations[] = [
                'type' => $type,
                'code' => $type === 'postcode' ? '[postcode_rule]' : $code,
            ];
        }
        $methods = [];
        foreach ((array) ($zdata['shipping_methods'] ?? []) as $m) {
            if (!is_object($m)) {
                continue;
            }
            $raw_settings = [];
            if (isset($m->instance_settings) && is_array($m->instance_settings)) {
                $raw_settings = $m->instance_settings;
            } elseif (isset($m->settings) && is_array($m->settings)) {
                $raw_settings = $m->settings;
            }
            $safe_settings = [];
            foreach (['min_amount', 'requires', 'cost', 'tax_status'] as $sk) {
                if (array_key_exists($sk, $raw_settings) && is_scalar($raw_settings[$sk]) && (string) $raw_settings[$sk] !== '') {
                    $safe_settings[$sk] = (string) $raw_settings[$sk];
                } elseif (method_exists($m, 'get_option')) {
                    $val = $m->get_option($sk, '');
                    if (is_scalar($val) && (string) $val !== '') {
                        $safe_settings[$sk] = (string) $val;
                    }
                }
            }
            $methods[] = [
                'instance_id'  => (int) ($m->instance_id ?? 0),
                'id'           => (string) ($m->id ?? ''),
                'method_title' => (string) ($m->method_title ?? ''),
                'title'        => (string) ($m->title ?? ''),
                'enabled'      => ((string) ($m->enabled ?? 'no')) === 'yes',
                'settings'     => $safe_settings,
            ];
        }
        return [
            'zone_id'   => (int) ($zdata['zone_id'] ?? $zdata['id'] ?? 0),
            'zone_name' => (string) ($zdata['zone_name'] ?? ''),
            'locations' => $locations,
            'methods'   => $methods,
        ];
    }

    private static function build_performance_payload(): array {
        global $wpdb;
        $autoload_total_bytes = 0;
        $autoload_count = 0;
        $top_autoload = [];
        $total_transients = 0;
        $expired_transients = 0;
        $db_bloat = [
            'revisions'                          => 0,
            'auto_drafts'                        => 0,
            'trashed_posts'                      => 0,
            'orphan_postmeta'                    => 0,
            'orphan_termmeta'                    => 0,
            'action_scheduler_logs'              => 0,
            'action_scheduler_completed_actions' => 0,
        ];

        if (isset($wpdb) && method_exists($wpdb, 'get_row')) {
            $now = time();
            $al_row = $wpdb->get_row(
                "SELECT COALESCE(SUM(LENGTH(option_value)), 0) AS total_bytes, COUNT(*) AS total_count FROM `{$wpdb->options}` WHERE autoload IN ('yes', 'on', 'auto', 'auto-on')",
                ARRAY_A
            );
            if (is_array($al_row)) {
                $autoload_total_bytes = (int) ($al_row['total_bytes'] ?? 0);
                $autoload_count = (int) ($al_row['total_count'] ?? 0);
            }
            // Strictly select option_name and byte length ONLY (never option_value).
            $top_rows = (array) $wpdb->get_results(
                "SELECT option_name, LENGTH(option_value) AS bytes FROM `{$wpdb->options}` WHERE autoload IN ('yes', 'on', 'auto', 'auto-on') ORDER BY bytes DESC LIMIT 20",
                ARRAY_A
            );
            foreach ($top_rows as $tr) {
                $top_autoload[] = [
                    'option_name' => (string) ($tr['option_name'] ?? ''),
                    'bytes'       => (int) ($tr['bytes'] ?? 0),
                ];
            }

            $t_like = $wpdb->esc_like('_transient_') . '%';
            $st_like = $wpdb->esc_like('_site_transient_') . '%';
            $tt_like = $wpdb->esc_like('_transient_timeout_') . '%';
            $stt_like = $wpdb->esc_like('_site_transient_timeout_') . '%';
            $total_transients = (int) $wpdb->get_var(
                $wpdb->prepare(
                    "SELECT COUNT(*) FROM `{$wpdb->options}` WHERE (option_name LIKE %s OR option_name LIKE %s) AND option_name NOT LIKE %s AND option_name NOT LIKE %s",
                    $t_like,
                    $st_like,
                    $tt_like,
                    $stt_like
                )
            );
            $expired_transients = (int) $wpdb->get_var(
                $wpdb->prepare(
                    "SELECT COUNT(*) FROM `{$wpdb->options}` WHERE (option_name LIKE %s OR option_name LIKE %s) AND CAST(option_value AS UNSIGNED) > 0 AND CAST(option_value AS UNSIGNED) < %d",
                    $tt_like,
                    $stt_like,
                    $now
                )
            );

            $db_bloat['revisions'] = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wpdb->posts}` WHERE post_type = 'revision'");
            $db_bloat['auto_drafts'] = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wpdb->posts}` WHERE post_status = 'auto-draft'");
            $db_bloat['trashed_posts'] = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wpdb->posts}` WHERE post_status = 'trash'");
            $db_bloat['orphan_postmeta'] = (int) $wpdb->get_var(
                "SELECT COUNT(*) FROM `{$wpdb->postmeta}` pm LEFT JOIN `{$wpdb->posts}` p ON p.ID = pm.post_id WHERE p.ID IS NULL"
            );
            if (!empty($wpdb->termmeta) && !empty($wpdb->terms)) {
                $db_bloat['orphan_termmeta'] = (int) $wpdb->get_var(
                    "SELECT COUNT(*) FROM `{$wpdb->termmeta}` tm LEFT JOIN `{$wpdb->terms}` t ON t.term_id = tm.term_id WHERE t.term_id IS NULL"
                );
            }

            $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
            $as_logs = $prefix . 'actionscheduler_logs';
            if ((string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $as_logs)) === $as_logs) {
                $db_bloat['action_scheduler_logs'] = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$as_logs}`");
            }
            $as_actions = $prefix . 'actionscheduler_actions';
            if ((string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $as_actions)) === $as_actions) {
                $db_bloat['action_scheduler_completed_actions'] = (int) $wpdb->get_var(
                    "SELECT COUNT(*) FROM `{$as_actions}` WHERE status IN ('complete', 'canceled')"
                );
            }
        }

        // OPcache status (no file paths)
        $opcache_info = ['enabled' => false];
        $restrict_api = trim((string) ini_get('opcache.restrict_api'));
        $opcache_restricted = false;
        if ($restrict_api !== '') {
            $norm_base = rtrim(str_replace('\\', '/', $restrict_api), '/\\');
            $norm_file = str_replace('\\', '/', __FILE__);
            $allowed_by_restrict = ($norm_file === $norm_base || strpos($norm_file, $norm_base . '/') === 0);
            $opcache_restricted = !$allowed_by_restrict;
        }
        if (function_exists('opcache_get_status') && !$opcache_restricted) {
            $status = @opcache_get_status(false);
            if (is_array($status)) {
                $mem = is_array($status['memory_usage'] ?? null) ? $status['memory_usage'] : [];
                $stats = is_array($status['opcache_statistics'] ?? null) ? $status['opcache_statistics'] : [];
                $opcache_info = [
                    'enabled'            => !empty($status['opcache_enabled']),
                    'cache_full'         => !empty($status['cache_full']),
                    'used_memory'        => (int) ($mem['used_memory'] ?? 0),
                    'free_memory'        => (int) ($mem['free_memory'] ?? 0),
                    'wasted_memory'      => (int) ($mem['wasted_memory'] ?? 0),
                    'hit_rate'           => isset($stats['opcache_hit_rate']) ? round((float) $stats['opcache_hit_rate'], 2) : null,
                    'num_cached_scripts' => (int) ($stats['num_cached_scripts'] ?? 0),
                ];
            }
        }

        // Object cache ping
        $ext_cache = function_exists('wp_using_ext_object_cache') && (bool) wp_using_ext_object_cache();
        $ping_ok = false;
        $ping_ms = null;
        if (function_exists('wp_cache_set') && function_exists('wp_cache_get')) {
            $t0 = microtime(true);
            $set_ok = wp_cache_set('azom_ops_diag_ping', '1', 'azom_ops', 30);
            $got = wp_cache_get('azom_ops_diag_ping', 'azom_ops');
            if (function_exists('wp_cache_delete')) {
                wp_cache_delete('azom_ops_diag_ping', 'azom_ops');
            }
            $ping_ms = round((microtime(true) - $t0) * 1000, 3);
            $ping_ok = $set_ok && ($got === '1');
        }

        return [
            'ok'                   => true,
            'autoload_total_bytes' => $autoload_total_bytes,
            'autoload_count'       => $autoload_count,
            'top_autoload_options' => $top_autoload,
            'transients'           => [
                'total'   => $total_transients,
                'expired' => $expired_transients,
            ],
            'db_bloat_counts'      => $db_bloat,
            'opcache'              => $opcache_info,
            'object_cache'         => [
                'external_object_cache' => $ext_cache,
                'ping_ok'               => $ping_ok,
                'latency_ms'            => $ping_ms,
            ],
        ];
    }

    private static function build_security_audit_payload(bool $include_checksums): array {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';

        $rest_user_enum_exposed = self::probe_rest_user_enumeration();

        $constants = [
            'disallow_file_edit'            => defined('DISALLOW_FILE_EDIT') && (bool) DISALLOW_FILE_EDIT,
            'disallow_file_mods'            => defined('DISALLOW_FILE_MODS') && (bool) DISALLOW_FILE_MODS,
            'wp_debug'                      => defined('WP_DEBUG') && (bool) WP_DEBUG,
            'wp_debug_display'              => defined('WP_DEBUG_DISPLAY') && (bool) WP_DEBUG_DISPLAY,
            'wp_debug_log'                  => defined('WP_DEBUG_LOG') && (bool) WP_DEBUG_LOG,
            'force_ssl_admin'               => defined('FORCE_SSL_ADMIN') && (bool) FORCE_SSL_ADMIN,
            'table_prefix'                  => $prefix,
            'table_prefix_is_default'       => $prefix === 'wp_',
            'xmlrpc_enabled'                => function_exists('apply_filters') ? (bool) apply_filters('xmlrpc_enabled', true) : true,
            'rest_user_enumeration_exposed' => $rest_user_enum_exposed,
        ];

        $public_probes = self::run_public_exposure_probes();

        // Aggregate admin counts, MFA plugins, and application passwords (ZERO usernames/emails/PII)
        $admin_count = 0;
        if (function_exists('count_users')) {
            $uc = count_users();
            if (is_array($uc) && isset($uc['avail_roles']['administrator'])) {
                $admin_count = (int) $uc['avail_roles']['administrator'];
            }
        }

        $active_plugins = array_map('strval', (array) get_option('active_plugins', []));
        if (is_multisite()) {
            $active_plugins = array_values(array_unique(array_merge(
                $active_plugins,
                array_keys((array) get_site_option('active_sitewide_plugins', []))
            )));
        }
        $mfa_plugins = [];
        foreach ($active_plugins as $pf) {
            $dir = strtolower((string) strtok($pf, '/'));
            $slug = substr($dir, -4) === '.php' ? substr($dir, 0, -4) : $dir;
            if (in_array($slug, self::MFA_PLUGIN_SLUGS, true)) {
                $mfa_plugins[] = $slug;
            }
        }
        $mfa_plugins = array_values(array_unique($mfa_plugins));

        $users_with_app_pw = 0;
        $total_app_pw = 0;
        if (isset($wpdb) && !empty($wpdb->usermeta) && method_exists($wpdb, 'get_col')) {
            $raw_vals = (array) $wpdb->get_col(
                "SELECT meta_value FROM `{$wpdb->usermeta}` WHERE meta_key = '_application_passwords' AND meta_value != '' AND meta_value != 'a:0:{}' LIMIT 500"
            );
            foreach ($raw_vals as $mv) {
                $cnt = substr_count((string) $mv, '"uuid"');
                if ($cnt > 0) {
                    $users_with_app_pw++;
                    $total_app_pw += $cnt;
                }
            }
        }

        $checksums = ['checked' => false, 'status' => 'skipped'];
        if ($include_checksums) {
            $checksums = self::verify_wp_core_checksums();
        }

        // Non-secret security/backup/mailer stack telemetry (no API keys, passwords, or PII).
        $wordfence_active = defined('WORDFENCE_VERSION') || class_exists('wfConfig');
        $updraft_last = get_option('updraft_last_backup', []);
        $updraft_last_ts = (is_array($updraft_last) && isset($updraft_last['backup_time']) && is_numeric($updraft_last['backup_time']))
            ? gmdate('Y-m-d\TH:i:s\Z', (int) $updraft_last['backup_time'])
            : '';
        $wpms_opt = get_option('wp_mail_smtp', []);
        $wpms_mailer = (is_array($wpms_opt) && isset($wpms_opt['mail']['mailer']) && is_string($wpms_opt['mail']['mailer']))
            ? sanitize_key($wpms_opt['mail']['mailer'])
            : '';

        return [
            'ok'             => true,
            'constants'      => $constants,
            'public_probes'  => $public_probes,
            'admin_and_auth' => [
                'admin_role_count'            => $admin_count,
                'mfa_plugins_detected'        => $mfa_plugins,
                'mfa_plugin_active'           => !empty($mfa_plugins),
                'users_with_app_passwords'    => $users_with_app_pw,
                'application_passwords_total' => $total_app_pw,
            ],
            'stack_telemetry' => [
                'wordfence_active'        => $wordfence_active,
                'updraftplus_active'      => defined('UPDRAFTPLUS_VERSION') || class_exists('UpdraftPlus'),
                'updraft_last_backup_gmt' => $updraft_last_ts,
                'wp_mail_smtp_active'     => defined('WPMS_PLUGIN_VER') || class_exists('WPMailSMTP\\Core'),
                'wp_mail_smtp_mailer'     => $wpms_mailer,
            ],
            'core_checksums' => $checksums,
        ];
    }

    private static function probe_rest_user_enumeration(): bool {
        if (!function_exists('rest_url') || !function_exists('wp_remote_get')) {
            return false;
        }
        $url = add_query_arg('per_page', '1', rest_url('wp/v2/users'));
        $resp = wp_remote_get($url, [
            'timeout'     => 4,
            'sslverify'   => false,
            'redirection' => 0,
        ]);
        if (is_wp_error($resp)) {
            return false;
        }
        $code = (int) wp_remote_retrieve_response_code($resp);
        return $code === 200;
    }

    private static function run_public_exposure_probes(): array {
        $targets = [
            [
                'target' => 'wp-content/debug.log',
                'url'    => function_exists('content_url') ? content_url('debug.log') : home_url('/wp-content/debug.log'),
                'kind'   => 'file',
            ],
            [
                'target' => 'wp-content/azom-ops-vault/',
                'url'    => function_exists('content_url') ? content_url('azom-ops-vault/') : home_url('/wp-content/azom-ops-vault/'),
                'kind'   => 'dir',
            ],
            [
                'target' => 'wp-content/azom-ops-vault/.htaccess',
                'url'    => function_exists('content_url') ? content_url('azom-ops-vault/.htaccess') : home_url('/wp-content/azom-ops-vault/.htaccess'),
                'kind'   => 'file',
            ],
            [
                'target' => 'wp-content/azom-ops-vault/web.config',
                'url'    => function_exists('content_url') ? content_url('azom-ops-vault/web.config') : home_url('/wp-content/azom-ops-vault/web.config'),
                'kind'   => 'file',
            ],
            [
                'target' => 'uploads/azom-ops-snapshots/',
                'url'    => self::uploads_url('azom-ops-snapshots/'),
                'kind'   => 'dir',
            ],
        ];

        $content_dir = defined('WP_CONTENT_DIR') ? rtrim((string) WP_CONTENT_DIR, '/\\') : '';
        if ($content_dir !== '' && is_dir($content_dir . '/azom-ops-vault')) {
            $snap_files = glob($content_dir . '/azom-ops-vault/snapshots/snap-*.json') ?: [];
            if (!empty($snap_files)) {
                $base = basename((string) end($snap_files));
                $targets[] = [
                    'target' => 'wp-content/azom-ops-vault/snapshots/' . $base,
                    'url'    => function_exists('content_url')
                        ? content_url('azom-ops-vault/snapshots/' . $base)
                        : home_url('/wp-content/azom-ops-vault/snapshots/' . $base),
                    'kind'   => 'file',
                ];
            }
            $pb_files = glob($content_dir . '/azom-ops-vault/plugin-backups/pbackup-*.zip') ?: [];
            if (!empty($pb_files)) {
                $base = basename((string) end($pb_files));
                $targets[] = [
                    'target' => 'wp-content/azom-ops-vault/plugin-backups/' . $base,
                    'url'    => function_exists('content_url')
                        ? content_url('azom-ops-vault/plugin-backups/' . $base)
                        : home_url('/wp-content/azom-ops-vault/plugin-backups/' . $base),
                    'kind'   => 'file',
                ];
            }
        }

        $results = [];
        foreach ($targets as $t) {
            $url = (string) $t['url'];
            if ($url === '' || !function_exists('wp_remote_get')) {
                $results[] = ['target' => $t['target'], 'status' => 0, 'publicly_readable' => false, 'ok' => true];
                continue;
            }
            $resp = wp_remote_get($url, [
                'timeout'     => 4,
                'sslverify'   => false,
                'redirection' => 1,
            ]);
            if (is_wp_error($resp)) {
                $results[] = ['target' => $t['target'], 'status' => 0, 'publicly_readable' => false, 'ok' => true];
                continue;
            }
            $code = (int) wp_remote_retrieve_response_code($resp);
            $body = (string) wp_remote_retrieve_body($resp);
            $readable = false;
            if ($code === 200) {
                $trimmed = ltrim($body);
                if ($t['kind'] === 'file') {
                    $readable = $trimmed !== '' && stripos($trimmed, '<!doctype') !== 0 && stripos($trimmed, '<html') !== 0;
                } else {
                    $readable = stripos($body, 'Index of /') !== false
                        || stripos($body, 'snap-') !== false
                        || stripos($body, 'pbackup-') !== false;
                }
            }
            $results[] = [
                'target'            => $t['target'],
                'status'            => $code,
                'publicly_readable' => $readable,
                'ok'                => !$readable,
            ];
        }
        return $results;
    }

    private static function uploads_url(string $sub): string {
        $upload = function_exists('wp_upload_dir') ? wp_upload_dir() : [];
        if (is_array($upload) && !empty($upload['baseurl'])) {
            return trailingslashit((string) $upload['baseurl']) . ltrim($sub, '/');
        }
        return home_url('/wp-content/uploads/' . ltrim($sub, '/'));
    }

    private static function verify_wp_core_checksums(): array {
        global $wp_version;
        $cached = get_transient(self::CORE_CHECKSUM_TRANSIENT);
        if (is_array($cached) && ($cached['wp_version'] ?? '') === (string) ($wp_version ?? '')) {
            $cached['cached'] = true;
            return $cached;
        }

        if (!function_exists('get_core_checksums')) {
            @require_once ABSPATH . 'wp-admin/includes/update.php';
        }
        $locale = function_exists('get_locale') ? (string) get_locale() : 'en_US';
        $checksums = function_exists('get_core_checksums')
            ? get_core_checksums((string) ($wp_version ?? ''), $locale)
            : false;

        if (!is_array($checksums) || empty($checksums)) {
            return [
                'checked'    => true,
                'cached'     => false,
                'wp_version' => (string) ($wp_version ?? ''),
                'status'     => 'unavailable',
                'verified'   => 0,
                'mismatched' => [],
                'missing'    => [],
            ];
        }

        $verified = 0;
        $mismatched = [];
        $missing = [];
        foreach ($checksums as $rel => $expected_md5) {
            $rel_str = ltrim(str_replace('\\', '/', (string) $rel), '/');
            if ($rel_str === '' || strpos($rel_str, 'wp-content/') === 0) {
                continue;
            }
            $full = trailingslashit(ABSPATH) . $rel_str;
            if (!is_file($full) || is_link($full)) {
                if (count($missing) < 50) {
                    $missing[] = $rel_str;
                }
                continue;
            }
            $actual = @md5_file($full);
            if (!is_string($actual) || !hash_equals(strtolower((string) $expected_md5), strtolower($actual))) {
                if (count($mismatched) < 50) {
                    $mismatched[] = $rel_str;
                }
            } else {
                $verified++;
            }
        }

        $result = [
            'checked'          => true,
            'cached'           => false,
            'wp_version'       => (string) ($wp_version ?? ''),
            'status'           => empty($mismatched) ? 'ok' : 'mismatch',
            'verified'         => $verified,
            'mismatched_count' => count($mismatched),
            'missing_count'    => count($missing),
            'mismatched'       => $mismatched,
            'missing'          => $missing,
        ];
        set_transient(self::CORE_CHECKSUM_TRANSIENT, $result, self::CORE_CHECKSUM_TTL);
        return $result;
    }

    private static function inspect_woo_essential_pages(): array {
        $specs = [
            'shop'      => [],
            'cart'      => [
                '[woocommerce_cart]',
                'wp:woocommerce/cart',
                'woocommerce-cart',
                '[fkcart',
                'fkcart',
                'funnel-builder',
            ],
            'checkout'  => [
                '[woocommerce_checkout]',
                'wp:woocommerce/checkout',
                'woocommerce-checkout',
                '[wfacp_forms',
                'wfacp_forms',
                'wfacp',
                'klarna_checkout',
            ],
            'myaccount' => [
                '[woocommerce_my_account]',
                'wp:woocommerce/my-account',
                'woocommerce-my-account',
            ],
        ];
        $out = [];
        foreach ($specs as $slug => $markers) {
            $page_id = function_exists('wc_get_page_id')
                ? (int) wc_get_page_id($slug)
                : (int) get_option('woocommerce_' . $slug . '_page_id', 0);
            $post = $page_id > 0 ? get_post($page_id) : null;
            $exists = $post instanceof WP_Post && $post->post_type === 'page' && $post->post_status === 'publish';
            $has_content = true;
            if ($exists && !empty($markers)) {
                $has_content = false;
                $content = (string) $post->post_content;
                $el_data = function_exists('get_post_meta') ? get_post_meta($page_id, '_elementor_data', true) : '';
                $haystack = $content . "\n" . (is_string($el_data) ? $el_data : (is_scalar($el_data) ? (string) $el_data : ''));
                foreach ($markers as $marker) {
                    if (stripos($haystack, $marker) !== false) {
                        $has_content = true;
                        break;
                    }
                }
            }
            $out[$slug] = [
                'page_id'              => $page_id > 0 ? $page_id : null,
                'exists'               => $exists,
                'status'               => $post instanceof WP_Post ? (string) $post->post_status : 'missing',
                'url'                  => $exists ? (string) (get_permalink($page_id) ?: '') : '',
                'has_expected_content' => $has_content,
                'ok'                   => $exists && $has_content,
            ];
        }
        return $out;
    }

    private static function find_newest_wc_fatal_log_path(): string {
        $upload = function_exists('wp_upload_dir') ? wp_upload_dir() : [];
        $default_dir = (is_array($upload) && !empty($upload['basedir']))
            ? (trailingslashit((string) $upload['basedir']) . 'wc-logs/')
            : (trailingslashit(WP_CONTENT_DIR) . 'uploads/wc-logs/');
        $log_dir = defined('WC_LOG_DIR') ? trailingslashit((string) WC_LOG_DIR) : $default_dir;
        if (!is_dir($log_dir) || is_link(rtrim($log_dir, '/\\'))) {
            return '';
        }
        $files = glob($log_dir . 'fatal-errors-*.log') ?: [];
        $candidates = [];
        foreach ($files as $f) {
            if (!is_link($f) && is_file($f) && is_readable($f)) {
                $candidates[$f] = (int) (@filemtime($f) ?: 0);
            }
        }
        if (empty($candidates)) {
            return '';
        }
        arsort($candidates, SORT_NUMERIC);
        return (string) array_key_first($candidates);
    }

    private static function read_newest_wc_fatal_log_tail(): array {
        $path = self::find_newest_wc_fatal_log_path();
        if ($path === '') {
            return [
                'found'        => false,
                'file_name'    => '',
                'bytes_total'  => 0,
                'modified_gmt' => '',
                'tail_lines'   => [],
            ];
        }
        $size = (int) (@filesize($path) ?: 0);
        $mtime = @filemtime($path);
        $raw = self::read_tail_bytes($path, self::MAX_LOG_TAIL_BYTES);
        $lines = $raw !== '' ? preg_split("/\r\n|\n|\r/", trim($raw)) : [];
        if (!is_array($lines)) {
            $lines = [];
        }
        $clean = [];
        foreach (array_slice($lines, -150) as $line) {
            $clean[] = self::scrub_text((string) $line);
        }
        return [
            'found'        => true,
            'file_name'    => basename($path),
            'bytes_total'  => $size,
            'modified_gmt' => $mtime !== false ? gmdate('Y-m-d\TH:i:s\Z', (int) $mtime) : '',
            'tail_lines'   => $clean,
        ];
    }

    private static function resolve_debug_log_path(): string {
        $path = trailingslashit(WP_CONTENT_DIR) . 'debug.log';
        if (defined('WP_DEBUG_LOG') && is_string(WP_DEBUG_LOG) && trim(WP_DEBUG_LOG) !== '') {
            $custom = trim((string) WP_DEBUG_LOG);
            if (strpos($custom, "\0") === false && strpos($custom, '..') === false) {
                $path = $custom;
            }
        }
        if (is_link($path) || !is_file($path) || !is_readable($path)) {
            return '';
        }
        return $path;
    }

    private static function read_tail_bytes(string $path, int $max_bytes): string {
        $size = @filesize($path);
        if ($size === false || $size <= 0) {
            return '';
        }
        $fp = @fopen($path, 'rb');
        if ($fp === false) {
            return '';
        }
        $read_bytes = min((int) $size, $max_bytes);
        if ($size > $read_bytes) {
            @fseek($fp, -$read_bytes, SEEK_END);
        }
        $raw = (string) @fread($fp, $read_bytes);
        @fclose($fp);
        return $raw;
    }

    private static function inspect_hook_callback_names(string $hook_name): array {
        global $wp_filter;
        if (!isset($wp_filter[$hook_name])) {
            return [];
        }
        $hook = $wp_filter[$hook_name];
        $by_prio = [];
        if (is_object($hook) && isset($hook->callbacks) && is_array($hook->callbacks)) {
            $by_prio = $hook->callbacks;
        } elseif (is_array($hook)) {
            $by_prio = $hook;
        }
        ksort($by_prio, SORT_NUMERIC);
        $out = [];
        foreach ($by_prio as $prio => $bucket) {
            if (!is_array($bucket)) {
                continue;
            }
            foreach ($bucket as $cb) {
                if (!is_array($cb) || !isset($cb['function'])) {
                    continue;
                }
                $fn = $cb['function'];
                if (is_string($fn)) {
                    $name = $fn;
                } elseif (is_array($fn) && count($fn) === 2) {
                    $target = is_object($fn[0]) ? get_class($fn[0]) : (string) $fn[0];
                    $name = $target . '::' . (string) $fn[1];
                } elseif ($fn instanceof \Closure) {
                    $name = 'Closure';
                } elseif (is_object($fn)) {
                    $name = get_class($fn) . '::__invoke';
                } else {
                    $name = 'unknown';
                }
                $out[] = ['priority' => (int) $prio, 'callback' => $name];
            }
        }
        return $out;
    }

    private static function classify_log_severity(string $line): string {
        if (stripos($line, 'Fatal error') !== false || stripos($line, 'CRITICAL ') !== false) {
            return 'fatal';
        }
        if (stripos($line, 'Parse error') !== false) {
            return 'parse';
        }
        if (stripos($line, 'PHP Warning') !== false || stripos($line, 'WARNING ') !== false) {
            return 'warning';
        }
        if (stripos($line, 'PHP Notice') !== false || stripos($line, 'NOTICE ') !== false) {
            return 'notice';
        }
        if (stripos($line, 'PHP Deprecated') !== false) {
            return 'deprecated';
        }
        if (stripos($line, 'Error') !== false || stripos($line, 'Exception') !== false) {
            return 'error';
        }
        return 'other';
    }

    private static function classify_log_component(string $line): string {
        if (preg_match('#(?:plugins|<WP_CONTENT>[/\\\\]plugins)[/\\\\]([A-Za-z0-9._-]+)#i', $line, $m)) {
            return 'plugin:' . strtolower((string) $m[1]);
        }
        if (preg_match('#(?:themes|<WP_CONTENT>[/\\\\]themes)[/\\\\]([A-Za-z0-9._-]+)#i', $line, $m)) {
            return 'theme:' . strtolower((string) $m[1]);
        }
        if (preg_match('#(?:mu-plugins|<WP_CONTENT>[/\\\\]mu-plugins)[/\\\\]([A-Za-z0-9._-]+)#i', $line, $m)) {
            return 'mu_plugin:' . strtolower((string) $m[1]);
        }
        if (stripos($line, 'wp-includes') !== false || stripos($line, 'wp-admin') !== false) {
            return 'core';
        }
        return 'unknown';
    }

    private static function scrub_text(string $text): string {
        if ($text === '') {
            return '';
        }
        if (class_exists('Azom_Ops_Bridge_Plugins') && is_callable([Azom_Ops_Bridge_Plugins::class, 'scrub_text'])) {
            $text = (string) Azom_Ops_Bridge_Plugins::scrub_text($text);
        }
        if (defined('WP_CONTENT_DIR') && WP_CONTENT_DIR !== '') {
            $text = str_replace(rtrim((string) WP_CONTENT_DIR, '/\\'), '<WP_CONTENT>', $text);
        }
        if (defined('ABSPATH') && ABSPATH !== '') {
            $text = str_replace(rtrim((string) ABSPATH, '/\\'), '<ABSPATH>', $text);
        }
        if (defined('AZOM_BRIDGE_SECRET') && (string) AZOM_BRIDGE_SECRET !== '') {
            $text = str_replace((string) AZOM_BRIDGE_SECRET, '[REDACTED]', $text);
        }
        if (defined('DB_PASSWORD') && (string) DB_PASSWORD !== '') {
            $text = str_replace((string) DB_PASSWORD, '[REDACTED]', $text);
        }
        $patterns = [
            '/[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/'                                      => '[REDACTED_EMAIL]',
            '/\b(?:\d{1,3}\.){3}\d{1,3}\b/'                                                            => '[REDACTED_IP]',
            '/(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s"\']+/i'                                    => '$1[REDACTED]',
            '/((?:api[_-]?key|secret|token|password|passwd|pwd|client_secret)\s*[=:]\s*)[^\s&"\',;]+/i' => '$1[REDACTED]',
            '/\b(?:ck|cs|sk|pk|rk|whsec)_(?:live|test)?_[A-Za-z0-9]{12,}\b/'                            => '[REDACTED]',
        ];
        foreach ($patterns as $regex => $replacement) {
            $replaced = preg_replace($regex, $replacement, $text);
            if (is_string($replaced)) {
                $text = $replaced;
            }
        }
        return $text;
    }
}
