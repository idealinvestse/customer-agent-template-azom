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
}
