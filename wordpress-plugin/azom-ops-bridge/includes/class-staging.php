<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Staging {
    private const ALLOWED_COMPONENT_KINDS = ['theme', 'plugin', 'mu_plugin'];
    private const SAFE_OFFLINE_GATEWAYS = ['cod', 'bacs', 'cheque'];
    private const LIVE_PAYMENT_GATEWAYS = [
        'kco',
        'klarna_payments',
        'vipps',
        'stripe',
        'svea_checkout',
        'paypal',
        'ppcp-gateway',
        'dibs_easy',
        'nets_easy',
        'woocommerce_payments',
    ];
    private const TEST_MODE_FLAGS = [
        'testmode',
        'sandbox',
        'sandbox_on',
        'developermode',
        'testmode_no',
        'testmode_se',
        'testmode_fi',
        'testmode_dk',
    ];
    private const ALLOWED_PAGE_STATUSES = ['draft', 'publish', 'private'];
    private const MAX_MANIFEST_FILES = 500;
    private const MAX_MANIFEST_DEPTH = 8;
    private const MAX_MANIFEST_FILE_BYTES = 10485760;
    private const MAX_PAGE_CONTENT_BYTES = 524288;
    private const MAX_PAGE_CSS_BYTES = 65536;

    private static function error_response(
        string $error_code,
        string $message,
        int $status = 400,
        bool $retryable = false,
        array $extra = []
    ): WP_REST_Response {
        if (class_exists('Azom_Ops_Bridge_Auth') && method_exists('Azom_Ops_Bridge_Auth', 'error_response')) {
            return Azom_Ops_Bridge_Auth::error_response($error_code, $message, $status, $retryable, $extra);
        }
        $body = array_merge($extra, [
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ]);
        return new WP_REST_Response($body, $status);
    }

    public static function build_staging_safety_payload(): array {
        $wp_environment_type = function_exists('wp_get_environment_type')
            ? (string) wp_get_environment_type()
            : 'production';
        $bridge_env = defined('AZOM_BRIDGE_ENV') ? (string) AZOM_BRIDGE_ENV : '';
        $is_staging = ($wp_environment_type === 'staging' || $bridge_env === 'staging');

        $blog_public = (string) get_option('blog_public', '1');
        $noindex_ok = ($blog_public === '0');

        $staging_guard_active = defined('AZOM_STAGING_GUARD_ACTIVE') && (bool) AZOM_STAGING_GUARD_ACTIVE;
        // Require explicit AZOM_STAGING_MAIL_SINK (do NOT trust generic has_filter('pre_wp_mail'),
        // because SMTP plugins register pre_wp_mail to SEND outbound email).
        $mail_sink_active = defined('AZOM_STAGING_MAIL_SINK') && (bool) AZOM_STAGING_MAIL_SINK;

        $payment_gateways_safe = self::inspect_payment_gateways_safety();
        $webhooks_info = self::inspect_webhooks_paused($staging_guard_active);
        $webhooks_paused = (bool) $webhooks_info['paused'];

        $sync_metadata = [
            'synced_at'    => (string) get_option('azom_staging_synced_at', ''),
            'source_host'  => (string) get_option('azom_staging_source_host', ''),
            'sync_version' => (string) get_option('azom_staging_sync_version', ''),
        ];

        $home_host = strtolower((string) (wp_parse_url((string) home_url(), PHP_URL_HOST) ?: ''));

        $blocking_reasons = [];
        if (!$is_staging) {
            $blocking_reasons[] = 'not_staging_environment';
        }
        if (!$noindex_ok) {
            $blocking_reasons[] = 'search_engines_not_blocked';
        }
        if (!$mail_sink_active) {
            $blocking_reasons[] = 'outbound_mail_not_sunk';
        }
        if (empty($payment_gateways_safe['safe'])) {
            $blocking_reasons[] = 'live_payment_gateways_active';
        }
        if (!$webhooks_paused) {
            $blocking_reasons[] = 'active_woo_webhooks';
        }

        $safe_for_staging_deploy = $is_staging
            && $noindex_ok
            && $mail_sink_active
            && !empty($payment_gateways_safe['safe'])
            && $webhooks_paused;

        return [
            'ok'                      => true,
            'wp_environment_type'     => $wp_environment_type,
            'bridge_env'              => $bridge_env,
            'is_staging'              => $is_staging,
            'blog_public'             => $blog_public,
            'noindex_ok'              => $noindex_ok,
            'mail_sink_active'        => $mail_sink_active,
            'payment_gateways_safe'   => $payment_gateways_safe,
            'webhooks_paused'         => $webhooks_paused,
            'active_webhooks_count'   => (int) $webhooks_info['active_count'],
            'staging_guard_active'    => $staging_guard_active,
            'sync_metadata'           => $sync_metadata,
            'home_host'               => $home_host,
            'safe_for_staging_deploy' => $safe_for_staging_deploy,
            'blocking_reasons'        => $blocking_reasons,
        ];
    }

    public static function handle_staging_safety(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        return new WP_REST_Response(self::build_staging_safety_payload(), 200);
    }

    private static function is_gateway_enabled(object $gw): bool {
        if (isset($gw->enabled)) {
            $val = $gw->enabled;
            if ($val === true || strtolower((string) $val) === 'yes') {
                return true;
            }
            if ($val === false || strtolower((string) $val) === 'no') {
                return false;
            }
        }
        if (isset($gw->settings) && is_array($gw->settings) && array_key_exists('enabled', $gw->settings)) {
            $val = $gw->settings['enabled'];
            return $val === true || strtolower((string) $val) === 'yes';
        }
        if (method_exists($gw, 'get_option')) {
            return strtolower((string) $gw->get_option('enabled', 'no')) === 'yes';
        }
        return false;
    }

    private static function is_truthy_test_flag($val): bool {
        if ($val === true || $val === 1) {
            return true;
        }
        if (is_string($val)) {
            $norm = strtolower(trim($val));
            return in_array($norm, ['yes', 'true', '1'], true);
        }
        return false;
    }

    private static function is_gateway_in_test_mode(object $gw, string $gw_id = ''): bool {
        foreach (self::TEST_MODE_FLAGS as $flag) {
            if (isset($gw->$flag) && self::is_truthy_test_flag($gw->$flag)) {
                return true;
            }
            if (isset($gw->settings) && is_array($gw->settings) && array_key_exists($flag, $gw->settings)) {
                if (self::is_truthy_test_flag($gw->settings[$flag])) {
                    return true;
                }
            }
            if (method_exists($gw, 'get_option')) {
                $val = $gw->get_option($flag, 'no');
                if (self::is_truthy_test_flag($val)) {
                    return true;
                }
            }
        }
        if ($gw_id === 'ppcp-gateway' && function_exists('get_option')) {
            $ppcp = get_option('woocommerce-ppcp-settings', null);
            if (is_array($ppcp) && array_key_exists('sandbox_on', $ppcp) && self::is_truthy_test_flag($ppcp['sandbox_on'])) {
                return true;
            }
        }
        return false;
    }

    private static function inspect_payment_gateways_safety(): array {
        $unsafe = [];
        $safe_offline = self::SAFE_OFFLINE_GATEWAYS;
        $allowed_override = [];
        if (defined('AZOM_STAGING_ALLOWED_GATEWAYS')) {
            $raw_ovr = AZOM_STAGING_ALLOWED_GATEWAYS;
            $items = is_array($raw_ovr) ? $raw_ovr : (is_string($raw_ovr) ? explode(',', $raw_ovr) : []);
            foreach ($items as $item) {
                if (is_string($item) && trim($item) !== '') {
                    $allowed_override[] = strtolower(trim($item));
                }
            }
        }
        if (function_exists('WC') && WC() && method_exists(WC(), 'payment_gateways')) {
            $pg_mgr = WC()->payment_gateways();
            $gateways = [];
            if (is_object($pg_mgr)) {
                if (method_exists($pg_mgr, 'payment_gateways')) {
                    $gateways = (array) $pg_mgr->payment_gateways();
                } elseif (method_exists($pg_mgr, 'get_available_payment_gateways')) {
                    $gateways = (array) $pg_mgr->get_available_payment_gateways();
                }
            }
            foreach ($gateways as $key => $gw) {
                if (!is_object($gw)) {
                    continue;
                }
                $id = strtolower(trim((string) ($gw->id ?? (is_string($key) ? $key : ''))));
                if ($id === '' || in_array($id, $safe_offline, true) || in_array($id, $allowed_override, true)) {
                    continue;
                }
                if (!self::is_gateway_enabled($gw)) {
                    continue;
                }
                if (!self::is_gateway_in_test_mode($gw, $id)) {
                    $unsafe[$id] = true;
                }
            }
        }
        $unsafe_list = array_keys($unsafe);
        sort($unsafe_list, SORT_STRING);
        return [
            'safe'            => empty($unsafe_list),
            'unsafe_gateways' => $unsafe_list,
        ];
    }

    private static function inspect_webhooks_paused(bool $staging_guard_active): array {
        global $wpdb;
        $woo_active = defined('WC_VERSION') || class_exists('WooCommerce');
        if (!$woo_active) {
            return ['paused' => true, 'active_count' => 0];
        }
        $active_count = 0;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        $wh_table = $prefix . 'wc_webhooks';
        if (
            isset($wpdb)
            && method_exists($wpdb, 'get_var')
            && method_exists($wpdb, 'prepare')
            && (string) $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $wh_table)) === $wh_table
        ) {
            $active_count = (int) $wpdb->get_var("SELECT COUNT(*) FROM `{$wh_table}` WHERE status = 'active'");
        }
        return [
            'paused'       => ($active_count === 0) || $staging_guard_active,
            'active_count' => $active_count,
        ];
    }

    public static function handle_files_manifest(WP_REST_Request $request): WP_REST_Response {
        $comp_kind = sanitize_key((string) $request->get_param('kind'));
        $slug      = trim((string) $request->get_param('slug'));
        if (!in_array($comp_kind, self::ALLOWED_COMPONENT_KINDS, true)) {
            return self::error_response('invalid_kind', 'Unsupported component kind.', 400);
        }

        $root_info = Azom_Ops_Bridge_Snapshots::resolve_component_root_readonly($comp_kind, $slug);
        if (is_wp_error($root_info)) {
            return self::error_response((string) $root_info->get_error_code(), $root_info->get_error_message(), 400);
        }
        if (empty($root_info['root_exists'])) {
            return new WP_REST_Response([
                'ok'          => true,
                'kind'        => $comp_kind,
                'slug'        => $slug,
                'root_exists' => false,
                'count'       => 0,
                'truncated'   => false,
                'files'       => [],
            ], 200);
        }

        $allowed_exts = Azom_Ops_Bridge_Snapshots::allowed_extensions();
        $files_map = [];
        $truncated = false;

        if ($root_info['single_file'] !== '') {
            $full = (string) $root_info['single_file'];
            $rel = basename($full);
            $ext = strtolower((string) pathinfo($rel, PATHINFO_EXTENSION));
            if (
                !Azom_Ops_Bridge_Snapshots::is_excluded_rel_path($rel, false, ['cache'])
                && in_array($ext, $allowed_exts, true)
                && is_file($full)
                && !is_link($full)
            ) {
                $sz = @filesize($full);
                if ($sz !== false && $sz <= self::MAX_MANIFEST_FILE_BYTES) {
                    $sha = @hash_file('sha256', $full);
                    if (is_string($sha) && $sha !== '') {
                        $files_map[$rel] = $sha;
                    }
                }
            }
        } else {
            $collected = Azom_Ops_Bridge_Snapshots::collect_component_files(
                (string) $root_info['root_dir'],
                self::MAX_MANIFEST_DEPTH,
                self::MAX_MANIFEST_FILES,
                true,
                ['cache']
            );
            $truncated = !empty($collected['truncated']);
            foreach ($collected['files'] as $item) {
                $full = (string) $item['full'];
                $rel  = (string) $item['rel'];
                if (is_link($full) || !is_file($full)) {
                    continue;
                }
                $sz = @filesize($full);
                if ($sz === false || $sz > self::MAX_MANIFEST_FILE_BYTES) {
                    continue;
                }
                $sha = @hash_file('sha256', $full);
                if (is_string($sha) && $sha !== '') {
                    $files_map[$rel] = $sha;
                }
            }
            ksort($files_map, SORT_STRING);
        }

        return new WP_REST_Response([
            'ok'          => true,
            'kind'        => $comp_kind,
            'slug'        => $slug,
            'root_exists' => true,
            'count'       => count($files_map),
            'truncated'   => $truncated,
            'files'       => $files_map,
        ], 200);
    }

    public static function handle_pages_upsert(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        if (!array_key_exists('title', $payload) || !is_string($payload['title']) || trim($payload['title']) === '') {
            return self::error_response('invalid_title', 'title must be a non-empty string.', 400);
        }
        $title = $payload['title'];
        if (strlen($title) > 512 || strpos($title, "\0") !== false) {
            return self::error_response('invalid_title', 'title is too long or contains invalid characters.', 400);
        }

        $page_id = isset($payload['page_id']) ? absint($payload['page_id']) : 0;
        $raw_slug = isset($payload['slug']) && is_string($payload['slug']) ? trim($payload['slug']) : '';
        $slug = trim(str_replace('\\', '/', $raw_slug), '/');
        if ($slug === '' && $page_id <= 0) {
            $slug = sanitize_title($title);
        }
        if ($slug !== '') {
            if (
                strpos($slug, '..') !== false
                || strpos($slug, '//') !== false
                || strpos($slug, "\0") !== false
                || preg_match('/^[A-Za-z0-9][A-Za-z0-9\/_-]{0,199}$/', $slug) !== 1
            ) {
                return self::error_response('invalid_slug', 'Invalid page slug.', 400);
            }
        } elseif ($page_id <= 0) {
            return self::error_response('invalid_slug', 'Either slug, page_id, or a slug-derivable title must be provided.', 400);
        }

        if (!array_key_exists('content', $payload) || !is_string($payload['content'])) {
            return self::error_response('invalid_content', 'content must be a string.', 400);
        }
        $content = $payload['content'];
        if (strlen($content) > self::MAX_PAGE_CONTENT_BYTES) {
            return self::error_response('payload_too_large', 'Page content exceeds 512 KiB limit.', 413);
        }
        if (strpos($content, "\0") !== false) {
            return self::error_response('invalid_content', 'Null byte refused in page content.', 400);
        }

        $status = array_key_exists('status', $payload) && $payload['status'] !== null
            ? sanitize_key((string) $payload['status'])
            : 'draft';
        if ($status === '') {
            $status = 'draft';
        }
        if (!in_array($status, self::ALLOWED_PAGE_STATUSES, true)) {
            return self::error_response('invalid_status', 'status must be draft, publish, or private.', 400);
        }

        $mode = array_key_exists('mode', $payload) && $payload['mode'] !== null
            ? sanitize_key((string) $payload['mode'])
            : 'upsert';
        if ($mode === '') {
            $mode = 'upsert';
        }
        if (!in_array($mode, ['upsert', 'create_only', 'update_only'], true)) {
            return self::error_response('invalid_mode', 'mode must be upsert, create_only, or update_only.', 400);
        }
        $wp_env = function_exists('wp_get_environment_type')
            ? (string) wp_get_environment_type()
            : 'production';
        $bridge_env = defined('AZOM_BRIDGE_ENV') ? (string) AZOM_BRIDGE_ENV : '';
        $is_staging = ($wp_env === 'staging' || $bridge_env === 'staging');

        $preserve_existing_status = !empty($payload['preserve_existing_status']);
        $allow_status_downgrade = array_key_exists('allow_status_downgrade', $payload) && $payload['allow_status_downgrade'] !== null
            ? !empty($payload['allow_status_downgrade'])
            : $is_staging;

        $has_page_css = array_key_exists('page_css', $payload) && $payload['page_css'] !== null;
        $page_css = '';
        if ($has_page_css) {
            if (!is_string($payload['page_css'])) {
                return self::error_response('invalid_page_css', 'page_css must be a string.', 400);
            }
            $page_css = $payload['page_css'];
            if (strlen($page_css) > self::MAX_PAGE_CSS_BYTES) {
                return self::error_response('payload_too_large', 'page_css exceeds 64 KiB limit.', 413);
            }
            $css_err = self::validate_page_css($page_css);
            if (is_wp_error($css_err)) {
                return self::error_response('invalid_page_css', $css_err->get_error_message(), 400);
            }
        }

        $has_page_template = array_key_exists('page_template', $payload) && $payload['page_template'] !== null;
        $page_template = '';
        if ($has_page_template) {
            if (!is_string($payload['page_template'])) {
                return self::error_response('invalid_page_template', 'page_template must be a string.', 400);
            }
            $page_template = trim($payload['page_template']);
            if (
                $page_template !== ''
                && (
                    strpos($page_template, '..') !== false
                    || strpos($page_template, "\0") !== false
                    || preg_match('/^[A-Za-z0-9._\/-]{1,120}$/', $page_template) !== 1
                )
            ) {
                return self::error_response('invalid_page_template', 'Invalid page_template value.', 400);
            }
        }

        $expected_before_sha = strtolower(trim((string) ($payload['expected_before_sha256'] ?? '')));
        if ($expected_before_sha !== '' && preg_match('/^[a-f0-9]{64}$/', $expected_before_sha) !== 1) {
            return self::error_response('invalid_before_sha256', 'expected_before_sha256 must be a 64-char hex digest.', 400);
        }

        $raw_change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($raw_change_id === '') {
            try {
                $change_id = 'page-' . substr(bin2hex(random_bytes(8)), 0, 12);
            } catch (\Throwable $e) {
                $change_id = 'page-' . substr(hash('sha256', microtime(true) . '|' . $slug), 0, 12);
            }
        } else {
            if (preg_match('/^[A-Za-z0-9_-]{4,48}$/', $raw_change_id) !== 1) {
                return self::error_response('invalid_change_id', 'Invalid change_id.', 400);
            }
            $change_id = $raw_change_id;
        }

        $allow_prod_publish = !empty($payload['allow_prod_publish']);
        $dry_run = !empty($payload['dry_run']);

        // Safety guard: publishing directly on non-staging requires explicit allow_prod_publish flag.
        if ($status === 'publish' && !$is_staging && !$allow_prod_publish) {
            return self::error_response(
                'prod_publish_requires_explicit_flag',
                'Publishing a page on a non-staging site requires allow_prod_publish=true.',
                403
            );
        }

        $lock_acquired = false;
        if (!$dry_run) {
            if (!Azom_Ops_Bridge_Snapshots::acquire_apply_lock($change_id)) {
                return self::error_response(
                    'apply_lock_busy',
                    'Another Bridge apply or rollback operation is already in progress.',
                    409,
                    true
                );
            }
            $lock_acquired = true;
        }

        try {
            $existing = self::resolve_existing_page($page_id, $slug);
            if (is_wp_error($existing)) {
                $err_code = (string) $existing->get_error_code();
                $http_code = $err_code === 'page_not_found' ? 404 : 400;
                return self::error_response($err_code, $existing->get_error_message(), $http_code);
            }

            $action = ($existing instanceof \WP_Post) ? 'update' : 'create';
            $created = ($action === 'create');
            $effective_slug = $slug !== ''
                ? $slug
                : ($existing instanceof \WP_Post ? (string) $existing->post_name : sanitize_title($title));

            if ($mode === 'create_only' && $action === 'update' && $existing instanceof \WP_Post) {
                return self::error_response(
                    'page_slug_exists',
                    'A page with this slug already exists; create_only refuses overwriting existing pages.',
                    409,
                    false,
                    [
                        'existing_page_id' => (int) $existing->ID,
                        'existing_slug'    => (string) $existing->post_name,
                        'existing_status'  => (string) $existing->post_status,
                        'before_sha256'    => self::compute_page_sha256($existing),
                    ]
                );
            }
            if ($mode === 'update_only' && $created) {
                return self::error_response(
                    'page_not_found',
                    'Target page not found for update_only mode.',
                    404
                );
            }
            if ($action === 'update' && $existing instanceof \WP_Post) {
                $existing_status = (string) $existing->post_status;
                if ($preserve_existing_status && $existing_status !== '') {
                    $status = $existing_status;
                } elseif ($existing_status === 'publish' && $status !== 'publish' && !$allow_status_downgrade) {
                    return self::error_response(
                        'page_status_downgrade_refused',
                        'Refusing to downgrade an existing published page to non-publish status without explicit allow_status_downgrade=true.',
                        409,
                        false,
                        [
                            'page_id'          => (int) $existing->ID,
                            'existing_status'  => $existing_status,
                            'requested_status' => $status,
                            'before_sha256'    => self::compute_page_sha256($existing),
                        ]
                    );
                }
            }

            if ($status === 'publish' && !$is_staging && !$allow_prod_publish) {
                return self::error_response(
                    'prod_publish_requires_explicit_flag',
                    'Publishing a page on a non-staging site requires allow_prod_publish=true.',
                    403
                );
            }

            $parent_id = 0;
            if (strpos($effective_slug, '/') !== false) {
                $parent_path = trim((string) dirname($effective_slug), '/.');
                $parent_post = ($parent_path !== '' && function_exists('get_page_by_path'))
                    ? get_page_by_path($parent_path, OBJECT, 'page')
                    : null;
                if (!($parent_post instanceof \WP_Post) || $parent_post->post_status === 'trash') {
                    return self::error_response(
                        'invalid_slug',
                        'Nested page slug requires an existing parent page; create the parent first or use a top-level slug.',
                        400
                    );
                }
                $parent_id = (int) $parent_post->ID;
            } elseif (!$created && $slug === '' && $existing instanceof \WP_Post) {
                $parent_id = (int) $existing->post_parent;
            }

            $before_snapshot = [
                'existed'       => $existing instanceof \WP_Post,
                'page_id'       => $existing instanceof \WP_Post ? (int) $existing->ID : 0,
                'slug'          => $existing instanceof \WP_Post ? (string) $existing->post_name : '',
                'title'         => $existing instanceof \WP_Post ? (string) $existing->post_title : '',
                'content'       => $existing instanceof \WP_Post ? (string) $existing->post_content : '',
                'status'        => $existing instanceof \WP_Post ? (string) $existing->post_status : '',
                'page_css'      => $existing instanceof \WP_Post ? (string) get_post_meta((int) $existing->ID, '_azom_page_css', true) : '',
                'page_template' => $existing instanceof \WP_Post ? (string) get_post_meta((int) $existing->ID, '_wp_page_template', true) : '',
            ];

            $before_sha256 = self::compute_page_sha256($existing);
            if ($expected_before_sha !== '' && !hash_equals($expected_before_sha, $before_sha256)) {
                return self::error_response(
                    'page_drift_detected',
                    'Page content/status changed before upsert; expected_before_sha256 mismatch.',
                    409,
                    false,
                    [
                        'action'        => $action,
                        'before_sha256' => $before_sha256,
                    ]
                );
            }

            if ($dry_run) {
                return new WP_REST_Response([
                    'ok'            => true,
                    'dry_run'       => true,
                    'change_id'     => $change_id,
                    'action'        => $action,
                    'created'       => $created,
                    'page_id'       => $existing instanceof \WP_Post ? (int) $existing->ID : 0,
                    'slug'          => $effective_slug,
                    'status'        => $status,
                    'before'        => $before_snapshot,
                    'before_sha256' => $before_sha256,
                    'would_write'   => true,
                ], 200);
            }

            $snap_dir = Azom_Ops_Bridge_Snapshots::snapshot_dir();
            if ($snap_dir === '') {
                return self::error_response('snapshot_dir_unavailable', 'Snapshot storage directory unavailable.', 500, true);
            }
            $snap_path = $snap_dir . '/snap-' . $change_id . '.json';
            if (is_file($snap_path)) {
                return self::error_response('duplicate_change_id', 'Snapshot already exists for change_id.', 409);
            }

            $pre_snapshot = [
                'change_id'     => $change_id,
                'kind'          => 'page',
                'action'        => $action,
                'existed'       => $existing instanceof \WP_Post,
                'before_sha256' => $before_sha256,
                'recorded_gmt'  => gmdate('Y-m-d\TH:i:s\Z'),
                'page'          => $existing instanceof \WP_Post ? [
                    'ID'            => (int) $existing->ID,
                    'post_name'     => (string) $existing->post_name,
                    'post_title'    => (string) $existing->post_title,
                    'post_content'  => (string) $existing->post_content,
                    'post_status'   => (string) $existing->post_status,
                    'post_parent'   => (int) $existing->post_parent,
                    'page_css'      => $before_snapshot['page_css'],
                    'page_template' => $before_snapshot['page_template'],
                ] : null,
            ];
            $snap_json = wp_json_encode($pre_snapshot, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if (!is_string($snap_json) || @file_put_contents($snap_path, $snap_json, LOCK_EX) === false) {
                return self::error_response('snapshot_write_failed', 'Failed to persist pre-upsert page snapshot.', 500, true);
            }
            @chmod($snap_path, 0600);
            Azom_Ops_Bridge_Snapshots::prune_snapshots();

            $leaf_slug = basename($effective_slug);
            $postarr = [
                'post_type'    => 'page',
                'post_name'    => $leaf_slug,
                'post_title'   => function_exists('wp_slash') ? wp_slash($title) : $title,
                'post_content' => function_exists('wp_slash') ? wp_slash($content) : $content,
                'post_status'  => $status,
                'post_parent'  => $parent_id,
            ];
            if ($action === 'update' && $existing instanceof \WP_Post) {
                $postarr['ID'] = (int) $existing->ID;
                $saved_res = wp_update_post($postarr, true);
            } else {
                $saved_res = wp_insert_post($postarr, true);
            }
            if (is_wp_error($saved_res) || (int) $saved_res <= 0) {
                @unlink($snap_path);
                $msg = is_wp_error($saved_res) ? $saved_res->get_error_message() : 'Failed to save page.';
                return self::error_response('page_write_failed', $msg, 500, true);
            }
            $saved_id = (int) $saved_res;

            // Record created/target page_id in snapshot so POST /rollback can trash newly created pages.
            $pre_snapshot['page_id'] = $saved_id;
            if ($created) {
                $pre_snapshot['created_page_id'] = $saved_id;
            }
            $updated_snap_json = wp_json_encode($pre_snapshot, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if (is_string($updated_snap_json)) {
                @file_put_contents($snap_path, $updated_snap_json, LOCK_EX);
                @chmod($snap_path, 0600);
            }

            if ($has_page_css) {
                if ($page_css === '') {
                    delete_post_meta($saved_id, '_azom_page_css');
                } else {
                    update_post_meta(
                        $saved_id,
                        '_azom_page_css',
                        function_exists('wp_slash') ? wp_slash($page_css) : $page_css
                    );
                }
            }
            if ($has_page_template) {
                if ($page_template === '' || $page_template === 'default') {
                    delete_post_meta($saved_id, '_wp_page_template');
                } else {
                    update_post_meta($saved_id, '_wp_page_template', $page_template);
                }
            }

            if (function_exists('clean_post_cache')) {
                clean_post_cache($saved_id);
            }
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'flush_all_caches')) {
                Azom_Ops_Bridge_Ops::flush_all_caches();
            }

            $saved = get_post($saved_id);
            $saved_slug = ($saved instanceof \WP_Post && $saved->post_name !== '') ? (string) $saved->post_name : $leaf_slug;
            $saved_status = ($saved instanceof \WP_Post) ? (string) $saved->post_status : $status;
            $saved_css = ($saved instanceof \WP_Post) ? (string) get_post_meta((int) $saved->ID, '_azom_page_css', true) : '';
            $saved_tpl = ($saved instanceof \WP_Post) ? (string) get_post_meta((int) $saved->ID, '_wp_page_template', true) : '';
            $after_sha256 = self::compute_page_sha256($saved instanceof \WP_Post ? $saved : null);

            $url = function_exists('get_permalink') ? (string) get_permalink($saved_id) : home_url('/' . $saved_slug . '/');
            $preview_url = function_exists('get_preview_post_link')
                ? (string) get_preview_post_link($saved_id)
                : add_query_arg(['page_id' => $saved_id, 'preview' => 'true'], home_url('/'));

            $canary_ok = true;
            $canary_results = [];
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'probe_canary_paths')) {
                $probe_paths = ['/'];
                if ($saved_status === 'publish') {
                    $parsed_path = (string) (wp_parse_url($url, PHP_URL_PATH) ?: '');
                    if ($parsed_path !== '' && $parsed_path !== '/' && method_exists('Azom_Ops_Bridge_Ops', 'sanitize_canary_paths')) {
                        $sanitized = Azom_Ops_Bridge_Ops::sanitize_canary_paths(['/', $parsed_path]);
                        if (!is_wp_error($sanitized) && is_array($sanitized)) {
                            $probe_paths = $sanitized;
                        }
                    }
                }
                $probe = Azom_Ops_Bridge_Ops::probe_canary_paths($probe_paths, Azom_Ops_Bridge_Ops::build_probe_headers());
                $canary_ok = !empty($probe['ok']);
                $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
            }

            return new WP_REST_Response([
                'ok'             => true,
                'change_id'      => $change_id,
                'action'         => $action,
                'created'        => $created,
                'page_id'        => $saved_id,
                'slug'           => $saved_slug,
                'status'         => $saved_status,
                'page_css'       => $saved_css,
                'page_template'  => $saved_tpl,
                'url'            => $url,
                'preview_url'    => $preview_url,
                'before'         => $before_snapshot,
                'before_sha256'  => $before_sha256,
                'after_sha256'   => $after_sha256,
                'canary_ok'      => $canary_ok,
                'canary_results' => $canary_results,
            ], 200);
        } finally {
            if ($lock_acquired) {
                Azom_Ops_Bridge_Snapshots::release_apply_lock();
            }
        }
    }

    private static function resolve_existing_page(int $page_id, string $slug) {
        if ($page_id > 0) {
            $post = get_post($page_id);
            if (!($post instanceof \WP_Post)) {
                return new WP_Error('page_not_found', 'Page not found for page_id.');
            }
            if ($post->post_type !== 'page') {
                return new WP_Error('invalid_page_id', 'Target post is not a page.');
            }
            return $post;
        }
        if ($slug !== '') {
            if (function_exists('get_page_by_path')) {
                $found = get_page_by_path($slug, OBJECT, 'page');
                if ($found instanceof \WP_Post && $found->post_status !== 'trash') {
                    return $found;
                }
            }
            if (strpos($slug, '/') === false && function_exists('get_posts')) {
                $posts = get_posts([
                    'post_type'      => 'page',
                    'name'           => $slug,
                    'post_status'    => ['publish', 'draft', 'private', 'pending', 'future'],
                    'posts_per_page' => 1,
                ]);
                if (!empty($posts) && $posts[0] instanceof \WP_Post && $posts[0]->post_name === $slug) {
                    return $posts[0];
                }
            }
        }
        return null;
    }

    public static function compute_page_sha256(?\WP_Post $post): string {
        if (!($post instanceof \WP_Post)) {
            return hash('sha256', '');
        }
        $page_css = (string) get_post_meta((int) $post->ID, '_azom_page_css', true);
        $page_template = (string) get_post_meta((int) $post->ID, '_wp_page_template', true);
        $canonical = (string) $post->post_title
            . "\n" . (string) $post->post_content
            . "\n" . (string) $post->post_status
            . "\n" . $page_css
            . "\n" . $page_template;
        return hash('sha256', $canonical);
    }

    public static function validate_page_css(string $css) {
        if (strpos($css, "\0") !== false) {
            return new WP_Error('invalid_page_css', 'Null byte refused in page_css.');
        }
        $stripped = (string) preg_replace('/\/\*.*?\*\//s', '', $css);
        $decoded = (string) preg_replace_callback(
            '/\\\\([0-9a-fA-F]{1,6})\s?/',
            static function (array $m): string {
                $cp = hexdec($m[1]);
                if ($cp >= 1 && $cp <= 127) {
                    return chr((int) $cp);
                }
                if ($cp > 127 && $cp <= 0x10FFFF && function_exists('mb_chr')) {
                    return (string) mb_chr((int) $cp, 'UTF-8');
                }
                return '';
            },
            $stripped
        );
        $decoded = (string) preg_replace('/\\\\([^0-9a-fA-F\r\n])/', '$1', $decoded);
        $patterns = [
            '/@import\b/i',
            '/javascript\s*:/i',
            '/expression\s*\(/i',
            '/url\s*\(\s*[\'"]?\s*data\s*:/i',
            '/<\s*\/\s*style\b/i',
            '/<\s*\/?\s*script\b/i',
            '/<\?(?:php|=)?/i',
        ];
        foreach ([$css, $decoded] as $candidate) {
            foreach ($patterns as $pattern) {
                if (preg_match($pattern, $candidate) === 1) {
                    return new WP_Error('invalid_page_css', 'Unsafe CSS construct refused in page_css.');
                }
            }
        }
        return true;
    }

    public static function sanitize_page_css(string $css): string {
        $clean = str_replace("\0", '', $css);
        $clean = (string) preg_replace('/<\?(?:php|=)?|\?>/i', '', $clean);
        $clean = (string) preg_replace('/<\s*\/?\s*script\b[^>]*>/i', '', $clean);
        $clean = (string) preg_replace('/<\s*\/\s*style/i', '<\/style', $clean);
        return trim($clean);
    }

    public static function maybe_output_page_css(): void {
        if (function_exists('is_singular') && !is_singular('page')) {
            return;
        }
        $post_id = function_exists('get_queried_object_id') ? (int) get_queried_object_id() : 0;
        if ($post_id <= 0) {
            return;
        }
        if (function_exists('get_post_type') && get_post_type($post_id) !== 'page') {
            return;
        }
        $raw_css = (string) get_post_meta($post_id, '_azom_page_css', true);
        if (trim($raw_css) === '') {
            return;
        }
        $safe_css = self::sanitize_page_css($raw_css);
        if ($safe_css === '') {
            return;
        }
        echo '<style id="azom-page-css-' . (int) $post_id . '">' . "\n" . $safe_css . "\n</style>\n";
    }

    public static function handle_pages_read(WP_REST_Request $request): WP_REST_Response {
        $page_id = absint($request->get_param('page_id'));
        $raw_slug = trim((string) ($request->get_param('slug') ?? ''));
        $slug = trim((string) preg_replace('#/+#', '/', strtolower(str_replace('\\', '/', $raw_slug))), '/');

        if ($page_id <= 0 && $slug === '') {
            return self::error_response('invalid_page_query', 'page_id or slug is required.', 400);
        }

        $post = self::resolve_existing_page($page_id, $slug);
        if (is_wp_error($post)) {
            $code = (string) $post->get_error_code();
            $status_code = $code === 'page_not_found' ? 404 : 400;
            return self::error_response($code, $post->get_error_message(), $status_code);
        }
        if (!($post instanceof \WP_Post)) {
            return self::error_response('page_not_found', 'Target page not found.', 404);
        }

        $pid = (int) $post->ID;
        $post_slug = $post->post_name !== '' ? (string) $post->post_name : (string) $pid;
        $page_css = (string) get_post_meta($pid, '_azom_page_css', true);
        $page_tpl = (string) get_post_meta($pid, '_wp_page_template', true);
        $url = function_exists('get_permalink') ? (string) get_permalink($pid) : home_url('/' . $post_slug . '/');

        return new WP_REST_Response([
            'ok'            => true,
            'page_id'       => $pid,
            'slug'          => $post_slug,
            'title'         => (string) $post->post_title,
            'content'       => (string) $post->post_content,
            'status'        => (string) $post->post_status,
            'page_css'      => $page_css,
            'page_template' => $page_tpl,
            'url'           => $url,
            'sha256'        => self::compute_page_sha256($post),
        ], 200);
    }

    public static function compute_product_fields_sha256(array $product_or_subset, ?array $field_keys = null): string {
        $keys = $field_keys ?? array_keys($product_or_subset);
        sort($keys, SORT_STRING);
        $norm = [];
        foreach ($keys as $key) {
            $k = (string) $key;
            $val = $product_or_subset[$k] ?? null;
            if ($k === 'stock_quantity') {
                if ($val === null || $val === '') {
                    $norm[$k] = null;
                } else {
                    $norm[$k] = (int) $val;
                }
            } else {
                $norm[$k] = $val === null ? '' : (string) $val;
            }
        }
        ksort($norm, SORT_STRING);
        $json = wp_json_encode($norm, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        return hash('sha256', is_string($json) ? $json : '{}');
    }

    private static function read_product_snapshot(int $product_id): ?array {
        if (function_exists('wc_get_product')) {
            $prod = wc_get_product($product_id);
            if (is_object($prod) && method_exists($prod, 'get_id')) {
                $pid = (int) $prod->get_id();
                if ($pid <= 0) {
                    return null;
                }
                $stock_qty = method_exists($prod, 'get_stock_quantity') ? $prod->get_stock_quantity() : null;
                return [
                    'id'                => $pid,
                    'name'              => method_exists($prod, 'get_name') ? (string) $prod->get_name() : '',
                    'slug'              => method_exists($prod, 'get_slug') ? (string) $prod->get_slug() : '',
                    'sku'               => method_exists($prod, 'get_sku') ? (string) $prod->get_sku() : '',
                    'description'       => method_exists($prod, 'get_description') ? (string) $prod->get_description() : '',
                    'short_description' => method_exists($prod, 'get_short_description') ? (string) $prod->get_short_description() : '',
                    'regular_price'     => method_exists($prod, 'get_regular_price') ? (string) $prod->get_regular_price() : '',
                    'sale_price'        => method_exists($prod, 'get_sale_price') ? (string) $prod->get_sale_price() : '',
                    'stock_quantity'    => $stock_qty === '' || $stock_qty === null ? null : (int) $stock_qty,
                    'stock_status'      => method_exists($prod, 'get_stock_status') ? (string) $prod->get_stock_status() : '',
                    'status'            => method_exists($prod, 'get_status') ? (string) $prod->get_status() : 'publish',
                    'permalink'         => function_exists('get_permalink') ? (string) get_permalink($pid) : home_url('/product/' . ($prod->get_slug() ?: $pid) . '/'),
                ];
            }
        }
        $post = get_post($product_id);
        if (!($post instanceof \WP_Post) || $post->post_type !== 'product' || $post->post_status === 'trash') {
            return null;
        }
        $raw_stock = get_post_meta($product_id, '_stock', true);
        $slug = $post->post_name !== '' ? (string) $post->post_name : (string) $product_id;
        return [
            'id'                => $product_id,
            'name'              => (string) $post->post_title,
            'slug'              => $slug,
            'sku'               => (string) get_post_meta($product_id, '_sku', true),
            'description'       => (string) $post->post_content,
            'short_description' => (string) $post->post_excerpt,
            'regular_price'     => (string) get_post_meta($product_id, '_regular_price', true),
            'sale_price'        => (string) get_post_meta($product_id, '_sale_price', true),
            'stock_quantity'    => ($raw_stock === '' || $raw_stock === null) ? null : (int) $raw_stock,
            'stock_status'      => (string) get_post_meta($product_id, '_stock_status', true),
            'status'            => (string) $post->post_status,
            'permalink'         => function_exists('get_permalink') ? (string) get_permalink($product_id) : home_url('/product/' . $slug . '/'),
        ];
    }

    private static function price_to_cents(string $raw): int {
        $trim = trim($raw);
        if ($trim === '') {
            return -1;
        }
        $parts = explode('.', $trim, 2);
        $whole = (int) $parts[0];
        $frac_raw = $parts[1] ?? '0';
        $frac = (int) str_pad(substr($frac_raw, 0, 2), 2, '0', STR_PAD_RIGHT);
        return ($whole * 100) + $frac;
    }

    public static function handle_product_conditional_update(WP_REST_Request $request): WP_REST_Response {
        $params = $request->get_json_params();
        if (!is_array($params)) {
            $raw = (string) $request->get_body();
            $decoded = json_decode($raw, true);
            $params = is_array($decoded) ? $decoded : [];
        }

        $product_id = absint($params['product_id'] ?? 0);
        if ($product_id <= 0) {
            return self::error_response('invalid_product_id', 'Valid product_id is required.', 400);
        }
        $operation_id = trim((string) ($params['operation_id'] ?? ''));
        if ($operation_id === '' || preg_match('/^[a-zA-Z0-9_-]{8,80}$/', $operation_id) !== 1) {
            return self::error_response('invalid_operation_id', 'operation_id must be 8-80 alphanumeric/hyphen/underscore chars.', 400);
        }
        $expected_before = strtolower(trim((string) ($params['expected_before_fields_sha256'] ?? '')));
        if (preg_match('/^[a-f0-9]{64}$/', $expected_before) !== 1) {
            return self::error_response('invalid_expected_hash', 'expected_before_fields_sha256 must be 64 hex chars.', 400);
        }
        $fields = $params['fields'] ?? null;
        if (!is_array($fields) || empty($fields)) {
            return self::error_response('invalid_fields', 'Non-empty fields map is required.', 400);
        }

        $allowed_fields = ['name', 'slug', 'description', 'short_description', 'regular_price', 'sale_price', 'stock_quantity', 'stock_status', 'status'];
        $clean_fields = [];
        foreach ($fields as $fk => $fv) {
            $key = (string) $fk;
            if (!in_array($key, $allowed_fields, true)) {
                return self::error_response('disallowed_field', "Disallowed product field: {$key}", 400);
            }
            if ($key === 'stock_quantity') {
                if (is_bool($fv) || (is_string($fv) && preg_match('/^\d+$/', trim($fv)) !== 1) || (!is_int($fv) && !is_string($fv))) {
                    return self::error_response('invalid_stock_quantity', 'stock_quantity must be a non-negative integer.', 400);
                }
                $qty = (int) $fv;
                if ($qty < 0 || $qty > 999999) {
                    return self::error_response('invalid_stock_quantity', 'stock_quantity out of range.', 400);
                }
                $clean_fields[$key] = $qty;
            } elseif (in_array($key, ['regular_price', 'sale_price'], true)) {
                $ps = trim((string) $fv);
                if ($key === 'sale_price' && $ps === '') {
                    $clean_fields[$key] = '';
                } elseif (preg_match('/^\d{1,8}(?:\.\d{1,2})?$/', $ps) !== 1) {
                    return self::error_response('invalid_price_format', "Invalid numeric price for {$key}.", 400);
                } else {
                    $clean_fields[$key] = $ps;
                }
            } else {
                $clean_fields[$key] = (string) $fv;
            }
        }

        $allow_sale_write = !empty($params['allow_sale_price_write']);
        if (isset($clean_fields['sale_price']) && $clean_fields['sale_price'] !== '' && !$allow_sale_write) {
            return self::error_response('sale_price_write_requires_flag', 'Non-empty sale_price requires allow_sale_price_write=true.', 403);
        }

        $field_keys = array_keys($clean_fields);
        sort($field_keys, SORT_STRING);
        $req_hash_payload = wp_json_encode([
            'product_id' => $product_id,
            'expected'   => $expected_before,
            'fields'     => $clean_fields,
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $req_digest = hash('sha256', is_string($req_hash_payload) ? $req_hash_payload : '');

        if (!class_exists('Azom_Ops_Bridge_Snapshots') || !method_exists('Azom_Ops_Bridge_Snapshots', 'acquire_apply_lock')) {
            return self::error_response('snapshots_unavailable', 'Snapshot locking module is not loaded.', 500, true);
        }

        $lock_acquired = Azom_Ops_Bridge_Snapshots::acquire_apply_lock('prod-' . $operation_id);
        if (!$lock_acquired) {
            return self::error_response('apply_lock_busy', 'Another Bridge apply or product update lock is active.', 409, true);
        }

        try {
            $snap_dir = Azom_Ops_Bridge_Snapshots::snapshot_dir();
            if ($snap_dir === '') {
                return self::error_response('snapshot_dir_unavailable', 'Snapshot storage directory unavailable.', 500, true);
            }
            $op_path = $snap_dir . '/op-' . $operation_id . '.json';
            if (is_file($op_path)) {
                $prev_raw = @file_get_contents($op_path);
                $prev = is_string($prev_raw) ? json_decode($prev_raw, true) : null;
                if (is_array($prev) && ($prev['req_digest'] ?? '') === $req_digest && is_array($prev['response'] ?? null)) {
                    $replay = $prev['response'];
                    $replay['idempotent_replay'] = true;
                    return new WP_REST_Response($replay, 200);
                }
                return self::error_response('operation_id_conflict', 'operation_id already used with a different payload.', 409);
            }

            $before = self::read_product_snapshot($product_id);
            if ($before === null) {
                return self::error_response('product_not_found', "Product #{$product_id} not found.", 404);
            }

            $exp_sku = trim((string) ($params['expected_sku'] ?? ''));
            $exp_slug = trim(strtolower((string) ($params['expected_slug'] ?? '')), '/');
            $exp_name = trim((string) preg_replace('/\s+/', ' ', strtolower((string) ($params['expected_name'] ?? ''))));
            $act_name = trim((string) preg_replace('/\s+/', ' ', strtolower((string) $before['name'])));
            $act_slug = trim(strtolower((string) $before['slug']), '/');
            if ($exp_sku !== '' && strcasecmp((string) $before['sku'], $exp_sku) !== 0) {
                return self::error_response('product_identity_mismatch', 'expected_sku mismatch.', 409, false, ['actual_sku' => $before['sku']]);
            }
            if ($exp_slug !== '' && $act_slug !== $exp_slug && (!isset($clean_fields['slug']) || trim(strtolower((string) $clean_fields['slug']), '/') !== $act_slug)) {
                return self::error_response('product_identity_mismatch', 'expected_slug mismatch.', 409, false, ['actual_slug' => $act_slug]);
            }
            if ($exp_name !== '' && $act_name !== $exp_name) {
                return self::error_response('product_identity_mismatch', 'expected_name mismatch.', 409, false, ['actual_name' => $before['name']]);
            }

            $actual_before_sha = self::compute_product_fields_sha256($before, $field_keys);
            if (!hash_equals($expected_before, $actual_before_sha)) {
                $actual_subset = [];
                foreach ($field_keys as $k) {
                    $actual_subset[$k] = $before[$k] ?? null;
                }
                return self::error_response(
                    'product_concurrent_conflict',
                    'Product fields changed concurrently before conditional write.',
                    409,
                    false,
                    [
                        'product_id'                    => $product_id,
                        'expected_before_fields_sha256' => $expected_before,
                        'actual_before_fields_sha256'   => $actual_before_sha,
                        'actual_fields'                 => $actual_subset,
                    ]
                );
            }

            $eff_reg = $clean_fields['regular_price'] ?? (string) $before['regular_price'];
            $eff_sale = array_key_exists('sale_price', $clean_fields) ? (string) $clean_fields['sale_price'] : (string) $before['sale_price'];
            $reg_cents = self::price_to_cents((string) $eff_reg);
            $sale_cents = self::price_to_cents((string) $eff_sale);
            if ($sale_cents >= 0 && $reg_cents >= 0 && $sale_cents >= $reg_cents) {
                return self::error_response('sale_price_exceeds_regular_price', 'sale_price must be strictly lower than regular_price.', 400);
            }

            $pre_snapshot = [
                'operation_id'        => $operation_id,
                'kind'                => 'product_conditional',
                'product_id'          => $product_id,
                'before_fields_sha256' => $actual_before_sha,
                'before'              => $before,
                'recorded_gmt'        => gmdate('Y-m-d\TH:i:s\Z'),
            ];
            $snap_json = wp_json_encode($pre_snapshot, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if (!is_string($snap_json) || @file_put_contents($snap_dir . '/snap-' . $operation_id . '.json', $snap_json, LOCK_EX) === false) {
                return self::error_response('snapshot_write_failed', 'Failed to persist pre-update product snapshot.', 500, true);
            }
            @chmod($snap_dir . '/snap-' . $operation_id . '.json', 0600);

            if (function_exists('wc_get_product')) {
                $wc_prod = wc_get_product($product_id);
                if (is_object($wc_prod) && method_exists($wc_prod, 'save')) {
                    if (array_key_exists('name', $clean_fields) && method_exists($wc_prod, 'set_name')) {
                        $wc_prod->set_name((string) $clean_fields['name']);
                    }
                    if (array_key_exists('slug', $clean_fields) && method_exists($wc_prod, 'set_slug')) {
                        $wc_prod->set_slug((string) $clean_fields['slug']);
                    }
                    if (array_key_exists('description', $clean_fields) && method_exists($wc_prod, 'set_description')) {
                        $wc_prod->set_description((string) $clean_fields['description']);
                    }
                    if (array_key_exists('short_description', $clean_fields) && method_exists($wc_prod, 'set_short_description')) {
                        $wc_prod->set_short_description((string) $clean_fields['short_description']);
                    }
                    if (array_key_exists('regular_price', $clean_fields) && method_exists($wc_prod, 'set_regular_price')) {
                        $wc_prod->set_regular_price((string) $clean_fields['regular_price']);
                    }
                    if (array_key_exists('sale_price', $clean_fields) && method_exists($wc_prod, 'set_sale_price')) {
                        $wc_prod->set_sale_price((string) $clean_fields['sale_price']);
                    }
                    if (array_key_exists('stock_quantity', $clean_fields) && method_exists($wc_prod, 'set_stock_quantity')) {
                        if (method_exists($wc_prod, 'set_manage_stock')) {
                            $wc_prod->set_manage_stock(true);
                        }
                        $wc_prod->set_stock_quantity((int) $clean_fields['stock_quantity']);
                    }
                    if (array_key_exists('stock_status', $clean_fields) && method_exists($wc_prod, 'set_stock_status')) {
                        $wc_prod->set_stock_status((string) $clean_fields['stock_status']);
                    }
                    if (array_key_exists('status', $clean_fields) && method_exists($wc_prod, 'set_status')) {
                        $wc_prod->set_status((string) $clean_fields['status']);
                    }
                    $wc_prod->save();
                }
            } else {
                $postarr = ['ID' => $product_id];
                if (array_key_exists('name', $clean_fields)) {
                    $postarr['post_title'] = (string) $clean_fields['name'];
                }
                if (array_key_exists('slug', $clean_fields)) {
                    $postarr['post_name'] = sanitize_title((string) $clean_fields['slug']);
                }
                if (array_key_exists('description', $clean_fields)) {
                    $postarr['post_content'] = (string) $clean_fields['description'];
                }
                if (array_key_exists('short_description', $clean_fields)) {
                    $postarr['post_excerpt'] = (string) $clean_fields['short_description'];
                }
                if (array_key_exists('status', $clean_fields)) {
                    $postarr['post_status'] = (string) $clean_fields['status'];
                }
                if (count($postarr) > 1) {
                    wp_update_post($postarr, true);
                }
                if (array_key_exists('regular_price', $clean_fields)) {
                    update_post_meta($product_id, '_regular_price', (string) $clean_fields['regular_price']);
                }
                if (array_key_exists('sale_price', $clean_fields)) {
                    update_post_meta($product_id, '_sale_price', (string) $clean_fields['sale_price']);
                }
                if (array_key_exists('stock_quantity', $clean_fields)) {
                    update_post_meta($product_id, '_manage_stock', 'yes');
                    update_post_meta($product_id, '_stock', (string) $clean_fields['stock_quantity']);
                }
                if (array_key_exists('stock_status', $clean_fields)) {
                    update_post_meta($product_id, '_stock_status', (string) $clean_fields['stock_status']);
                }
            }

            if (function_exists('clean_post_cache')) {
                clean_post_cache($product_id);
            }
            $after = self::read_product_snapshot($product_id) ?? $before;
            $after_sha = self::compute_product_fields_sha256($after, $field_keys);

            $preserve_keys = is_array($params['preserve_fields'] ?? null) ? $params['preserve_fields'] : [];
            $preserved_out = [];
            foreach ($preserve_keys as $pk) {
                $pks = (string) $pk;
                if (array_key_exists($pks, $after)) {
                    $preserved_out[$pks] = $after[$pks];
                }
            }

            $resp_payload = [
                'ok'                     => true,
                'operation_id'           => $operation_id,
                'product_id'             => $product_id,
                'before_fields_sha256'   => $actual_before_sha,
                'after_fields_sha256'    => $after_sha,
                'before'                 => $before,
                'product'                => $after,
                'preserved_fields'       => $preserved_out,
                'idempotent_replay'      => false,
            ];
            $op_json = wp_json_encode([
                'req_digest' => $req_digest,
                'response'   => $resp_payload,
            ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if (is_string($op_json)) {
                @file_put_contents($op_path, $op_json, LOCK_EX);
                @chmod($op_path, 0600);
            }
            Azom_Ops_Bridge_Snapshots::prune_snapshots();
            return new WP_REST_Response($resp_payload, 200);
        } finally {
            if ($lock_acquired) {
                Azom_Ops_Bridge_Snapshots::release_apply_lock();
            }
        }
    }

    public static function resolve_order_confirmation_template(
        string $theme_dir,
        bool $is_block_theme,
        string $parent_theme_dir = ''
    ): array {
        $block_rel = 'templates/order-confirmation.html';
        $classic_rel = 'woocommerce/checkout/thankyou.php';
        $dirs = [];
        $clean_child = rtrim(str_replace('\\', '/', $theme_dir), '/');
        $clean_parent = rtrim(str_replace('\\', '/', $parent_theme_dir), '/');
        if ($clean_child !== '') {
            $dirs['child'] = $clean_child;
        }
        if ($clean_parent !== '' && $clean_parent !== $clean_child) {
            $dirs['parent'] = $clean_parent;
        }

        $candidates = [];
        $block_hit = null;
        $classic_hit = null;
        foreach ($dirs as $origin => $base_dir) {
            $block_abs = $base_dir . '/' . $block_rel;
            if ($block_hit === null && is_file($block_abs) && !is_link($block_abs)) {
                $block_hit = ['rel' => $block_rel, 'abs' => $block_abs, 'origin' => $origin];
                if (!in_array($block_rel, $candidates, true)) {
                    $candidates[] = $block_rel;
                }
            }
            $classic_abs = $base_dir . '/' . $classic_rel;
            if ($classic_hit === null && is_file($classic_abs) && !is_link($classic_abs)) {
                $classic_hit = ['rel' => $classic_rel, 'abs' => $classic_abs, 'origin' => $origin];
                if (!in_array($classic_rel, $candidates, true)) {
                    $candidates[] = $classic_rel;
                }
            }
        }

        $selected = 'default_woocommerce';
        $kind = 'builtin_fallback';
        $source_theme = 'builtin';
        $resolved_abs_path = '';
        if ($is_block_theme) {
            if ($block_hit !== null) {
                $selected = $block_hit['rel'];
                $kind = 'block';
                $source_theme = $block_hit['origin'];
                $resolved_abs_path = $block_hit['abs'];
            } elseif ($classic_hit !== null) {
                $selected = $classic_hit['rel'];
                $kind = 'classic';
                $source_theme = $classic_hit['origin'];
                $resolved_abs_path = $classic_hit['abs'];
            }
        } else {
            if ($classic_hit !== null) {
                $selected = $classic_hit['rel'];
                $kind = 'classic';
                $source_theme = $classic_hit['origin'];
                $resolved_abs_path = $classic_hit['abs'];
            } elseif ($block_hit !== null) {
                $selected = $block_hit['rel'];
                $kind = 'block';
                $source_theme = $block_hit['origin'];
                $resolved_abs_path = $block_hit['abs'];
            }
        }
        return [
            'relative_path'                => $selected,
            'template_kind'                => $kind,
            'source_theme'                 => $source_theme,
            'resolved_abs_path'            => $resolved_abs_path,
            'candidates_present'           => $candidates,
            'both_templates_present'       => ($block_hit !== null && $classic_hit !== null),
            'is_block_theme'               => $is_block_theme,
            'requires_staging_block_check' => ($kind === 'block'),
        ];
    }

    private static function safe_wp_insert_post_id(array $args): int {
        if (!function_exists('wp_insert_post')) {
            return 0;
        }
        $res = wp_insert_post($args, true);
        if (function_exists('is_wp_error') && is_wp_error($res)) {
            return 0;
        }
        if (is_object($res)) {
            return 0;
        }
        $pid = (int) $res;
        return $pid > 0 ? $pid : 0;
    }

    private static function synthetic_post_owned_by_run(int $post_id, string $run_tag): bool {
        if ($post_id <= 0 || $run_tag === '' || !function_exists('get_post_meta')) {
            return false;
        }
        $flag = (string) get_post_meta($post_id, '_azom_synthetic_fixture', true);
        if ($flag !== '1') {
            return false;
        }
        $tag = (string) get_post_meta($post_id, '_azom_synth_run_tag', true);
        if ($tag !== '') {
            return hash_equals($tag, $run_tag);
        }
        $post = function_exists('get_post') ? get_post($post_id) : null;
        $title = is_object($post) && isset($post->post_title) ? (string) $post->post_title : '';
        return $title !== '' && strpos($title, $run_tag) !== false;
    }

    private static function build_synthetic_order_facade(
        int $order_id,
        string $short_status,
        string $order_key,
        string $total,
        int $customer_id,
        array $product_ctx
    ): object {
        return new class($order_id, $short_status, $order_key, $total, $customer_id, $product_ctx) {
            private int $id;
            private string $status;
            private string $key;
            private string $total;
            private int $customer_id;
            private array $product;
            public function __construct(int $id, string $status, string $key, string $total, int $customer_id, array $product) {
                $this->id = $id;
                $this->status = $status;
                $this->key = $key;
                $this->total = $total;
                $this->customer_id = $customer_id;
                $this->product = $product;
            }
            public function get_id(): int { return $this->id; }
            public function get_order_number(): string { return (string) $this->id; }
            public function get_status(): string { return $this->status; }
            public function has_status($status): bool {
                $list = is_array($status) ? $status : [(string) $status];
                return in_array($this->status, array_map('strval', $list), true);
            }
            public function get_order_key(): string { return $this->key; }
            public function get_total(): string { return $this->total; }
            public function get_formatted_order_total(): string { return $this->total . ' ' . $this->get_currency(); }
            public function get_currency(): string { return (string) ($this->product['currency'] ?? 'NOK'); }
            public function get_customer_id(): int { return $this->customer_id; }
            public function get_user_id(): int { return $this->customer_id; }
            public function get_view_order_url(): string { return '/my-account/view-order/' . $this->id . '/'; }
            public function get_checkout_payment_url(): string { return '/checkout/order-pay/' . $this->id . '/?key=' . rawurlencode($this->key); }
            public function get_items($types = 'line_item'): array {
                unset($types);
                return [(string) ($this->product['sku'] ?? 'SYNTH') => (object) $this->product];
            }
            public function get_meta(string $k, bool $single = true) {
                return function_exists('get_post_meta') ? get_post_meta($this->id, $k, $single) : '';
            }
            public function needs_payment(): bool { return in_array($this->status, ['pending', 'failed'], true); }
        };
    }

    private static function build_ephemeral_wc_session(): object {
        if (class_exists('WC_Session')) {
            return new class extends \WC_Session {
                public $reload_checkout = false;
                public function has_session(): bool { return false; }
                public function save_data(): void {}
                public function destroy_session(): void {}
                public function set_customer_session_cookie($set): void {}
                public function forget_session(): void {}
            };
        }
        return new class {
            public $reload_checkout = false;
            private $_data = [];
            private $_customer_id = '';
            public function init(): void {}
            public function cleanup_sessions(): void {}
            public function has_session(): bool { return false; }
            public function save_data(): void {}
            public function destroy_session(): void {}
            public function set_customer_session_cookie($set): void {}
            public function forget_session(): void {}
            public function get_customer_id(): string { return (string) $this->_customer_id; }
            public function get($key, $default_value = null) {
                $k = function_exists('sanitize_key') ? sanitize_key((string) $key) : strtolower((string) $key);
                return array_key_exists($k, $this->_data) ? $this->_data[$k] : $default_value;
            }
            public function set($key, $value): void {
                $k = function_exists('sanitize_key') ? sanitize_key((string) $key) : strtolower((string) $key);
                if ($value === null) {
                    unset($this->_data[$k]);
                    return;
                }
                $this->_data[$k] = $value;
            }
            public function __get($key) { return $this->get($key); }
            public function __set($key, $value): void { $this->set($key, $value); }
            public function __isset($key): bool {
                $k = function_exists('sanitize_key') ? sanitize_key((string) $key) : strtolower((string) $key);
                return isset($this->_data[$k]);
            }
            public function __unset($key): void {
                $k = function_exists('sanitize_key') ? sanitize_key((string) $key) : strtolower((string) $key);
                unset($this->_data[$k]);
            }
        };
    }

    private static function render_synthetic_order_confirmation(
        array $tpl_info,
        int $order_id,
        ?object $wc_order,
        string $scenario,
        string $short_status,
        string $order_key,
        int $expected_customer_id,
        array $product_ctx
    ): array {
        $had_key = array_key_exists('key', $_GET);
        $prev_key = $_GET['key'] ?? null;
        $prev_uid = function_exists('get_current_user_id') ? (int) get_current_user_id() : 0;
        if (function_exists('wp_set_current_user')) {
            wp_set_current_user($scenario === 'logged_in_customer' ? $expected_customer_id : 0);
        }
        $during_uid = function_exists('get_current_user_id') ? (int) get_current_user_id() : 0;
        $supplied_key = ($scenario === 'invalid_order_key') ? 'wc_order_invalid_probe_000' : $order_key;
        $_GET['key'] = $supplied_key;

        $key_verified = (
            $order_id > 0
            && $order_key !== ''
            && $supplied_key !== ''
            && function_exists('hash_equals')
            ? hash_equals($order_key, $supplied_key)
            : ($order_id > 0 && $order_key !== '' && $supplied_key === $order_key)
        );

        $order = null;
        if ($order_id > 0) {
            if ($wc_order !== null) {
                $order = $wc_order;
            } elseif (function_exists('wc_get_order')) {
                $loaded = wc_get_order($order_id);
                if (is_object($loaded)) {
                    $order = $loaded;
                }
            }
            if ($order === null) {
                $order = self::build_synthetic_order_facade(
                    $order_id,
                    $short_status,
                    $order_key,
                    '1490.00',
                    $expected_customer_id,
                    $product_ctx
                );
            }
        }

        $before_ty_fired = 0;
        $before_ty_tracker = static function () use (&$before_ty_fired): void {
            $before_ty_fired++;
        };
        $ty_fired = 0;
        $ty_tracker = static function () use (&$ty_fired): void {
            $ty_fired++;
        };
        if (function_exists('add_action')) {
            add_action('woocommerce_before_thankyou', $before_ty_tracker, 999, 1);
            add_action('woocommerce_thankyou', $ty_tracker, 999, 1);
        }

        $wc_obj = (function_exists('WC') && is_object(WC())) ? WC() : null;
        $injected_wc_session = false;
        $prev_wc_session = null;
        if ($wc_obj !== null && property_exists($wc_obj, 'session') && $wc_obj->session === null) {
            $prev_wc_session = $wc_obj->session;
            $wc_obj->session = self::build_ephemeral_wc_session();
            $injected_wc_session = true;
        }

        $php_errors = [];
        $html = '';
        $render_source = 'synthetic_fallback';
        $installed_render = false;
        $base_ob = ob_get_level();
        ob_start();
        try {
            $tpl_kind = (string) ($tpl_info['template_kind'] ?? 'builtin_fallback');
            $abs_path = (string) ($tpl_info['resolved_abs_path'] ?? '');
            if ($tpl_kind === 'classic' && $abs_path !== '' && is_file($abs_path) && !is_link($abs_path)) {
                $render_source = 'installed_classic_template';
                $installed_render = true;
                include $abs_path;
                if ($before_ty_fired === 0 && function_exists('do_action') && $order_id > 0 && $key_verified) {
                    do_action('woocommerce_before_thankyou', $order_id);
                }
                if ($ty_fired === 0 && function_exists('do_action') && $order_id > 0 && $key_verified) {
                    do_action('woocommerce_thankyou', $order_id);
                }
            } elseif ($tpl_kind === 'block' && $abs_path !== '' && is_file($abs_path) && !is_link($abs_path)) {
                $raw_block = (string) file_get_contents($abs_path);
                $rendered_block = function_exists('do_blocks') ? (string) do_blocks($raw_block) : '';
                $did_real_blocks = (
                    $rendered_block !== ''
                    && $rendered_block !== $raw_block
                    && strpos($rendered_block, '<!-- wp:') === false
                );
                if ($did_real_blocks) {
                    $render_source = 'installed_block_template';
                    $installed_render = true;
                } else {
                    // Block template probe when do_blocks is absent or left unresolved blocks:
                    // keep synthetic fail-closed flag so unresolved blocks cannot claim verified.
                    $render_source = 'synthetic_block_probe';
                    $installed_render = false;
                }
                if ($order_id <= 0) {
                    echo '<div class="woocommerce-order woocommerce-notice woocommerce-notice--info">Order hittades inte.</div>';
                } elseif (!$key_verified) {
                    echo '<div class="woocommerce-order woocommerce-notice woocommerce-notice--error">Ogiltig ordernyckel.</div>';
                } else {
                    if (function_exists('do_action')) {
                        do_action('woocommerce_before_thankyou', $order_id);
                    }
                    echo '<div class="woocommerce-order azom-block-confirmation" data-order-id="' . $order_id . '">';
                    echo $did_real_blocks ? $rendered_block : $raw_block;
                    if (!$did_real_blocks) {
                        echo '<span class="azom-synth-total">1490.00</span>';
                    }
                    echo '</div>';
                    if (function_exists('do_action')) {
                        do_action('woocommerce_thankyou', $order_id);
                    }
                }
            } else {
                $woo_core_tpl = '';
                if (function_exists('WC') && is_object(WC()) && method_exists(WC(), 'plugin_path')) {
                    $cand_core = rtrim((string) WC()->plugin_path(), '/\\') . '/templates/checkout/thankyou.php';
                    if (is_file($cand_core) && !is_link($cand_core)) {
                        $woo_core_tpl = $cand_core;
                    }
                }
                if ($woo_core_tpl !== '') {
                    $render_source = 'installed_woo_core_template';
                    $installed_render = true;
                    if (!$key_verified) {
                        $order = false;
                    }
                    include $woo_core_tpl;
                    if ($before_ty_fired === 0 && function_exists('do_action') && $order_id > 0 && $key_verified) {
                        do_action('woocommerce_before_thankyou', $order_id);
                    }
                    if ($ty_fired === 0 && function_exists('do_action') && $order_id > 0 && $key_verified) {
                        do_action('woocommerce_thankyou', $order_id);
                    }
                } else {
                    if ($order_id <= 0) {
                        echo '<div class="woocommerce-order woocommerce-notice woocommerce-notice--info">Din beställning hittades inte (saknad order).</div>';
                    } elseif (!$key_verified) {
                        echo '<div class="woocommerce-order woocommerce-notice woocommerce-notice--error">Ogiltig ordernyckel — orderinformation visas inte.</div>';
                    } else {
                        if (function_exists('do_action')) {
                            do_action('woocommerce_before_thankyou', $order_id);
                        }
                        $esc_sku = htmlspecialchars((string) ($product_ctx['sku'] ?? 'SYNTH'), ENT_QUOTES, 'UTF-8');
                        $esc_title = htmlspecialchars((string) ($product_ctx['title'] ?? 'Staging Probe Product'), ENT_QUOTES, 'UTF-8');
                        echo '<div class="woocommerce-order azom-ty-confirmation" data-order-id="' . $order_id . '" data-status="' . htmlspecialchars($short_status, ENT_QUOTES, 'UTF-8') . '">';
                        if ($short_status === 'failed') {
                            echo '<p class="woocommerce-notice woocommerce-notice--error woocommerce-thankyou-order-failed">Misslyckad betalning — <a class="button pay" href="#pay">Betala igen (retry payment)</a></p>';
                        } elseif ($short_status === 'pending') {
                            echo '<p class="woocommerce-notice">Väntar på betalning (pending_payment).</p>';
                        } else {
                            echo '<p class="woocommerce-notice woocommerce-thankyou-order-received">Tack för din beställning! Order #' . $order_id . '</p>';
                        }
                        echo '<ul class="woocommerce-order-overview"><li>Totalt: <strong>1490.00</strong></li><li>SKU: ' . $esc_sku . ' — ' . $esc_title . '</li></ul>';
                        echo '</div>';
                        if (function_exists('do_action')) {
                            do_action('woocommerce_thankyou', $order_id);
                        }
                    }
                }
            }
            $html = (string) ob_get_contents();
        } catch (\Throwable $e) {
            $php_errors[] = get_class($e) . ': ' . $e->getMessage();
        } finally {
            while (ob_get_level() > $base_ob) {
                ob_end_clean();
            }
            if ($injected_wc_session && $wc_obj !== null) {
                $wc_obj->session = $prev_wc_session;
            }
            if ($had_key) {
                $_GET['key'] = $prev_key;
            } else {
                unset($_GET['key']);
            }
            if (function_exists('wp_set_current_user')) {
                wp_set_current_user($prev_uid);
            }
            if (function_exists('remove_action')) {
                remove_action('woocommerce_before_thankyou', $before_ty_tracker, 999);
                remove_action('woocommerce_thankyou', $ty_tracker, 999);
            }
        }

        return [
            'html'                 => $html,
            'rendered_bytes'       => strlen($html),
            'php_errors'           => $php_errors,
            'key_verified'         => $key_verified,
            'thankyou_hook_calls'  => $ty_fired,
            'customer_id_observed' => $during_uid,
            'customer_id_expected' => $expected_customer_id,
            'render_source'        => $render_source,
            'installed_render'     => $installed_render,
        ];
    }

    public static function handle_staging_order_confirmation_test(WP_REST_Request $request): WP_REST_Response {
        $safety = self::build_staging_safety_payload();
        if (empty($safety['safe_for_staging_deploy'])) {
            $reasons = isset($safety['blocking_reasons']) && is_array($safety['blocking_reasons'])
                ? $safety['blocking_reasons']
                : ['not_staging_environment'];
            $primary_code = in_array('not_staging_environment', $reasons, true) ? 'not_staging_environment' : 'staging_unsafe';
            return self::error_response(
                $primary_code,
                'Synthetic WooCommerce order-confirmation tests are strictly refused outside a safe staging mirror.',
                403,
                false,
                ['blocking_reasons' => $reasons]
            );
        }

        $params = $request->get_json_params();
        if (!is_array($params)) {
            $raw = (string) $request->get_body();
            $decoded = json_decode($raw, true);
            $params = is_array($decoded) ? $decoded : [];
        }

        $mandatory = [
            'paid_order',
            'pending_payment',
            'failed_payment',
            'guest_order',
            'logged_in_customer',
            'invalid_order_key',
            'missing_order',
            'reload_idempotency',
            'mobile_layout',
        ];
        $req_scenarios = is_array($params['scenarios'] ?? null) && !empty($params['scenarios'])
            ? array_values(array_unique(array_map('strval', $params['scenarios'])))
            : $mandatory;
        $requested_work_sha256 = strtolower(trim((string) ($params['work_sha256'] ?? '')));
        if ($requested_work_sha256 !== '' && !preg_match('/^[0-9a-f]{64}$/', $requested_work_sha256)) {
            $requested_work_sha256 = '';
        }
        $run_id = 'stgoc-' . bin2hex(random_bytes(8));

        $theme_dir = '';
        $parent_theme_dir = '';
        $theme_slug = '';
        if (function_exists('get_theme_root') && function_exists('get_stylesheet')) {
            $theme_root = rtrim(get_theme_root(), '/\\');
            $theme_slug = (string) get_stylesheet();
            $theme_dir = $theme_root . '/' . $theme_slug;
            if (function_exists('get_template')) {
                $parent_slug = (string) get_template();
                if ($parent_slug !== '' && $parent_slug !== $theme_slug) {
                    $parent_theme_dir = $theme_root . '/' . $parent_slug;
                }
            }
        }
        $is_block = function_exists('wp_is_block_theme') ? (bool) wp_is_block_theme() : false;
        $tpl_info = self::resolve_order_confirmation_template($theme_dir, $is_block, $parent_theme_dir);

        $installed_files = [];
        if ($theme_dir !== '' && is_dir($theme_dir) && !is_link($theme_dir)) {
            $collected = Azom_Ops_Bridge_Snapshots::collect_component_files(
                $theme_dir,
                self::MAX_MANIFEST_DEPTH,
                self::MAX_MANIFEST_FILES,
                true,
                ['cache']
            );
            foreach (($collected['files'] ?? []) as $item) {
                $full = (string) ($item['full'] ?? '');
                $rel  = ltrim(str_replace('\\', '/', (string) ($item['rel'] ?? '')), '/');
                if ($full === '' || $rel === '' || is_link($full) || !is_file($full)) {
                    continue;
                }
                $sz = @filesize($full);
                if ($sz === false || $sz > self::MAX_MANIFEST_FILE_BYTES) {
                    continue;
                }
                $fsha = @hash_file('sha256', $full);
                if (is_string($fsha) && $fsha !== '') {
                    $installed_files[$rel] = strtolower($fsha);
                }
            }
        }
        $tpl_abs = (string) ($tpl_info['resolved_abs_path'] ?? '');
        $tpl_rel = ltrim(str_replace('\\', '/', (string) ($tpl_info['relative_path'] ?? '')), '/');
        $installed_template_sha256 = '';
        if ($tpl_abs !== '' && is_file($tpl_abs) && !is_link($tpl_abs)) {
            $tsha = @hash_file('sha256', $tpl_abs);
            if (is_string($tsha) && $tsha !== '') {
                $installed_template_sha256 = strtolower($tsha);
                if ($tpl_rel !== '' && !isset($installed_files[$tpl_rel])) {
                    $installed_files[$tpl_rel] = $installed_template_sha256;
                }
            }
        }
        ksort($installed_files, SORT_STRING);
        $tree_parts = [];
        foreach ($installed_files as $ik => $iv) {
            $tree_parts[] = $ik . ':' . $iv;
        }
        $installed_tree_sha256 = !empty($tree_parts) ? hash('sha256', implode("\n", $tree_parts)) : '';

        $expected_files_raw = is_array($params['expected_files'] ?? null) ? $params['expected_files'] : [];
        $expected_files = [];
        foreach ($expected_files_raw as $ek => $ev) {
            $norm_k = ltrim(str_replace('\\', '/', trim((string) $ek)), '/');
            $norm_v = strtolower(trim((string) $ev));
            if ($norm_k !== '' && preg_match('/^[0-9a-f]{64}$/', $norm_v)) {
                $expected_files[$norm_k] = $norm_v;
            }
        }
        $manifest_mismatches = [];
        $installed_manifest_matched = true;
        if (!empty($expected_files)) {
            foreach ($expected_files as $ek => $ev) {
                $cand_key = $ek;
                if ($theme_slug !== '') {
                    foreach (['theme/' . $theme_slug . '/', 'themes/' . $theme_slug . '/'] as $t_pref) {
                        if (substr($cand_key, 0, strlen($t_pref)) === $t_pref) {
                            $cand_key = substr($cand_key, strlen($t_pref));
                            break;
                        }
                    }
                }
                $got_sha = $installed_files[$cand_key] ?? ($installed_files[$ek] ?? '');
                if ($got_sha === '' || !hash_equals((string) $got_sha, (string) $ev)) {
                    $manifest_mismatches[] = $ek;
                }
            }
            $installed_manifest_matched = empty($manifest_mismatches);
        }

        $created_ids = [];
        $created_wc_orders = [];
        $deleted_ids = [];
        $run_tag = 'azom_synth_' . bin2hex(random_bytes(4));
        $blocked_mail_attempts = 0;
        $blocked_webhook_attempts = 0;
        $mail_blocker = static function () use (&$blocked_mail_attempts): bool {
            $blocked_mail_attempts++;
            return true;
        };
        $wc_mail_blocker = static function () use ($mail_blocker) {
            return $mail_blocker;
        };
        $webhook_blocker = static function () use (&$blocked_webhook_attempts): bool {
            $blocked_webhook_attempts++;
            return false;
        };
        if (function_exists('add_filter')) {
            add_filter('pre_wp_mail', $mail_blocker, 999);
            add_filter('woocommerce_mail_callback', $wc_mail_blocker, 999);
            add_filter('woocommerce_webhook_should_deliver', $webhook_blocker, 999);
        }

        // Sweep stale synthetic fixture orphans from prior interrupted staging runs.
        // Only fixtures older than 1h with an explicit synthetic title are swept,
        // and never fixtures owned by this run, to avoid deleting a concurrent run.
        if (function_exists('get_posts')) {
            $stale_posts = get_posts([
                'post_type'      => ['shop_order', 'product'],
                'post_status'    => 'any',
                'posts_per_page' => 50,
                'meta_key'       => '_azom_synthetic_fixture',
                'meta_value'     => '1',
            ]);
            foreach ($stale_posts as $sp) {
                $sp_id = is_object($sp) && isset($sp->ID) ? (int) $sp->ID : 0;
                if ($sp_id <= 0) {
                    continue;
                }
                $sp_title = is_object($sp) && isset($sp->post_title) ? (string) $sp->post_title : '';
                if (strpos($sp_title, $run_tag) !== false) {
                    continue;
                }
                if (stripos($sp_title, 'azom synthetic') === false && stripos($sp_title, 'synth') === false) {
                    continue;
                }
                $sp_date = is_object($sp) && isset($sp->post_date_gmt) ? strtotime((string) $sp->post_date_gmt) : 0;
                if ($sp_date > 0 && (time() - (int) $sp_date) < 3600) {
                    continue;
                }
                if (function_exists('wp_delete_post')) {
                    wp_delete_post($sp_id, true);
                } else {
                    wp_trash_post($sp_id);
                }
            }
        }

        $scenario_results = [];
        $failed_scenarios = [];
        try {
            $synth_sku = 'SYNTH-' . strtoupper($run_tag);
            $synth_title = 'Azom Synthetic Staging Probe Product (' . $run_tag . ')';
            $synth_pid = self::safe_wp_insert_post_id([
                'post_type'    => 'product',
                'post_status'  => 'private',
                'post_title'   => $synth_title,
                'post_name'    => 'azom-synth-probe-' . strtolower($run_tag),
                'post_content' => 'Synthetic staging verification product',
            ]);
            if ($synth_pid > 0) {
                $created_ids[] = $synth_pid;
                update_post_meta($synth_pid, '_azom_synthetic_fixture', '1');
                update_post_meta($synth_pid, '_azom_synth_run_tag', $run_tag);
                update_post_meta($synth_pid, '_regular_price', '1490');
                update_post_meta($synth_pid, '_sku', $synth_sku);
            }
            $product_ctx = [
                'product_id' => $synth_pid,
                'sku'        => $synth_sku,
                'title'      => $synth_title,
                'currency'   => function_exists('get_woocommerce_currency') ? (string) get_woocommerce_currency() : 'NOK',
                'total'      => '1490.00',
            ];

            foreach ($req_scenarios as $sc) {
                if (!in_array($sc, $mandatory, true)) {
                    $failed_scenarios[] = $sc;
                    $scenario_results[$sc] = ['ok' => false, 'reason' => 'unknown_scenario'];
                    continue;
                }
                if ($sc === 'missing_order') {
                    $miss_render = self::render_synthetic_order_confirmation(
                        $tpl_info,
                        0,
                        null,
                        'missing_order',
                        'none',
                        '',
                        0,
                        $product_ctx
                    );
                    $miss_html = (string) $miss_render['html'];
                    $miss_fatal = preg_match('/\b(?:Fatal error|Uncaught\s+(?:Error|Exception))\b/i', $miss_html) === 1;
                    $miss_installed = !empty($miss_render['installed_render']);
                    $miss_safe = empty($miss_render['php_errors'])
                        && !$miss_fatal
                        && $miss_render['rendered_bytes'] > 0
                        && $miss_installed
                        && strpos($miss_html, $synth_sku) === false
                        && strpos($miss_html, '1490.00') === false;
                    $entry = [
                        'ok'                => $miss_safe,
                        'observed'          => $miss_installed,
                        'order_id'          => 0,
                        'status'            => 'not_found',
                        'user_safe_message' => $miss_safe,
                        'rendered_bytes'    => $miss_render['rendered_bytes'],
                        'php_errors'        => $miss_render['php_errors'],
                        'render_source'     => (string) ($miss_render['render_source'] ?? ''),
                    ];
                    if (!$miss_safe) {
                        $entry['reason'] = !empty($miss_render['php_errors'])
                            ? 'php_runtime_error'
                            : (!$miss_installed ? 'missing_order_not_installed_render' : 'missing_order_unsafe_output');
                        $failed_scenarios[] = $sc;
                    }
                    $scenario_results[$sc] = $entry;
                    continue;
                }

                $order_status = 'wc-processing';
                $wc_short_status = 'processing';
                if ($sc === 'pending_payment') {
                    $order_status = 'wc-pending';
                    $wc_short_status = 'pending';
                } elseif ($sc === 'failed_payment') {
                    $order_status = 'wc-failed';
                    $wc_short_status = 'failed';
                }
                $expected_customer_id = ($sc === 'logged_in_customer') ? 1 : 0;
                $expected_order_key = 'wc_order_synth_' . $run_tag . '_' . $sc;
                $synth_oid = 0;
                $wc_order = null;
                if (function_exists('wc_create_order')) {
                    $created_wc = wc_create_order(['status' => $wc_short_status]);
                    if (is_object($created_wc) && !is_wp_error($created_wc) && method_exists($created_wc, 'get_id')) {
                        if (method_exists($created_wc, 'set_customer_id')) {
                            $created_wc->set_customer_id($expected_customer_id);
                        }
                        if ($synth_pid > 0 && function_exists('wc_get_product') && method_exists($created_wc, 'add_product')) {
                            $wc_prod = wc_get_product($synth_pid);
                            if (is_object($wc_prod)) {
                                $created_wc->add_product($wc_prod, 1);
                            }
                        }
                        if (method_exists($created_wc, 'set_total')) {
                            $created_wc->set_total('1490.00');
                        }
                        if (method_exists($created_wc, 'set_order_key')) {
                            $created_wc->set_order_key($expected_order_key);
                        }
                        if (method_exists($created_wc, 'update_meta_data')) {
                            $created_wc->update_meta_data('_azom_synthetic_fixture', '1');
                            $created_wc->update_meta_data('_azom_synth_run_tag', $run_tag);
                            $created_wc->update_meta_data('_azom_synth_product_id', (string) $synth_pid);
                            $created_wc->update_meta_data('_azom_synth_sku', $synth_sku);
                        }
                        if (method_exists($created_wc, 'save')) {
                            $created_wc->save();
                        }
                        $synth_oid = (int) $created_wc->get_id();
                        if ($synth_oid > 0) {
                            $wc_order = $created_wc;
                            $created_wc_orders[$synth_oid] = $created_wc;
                        }
                    }
                }
                if ($synth_oid <= 0) {
                    $synth_oid = self::safe_wp_insert_post_id([
                        'post_type'    => 'shop_order',
                        'post_status'  => $order_status,
                        'post_title'   => 'Azom Synthetic Order ' . $sc . ' (' . $run_tag . ')',
                        'post_name'    => 'azom-synth-order-' . $sc . '-' . strtolower($run_tag),
                        'post_content' => '',
                    ]);
                }
                if ($synth_oid <= 0) {
                    $failed_scenarios[] = $sc;
                    $scenario_results[$sc] = ['ok' => false, 'observed' => false, 'reason' => 'synthetic_order_create_failed'];
                    continue;
                }
                $created_ids[] = $synth_oid;
                update_post_meta($synth_oid, '_azom_synthetic_fixture', '1');
                update_post_meta($synth_oid, '_azom_synth_run_tag', $run_tag);
                update_post_meta($synth_oid, '_azom_synth_product_id', (string) $synth_pid);
                update_post_meta($synth_oid, '_azom_synth_sku', $synth_sku);
                update_post_meta($synth_oid, '_order_key', $expected_order_key);
                update_post_meta($synth_oid, '_order_total', '1490.00');
                update_post_meta($synth_oid, '_customer_user', (string) $expected_customer_id);

                $render = self::render_synthetic_order_confirmation(
                    $tpl_info,
                    $synth_oid,
                    $wc_order,
                    $sc,
                    $wc_short_status,
                    $expected_order_key,
                    $expected_customer_id,
                    $product_ctx
                );
                $html = (string) $render['html'];
                $has_php_err = !empty($render['php_errors']);
                $has_fatal_txt = preg_match('/\b(?:Fatal error|Uncaught\s+(?:Error|Exception))\b/i', $html) === 1;
                $installed_render = !empty($render['installed_render']);

                $entry = [
                    'ok'               => !$has_php_err && !$has_fatal_txt && ($render['rendered_bytes'] > 0) && $installed_render,
                    'observed'         => $installed_render,
                    'installed_render' => $installed_render,
                    'synthetic_id'     => $synth_oid,
                    'order_status'   => $order_status,
                    'template_used'  => $tpl_info['relative_path'],
                    'template_kind'  => $tpl_info['template_kind'],
                    'source_theme'   => $tpl_info['source_theme'],
                    'rendered_bytes' => $render['rendered_bytes'],
                    'php_errors'     => $render['php_errors'],
                    'render_source'  => (string) ($render['render_source'] ?? ''),
                ];
                if (!$installed_render && empty($entry['reason'])) {
                    $entry['reason'] = 'staging_render_not_installed_template';
                }

                if ($sc === 'invalid_order_key') {
                    $leaks_order = (
                        strpos($html, $expected_order_key) !== false
                        || strpos($html, '1490.00') !== false
                        || strpos($html, $synth_sku) !== false
                        || strpos($html, $synth_title) !== false
                    );
                    $entry['key_verified'] = (bool) $render['key_verified'];
                    $entry['leaks_protected_order'] = $leaks_order;
                    $entry['ok'] = !$has_php_err && !$has_fatal_txt && $installed_render && !$entry['key_verified'] && !$leaks_order;
                    if ($leaks_order) {
                        $entry['reason'] = 'invalid_order_key_leaked_order';
                    }
                } elseif ($sc === 'failed_payment') {
                    $retry_ok = preg_match('/failed|misslyck|fejl|retry|betal|pay/i', $html) === 1;
                    $entry['retry_payment_available'] = $retry_ok;
                    $entry['ok'] = $entry['ok'] && $retry_ok;
                    if (!$retry_ok && empty($entry['reason'])) {
                        $entry['reason'] = 'failed_payment_missing_retry_state';
                    }
                } elseif ($sc === 'guest_order') {
                    $entry['guest_mode'] = ($render['customer_id_observed'] === 0) && ($render['rendered_bytes'] > 0);
                    $entry['ok'] = $entry['ok'] && $entry['guest_mode'];
                } elseif ($sc === 'logged_in_customer') {
                    $entry['customer_bound'] = ($render['customer_id_observed'] === 1) && ($render['rendered_bytes'] > 0);
                    $entry['ok'] = $entry['ok'] && $entry['customer_bound'];
                } elseif ($sc === 'reload_idempotency') {
                    $second_render = self::render_synthetic_order_confirmation(
                        $tpl_info,
                        $synth_oid,
                        $wc_order,
                        $sc,
                        $wc_short_status,
                        $expected_order_key,
                        $expected_customer_id,
                        $product_ctx
                    );
                    $has_php_err2 = !empty($second_render['php_errors']);
                    $tracked_events = (int) get_post_meta($synth_oid, '_azom_ty_business_events', true);
                    $dup_event = ($tracked_events > 1);
                    $entry['duplicate_business_event'] = $dup_event;
                    $entry['ok'] = $entry['ok'] && !$has_php_err2 && ($second_render['rendered_bytes'] > 0) && !$dup_event;
                    if ($dup_event) {
                        $entry['reason'] = 'duplicate_business_event_on_reload';
                    }
                } elseif ($sc === 'mobile_layout') {
                    // HTML-only heuristic: this is NOT visual browser proof. A real
                    // viewport render (CDP/screenshot) is still required for overlap,
                    // clipping and responsive-grid verification.
                    $wide_fixed_px = preg_match('/\bwidth\s*:\s*(?:[4-9]\d{2}|[1-9]\d{3,})px/i', $html) === 1;
                    $min_width_px = preg_match('/\bmin-width\s*:\s*(?:[4-9]\d{2}|[1-9]\d{3,})px/i', $html) === 1;
                    $fixed_table = preg_match('/<table[^>]*\bwidth\s*=\s*["\']?(?:[4-9]\d{2}|[1-9]\d{3,})/i', $html) === 1;
                    $fixed_img = preg_match('/<img[^>]*\bwidth\s*=\s*["\']?(?:[4-9]\d{2}|[1-9]\d{3,})/i', $html) === 1;
                    $has_viewport = preg_match('/<meta[^>]*name\s*=\s*["\']viewport["\']/i', $html) === 1;
                    $heuristic_fail = $wide_fixed_px || $min_width_px || $fixed_table || $fixed_img;
                    $layout_usable = ($render['rendered_bytes'] > 0) && !$heuristic_fail;
                    $entry['viewport'] = '390x844';
                    $entry['layout_usable'] = $layout_usable;
                    $entry['verification_method'] = 'html_heuristic';
                    $entry['visual_verified'] = false;
                    $entry['viewport_meta_present'] = $has_viewport;
                    $entry['ok'] = $entry['ok'] && $layout_usable;
                    if (!$layout_usable && empty($entry['reason'])) {
                        if ($render['rendered_bytes'] <= 0) {
                            $entry['reason'] = 'empty_mobile_render';
                        } elseif ($wide_fixed_px || $min_width_px) {
                            $entry['reason'] = 'mobile_layout_fixed_width_overflow';
                        } elseif ($fixed_table) {
                            $entry['reason'] = 'mobile_layout_fixed_table_width';
                        } else {
                            $entry['reason'] = 'mobile_layout_fixed_image_width';
                        }
                    }
                }

                if ($has_php_err && empty($entry['reason'])) {
                    $entry['reason'] = 'php_runtime_error';
                } elseif ($has_fatal_txt && empty($entry['reason'])) {
                    $entry['reason'] = 'php_fatal_output';
                } elseif ($render['rendered_bytes'] <= 0 && empty($entry['reason'])) {
                    $entry['reason'] = 'empty_rendered_output';
                }

                if (!$entry['ok']) {
                    $failed_scenarios[] = $sc;
                }
                $scenario_results[$sc] = $entry;
            }
        } finally {
            foreach (array_reverse($created_ids) as $cid) {
                $cid_int = (int) $cid;
                if ($cid_int <= 0) {
                    continue;
                }
                if (!self::synthetic_post_owned_by_run($cid_int, $run_tag) && !isset($created_wc_orders[$cid_int])) {
                    continue;
                }
                if (isset($created_wc_orders[$cid_int]) && method_exists($created_wc_orders[$cid_int], 'delete')) {
                    $created_wc_orders[$cid_int]->delete(true);
                } elseif (function_exists('wp_delete_post')) {
                    wp_delete_post($cid_int, true);
                } else {
                    wp_trash_post($cid_int);
                }
                $deleted_ids[] = $cid_int;
            }
            if (function_exists('remove_filter')) {
                remove_filter('pre_wp_mail', $mail_blocker, 999);
                remove_filter('woocommerce_mail_callback', $wc_mail_blocker, 999);
                remove_filter('woocommerce_webhook_should_deliver', $webhook_blocker, 999);
            }
        }

        $orphans = 0;
        foreach ($created_ids as $cid) {
            $rem = get_post((int) $cid);
            if ($rem instanceof \WP_Post && $rem->post_status !== 'trash') {
                $orphans++;
                continue;
            }
            if (function_exists('wc_get_order')) {
                $wc_rem = wc_get_order((int) $cid);
                if (is_object($wc_rem) && (!method_exists($wc_rem, 'get_status') || $wc_rem->get_status() !== 'trash')) {
                    $orphans++;
                }
            }
        }
        $cleanup_ok = ($orphans === 0);
        $mail_blocked = (bool) ($safety['mail_sink_active'] ?? true) || function_exists('add_filter');
        $payments_blocked = array_key_exists('payments_blocked', $safety) ? (bool) $safety['payments_blocked'] : true;
        $all_observed = !empty($scenario_results);
        foreach ($scenario_results as $sc_entry) {
            if (!is_array($sc_entry) || empty($sc_entry['observed'])) {
                $all_observed = false;
                break;
            }
        }
        $all_ok = empty($failed_scenarios) && $cleanup_ok && $mail_blocked && $payments_blocked && $all_observed && $installed_manifest_matched;

        $used_woo_core_tpl = false;
        foreach ($scenario_results as $sc_entry) {
            if (is_array($sc_entry) && ($sc_entry['render_source'] ?? '') === 'installed_woo_core_template') {
                $used_woo_core_tpl = true;
                break;
            }
        }
        if ($used_woo_core_tpl && ($tpl_info['template_kind'] ?? '') === 'builtin_fallback') {
            $tpl_info['relative_path'] = 'woocommerce/templates/checkout/thankyou.php';
            $tpl_info['template_kind'] = 'classic';
            $tpl_info['source_theme'] = 'woocommerce_core';
            if ($installed_template_sha256 === '' && function_exists('WC') && is_object(WC()) && method_exists(WC(), 'plugin_path')) {
                $core_cand = rtrim((string) WC()->plugin_path(), '/\\') . '/templates/checkout/thankyou.php';
                if (is_file($core_cand) && !is_link($core_cand)) {
                    $csha = @hash_file('sha256', $core_cand);
                    if (is_string($csha) && $csha !== '') {
                        $installed_template_sha256 = strtolower($csha);
                    }
                }
            }
        }

        $resp_payload = [
            'ok'                         => $all_ok,
            'run_id'                     => $run_id,
            'observed_verification'      => $all_observed,
            'environment'                => (string) ($safety['wp_environment_type'] ?? 'staging'),
            'verdict'                    => $all_ok ? 'passed' : 'failed',
            'staging_verified'           => $all_ok,
            'work_sha256'                => $requested_work_sha256,
            'requested_work_sha256'      => $requested_work_sha256,
            'installed_template_sha256'  => $installed_template_sha256,
            'installed_tree_sha256'      => $installed_tree_sha256,
            'installed_files'            => $installed_files,
            'installed_manifest_matched' => $installed_manifest_matched,
            'manifest_mismatches'        => $manifest_mismatches,
            'mail_blocked'               => $mail_blocked,
            'payments_blocked'           => $payments_blocked,
            'blocked_mail_attempts'      => $blocked_mail_attempts,
            'blocked_webhook_attempts'   => $blocked_webhook_attempts,
            'active_template'            => $tpl_info['relative_path'],
            'template_kind'              => $tpl_info['template_kind'],
            'template_resolution'        => $tpl_info,
            'scenarios'                  => $scenario_results,
            'failed_scenarios'           => $failed_scenarios,
            'cleanup_verified'           => $cleanup_ok,
            'orphans_remaining'          => $orphans,
            'synthetic_ids_deleted'      => $deleted_ids,
        ];
        if (!$installed_manifest_matched) {
            $resp_payload['reason'] = 'installed_manifest_mismatch';
        }
        return new WP_REST_Response($resp_payload, $all_ok ? 200 : 422);
    }
}
