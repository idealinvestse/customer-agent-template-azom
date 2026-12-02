<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Auth {
    private const MAX_SKEW_SECONDS = 300;
    private const NONCE_TTL_SECONDS = 600;
    private const MIN_SECRET_LEN = 32;
    private const DB_VERSION_OPTION = 'azom_ops_bridge_nonce_table_version';
    private const DB_SCHEMA_VERSION = '1';
    private const RATE_LIMIT_MAX_FAILURES = 30;
    private const RATE_LIMIT_WINDOW_SECONDS = 300;
    private const AUDIT_LOG_OPTION = 'azom_ops_bridge_audit_log';
    private const AUDIT_LOG_MAX_ENTRIES = 100;
    private const NONCE_FALLBACK_PRUNE_BATCH = 50;

    private static bool $table_checked = false;
    private static string $last_key_slot = '';
    private static bool $in_post_dispatch = false;
    /** @var array<string, array{result: bool|WP_Error, slot: string}> */
    private static array $verified_requests = [];

    public static function set_in_post_dispatch(bool $active): void {
        self::$in_post_dispatch = $active;
    }

    public static function reset_request_cache(): void {
        self::$verified_requests = [];
        self::$in_post_dispatch = false;
    }

    public static function install_table(): void {
        global $wpdb;
        if (!isset($wpdb) || !method_exists($wpdb, 'query')) {
            return;
        }
        $table = self::table_name();
        $charset = method_exists($wpdb, 'get_charset_collate') ? $wpdb->get_charset_collate() : '';
        $sql = "CREATE TABLE IF NOT EXISTS {$table} (
            nonce_hash CHAR(64) NOT NULL,
            expires_at BIGINT UNSIGNED NOT NULL,
            PRIMARY KEY (nonce_hash),
            KEY expires_idx (expires_at)
        ) {$charset};";
        $res = $wpdb->query($sql);
        self::$table_checked = true;
        if ($res !== false && function_exists('update_option')) {
            update_option(self::DB_VERSION_OPTION, self::DB_SCHEMA_VERSION, true);
        }
    }

    private static function ensure_table_installed(): void {
        if (self::$table_checked) {
            return;
        }
        self::$table_checked = true;
        if (function_exists('get_option') && (string) get_option(self::DB_VERSION_OPTION, '') === self::DB_SCHEMA_VERSION) {
            return;
        }
        self::install_table();
    }

    public static function table_name(): string {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        return $prefix . 'azom_ops_nonces';
    }

    public static function is_secret_configured(): bool {
        if (!defined('AZOM_BRIDGE_SECRET')) {
            return false;
        }
        $secret = trim((string) AZOM_BRIDGE_SECRET);
        return strlen($secret) >= self::MIN_SECRET_LEN;
    }

    public static function is_previous_secret_configured(): bool {
        if (!defined('AZOM_BRIDGE_SECRET_PREVIOUS')) {
            return false;
        }
        $secret = trim((string) AZOM_BRIDGE_SECRET_PREVIOUS);
        return strlen($secret) >= self::MIN_SECRET_LEN;
    }

    public static function get_last_key_slot(): string {
        return self::$last_key_slot;
    }

    public static function error_response(
        string $error_code,
        string $message,
        int $status = 400,
        bool $retryable = false,
        array $extra = []
    ): WP_REST_Response {
        $payload = array_merge($extra, [
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ]);
        return new WP_REST_Response($payload, $status);
    }

    public static function is_bridge_request_path(): bool {
        $uri = (isset($_SERVER['REQUEST_URI']) && is_string($_SERVER['REQUEST_URI']))
            ? $_SERVER['REQUEST_URI']
            : '';
        if ($uri !== '') {
            $parsed = function_exists('wp_parse_url')
                ? wp_parse_url($uri, PHP_URL_PATH)
                : parse_url($uri, PHP_URL_PATH);
            $path = is_string($parsed) ? $parsed : '';
            if ($path !== '' && preg_match('#^/(?:[^/]+/)?(?:wp-json/)?azom-ops/v1(?:/|$)#', $path) === 1) {
                return true;
            }
        }
        $rest_route = (isset($_GET['rest_route']) && is_string($_GET['rest_route']))
            ? $_GET['rest_route']
            : '';
        if ($rest_route === '/azom-ops/v1' || strpos($rest_route, '/azom-ops/v1/') === 0) {
            return true;
        }
        return false;
    }

    public static function record_audit_event(
        string $route,
        string $method,
        int $status,
        string $change_id = '',
        string $key_slot = ''
    ): void {
        if (!function_exists('get_option') || !function_exists('update_option')) {
            return;
        }
        $raw_route = (string) strtok($route, '?');
        $clean_route = (string) preg_replace('/[^A-Za-z0-9_\/.:-]/', '', $raw_route);
        if (strlen($clean_route) > 160) {
            $clean_route = substr($clean_route, 0, 160);
        }
        $clean_method = strtoupper((string) preg_replace('/[^A-Za-z]/', '', $method));
        if (strlen($clean_method) > 16) {
            $clean_method = substr($clean_method, 0, 16);
        }
        $clean_change_id = (string) preg_replace('/[^A-Za-z0-9_-]/', '', $change_id);
        if (strlen($clean_change_id) > 48) {
            $clean_change_id = substr($clean_change_id, 0, 48);
        }
        $clean_slot = in_array($key_slot, ['primary', 'secondary'], true) ? $key_slot : '';

        $entry = [
            'ts'        => gmdate('Y-m-d\TH:i:s\Z'),
            'route'     => $clean_route,
            'method'    => $clean_method,
            'status'    => $status,
            'change_id' => $clean_change_id,
            'key_slot'  => $clean_slot,
        ];

        $log = get_option(self::AUDIT_LOG_OPTION, []);
        if (!is_array($log)) {
            $log = [];
        }
        $log[] = $entry;
        if (count($log) > self::AUDIT_LOG_MAX_ENTRIES) {
            $log = array_slice($log, -self::AUDIT_LOG_MAX_ENTRIES);
        }
        update_option(self::AUDIT_LOG_OPTION, array_values($log), false);
    }

    public static function get_audit_log(int $limit = 50): array {
        if ($limit <= 0 || !function_exists('get_option')) {
            return [];
        }
        if ($limit > self::AUDIT_LOG_MAX_ENTRIES) {
            $limit = self::AUDIT_LOG_MAX_ENTRIES;
        }
        $log = get_option(self::AUDIT_LOG_OPTION, []);
        if (!is_array($log) || empty($log)) {
            return [];
        }
        return array_reverse(array_slice(array_values($log), -$limit));
    }

    private static function request_cache_key(WP_REST_Request $request): string {
        $req_id = function_exists('spl_object_id') ? (string) spl_object_id($request) : md5((string) $request->get_route());
        return implode('|', [
            $req_id,
            strtoupper((string) $request->get_method()),
            (string) $request->get_route(),
            trim((string) $request->get_header('X-Azom-Timestamp')),
            trim((string) $request->get_header('X-Azom-Nonce')),
            strtolower(trim((string) $request->get_header('X-Azom-Signature'))),
        ]);
    }

    private static function is_post_dispatch_context(): bool {
        if (self::$in_post_dispatch) {
            return true;
        }
        return function_exists('doing_filter') && doing_filter('rest_post_dispatch');
    }

    private static function remember_request_result(string $cache_key, $result, string $slot) {
        if (count(self::$verified_requests) >= 32) {
            self::$verified_requests = array_slice(self::$verified_requests, -16, null, true);
        }
        self::$verified_requests[$cache_key] = [
            'result' => $result,
            'slot'   => $slot,
        ];
        return $result;
    }

    public static function verify_request(WP_REST_Request $request) {
        $cache_key = self::request_cache_key($request);
        if (self::is_post_dispatch_context()) {
            // WP core rest_send_allow_header() re-invokes permission_callback after dispatch()
            // already consumed the single-use nonce. Reuse the intra-request auth result instead
            // of triggering a bogus azom_bridge_replay failure and exhausting the IP rate limit.
            if (isset(self::$verified_requests[$cache_key])) {
                self::$last_key_slot = self::$verified_requests[$cache_key]['slot'];
                return self::$verified_requests[$cache_key]['result'];
            }
            return false;
        }

        self::$last_key_slot = '';

        if (!self::is_secret_configured()) {
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_unconfigured', 'Bridge secret is not configured.', ['status' => 503]),
                ''
            );
        }

        if (!self::ip_allowed()) {
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_ip_denied', 'Client IP not allowlisted.', ['status' => 403]),
                ''
            );
        }

        $remote_ip = self::client_ip();
        if (self::is_rate_limited($remote_ip)) {
            return self::remember_request_result(
                $cache_key,
                new WP_Error(
                    'azom_bridge_rate_limited',
                    'Too many failed authentication attempts. Retry later.',
                    ['status' => 429]
                ),
                ''
            );
        }

        $ts_raw = trim((string) $request->get_header('X-Azom-Timestamp'));
        $nonce  = trim((string) $request->get_header('X-Azom-Nonce'));
        $sig    = strtolower(trim((string) $request->get_header('X-Azom-Signature')));

        if ($ts_raw === '' || !ctype_digit($ts_raw) || $nonce === '' || !preg_match('/^[a-f0-9]{16,64}$/', $nonce)) {
            self::record_auth_failure($remote_ip);
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_bad_headers', 'Missing or invalid auth headers.', ['status' => 401]),
                ''
            );
        }

        $ts = (int) $ts_raw;
        if (abs(time() - $ts) > self::MAX_SKEW_SECONDS) {
            self::record_auth_failure($remote_ip);
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_expired', 'Request timestamp outside allowed window.', ['status' => 401]),
                ''
            );
        }

        $method = strtoupper((string) $request->get_method());
        $signed_target = self::canonical_route($request);
        $body = (string) $request->get_body();
        $body_hash = hash('sha256', $body);
        $canonical = $ts_raw . "\n" . $nonce . "\n" . $method . "\n" . $signed_target . "\n" . $body_hash;

        $matched_slot = '';
        if (preg_match('/^[a-f0-9]{64}$/', $sig) === 1) {
            $expected_primary = hash_hmac('sha256', $canonical, trim((string) AZOM_BRIDGE_SECRET));
            if (hash_equals($expected_primary, $sig)) {
                $matched_slot = 'primary';
            } elseif (self::is_previous_secret_configured()) {
                $expected_prev = hash_hmac('sha256', $canonical, trim((string) AZOM_BRIDGE_SECRET_PREVIOUS));
                if (hash_equals($expected_prev, $sig)) {
                    $matched_slot = 'secondary';
                }
            }
        }

        if ($matched_slot === '') {
            self::record_auth_failure($remote_ip);
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_sig_invalid', 'Invalid HMAC signature.', ['status' => 401]),
                ''
            );
        }

        if (!self::consume_nonce($nonce)) {
            self::record_auth_failure($remote_ip);
            return self::remember_request_result(
                $cache_key,
                new WP_Error('azom_bridge_replay', 'Nonce already used.', ['status' => 401]),
                ''
            );
        }

        self::$last_key_slot = $matched_slot;
        return self::remember_request_result($cache_key, true, $matched_slot);
    }

    public static function prune_expired_nonces(): int {
        global $wpdb;
        $now = time();
        $deleted = 0;

        if (isset($wpdb) && method_exists($wpdb, 'prepare') && method_exists($wpdb, 'query')) {
            self::ensure_table_installed();
            $table = self::table_name();
            $res = $wpdb->query($wpdb->prepare("DELETE FROM {$table} WHERE expires_at < %d", $now));
            if (is_int($res) && $res > 0) {
                $deleted += $res;
            }
        }

        $deleted += self::prune_expired_fallback_options($now, 200);
        return $deleted;
    }

    private static function client_ip(): string {
        if (!isset($_SERVER['REMOTE_ADDR']) || !is_string($_SERVER['REMOTE_ADDR'])) {
            return '';
        }
        return trim($_SERVER['REMOTE_ADDR']);
    }

    private static function rate_limit_key(string $ip): string {
        return 'azom_ops_rl_' . substr(hash('sha256', $ip), 0, 32);
    }

    private static function rate_limit_option_key(string $ip): string {
        return 'azom_ops_rl_opt_' . substr(hash('sha256', $ip), 0, 32);
    }

    private static function is_rate_limited(string $ip): bool {
        if ($ip === '') {
            return false;
        }
        $raw = function_exists('get_transient') ? get_transient(self::rate_limit_key($ip)) : false;
        if ((!is_array($raw) || empty($raw)) && function_exists('get_option')) {
            // Redis object-cache wp_cache_flush() wipes transients; fall back to non-autoloaded option mirror.
            $raw = get_option(self::rate_limit_option_key($ip), false);
        }
        if (!is_array($raw) || empty($raw)) {
            return false;
        }
        $cutoff = time() - self::RATE_LIMIT_WINDOW_SECONDS;
        $recent = 0;
        foreach ($raw as $ts) {
            if (is_numeric($ts) && (int) $ts >= $cutoff) {
                $recent++;
            }
        }
        return $recent >= self::RATE_LIMIT_MAX_FAILURES;
    }

    private static function record_auth_failure(string $ip): void {
        if ($ip === '') {
            return;
        }
        $now = time();
        $cutoff = $now - self::RATE_LIMIT_WINDOW_SECONDS;
        $key = self::rate_limit_key($ip);
        $opt_key = self::rate_limit_option_key($ip);
        $raw = function_exists('get_transient') ? get_transient($key) : false;
        if (!is_array($raw) && function_exists('get_option')) {
            $raw = get_option($opt_key, false);
        }
        $recent = [];
        if (is_array($raw)) {
            foreach ($raw as $ts) {
                if (is_numeric($ts) && (int) $ts >= $cutoff) {
                    $recent[] = (int) $ts;
                }
            }
        }
        $recent[] = $now;
        $cap = self::RATE_LIMIT_MAX_FAILURES + 10;
        if (count($recent) > $cap) {
            $recent = array_slice($recent, -$cap);
        }
        if (function_exists('set_transient')) {
            set_transient($key, $recent, self::RATE_LIMIT_WINDOW_SECONDS);
        }
        if (function_exists('update_option')) {
            update_option($opt_key, $recent, false);
        }
    }

    private static function canonical_route(WP_REST_Request $request): string {
        $route = (string) $request->get_route();
        $query_params = $request->get_query_params();
        if (!is_array($query_params)) {
            return $route;
        }
        // Exclude WP internal routing query vars from HMAC target matching.
        unset($query_params['rest_route'], $query_params['_method'], $query_params['_envelope']);
        if (!$query_params) {
            return $route;
        }
        ksort($query_params, SORT_STRING);
        $qs = http_build_query($query_params, '', '&', PHP_QUERY_RFC3986);
        return $qs !== '' ? ($route . '?' . $qs) : $route;
    }

    private static function consume_nonce(string $nonce): bool {
        global $wpdb;
        $hash = hash('sha256', $nonce);
        $now = time();
        $expires = $now + self::NONCE_TTL_SECONDS;

        if (isset($wpdb) && method_exists($wpdb, 'prepare')) {
            self::ensure_table_installed();
            $table = self::table_name();
            // Prune expired nonces so old entries never pile up.
            $wpdb->query($wpdb->prepare("DELETE FROM {$table} WHERE expires_at < %d", $now));
            $inserted = $wpdb->query(
                $wpdb->prepare(
                    "INSERT IGNORE INTO {$table} (nonce_hash, expires_at) VALUES (%s, %d)",
                    $hash,
                    $expires
                )
            );
            if ($inserted === false) {
                self::install_table();
                $inserted = $wpdb->query(
                    $wpdb->prepare(
                        "INSERT IGNORE INTO {$table} (nonce_hash, expires_at) VALUES (%s, %d)",
                        $hash,
                        $expires
                    )
                );
            }
            if (is_int($inserted)) {
                return $inserted === 1;
            }
        }

        // Fail-closed DB option fallback if custom table write failed.
        self::prune_expired_fallback_options($now, self::NONCE_FALLBACK_PRUNE_BATCH);
        $opt_key = 'azom_ops_nonce_' . $hash;
        $existing = function_exists('get_option') ? get_option($opt_key, null) : null;
        if ($existing !== null) {
            $existing_exp = is_array($existing) ? (int) ($existing['expires_at'] ?? 0) : (int) $existing;
            if ($existing_exp > 0 && $existing_exp < $now && function_exists('delete_option')) {
                delete_option($opt_key);
            } else {
                return false;
            }
        }
        return add_option($opt_key, (string) $expires, '', 'no');
    }

    private static function prune_expired_fallback_options(int $now, int $limit): int {
        global $wpdb;
        if ($limit <= 0 || !isset($wpdb) || !method_exists($wpdb, 'prepare') || !method_exists($wpdb, 'get_results')) {
            return 0;
        }
        $like = $wpdb->esc_like('azom_ops_nonce_') . '%';
        $rows = $wpdb->get_results(
            $wpdb->prepare(
                "SELECT option_name, option_value FROM {$wpdb->options} WHERE option_name LIKE %s ORDER BY option_id ASC LIMIT %d",
                $like,
                $limit
            )
        );
        if (!is_array($rows) || empty($rows)) {
            return 0;
        }
        $pruned = 0;
        foreach ($rows as $row) {
            if (!isset($row->option_name)) {
                continue;
            }
            $raw_val = $row->option_value ?? '';
            $exp = 0;
            if (is_numeric($raw_val)) {
                $exp = (int) $raw_val;
            } elseif (is_string($raw_val)) {
                $decoded = json_decode($raw_val, true);
                if (is_array($decoded) && isset($decoded['expires_at'])) {
                    $exp = (int) $decoded['expires_at'];
                } elseif (preg_match('/"expires_at";i:(\d+)/', $raw_val, $m) === 1) {
                    $exp = (int) $m[1];
                }
            }
            if ($exp > 0 && $exp < $now && function_exists('delete_option')) {
                if (delete_option((string) $row->option_name)) {
                    $pruned++;
                }
            }
        }
        return $pruned;
    }

    private static function ip_allowed(): bool {
        if (!defined('AZOM_BRIDGE_ALLOWED_IPS')) {
            return true;
        }
        $raw = trim((string) AZOM_BRIDGE_ALLOWED_IPS);
        if ($raw === '') {
            return true;
        }
        $remote = self::client_ip();
        if ($remote === '') {
            return false;
        }
        $entries = array_filter(array_map('trim', explode(',', $raw)));
        foreach ($entries as $cidr) {
            if (self::ip_in_cidr($remote, $cidr)) {
                return true;
            }
        }
        return false;
    }

    private static function ip_in_cidr(string $ip, string $cidr): bool {
        if (strpos($cidr, '/') === false) {
            $ip_bin = @inet_pton($ip);
            $cidr_bin = @inet_pton($cidr);
            if ($ip_bin === false || $cidr_bin === false) {
                return false;
            }
            return strlen($ip_bin) === strlen($cidr_bin) && hash_equals($ip_bin, $cidr_bin);
        }
        [$subnet, $bits_str] = explode('/', $cidr, 2);
        $bits_str = trim($bits_str);
        if ($bits_str === '' || !ctype_digit($bits_str)) {
            return false;
        }
        $ip_bin = @inet_pton($ip);
        $sub_bin = @inet_pton(trim($subnet));
        if ($ip_bin === false || $sub_bin === false || strlen($ip_bin) !== strlen($sub_bin)) {
            return false;
        }
        $bits = (int) $bits_str;
        $max_bits = strlen($ip_bin) * 8;
        if ($bits < 0 || $bits > $max_bits) {
            return false;
        }
        $full_bytes = intdiv($bits, 8);
        $rem_bits = $bits % 8;
        if ($full_bytes > 0 && substr($ip_bin, 0, $full_bytes) !== substr($sub_bin, 0, $full_bytes)) {
            return false;
        }
        if ($rem_bits > 0) {
            $mask = (~((1 << (8 - $rem_bits)) - 1)) & 0xFF;
            return (ord($ip_bin[$full_bytes]) & $mask) === (ord($sub_bin[$full_bytes]) & $mask);
        }
        return true;
    }
}
