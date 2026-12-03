<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Ops {
    private const MAX_MAINTENANCE_SECONDS = 900;
    private const MAINTENANCE_OPTION = 'azom_ops_maintenance_until';
    private const PROBE_MAX_SKEW_SECONDS = 60;
    private const MAX_CANARY_PATHS = 6;
    private const MAX_CACHE_FLUSH_ITEMS = 20;
    private const BLOCKED_CANARY_PREFIXES = [
        '/wp-admin',
        '/wp-login',
        '/wp-json',
        '/xmlrpc',
        '/wp-cron.php',
    ];
    private const FATAL_BODY_MARKERS = [
        'Fatal error:',
        'Parse error:',
        'There has been a critical error on this website',
        'Det har uppstått ett kritiskt fel på den här webbplatsen',
        'Det har oppstått en kritisk feil på dette nettstedet',
        'Der er opstået en kritisk fejl på dette websted',
    ];
    private const ALLOWED_OPTIONS = [
        'blog_public'                         => 'bool_int',
        'blogname'                            => 'text_255',
        'blogdescription'                     => 'text_500',
        'posts_per_page'                      => 'int_1_100',
        'woocommerce_calc_taxes'              => 'yes_no',
        'woocommerce_enable_guest_checkout'   => 'yes_no',
        'woocommerce_manage_stock'            => 'yes_no',
        'woocommerce_notify_low_stock_amount' => 'int_0_10000',
        'woocommerce_default_country'         => 'woo_country',
        'woocommerce_currency'                => 'currency_3',
        'woocommerce_price_num_decimals'      => 'int_0_4',
        'woocommerce_enable_reviews'          => 'yes_no',
    ];
    private const FORBIDDEN_OPTIONS = [
        'siteurl',
        'home',
        'admin_email',
        'users_can_register',
        'default_role',
        'active_plugins',
        'active_sitewide_plugins',
        'template',
        'stylesheet',
        'db_version',
        'cron',
        'rewrite_rules',
        'auth_key',
        'secure_auth_key',
        'logged_in_key',
        'nonce_key',
    ];

    public static function build_probe_headers(): array {
        $headers = ['Cache-Control' => 'no-cache'];
        if (Azom_Ops_Bridge_Auth::is_secret_configured()) {
            $ts = (string) time();
            $sig = hash_hmac('sha256', 'azom-probe:' . $ts, trim((string) AZOM_BRIDGE_SECRET));
            $headers['X-Azom-Health-Probe'] = $ts . '.' . $sig;
        }
        return $headers;
    }

    public static function sanitize_canary_paths($raw_paths) {
        if ($raw_paths === null) {
            return ['/'];
        }
        if (!is_array($raw_paths)) {
            return new WP_Error('invalid_canary_paths', 'canary_paths must be an array of relative paths.');
        }
        if (empty($raw_paths)) {
            return ['/'];
        }
        $clean = [];
        $seen = [];
        foreach ($raw_paths as $entry) {
            if (!is_string($entry)) {
                return new WP_Error('invalid_canary_path', 'canary_paths entries must be strings.');
            }
            $path = trim($entry);
            if ($path === '' || $path[0] !== '/') {
                return new WP_Error('invalid_canary_path', 'Canary path must be a relative path starting with /.');
            }
            if (
                strpos($path, '..') !== false
                || strpos($path, '//') !== false
                || strpos($path, '://') !== false
                || strpos($path, '?') !== false
                || strpos($path, '#') !== false
                || strpos($path, "\0") !== false
            ) {
                return new WP_Error('invalid_canary_path', 'Unsafe characters in canary_paths entry.');
            }
            if (preg_match('#^/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?)?$#', $path) !== 1 || strlen($path) > 120) {
                return new WP_Error('invalid_canary_path', 'Invalid canary_paths entry format.');
            }
            $lower = strtolower($path);
            foreach (self::BLOCKED_CANARY_PREFIXES as $blocked) {
                if ($lower === $blocked || strpos($lower, $blocked . '/') === 0 || strpos($lower, $blocked . '.') === 0) {
                    return new WP_Error('blocked_canary_path', 'Blocked administrative path in canary_paths.');
                }
            }
            if (!isset($seen[$path])) {
                $seen[$path] = true;
                $clean[] = $path;
                if (count($clean) >= self::MAX_CANARY_PATHS) {
                    break;
                }
            }
        }
        return empty($clean) ? ['/'] : $clean;
    }

    public static function detect_fatal_body(string $body, int $status = 200): bool {
        if ($status >= 200 && $status < 300 && trim($body) === '') {
            return true;
        }
        foreach (self::FATAL_BODY_MARKERS as $marker) {
            if (stripos($body, $marker) !== false) {
                return true;
            }
        }
        return false;
    }

    public static function resolve_probe_base_url(): string {
        if (defined('AZOM_BRIDGE_PROBE_BASE_URL') && is_string(AZOM_BRIDGE_PROBE_BASE_URL)) {
            $custom = rtrim(trim(AZOM_BRIDGE_PROBE_BASE_URL), '/');
            if ($custom !== '') {
                $parsed = wp_parse_url($custom);
                $scheme = isset($parsed['scheme']) ? strtolower((string) $parsed['scheme']) : '';
                $host   = isset($parsed['host']) ? strtolower((string) $parsed['host']) : '';
                if (in_array($scheme, ['http', 'https'], true) && $host !== '') {
                    return $custom;
                }
            }
        }
        return '';
    }

    public static function probe_canary_paths(array $paths, ?array $probe_headers = null): array {
        $targets = empty($paths) ? ['/'] : array_slice($paths, 0, self::MAX_CANARY_PATHS);
        $headers = $probe_headers !== null ? $probe_headers : self::build_probe_headers();
        $probe_base = self::resolve_probe_base_url();
        $results = [];
        $all_ok = true;
        $overall_status = 200;

        $home_host_header = '';
        if ($probe_base !== '') {
            $home_parsed = wp_parse_url((string) home_url('/'));
            $home_host = isset($home_parsed['host']) ? (string) $home_parsed['host'] : '';
            $home_port = isset($home_parsed['port']) ? (int) $home_parsed['port'] : 0;
            if ($home_host !== '') {
                $home_host_header = $home_port > 0 ? ($home_host . ':' . $home_port) : $home_host;
            }
        }

        foreach ($targets as $path) {
            $full_home_url = (string) home_url((string) $path);
            $request_headers = $headers;
            if ($probe_base !== '') {
                $home_path = (string) (wp_parse_url($full_home_url, PHP_URL_PATH) ?: (string) $path);
                if ($home_path === '' || $home_path[0] !== '/') {
                    $home_path = '/' . ltrim($home_path, '/');
                }
                $probe_target = $probe_base . $home_path;
                if ($home_host_header !== '' && !isset($request_headers['Host']) && !isset($request_headers['host'])) {
                    $request_headers['Host'] = $home_host_header;
                }
            } else {
                $probe_target = $full_home_url;
            }
            $probe_url = add_query_arg('azom_probe', (string) time(), $probe_target);
            $probe = wp_remote_get($probe_url, [
                'timeout'     => 8,
                'sslverify'   => false,
                'redirection' => 2,
                'headers'     => $request_headers,
            ]);
            if (is_wp_error($probe)) {
                $results[] = [
                    'path'           => (string) $path,
                    'status'         => 0,
                    'ok'             => false,
                    'fatal_detected' => false,
                ];
                $all_ok = false;
                $overall_status = 500;
                continue;
            }
            $code = (int) wp_remote_retrieve_response_code($probe);
            $body = (string) wp_remote_retrieve_body($probe);
            $status_ok = ($code >= 200 && $code < 400);
            $fatal = self::detect_fatal_body($body, $code);
            $path_ok = $status_ok && !$fatal;
            $results[] = [
                'path'           => (string) $path,
                'status'         => $code,
                'ok'             => $path_ok,
                'fatal_detected' => $fatal,
            ];
            if (!$path_ok) {
                $all_ok = false;
                $overall_status = ($code >= 400) ? $code : 500;
            }
        }

        return [
            'ok'             => $all_ok,
            'http_status'    => $overall_status,
            'canary_results' => $results,
        ];
    }

    public static function is_valid_probe_request(): bool {
        $raw = (isset($_SERVER['HTTP_X_AZOM_HEALTH_PROBE']) && is_string($_SERVER['HTTP_X_AZOM_HEALTH_PROBE']))
            ? trim($_SERVER['HTTP_X_AZOM_HEALTH_PROBE'])
            : '';
        if ($raw === '' || !Azom_Ops_Bridge_Auth::is_secret_configured()) {
            return false;
        }
        if (preg_match('/^(\d{10,12})\.([a-f0-9]{64})$/i', $raw, $m) !== 1) {
            return false;
        }
        $ts = (int) $m[1];
        if (abs(time() - $ts) > self::PROBE_MAX_SKEW_SECONDS) {
            return false;
        }
        $sig = strtolower($m[2]);
        $expected = hash_hmac('sha256', 'azom-probe:' . $m[1], trim((string) AZOM_BRIDGE_SECRET));
        if (hash_equals($expected, $sig)) {
            return true;
        }
        if (Azom_Ops_Bridge_Auth::is_previous_secret_configured()) {
            $expected_prev = hash_hmac('sha256', 'azom-probe:' . $m[1], trim((string) AZOM_BRIDGE_SECRET_PREVIOUS));
            return hash_equals($expected_prev, $sig);
        }
        return false;
    }

    public static function flush_all_caches(): array {
        $flushed = [];
        if (function_exists('wp_cache_flush')) {
            wp_cache_flush();
            $flushed[] = 'wp_object_cache';
        }
        if (function_exists('wc_delete_product_transients')) {
            wc_delete_product_transients();
            $flushed[] = 'wc_product_transients';
        }
        if (defined('LSCWP_V') && has_action('litespeed_purge_all')) {
            do_action('litespeed_purge_all');
            $flushed[] = 'litespeed';
        }
        if (function_exists('rocket_clean_domain')) {
            rocket_clean_domain();
            $flushed[] = 'wp_rocket';
        }
        if (function_exists('w3tc_flush_all')) {
            w3tc_flush_all();
            $flushed[] = 'w3tc';
        }
        if (function_exists('wp_cache_clear_cache')) {
            wp_cache_clear_cache();
            $flushed[] = 'wp_super_cache';
        }
        if (function_exists('sg_cachepress_purge_cache')) {
            sg_cachepress_purge_cache();
            $flushed[] = 'sg_optimizer';
        }
        if (class_exists('autoptimizeCache') && method_exists('autoptimizeCache', 'clearall')) {
            \autoptimizeCache::clearall();
            $flushed[] = 'autoptimize';
        }
        return $flushed;
    }

    public static function is_maintenance_active(): bool {
        $until = (int) get_option(self::MAINTENANCE_OPTION, 0);
        if ($until > 0 && time() < $until) {
            return true;
        }
        if ($until > 0) {
            delete_option(self::MAINTENANCE_OPTION);
        }
        return is_file(ABSPATH . '.maintenance');
    }

    private static function is_bridge_maintenance_active(): bool {
        $until = (int) get_option(self::MAINTENANCE_OPTION, 0);
        if ($until > 0 && time() < $until) {
            return true;
        }
        if ($until > 0) {
            delete_option(self::MAINTENANCE_OPTION);
        }
        return false;
    }

    private static function maintenance_retry_after(): int {
        $until = (int) get_option(self::MAINTENANCE_OPTION, 0);
        return max(30, $until > time() ? ($until - time()) : 120);
    }

    private static function can_bypass_maintenance(): bool {
        if (defined('WP_CLI') && WP_CLI) {
            return true;
        }
        if (function_exists('current_user_can') && current_user_can('manage_options')) {
            return true;
        }
        if (self::is_valid_probe_request()) {
            return true;
        }
        if (Azom_Ops_Bridge_Auth::is_bridge_request_path()) {
            return true;
        }
        return false;
    }

    public static function maybe_render_maintenance(): void {
        if (!self::is_maintenance_active()) {
            return;
        }
        if (self::can_bypass_maintenance()) {
            return;
        }
        $retry_after = self::maintenance_retry_after();
        status_header(503);
        header('Retry-After: ' . $retry_after);
        wp_die(
            esc_html__('Webbplatsen uppdateras just nu. Försök igen om en kort stund.', 'azom-ops-bridge'),
            esc_html__('Underhållsläge', 'azom-ops-bridge'),
            ['response' => 503]
        );
    }

    public static function maybe_block_rest_maintenance($result, $server, $request) {
        unset($server);
        if (!self::is_bridge_maintenance_active()) {
            return $result;
        }
        if (self::can_bypass_maintenance()) {
            return $result;
        }
        $route = ($request instanceof WP_REST_Request) ? (string) $request->get_route() : '';
        if ($route === '/azom-ops/v1' || strpos($route, '/azom-ops/v1/') === 0) {
            return $result;
        }
        $is_woo_rest = (
            $route === '/wc'
            || strpos($route, '/wc/') === 0
            || $route === '/wc/store'
            || strpos($route, '/wc/store/') === 0
        );
        if (!$is_woo_rest) {
            return $result;
        }
        $resp = Azom_Ops_Bridge_Auth::error_response(
            'maintenance_active',
            'Webbplatsen uppdateras just nu. Försök igen om en kort stund.',
            503,
            true
        );
        $resp->header('Retry-After', (string) self::maintenance_retry_after());
        return $resp;
    }

    public static function maybe_block_ajax_maintenance(): void {
        if (!self::is_bridge_maintenance_active()) {
            return;
        }
        if (self::can_bypass_maintenance()) {
            return;
        }
        $wc_ajax = (isset($_GET['wc-ajax']) && is_string($_GET['wc-ajax']))
            ? strtolower(trim($_GET['wc-ajax']))
            : '';
        if ($wc_ajax !== 'checkout') {
            return;
        }
        status_header(503);
        header('Retry-After: ' . self::maintenance_retry_after());
        wp_send_json([
            'result'   => 'failure',
            'messages' => '<ul class="woocommerce-error" role="alert"><li>'
                . esc_html__('Webbplatsen uppdateras just nu. Försök igen om en kort stund.', 'azom-ops-bridge')
                . '</li></ul>',
            'refresh'  => false,
            'reload'   => false,
        ], 503);
    }

    public static function handle_cache_flush(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            $payload = [];
        }
        $scope = isset($payload['scope']) ? sanitize_key((string) $payload['scope']) : 'all';
        if ($scope === '') {
            $scope = 'all';
        }
        if (!in_array($scope, ['all', 'urls', 'post_ids'], true)) {
            return Azom_Ops_Bridge_Auth::error_response(
                'invalid_cache_scope',
                'Unsupported cache flush scope. Expected all, urls, or post_ids.',
                400
            );
        }

        if ($scope === 'all') {
            $flushed = self::flush_all_caches();
            return new WP_REST_Response([
                'ok'       => true,
                'scope'    => 'all',
                'flushed'  => $flushed,
                'fallback' => false,
            ], 200);
        }

        if ($scope === 'post_ids') {
            $raw_ids = $payload['post_ids'] ?? null;
            if (!is_array($raw_ids) || empty($raw_ids)) {
                return Azom_Ops_Bridge_Auth::error_response(
                    'missing_post_ids',
                    'post_ids must be a non-empty array when scope is post_ids.',
                    400
                );
            }
            if (count($raw_ids) > self::MAX_CACHE_FLUSH_ITEMS) {
                return Azom_Ops_Bridge_Auth::error_response(
                    'too_many_items',
                    'post_ids exceeds max limit of 20 items.',
                    400
                );
            }
            $post_ids = [];
            foreach ($raw_ids as $raw_id) {
                $pid = absint($raw_id);
                if ($pid > 0) {
                    $post_ids[$pid] = $pid;
                }
            }
            $post_ids = array_values($post_ids);
            if (empty($post_ids)) {
                return Azom_Ops_Bridge_Auth::error_response('invalid_post_ids', 'No valid post_ids provided.', 400);
            }
            $flushed = self::flush_post_ids($post_ids);
            $used_fallback = false;
            if (empty($flushed)) {
                $flushed = self::flush_all_caches();
                $used_fallback = true;
            }
            return new WP_REST_Response([
                'ok'       => true,
                'scope'    => 'post_ids',
                'count'    => count($post_ids),
                'flushed'  => $flushed,
                'fallback' => $used_fallback,
            ], 200);
        }

        // scope === 'urls'
        $raw_urls = $payload['urls'] ?? null;
        if (!is_array($raw_urls) || empty($raw_urls)) {
            return Azom_Ops_Bridge_Auth::error_response(
                'missing_urls',
                'urls must be a non-empty array when scope is urls.',
                400
            );
        }
        if (count($raw_urls) > self::MAX_CACHE_FLUSH_ITEMS) {
            return Azom_Ops_Bridge_Auth::error_response(
                'too_many_items',
                'urls exceeds max limit of 20 items.',
                400
            );
        }
        $site_host = strtolower((string) wp_parse_url(home_url('/'), PHP_URL_HOST));
        $urls = [];
        foreach ($raw_urls as $entry) {
            if (!is_string($entry)) {
                return Azom_Ops_Bridge_Auth::error_response('invalid_url', 'urls entries must be strings.', 400);
            }
            $u = trim($entry);
            if ($u === '') {
                return Azom_Ops_Bridge_Auth::error_response('invalid_url', 'Empty URL in urls list.', 400);
            }
            if ($u[0] === '/') {
                $u = home_url($u);
            }
            $parsed = wp_parse_url($u);
            $scheme = isset($parsed['scheme']) ? strtolower((string) $parsed['scheme']) : '';
            $host = isset($parsed['host']) ? strtolower((string) $parsed['host']) : '';
            if (!in_array($scheme, ['http', 'https'], true) || $host === '' || ($site_host !== '' && $host !== $site_host)) {
                return Azom_Ops_Bridge_Auth::error_response('invalid_url', 'URL must belong to the target site.', 400);
            }
            $urls[] = esc_url_raw($u);
        }
        $urls = array_values(array_unique(array_filter($urls)));
        if (empty($urls)) {
            return Azom_Ops_Bridge_Auth::error_response('invalid_url', 'No valid URLs provided.', 400);
        }

        $flushed = self::flush_urls($urls);
        $used_fallback = false;
        if (empty($flushed)) {
            $flushed = self::flush_all_caches();
            $used_fallback = true;
        }
        return new WP_REST_Response([
            'ok'       => true,
            'scope'    => 'urls',
            'count'    => count($urls),
            'flushed'  => $flushed,
            'fallback' => $used_fallback,
        ], 200);
    }

    private static function flush_post_ids(array $post_ids): array {
        $flushed = [];
        foreach ($post_ids as $pid) {
            if (function_exists('clean_post_cache')) {
                clean_post_cache($pid);
                $flushed['clean_post_cache'] = true;
            }
            if (function_exists('rocket_clean_post')) {
                rocket_clean_post($pid);
                $flushed['wp_rocket_post'] = true;
            }
            if (defined('LSCWP_V') && has_action('litespeed_purge_post')) {
                do_action('litespeed_purge_post', $pid);
                $flushed['litespeed_post'] = true;
            } elseif (function_exists('litespeed_purge_post')) {
                litespeed_purge_post($pid);
                $flushed['litespeed_post'] = true;
            }
        }
        return array_keys($flushed);
    }

    private static function flush_urls(array $urls): array {
        $flushed = [];
        if (function_exists('rocket_clean_files')) {
            rocket_clean_files($urls);
            $flushed['wp_rocket_urls'] = true;
        }
        if (defined('LSCWP_V') && has_action('litespeed_purge_url')) {
            foreach ($urls as $u) {
                do_action('litespeed_purge_url', $u);
            }
            $flushed['litespeed_urls'] = true;
        }
        if (function_exists('url_to_postid')) {
            $mapped_ids = [];
            foreach ($urls as $u) {
                $pid = (int) url_to_postid($u);
                if ($pid > 0) {
                    $mapped_ids[$pid] = $pid;
                }
            }
            if (!empty($mapped_ids)) {
                foreach (self::flush_post_ids(array_values($mapped_ids)) as $key) {
                    $flushed[$key] = true;
                }
            }
        }
        return array_keys($flushed);
    }

    public static function handle_maintenance(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return Azom_Ops_Bridge_Auth::error_response('invalid_json', 'Invalid JSON', 400);
        }
        $enabled = !empty($payload['enabled']);
        $bridge_maintenance_exists = (get_option(self::MAINTENANCE_OPTION, null) !== null);
        $legacy_file = ABSPATH . '.maintenance';
        if ($bridge_maintenance_exists && is_file($legacy_file)) {
            @unlink($legacy_file);
        }
        if (!$enabled) {
            delete_option(self::MAINTENANCE_OPTION);
            return new WP_REST_Response(['ok' => true, 'enabled' => false], 200);
        }
        $duration = (int) ($payload['duration_seconds'] ?? 300);
        if ($duration < 30) {
            $duration = 30;
        }
        if ($duration > self::MAX_MAINTENANCE_SECONDS) {
            $duration = self::MAX_MAINTENANCE_SECONDS;
        }
        // Option-backed timed maintenance keeps /wp-json/azom-ops/v1/* reachable so
        // /maintenance {"enabled":false} and /apply health probes cannot lock themselves out.
        $until = time() + $duration;
        update_option(self::MAINTENANCE_OPTION, $until, false);
        return new WP_REST_Response([
            'ok'               => true,
            'enabled'          => true,
            'duration_seconds' => $duration,
            'until'            => $until,
        ], 200);
    }

    public static function clear_maintenance_on_deactivation(): void {
        if (function_exists('delete_option')) {
            delete_option(self::MAINTENANCE_OPTION);
            delete_option('azom_ops_apply_lock');
            delete_option('azom_ops_apply_lock_atomic');
        }
        if (class_exists('Azom_Ops_Bridge_Snapshots') && method_exists('Azom_Ops_Bridge_Snapshots', 'vault_root_dir')) {
            $vault_root = Azom_Ops_Bridge_Snapshots::vault_root_dir();
            if ($vault_root !== '' && is_file($vault_root . '/.apply.lock')) {
                @unlink($vault_root . '/.apply.lock');
            }
        }
        if (function_exists('delete_transient')) {
            delete_transient('azom_ops_apply_lock');
        }
        if (function_exists('delete_site_transient')) {
            delete_site_transient('azom_ops_apply_lock');
        }
        if (function_exists('wp_unschedule_hook')) {
            wp_unschedule_hook('azom_ops_run_job');
        } elseif (function_exists('wp_clear_scheduled_hook')) {
            wp_clear_scheduled_hook('azom_ops_run_job');
        }
        // Intentionally leave ABSPATH . '.maintenance' untouched; WordPress core manages that file.
    }

    public static function handle_canary_probe(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            $payload = [];
        }
        $raw_paths = array_key_exists('canary_paths', $payload) ? $payload['canary_paths'] : null;
        $paths = self::sanitize_canary_paths($raw_paths);
        if (is_wp_error($paths)) {
            return Azom_Ops_Bridge_Auth::error_response(
                (string) $paths->get_error_code(),
                (string) $paths->get_error_message(),
                400
            );
        }
        $probe = self::probe_canary_paths($paths);
        return new WP_REST_Response($probe, 200);
    }

    public static function handle_vault_gc(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            $payload = [];
        }
        $max_snap_count = isset($payload['max_snapshot_count']) ? max(1, min(200, (int) $payload['max_snapshot_count'])) : 50;
        $max_snap_bytes = isset($payload['max_snapshot_bytes']) ? max(1048576, min(524288000, (int) $payload['max_snapshot_bytes'])) : 52428800;
        $max_bak_count  = isset($payload['max_backup_count']) ? max(1, min(200, (int) $payload['max_backup_count'])) : 30;
        $max_bak_bytes  = isset($payload['max_backup_bytes']) ? max(1048576, min(1073741824, (int) $payload['max_backup_bytes'])) : 262144000;

        $snap_res = ['freed_count' => 0, 'freed_bytes' => 0];
        if (class_exists('Azom_Ops_Bridge_Snapshots') && method_exists(Azom_Ops_Bridge_Snapshots::class, 'prune_snapshots')) {
            $raw_snap = Azom_Ops_Bridge_Snapshots::prune_snapshots($max_snap_count, $max_snap_bytes);
            if (is_array($raw_snap)) {
                $snap_res['freed_count'] = (int) ($raw_snap['freed_count'] ?? $raw_snap['removed_count'] ?? $raw_snap['deleted'] ?? 0);
                $snap_res['freed_bytes'] = (int) ($raw_snap['freed_bytes'] ?? $raw_snap['removed_bytes'] ?? 0);
            }
        }

        $bak_res = ['freed_count' => 0, 'freed_bytes' => 0];
        if (class_exists('Azom_Ops_Bridge_Plugins') && method_exists(Azom_Ops_Bridge_Plugins::class, 'prune_plugin_backups')) {
            $raw_bak = Azom_Ops_Bridge_Plugins::prune_plugin_backups($max_bak_count, $max_bak_bytes);
            if (is_array($raw_bak)) {
                $bak_res['freed_count'] = (int) ($raw_bak['freed_count'] ?? $raw_bak['removed_count'] ?? $raw_bak['deleted'] ?? 0);
                $bak_res['freed_bytes'] = (int) ($raw_bak['freed_bytes'] ?? $raw_bak['removed_bytes'] ?? 0);
            }
        }

        $nonces_freed = Azom_Ops_Bridge_Auth::prune_expired_nonces();

        return new WP_REST_Response([
            'ok'                    => true,
            'snapshots_freed_count' => $snap_res['freed_count'],
            'snapshots_freed_bytes' => $snap_res['freed_bytes'],
            'backups_freed_count'   => $bak_res['freed_count'],
            'backups_freed_bytes'   => $bak_res['freed_bytes'],
            'nonces_freed_count'    => $nonces_freed,
            'total_freed_bytes'     => $snap_res['freed_bytes'] + $bak_res['freed_bytes'],
        ], 200);
    }

    public static function handle_options_get(WP_REST_Request $request): WP_REST_Response {
        $keys_param = $request->get_param('keys');
        $keys = [];
        if ($keys_param === null || $keys_param === '') {
            $keys = array_keys(self::ALLOWED_OPTIONS);
        } elseif (is_string($keys_param)) {
            $keys = array_values(array_filter(array_map('trim', explode(',', $keys_param))));
        } elseif (is_array($keys_param)) {
            foreach ($keys_param as $k) {
                if (is_string($k) && trim($k) !== '') {
                    $keys[] = trim($k);
                }
            }
            $keys = array_values(array_unique($keys));
        } else {
            return Azom_Ops_Bridge_Auth::error_response('invalid_keys', 'keys parameter must be a string or array.', 400);
        }

        if (empty($keys)) {
            $keys = array_keys(self::ALLOWED_OPTIONS);
        }

        foreach ($keys as $key) {
            $err = self::validate_option_key($key);
            if ($err !== null) {
                return $err;
            }
        }

        $values = self::read_options_map($keys);
        $sha = self::canonical_sha256($values);
        if ($sha === '') {
            return Azom_Ops_Bridge_Auth::error_response('json_encode_failed', 'Failed to encode options snapshot.', 500);
        }

        return new WP_REST_Response([
            'ok'      => true,
            'options' => $values,
            'sha256'  => $sha,
        ], 200);
    }

    public static function handle_options_apply(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return Azom_Ops_Bridge_Auth::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id) !== 1) {
            return Azom_Ops_Bridge_Auth::error_response('invalid_change_id', 'Invalid change_id.', 400);
        }

        $raw_options = $payload['options'] ?? null;
        if (!is_array($raw_options) || empty($raw_options)) {
            return Azom_Ops_Bridge_Auth::error_response('invalid_options', 'options must be a non-empty key/value object.', 400);
        }

        $expected_sha = strtolower(trim((string) ($payload['expected_before_sha256'] ?? '')));
        if (preg_match('/^[a-f0-9]{64}$/', $expected_sha) !== 1) {
            return Azom_Ops_Bridge_Auth::error_response(
                'missing_before_sha256',
                'expected_before_sha256 must be a 64-character hex digest.',
                400
            );
        }

        $sanitized = [];
        foreach ($raw_options as $key => $raw_val) {
            if (!is_string($key)) {
                return Azom_Ops_Bridge_Auth::error_response('invalid_option_key', 'Option keys must be strings.', 400);
            }
            $err = self::validate_option_key($key);
            if ($err !== null) {
                return $err;
            }
            $val = self::sanitize_option_value($key, $raw_val);
            if (is_wp_error($val)) {
                return Azom_Ops_Bridge_Auth::error_response(
                    (string) $val->get_error_code(),
                    (string) $val->get_error_message(),
                    400,
                    false,
                    ['option' => $key]
                );
            }
            $sanitized[$key] = $val;
        }

        $keys = array_keys($sanitized);
        $before = self::read_options_map($keys);
        $before_sha = self::canonical_sha256($before);
        if ($before_sha === '') {
            return Azom_Ops_Bridge_Auth::error_response('json_encode_failed', 'Failed to encode pre-change options.', 500);
        }

        if (!hash_equals($before_sha, $expected_sha)) {
            return Azom_Ops_Bridge_Auth::error_response(
                'stale_before_sha256',
                'Options changed before apply; expected_before_sha256 mismatch.',
                409,
                false,
                ['before_sha256' => $before_sha, 'before' => $before]
            );
        }

        $changed = false;
        foreach ($sanitized as $key => $val) {
            if (!array_key_exists($key, $before) || $before[$key] !== $val) {
                update_option($key, $val);
                $changed = true;
            }
        }

        $after = self::read_options_map($keys);
        $after_sha = self::canonical_sha256($after);
        if ($after_sha === '') {
            return Azom_Ops_Bridge_Auth::error_response('json_encode_failed', 'Failed to encode post-change options.', 500);
        }

        if ($changed) {
            self::flush_all_caches();
        }

        return new WP_REST_Response([
            'ok'            => true,
            'change_id'     => $change_id,
            'before'        => $before,
            'after'         => $after,
            'before_sha256' => $before_sha,
            'after_sha256'  => $after_sha,
        ], 200);
    }

    private static function validate_option_key(string $key): ?WP_REST_Response {
        $lower = strtolower($key);
        if (
            in_array($lower, self::FORBIDDEN_OPTIONS, true)
            || preg_match('/(?:secret|token|password|passwd|api_key|auth_key|salt)/', $lower) === 1
        ) {
            return Azom_Ops_Bridge_Auth::error_response(
                'forbidden_option',
                'Option key is forbidden: ' . $key,
                403,
                false,
                ['option' => $key]
            );
        }
        if (!array_key_exists($key, self::ALLOWED_OPTIONS)) {
            return Azom_Ops_Bridge_Auth::error_response(
                'disallowed_option',
                'Option key is not in the bridge allowlist: ' . $key,
                400,
                false,
                ['option' => $key]
            );
        }
        return null;
    }

    private static function sanitize_option_value(string $key, $raw_val) {
        $rule = self::ALLOWED_OPTIONS[$key] ?? '';
        switch ($rule) {
            case 'bool_int':
                if (is_bool($raw_val)) {
                    return $raw_val ? 1 : 0;
                }
                if (is_int($raw_val) && ($raw_val === 0 || $raw_val === 1)) {
                    return $raw_val;
                }
                if (is_string($raw_val) && ($raw_val === '0' || $raw_val === '1')) {
                    return (int) $raw_val;
                }
                return new WP_Error('invalid_option_value', 'Option requires 0 or 1.');

            case 'text_255':
            case 'text_500':
                if (!is_string($raw_val)) {
                    return new WP_Error('invalid_option_value', 'Option requires a string.');
                }
                $max_len = $rule === 'text_255' ? 255 : 500;
                $clean = function_exists('sanitize_text_field')
                    ? sanitize_text_field($raw_val)
                    : trim(strip_tags($raw_val));
                if (strlen($clean) > $max_len) {
                    return new WP_Error('invalid_option_value', 'Option text exceeds max length.');
                }
                return $clean;

            case 'int_1_100':
            case 'int_0_10000':
            case 'int_0_4':
                if (is_bool($raw_val) || (!is_int($raw_val) && !(is_string($raw_val) && preg_match('/^\d+$/', trim($raw_val)) === 1))) {
                    return new WP_Error('invalid_option_value', 'Option requires a non-negative integer.');
                }
                $int_val = (int) $raw_val;
                $bounds = [
                    'int_1_100'   => [1, 100],
                    'int_0_10000' => [0, 10000],
                    'int_0_4'     => [0, 4],
                ];
                [$min, $max] = $bounds[$rule];
                if ($int_val < $min || $int_val > $max) {
                    return new WP_Error('invalid_option_value', "Option integer must be between {$min} and {$max}.");
                }
                return $int_val;

            case 'yes_no':
                if (is_bool($raw_val)) {
                    return $raw_val ? 'yes' : 'no';
                }
                if (!is_string($raw_val)) {
                    return new WP_Error('invalid_option_value', "Option requires 'yes' or 'no'.");
                }
                $low = strtolower(trim($raw_val));
                if (!in_array($low, ['yes', 'no'], true)) {
                    return new WP_Error('invalid_option_value', "Option requires 'yes' or 'no'.");
                }
                return $low;

            case 'woo_country':
                if (!is_string($raw_val)) {
                    return new WP_Error('invalid_option_value', 'Country code must be a string.');
                }
                $clean = strtoupper(trim($raw_val));
                if (preg_match('/^[A-Z]{2}(?::[A-Z0-9_-]{1,20})?$/', $clean) !== 1) {
                    return new WP_Error('invalid_option_value', 'Invalid WooCommerce default country format.');
                }
                return $clean;

            case 'currency_3':
                if (!is_string($raw_val)) {
                    return new WP_Error('invalid_option_value', 'Currency code must be a string.');
                }
                $clean = strtoupper(trim($raw_val));
                if (preg_match('/^[A-Z]{3}$/', $clean) !== 1) {
                    return new WP_Error('invalid_option_value', 'Invalid 3-letter currency code.');
                }
                return $clean;

            default:
                return new WP_Error('invalid_option_value', 'Unsupported option rule.');
        }
    }

    private static function read_options_map(array $keys): array {
        $out = [];
        foreach ($keys as $key) {
            $rule = self::ALLOWED_OPTIONS[$key] ?? '';
            $raw = get_option($key, null);
            if (in_array($rule, ['bool_int', 'int_1_100', 'int_0_10000', 'int_0_4'], true)) {
                $out[$key] = $raw !== null ? (int) $raw : 0;
            } else {
                $out[$key] = $raw !== null ? (string) $raw : '';
            }
        }
        ksort($out, SORT_STRING);
        return $out;
    }

    private static function canonical_sha256(array $data): string {
        ksort($data, SORT_STRING);
        $json = wp_json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($json)) {
            return '';
        }
        return hash('sha256', $json);
    }
}
