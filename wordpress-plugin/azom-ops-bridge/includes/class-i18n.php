<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_I18n {
    private const MAX_ELEMENTOR_PATCHES = 200;
    private const MAX_ELEMENTOR_BYTES = 524288;
    private const MAX_SITE_STRING_UPDATES = 200;
    private const MAX_CATALOG_BYTES = 524288;
    private const ALLOWED_LOCALES = ['da_DK', 'nb_NO', 'sv_SE'];
    private const ALLOWED_PACK_TYPES = ['core', 'plugin', 'theme'];
    private const ALLOWED_SITE_SCOPES = [
        'menus',
        'widgets',
        'theme_mods',
        'fse_templates',
        'woo_emails',
        'seo_globals',
        'woo_store_strings',
        'all',
    ];
    private const ALLOWED_CATALOG_SCOPES = ['loco_plugin', 'loco_theme', 'wp_plugin', 'wp_theme', 'theme', 'plugin'];
    private const ALLOWED_ELEMENTOR_POST_TYPES = ['page', 'post', 'product', 'elementor_library'];
    private const ELEMENTOR_HTML_KEYS = [
        'editor',
        'html',
        'tab_content',
        'alert_description',
        'description',
        'testimonial_content',
        'slide_description',
    ];
    private const ELEMENTOR_TEXT_KEYS = [
        'title',
        'title_text',
        'description_text',
        'text',
        'caption',
        'heading',
        'button_text',
        'prefix',
        'suffix',
        'placeholder',
        'label',
        'tab_title',
        'alert_title',
        'sub_title',
        'subtitle',
        'before_text',
        'highlighted_text',
        'after_text',
        'ribbon_title',
        'testimonial_name',
        'testimonial_job',
        'field_label',
        'accordion_title',
        'slide_heading',
    ];
    private const ALLOWED_WIDGET_OPTIONS = [
        'widget_text',
        'widget_block',
        'widget_custom_html',
        'widget_nav_menu',
    ];
    private const ALLOWED_WIDGET_FIELDS = ['title', 'text', 'content'];
    private const ALLOWED_WOO_EMAIL_KEYS = [
        'subject',
        'heading',
        'additional_content',
        'subject_paid',
        'subject_downloadable',
        'heading_downloadable',
    ];
    private const ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS = [
        'woocommerce_email_footer_text',
        'woocommerce_email_from_name',
    ];
    private const ALLOWED_WOO_STORE_OPTIONS = [
        'woocommerce_demo_store_notice',
        'woocommerce_checkout_privacy_policy_text',
        'woocommerce_registration_privacy_policy_text',
        'wapf_add_to_cart_text',
    ];
    private const ALLOWED_WC_FIELDS_OPTIONS = [
        'wc_fields_billing',
        'wc_fields_shipping',
        'wc_fields_additional',
    ];
    private const ALLOWED_FKCART_KEYS = [
        'cart_heading',
        'coupon_placeholder_text',
        'coupon_heading',
        'coupon_button_text',
        'saving_text',
        'shipping_tax_calculation_text',
        'reset_to_variations',
        'continue_shopping_text',
        'checkout_button_text',
        'empty_cart_heading',
        'empty_cart_description',
        'empty_cart_button_text',
        'upsell_heading',
        'reward_title',
        'reward_free_shipping_text',
        'reward_discount_text',
        'reward_free_gift_text',
        'reward_completed_text',
        'order_summary_heading',
        'subtotal_text',
        'shipping_text',
        'discount_text',
        'tax_text',
        'total_text',
    ];
    private const ALLOWED_SEO_GLOBAL_OPTIONS = [
        'wpseo_titles',
        'rank-math-options-titles',
    ];
    private const ALLOWED_AIOSEO_OPTIONS = [
        'aioseo_options',
        'aioseo_options_dynamic',
    ];
    private const ALLOWED_AIOSEO_BREADCRUMB_KEYS = [
        'homepageLabel',
        'breadcrumbPrefix',
        'archiveFormat',
        'searchResultFormat',
        'errorFormat404',
    ];
    private const ALLOWED_AIOSEO_SEARCH_KEYS = [
        'title',
        'metaDescription',
        'titleFormat',
        'descriptionFormat',
        'siteTitle',
    ];
    private const DENIED_THEME_MOD_FIRST_SEGMENTS = [
        'sidebars_widgets',
        'nav_menu_locations',
        'custom_css_post_id',
        'custom_logo',
        'background_image',
        'background_color',
        'header_textcolor',
        'background_preset',
        'background_position_x',
        'background_position_y',
        'background_size',
        'background_repeat',
        'background_attachment',
    ];
    private const DENIED_SEO_GLOBAL_KEY_RE = '/(?:noindex|disable|strip|hide|remove|schema|image|img|logo|icon|id|twitter|facebook|social|redirect|sitemap)/i';
    private const DENIED_SECRET_KEY_RE = '/(?:secret|token|key|pass|passwd|api|pixel|ga4|gtm|fbq|analytics|webhook|dsn|oauth|auth|private|license|licence|recipient|password|client_id|merchant)/i';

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
        return new WP_REST_Response(array_merge($extra, [
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ]), $status);
    }

    private static function canonical_sha256($data): string {
        $normalized = self::sort_recursive($data);
        $json = wp_json_encode($normalized, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        return is_string($json) ? hash('sha256', $json) : '';
    }

    private static function sort_recursive($val) {
        if (!is_array($val)) {
            return $val;
        }
        $is_list = array_keys($val) === range(0, count($val) - 1);
        if (!$is_list) {
            ksort($val, SORT_STRING);
        }
        foreach ($val as $k => $v) {
            $val[$k] = self::sort_recursive($v);
        }
        return $val;
    }

    private static function sanitize_html_value(string $raw): string {
        if (function_exists('wp_kses_post')) {
            return (string) wp_kses_post($raw);
        }
        $clean = str_replace("\0", '', $raw);
        $clean = (string) preg_replace('/<\?(?:php|=)?|\?>/i', '', $clean);
        $clean = (string) preg_replace('/<\s*\/?\s*script\b[^>]*>[\s\S]*?(?:<\s*\/\s*script\s*>)?/i', '', $clean);
        return $clean;
    }

    /**
     * Sanitize Gutenberg block HTML while preserving <!-- wp:... --> / <!-- /wp:... -->
     * comments verbatim and rejecting dangerous payloads inside block comment JSON.
     *
     * @return string|WP_Error
     */
    private static function sanitize_block_html_value(string $raw) {
        if (strpos($raw, "\0") !== false) {
            return new WP_Error('invalid_block_comment', 'Null byte refused in Gutenberg block content.');
        }
        $placeholders = [];
        $bad_comment = false;
        $idx = 0;
        $masked = preg_replace_callback(
            '/<!--\s*\/?wp:[a-z0-9_\/-]+(?:\s+[\s\S]*?)?-->/i',
            static function (array $m) use (&$placeholders, &$bad_comment, &$idx): string {
                $comment = (string) $m[0];
                if (
                    preg_match('/<\s*script\b|javascript\s*:|vbscript\s*:|\bon[a-z]+\s*=|"on(?:click|error|load|mouseover|mouseenter|mouseleave|focus|blur|submit|change|input|keydown|keyup|keypress|mousedown|mouseup|pointer[a-z]+|touch[a-z]+|animation[a-z]+|transition[a-z]+)"\s*:/i', $comment) === 1
                    || strpos($comment, '<?') !== false
                ) {
                    $bad_comment = true;
                    return '';
                }
                $token = 'AZOMBLKCMT' . $idx . 'XEND';
                $idx++;
                $placeholders[$token] = $comment;
                return $token;
            },
            $raw
        );
        if ($bad_comment || !is_string($masked)) {
            return new WP_Error(
                'invalid_block_comment',
                'Gutenberg block comment contains forbidden script or event-handler payload.'
            );
        }
        $sanitized = self::sanitize_html_value($masked);
        if (!empty($placeholders)) {
            $sanitized = strtr($sanitized, $placeholders);
        }
        return $sanitized;
    }

    private static function is_safe_i18n_url(string $url): bool {
        $u = trim($url);
        if ($u === '' || strpos($u, "\0") !== false) {
            return false;
        }
        $lower = strtolower($u);
        if (
            strpos($lower, 'javascript:') === 0
            || strpos($lower, 'vbscript:') === 0
            || strpos($lower, 'data:') === 0
        ) {
            return false;
        }
        return (
            strpos($u, '/') === 0
            || strpos($lower, 'https://') === 0
            || strpos($u, '#') === 0
            || strpos($lower, 'mailto:') === 0
            || strpos($lower, 'tel:') === 0
        );
    }

    private static function sanitize_text_value(string $raw): string {
        $clean = str_replace("\0", '', $raw);
        if (function_exists('sanitize_text_field')) {
            return (string) sanitize_text_field($clean);
        }
        return trim(strip_tags($clean));
    }

    private static function lang_root_dir(): string {
        if (defined('WP_LANG_DIR') && is_string(WP_LANG_DIR) && trim((string) WP_LANG_DIR) !== '') {
            return rtrim(str_replace('\\', '/', (string) WP_LANG_DIR), '/');
        }
        $content = defined('WP_CONTENT_DIR') ? rtrim(str_replace('\\', '/', (string) WP_CONTENT_DIR), '/') : '';
        return $content !== '' ? ($content . '/languages') : '';
    }

    private static function atomic_write_file(string $path, string $bytes, int $mode = 0644): bool {
        $dir = dirname($path);
        if (!is_dir($dir) && !(function_exists('wp_mkdir_p') ? wp_mkdir_p($dir) : @mkdir($dir, 0755, true))) {
            return false;
        }
        $tmp = $path . '.azom-tmp-' . wp_generate_password(8, false, false);
        if (@file_put_contents($tmp, $bytes) === false) {
            @unlink($tmp);
            return false;
        }
        @chmod($tmp, $mode);
        if (!@rename($tmp, $path)) {
            @unlink($tmp);
            return false;
        }
        if (substr(strtolower($path), -4) === '.php' && class_exists('Azom_Ops_Bridge_Snapshots')) {
            Azom_Ops_Bridge_Snapshots::invalidate_opcache($path);
        }
        return true;
    }

    private static function persist_snapshot(string $change_id, array $snapshot) {
        $snap_dir = Azom_Ops_Bridge_Snapshots::snapshot_dir();
        if ($snap_dir === '') {
            return new WP_Error('snapshot_dir_unavailable', 'Snapshot storage directory unavailable.');
        }
        $snap_path = $snap_dir . '/snap-' . $change_id . '.json';
        if (is_file($snap_path)) {
            return new WP_Error('duplicate_change_id', 'Snapshot already exists for change_id.');
        }
        $json = wp_json_encode($snapshot, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($json) || @file_put_contents($snap_path, $json, LOCK_EX) === false) {
            return new WP_Error('snapshot_write_failed', 'Failed to persist local snapshot.');
        }
        @chmod($snap_path, 0600);
        Azom_Ops_Bridge_Snapshots::prune_snapshots();
        return $snap_path;
    }

    private static function clear_elementor_cache(int $post_id): void {
        if ($post_id > 0 && function_exists('delete_post_meta')) {
            delete_post_meta($post_id, '_elementor_css');
            delete_post_meta($post_id, '_elementor_element_cache');
        }
        if (
            class_exists('\\Elementor\\Plugin')
            && isset(\Elementor\Plugin::$instance)
            && is_object(\Elementor\Plugin::$instance)
            && isset(\Elementor\Plugin::$instance->files_manager)
            && is_object(\Elementor\Plugin::$instance->files_manager)
            && method_exists(\Elementor\Plugin::$instance->files_manager, 'clear_cache')
        ) {
            \Elementor\Plugin::$instance->files_manager->clear_cache();
        }
        if ($post_id > 0 && function_exists('clean_post_cache')) {
            clean_post_cache($post_id);
        }
        Azom_Ops_Bridge_Ops::flush_all_caches();
    }

    // -----------------------------------------------------------------------
    // 1. Elementor _elementor_data Safe Text Extraction & Patch
    // -----------------------------------------------------------------------

    private static function decode_elementor_data(int $post_id): array {
        $raw = function_exists('get_post_meta') ? get_post_meta($post_id, '_elementor_data', true) : '';
        if (is_array($raw)) {
            $json = wp_json_encode($raw, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            return ['exists' => !empty($raw), 'raw' => is_string($json) ? $json : '[]', 'tree' => $raw];
        }
        if (!is_string($raw) || trim($raw) === '') {
            return ['exists' => false, 'raw' => '', 'tree' => []];
        }
        $decoded = json_decode($raw, true);
        if (!is_array($decoded)) {
            return ['exists' => false, 'raw' => $raw, 'tree' => null];
        }
        return ['exists' => true, 'raw' => $raw, 'tree' => $decoded];
    }

    private static function extract_elementor_entries(array $tree): array {
        $entries = [];
        $walk = static function ($nodes, string $prefix) use (&$walk, &$entries): void {
            if (!is_array($nodes)) {
                return;
            }
            foreach ($nodes as $idx => $node) {
                if (!is_array($node)) {
                    continue;
                }
                $node_path = $prefix === '' ? (string) $idx : ($prefix . '.' . $idx);
                $node_id = isset($node['id']) && is_string($node['id']) ? trim($node['id']) : '';
                if ($node_id !== '' && isset($node['settings']) && is_array($node['settings'])) {
                    foreach ($node['settings'] as $key => $val) {
                        $k = (string) $key;
                        if (is_string($val) && trim($val) !== '') {
                            if (in_array($k, self::ELEMENTOR_HTML_KEYS, true)) {
                                $entries[] = [
                                    'node_id' => $node_id,
                                    'path'    => $node_path . '.settings.' . $k,
                                    'field'   => $k,
                                    'kind'    => 'html',
                                    'value'   => $val,
                                    'sha256'  => hash('sha256', $val),
                                ];
                            } elseif (in_array($k, self::ELEMENTOR_TEXT_KEYS, true)) {
                                $entries[] = [
                                    'node_id' => $node_id,
                                    'path'    => $node_path . '.settings.' . $k,
                                    'field'   => $k,
                                    'kind'    => 'text',
                                    'value'   => $val,
                                    'sha256'  => hash('sha256', $val),
                                ];
                            }
                        } elseif (is_array($val)) {
                            if ($k === 'link' && isset($val['url']) && is_string($val['url']) && trim($val['url']) !== '') {
                                $entries[] = [
                                    'node_id' => $node_id,
                                    'path'    => $node_path . '.settings.link.url',
                                    'field'   => 'link.url',
                                    'kind'    => 'url',
                                    'value'   => $val['url'],
                                    'sha256'  => hash('sha256', $val['url']),
                                ];
                            }
                            foreach ($val as $r_idx => $r_item) {
                                if (!is_array($r_item) || !isset($r_item['_id'])) {
                                    continue;
                                }
                                $rep_id = (string) $r_item['_id'];
                                foreach ($r_item as $rk => $rv) {
                                    $rk_s = (string) $rk;
                                    if ($rk_s === 'link' && is_array($rv) && isset($rv['url']) && is_string($rv['url']) && trim($rv['url']) !== '') {
                                        $entries[] = [
                                            'node_id'     => $node_id,
                                            'repeater_id' => $rep_id,
                                            'path'        => $node_path . '.settings.' . $k . '.' . $r_idx . '.link.url',
                                            'field'       => 'link.url',
                                            'kind'        => 'url',
                                            'value'       => $rv['url'],
                                            'sha256'      => hash('sha256', $rv['url']),
                                        ];
                                        continue;
                                    }
                                    if (!is_string($rv) || trim($rv) === '') {
                                        continue;
                                    }
                                    if (in_array($rk_s, self::ELEMENTOR_HTML_KEYS, true)) {
                                        $entries[] = [
                                            'node_id'     => $node_id,
                                            'repeater_id' => $rep_id,
                                            'path'        => $node_path . '.settings.' . $k . '.' . $r_idx . '.' . $rk_s,
                                            'field'       => $rk_s,
                                            'kind'        => 'html',
                                            'value'       => $rv,
                                            'sha256'      => hash('sha256', $rv),
                                        ];
                                    } elseif (in_array($rk_s, self::ELEMENTOR_TEXT_KEYS, true)) {
                                        $entries[] = [
                                            'node_id'     => $node_id,
                                            'repeater_id' => $rep_id,
                                            'path'        => $node_path . '.settings.' . $k . '.' . $r_idx . '.' . $rk_s,
                                            'field'       => $rk_s,
                                            'kind'        => 'text',
                                            'value'       => $rv,
                                            'sha256'      => hash('sha256', $rv),
                                        ];
                                    }
                                }
                            }
                        }
                    }
                }
                if (isset($node['elements']) && is_array($node['elements'])) {
                    $walk($node['elements'], $node_path . '.elements');
                }
            }
        };
        $walk($tree, '');
        return $entries;
    }

    private static function is_allowed_elementor_field(string $field): string {
        if ($field === 'link.url') {
            return 'url';
        }
        if (in_array($field, self::ELEMENTOR_HTML_KEYS, true)) {
            return 'html';
        }
        if (in_array($field, self::ELEMENTOR_TEXT_KEYS, true)) {
            return 'text';
        }
        return '';
    }

    private static function count_elementor_nodes(array $tree): int {
        $count = 0;
        $walk = static function ($nodes) use (&$walk, &$count): void {
            if (!is_array($nodes)) {
                return;
            }
            foreach ($nodes as $node) {
                if (!is_array($node)) {
                    continue;
                }
                if (isset($node['id']) && is_string($node['id']) && trim($node['id']) !== '') {
                    $count++;
                }
                if (isset($node['elements']) && is_array($node['elements'])) {
                    $walk($node['elements']);
                }
            }
        };
        $walk($tree);
        return $count;
    }

    private static function apply_elementor_patch(array &$tree, string $node_id, string $field, string $value, string $path = '', string $repeater_id = ''): bool {
        $kind = self::is_allowed_elementor_field($field);
        if ($kind === '') {
            return false;
        }
        if ($kind === 'url') {
            $sanitized = trim($value);
        } elseif ($kind === 'html') {
            $sanitized = self::sanitize_html_value($value);
        } else {
            $sanitized = self::sanitize_text_value($value);
        }
        $patched = false;

        $walk = static function (&$nodes, string $prefix) use (&$walk, &$patched, $node_id, $field, $sanitized, $path, $repeater_id): void {
            if (!is_array($nodes) || $patched) {
                return;
            }
            foreach ($nodes as $idx => &$node) {
                if (!is_array($node)) {
                    continue;
                }
                $node_path = $prefix === '' ? (string) $idx : ($prefix . '.' . $idx);
                $cur_id = isset($node['id']) && is_string($node['id']) ? trim($node['id']) : '';
                if ($cur_id === $node_id && isset($node['settings']) && is_array($node['settings'])) {
                    $direct_path = $node_path . '.settings.' . $field;
                    if (
                        $field === 'link.url'
                        && $repeater_id === ''
                        && ($path === '' || $path === $direct_path)
                        && isset($node['settings']['link'])
                        && is_array($node['settings']['link'])
                        && array_key_exists('url', $node['settings']['link'])
                        && is_string($node['settings']['link']['url'])
                    ) {
                        $node['settings']['link']['url'] = $sanitized;
                        $patched = true;
                        return;
                    }
                    if (
                        $repeater_id === ''
                        && ($path === '' || $path === $direct_path)
                        && array_key_exists($field, $node['settings'])
                        && is_string($node['settings'][$field])
                    ) {
                        $node['settings'][$field] = $sanitized;
                        $patched = true;
                        return;
                    }
                    foreach ($node['settings'] as $sk => &$sv) {
                        if (!is_array($sv)) {
                            continue;
                        }
                        foreach ($sv as $r_idx => &$r_item) {
                            if (!is_array($r_item) || !isset($r_item['_id'])) {
                                continue;
                            }
                            $rep_path = $node_path . '.settings.' . $sk . '.' . $r_idx . '.' . $field;
                            $id_match = ($repeater_id !== '' && (string) $r_item['_id'] === $repeater_id);
                            $path_match = ($path !== '' && $path === $rep_path);
                            if (
                                $field === 'link.url'
                                && ($id_match || $path_match)
                                && isset($r_item['link'])
                                && is_array($r_item['link'])
                                && array_key_exists('url', $r_item['link'])
                                && is_string($r_item['link']['url'])
                            ) {
                                $r_item['link']['url'] = $sanitized;
                                $patched = true;
                                return;
                            }
                            if (($id_match || $path_match) && array_key_exists($field, $r_item) && is_string($r_item[$field])) {
                                $r_item[$field] = $sanitized;
                                $patched = true;
                                return;
                            }
                        }
                        unset($r_item);
                    }
                    unset($sv);
                }
                if (isset($node['elements']) && is_array($node['elements'])) {
                    $walk($node['elements'], $node_path . '.elements');
                    if ($patched) {
                        return;
                    }
                }
            }
            unset($node);
        };
        $walk($tree, '');
        return $patched;
    }

    public static function handle_elementor_list(WP_REST_Request $request): WP_REST_Response {
        $raw_types = $request->get_param('post_types');
        $post_types = [];
        if (is_array($raw_types)) {
            $post_types = array_values(array_filter(array_map('sanitize_key', $raw_types)));
        } elseif (is_string($raw_types) && trim($raw_types) !== '') {
            $post_types = array_values(array_filter(array_map('sanitize_key', explode(',', $raw_types))));
        }
        if (empty($post_types)) {
            $post_types = self::ALLOWED_ELEMENTOR_POST_TYPES;
        } else {
            foreach ($post_types as $pt) {
                if (!in_array($pt, self::ALLOWED_ELEMENTOR_POST_TYPES, true)) {
                    return self::error_response('invalid_post_type', 'Unsupported post_type for Elementor discovery.', 400, false, ['post_type' => $pt]);
                }
            }
        }
        $limit = (int) ($request->get_param('limit') ?? 50);
        if ($limit < 1) {
            $limit = 1;
        } elseif ($limit > 200) {
            $limit = 200;
        }
        $page = max(1, (int) ($request->get_param('page') ?? 1));

        $matched = [];
        if (function_exists('get_posts')) {
            $candidates = get_posts([
                'post_type'      => $post_types,
                'post_status'    => ['publish', 'draft', 'private'],
                'posts_per_page' => 500,
            ]);
            foreach ((array) $candidates as $p) {
                if (!($p instanceof \WP_Post)) {
                    continue;
                }
                $decoded = self::decode_elementor_data((int) $p->ID);
                if (!$decoded['exists'] || !is_array($decoded['tree']) || empty($decoded['tree'])) {
                    continue;
                }
                $matched[] = [
                    'post_id'     => (int) $p->ID,
                    'post_type'   => (string) $p->post_type,
                    'title'       => (string) $p->post_title,
                    'slug'        => (string) $p->post_name,
                    'status'      => (string) $p->post_status,
                    'node_count'  => self::count_elementor_nodes($decoded['tree']),
                    'entry_count' => count(self::extract_elementor_entries($decoded['tree'])),
                ];
            }
        }
        $total = count($matched);
        $offset = ($page - 1) * $limit;
        $slice = array_slice($matched, $offset, $limit);
        $truncated = ($offset + count($slice)) < $total;

        return new WP_REST_Response([
            'ok'        => true,
            'posts'     => $slice,
            'total'     => $total,
            'page'      => $page,
            'limit'     => $limit,
            'truncated' => $truncated,
        ], 200);
    }

    public static function handle_elementor_get(WP_REST_Request $request): WP_REST_Response {
        $post_id = absint($request->get_param('post_id'));
        if ($post_id <= 0) {
            return self::error_response('invalid_post_id', 'post_id must be a positive integer.', 400);
        }
        $post = get_post($post_id);
        if (!($post instanceof \WP_Post)) {
            return self::error_response('post_not_found', 'Requested post_id does not exist.', 404);
        }
        $decoded = self::decode_elementor_data($post_id);
        if ($decoded['tree'] === null) {
            return self::error_response('invalid_elementor_data', 'Stored _elementor_data is not valid JSON.', 422);
        }
        $entries = $decoded['exists'] ? self::extract_elementor_entries($decoded['tree']) : [];
        $canonical_raw = $decoded['exists']
            ? (string) wp_json_encode($decoded['tree'], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES)
            : '';
        return new WP_REST_Response([
            'ok'            => true,
            'post_id'       => $post_id,
            'post_type'     => (string) $post->post_type,
            'has_elementor' => $decoded['exists'],
            'before_sha256' => hash('sha256', $canonical_raw),
            'count'         => count($entries),
            'entries'       => $entries,
        ], 200);
    }

    public static function handle_elementor_apply(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON payload.', 400);
        }
        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (!preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id.', 400);
        }
        $post_id = absint($payload['post_id'] ?? 0);
        if ($post_id <= 0) {
            return self::error_response('invalid_post_id', 'post_id must be a positive integer.', 400);
        }
        $post = get_post($post_id);
        if (!($post instanceof \WP_Post)) {
            return self::error_response('post_not_found', 'Requested post_id does not exist.', 404);
        }
        $patches = $payload['patches'] ?? null;
        if (!is_array($patches) || empty($patches)) {
            return self::error_response('invalid_patches', 'patches must be a non-empty array.', 400);
        }
        if (count($patches) > self::MAX_ELEMENTOR_PATCHES) {
            return self::error_response('too_many_patches', 'Maximum 200 Elementor patches per request.', 400);
        }
        $decoded = self::decode_elementor_data($post_id);
        if (!$decoded['exists'] || !is_array($decoded['tree'])) {
            return self::error_response('elementor_data_missing', 'Post has no valid _elementor_data.', 404);
        }
        $canonical_before = (string) wp_json_encode($decoded['tree'], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $before_sha = hash('sha256', $canonical_before);
        $expected_sha = strtolower(trim((string) ($payload['expected_before_sha256'] ?? '')));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return self::error_response(
                'stale_digest',
                'Elementor data changed before apply; expected_before_sha256 mismatch.',
                409,
                false,
                ['before_sha256' => $before_sha]
            );
        }

        $tree = $decoded['tree'];
        $applied = 0;
        $total_bytes = 0;
        foreach ($patches as $patch) {
            if (!is_array($patch)) {
                return self::error_response('invalid_patch', 'Each patch must be an object.', 400);
            }
            $node_id = trim((string) ($patch['node_id'] ?? ''));
            $field = trim((string) ($patch['field'] ?? ''));
            $path = trim((string) ($patch['path'] ?? ''));
            $repeater_id = trim((string) ($patch['repeater_id'] ?? ''));
            if ($node_id === '' || $field === '' || !array_key_exists('value', $patch) || !is_string($patch['value'])) {
                return self::error_response('invalid_patch', 'Patch requires node_id, field, and string value.', 400);
            }
            if (strpos($patch['value'], "\0") !== false) {
                return self::error_response('invalid_patch', 'Null byte refused in patch value.', 400);
            }
            if (self::is_allowed_elementor_field($field) === '') {
                return self::error_response('forbidden_elementor_field', 'Elementor field is not allowlisted for i18n patching.', 403, false, ['field' => $field]);
            }
            if ($field === 'link.url' && !self::is_safe_i18n_url($patch['value'])) {
                return self::error_response('invalid_url', 'Elementor link.url must be relative, https, #anchor, mailto:, or tel:.', 400);
            }
            $total_bytes += strlen($patch['value']);
            if ($total_bytes > self::MAX_ELEMENTOR_BYTES) {
                return self::error_response('payload_too_large', 'Elementor patch payload exceeds 512 KiB limit.', 413);
            }
            if (!self::apply_elementor_patch($tree, $node_id, $field, $patch['value'], $path, $repeater_id)) {
                return self::error_response('patch_target_not_found', 'Target Elementor node/field was not found.', 404, false, ['node_id' => $node_id, 'field' => $field]);
            }
            $applied++;
        }

        $after_json = wp_json_encode($tree, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($after_json) || strlen($after_json) > self::MAX_ELEMENTOR_BYTES * 2) {
            return self::error_response('json_encode_failed', 'Failed to encode updated _elementor_data.', 500);
        }
        $after_sha = hash('sha256', $after_json);
        $dry_run = !empty($payload['dry_run']);
        if ($dry_run) {
            return new WP_REST_Response([
                'ok'              => true,
                'dry_run'         => true,
                'change_id'       => $change_id,
                'post_id'         => $post_id,
                'patches_applied' => $applied,
                'before_sha256'   => $before_sha,
                'after_sha256'    => $after_sha,
                'would_write'     => true,
            ], 200);
        }

        $snap_res = self::persist_snapshot($change_id, [
            'change_id'     => $change_id,
            'kind'          => 'elementor',
            'post_id'       => $post_id,
            'before_raw'    => $decoded['raw'],
            'before_sha256' => $before_sha,
            'recorded_gmt'  => gmdate('Y-m-d\TH:i:s\Z'),
        ]);
        if (is_wp_error($snap_res)) {
            $code = (string) $snap_res->get_error_code();
            return self::error_response($code, $snap_res->get_error_message(), $code === 'duplicate_change_id' ? 409 : 500);
        }

        update_post_meta($post_id, '_elementor_data', function_exists('wp_slash') ? wp_slash($after_json) : $after_json);
        self::clear_elementor_cache($post_id);

        $probe_paths = ['/'];
        if ($post->post_status === 'publish' && function_exists('get_permalink')) {
            $p_path = (string) (wp_parse_url((string) get_permalink($post_id), PHP_URL_PATH) ?: '');
            if ($p_path !== '' && $p_path !== '/') {
                $san = Azom_Ops_Bridge_Ops::sanitize_canary_paths(['/', $p_path]);
                if (!is_wp_error($san) && is_array($san)) {
                    $probe_paths = $san;
                }
            }
        }
        $probe = Azom_Ops_Bridge_Ops::probe_canary_paths($probe_paths, Azom_Ops_Bridge_Ops::build_probe_headers());

        return new WP_REST_Response([
            'ok'              => true,
            'dry_run'         => false,
            'change_id'       => $change_id,
            'post_id'         => $post_id,
            'patches_applied' => $applied,
            'before_sha256'   => $before_sha,
            'after_sha256'    => $after_sha,
            'canary_ok'       => !empty($probe['ok']),
            'canary_results'  => is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [],
        ], 200);
    }

    // -----------------------------------------------------------------------
    // 2. Site Strings (menus, widgets, theme_mods, fse_templates, woo_emails)
    // -----------------------------------------------------------------------

    private static function is_allowed_woo_email_option(string $opt): bool {
        if ($opt === 'kt_woomail' || in_array($opt, self::ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS, true)) {
            return true;
        }
        if (preg_match('/^woocommerce_[a-z0-9_]+_settings$/', $opt) !== 1) {
            return false;
        }
        // Only allow known WooCommerce email settings options, never payment gateways or API configs.
        return preg_match('/^woocommerce_(?:new_order|cancelled_order|failed_order|customer_[a-z0-9_]+)_settings$/', $opt) === 1;
    }

    private static function is_allowed_kt_woomail_key(string $key): bool {
        if ($key === '' || preg_match(self::DENIED_SECRET_KEY_RE, $key) === 1) {
            return false;
        }
        return preg_match('/^(?:[a-z0-9_]+_(?:subtitle|body|heading|additional_content|subject)|footer_credit|placeholder_[a-z0-9_]+)$/i', $key) === 1;
    }

    private static function is_allowed_wc_fields_key(string $key): bool {
        return preg_match('/^[A-Za-z0-9_-]{1,80}\.(?:label|placeholder)$/', $key) === 1;
    }

    private static function is_allowed_fkcart_key(string $key): bool {
        return in_array($key, self::ALLOWED_FKCART_KEYS, true);
    }

    private static function is_allowed_wapf_field_path(string $key): bool {
        return preg_match('/^fields\.\d+\.(?:label|description|placeholder|options\.default|options\.choices\.\d+\.label)$/', $key) === 1;
    }

    private static function is_allowed_aioseo_key(string $key): bool {
        if ($key === '' || strpos($key, '..') !== false) {
            return false;
        }
        $segments = explode('.', $key);
        if (count($segments) < 2 || count($segments) > 8) {
            return false;
        }
        foreach ($segments as $seg) {
            if ($seg === '' || preg_match('/^[A-Za-z0-9_-]{1,80}$/', $seg) !== 1 || preg_match(self::DENIED_SECRET_KEY_RE, $seg) === 1) {
                return false;
            }
        }
        if ($segments[0] === 'breadcrumbs') {
            return count($segments) === 2 && in_array($segments[1], self::ALLOWED_AIOSEO_BREADCRUMB_KEYS, true);
        }
        if ($segments[0] === 'searchAppearance') {
            $leaf = $segments[count($segments) - 1];
            return in_array($leaf, self::ALLOWED_AIOSEO_SEARCH_KEYS, true);
        }
        return false;
    }

    private static function walk_aioseo_node($node, string $opt, string $prefix, int $depth, array &$items): void {
        if ($depth > 7 || !is_array($node)) {
            return;
        }
        ksort($node, SORT_STRING);
        foreach ($node as $k => $v) {
            $k_str = (string) $k;
            $full = $prefix === '' ? $k_str : ($prefix . '.' . $k_str);
            if (is_string($v)) {
                if (trim($v) === '' || strlen($v) > 2048) {
                    continue;
                }
                if (self::is_allowed_aioseo_key($full)) {
                    $items[] = [
                        'scope'  => 'seo_globals',
                        'option' => $opt,
                        'key'    => $full,
                        'value'  => $v,
                    ];
                }
            } elseif (is_array($v) && $depth < 7) {
                self::walk_aioseo_node($v, $opt, $full, $depth + 1, $items);
            }
        }
    }

    private static function walk_wapf_group(int $post_id, $group, array &$items): void {
        if ($post_id <= 0 || !is_array($group) || empty($group['fields']) || !is_array($group['fields'])) {
            return;
        }
        foreach ($group['fields'] as $fidx => $fld) {
            if (!is_numeric($fidx) || !is_array($fld)) {
                continue;
            }
            $base = 'fields.' . (int) $fidx;
            foreach (['label', 'description', 'placeholder'] as $fk) {
                if (isset($fld[$fk]) && is_string($fld[$fk]) && trim($fld[$fk]) !== '') {
                    $items[] = [
                        'scope'   => 'woo_store_strings',
                        'option'  => '_wapf_fieldgroup',
                        'post_id' => $post_id,
                        'field'   => $base . '.' . $fk,
                        'value'   => $fld[$fk],
                    ];
                }
            }
            if (isset($fld['options']) && is_array($fld['options'])) {
                if (isset($fld['options']['default']) && is_string($fld['options']['default']) && trim($fld['options']['default']) !== '') {
                    $items[] = [
                        'scope'   => 'woo_store_strings',
                        'option'  => '_wapf_fieldgroup',
                        'post_id' => $post_id,
                        'field'   => $base . '.options.default',
                        'value'   => $fld['options']['default'],
                    ];
                }
                if (isset($fld['options']['choices']) && is_array($fld['options']['choices'])) {
                    foreach ($fld['options']['choices'] as $cidx => $ch) {
                        if (is_numeric($cidx) && is_array($ch) && isset($ch['label']) && is_string($ch['label']) && trim($ch['label']) !== '') {
                            $items[] = [
                                'scope'   => 'woo_store_strings',
                                'option'  => '_wapf_fieldgroup',
                                'post_id' => $post_id,
                                'field'   => $base . '.options.choices.' . (int) $cidx . '.label',
                                'value'   => $ch['label'],
                            ];
                        }
                    }
                }
            }
        }
    }

    private static function is_forbidden_theme_mod_key(string $key): bool {
        if ($key === '') {
            return true;
        }
        $segments = explode('.', $key);
        if (count($segments) > 6) {
            return true;
        }
        if (in_array($segments[0], self::DENIED_THEME_MOD_FIRST_SEGMENTS, true)) {
            return true;
        }
        foreach ($segments as $seg) {
            if ($seg === '' || preg_match('/^[A-Za-z0-9_-]{1,100}$/', $seg) !== 1) {
                return true;
            }
            if (preg_match(self::DENIED_SECRET_KEY_RE, $seg) === 1) {
                return true;
            }
        }
        return false;
    }

    private static function is_allowed_seo_global_key(string $key): bool {
        if ($key === '' || preg_match('/^[A-Za-z0-9_-]{1,100}$/', $key) !== 1) {
            return false;
        }
        if (preg_match(self::DENIED_SECRET_KEY_RE, $key) === 1) {
            return false;
        }
        if (preg_match(self::DENIED_SEO_GLOBAL_KEY_RE, $key) === 1) {
            return false;
        }
        return true;
    }

    private static function walk_theme_mod_strings(array $mods, string $stylesheet, string $prefix, int $depth, array &$items): void {
        if ($depth > 6) {
            return;
        }
        ksort($mods, SORT_STRING);
        foreach ($mods as $k => $v) {
            $k_str = (string) $k;
            $full_key = $prefix === '' ? $k_str : ($prefix . '.' . $k_str);
            if (self::is_forbidden_theme_mod_key($full_key)) {
                continue;
            }
            if (is_string($v)) {
                if (trim($v) === '' || strlen($v) > 4096) {
                    continue;
                }
                $items[] = [
                    'scope'      => 'theme_mods',
                    'stylesheet' => $stylesheet,
                    'key'        => $full_key,
                    'value'      => $v,
                ];
            } elseif (is_array($v) && $depth < 6) {
                self::walk_theme_mod_strings($v, $stylesheet, $full_key, $depth + 1, $items);
            }
        }
    }

    private static function get_nested_array_key(array $arr, string $dotted_key): array {
        $segments = explode('.', $dotted_key);
        $cursor = $arr;
        foreach ($segments as $seg) {
            if (!is_array($cursor) || !array_key_exists($seg, $cursor)) {
                return ['existed' => false, 'value' => null];
            }
            $cursor = $cursor[$seg];
        }
        return ['existed' => true, 'value' => $cursor];
    }

    private static function set_nested_array_key(array &$arr, string $dotted_key, $value, bool $unset = false): void {
        $segments = explode('.', $dotted_key);
        $last = array_pop($segments);
        if ($last === null) {
            return;
        }
        $cursor =& $arr;
        foreach ($segments as $seg) {
            if (!isset($cursor[$seg]) || !is_array($cursor[$seg])) {
                if ($unset) {
                    return;
                }
                $cursor[$seg] = [];
            }
            $cursor =& $cursor[$seg];
        }
        if ($unset) {
            unset($cursor[$last]);
        } else {
            $cursor[$last] = $value;
        }
    }

    private static function collect_site_strings(string $scope, bool &$truncated = false): array {
        $truncated = false;
        $scopes = $scope === 'all'
            ? ['menus', 'widgets', 'theme_mods', 'fse_templates', 'woo_emails', 'seo_globals', 'woo_store_strings']
            : [$scope];
        $items = [];

        if (in_array('menus', $scopes, true) && function_exists('get_posts')) {
            $nav_items = get_posts([
                'post_type'      => ['nav_menu_item', 'wp_navigation'],
                'post_status'    => ['publish', 'draft'],
                'posts_per_page' => 201,
            ]);
            if (is_array($nav_items) && count($nav_items) > 200) {
                $truncated = true;
                $nav_items = array_slice($nav_items, 0, 200);
            }
            foreach ((array) $nav_items as $p) {
                if (!($p instanceof \WP_Post)) {
                    continue;
                }
                if ($p->post_type === 'nav_menu_item') {
                    $items[] = [
                        'scope'      => 'menus',
                        'post_type'  => 'nav_menu_item',
                        'id'         => (int) $p->ID,
                        'title'      => (string) $p->post_title,
                        'attr_title' => (string) $p->post_excerpt,
                        'url'        => function_exists('get_post_meta') ? (string) get_post_meta((int) $p->ID, '_menu_item_url', true) : '',
                    ];
                } else {
                    $items[] = [
                        'scope'     => 'menus',
                        'post_type' => 'wp_navigation',
                        'id'        => (int) $p->ID,
                        'title'     => (string) $p->post_title,
                        'content'   => (string) $p->post_content,
                    ];
                }
            }
        }

        if (in_array('widgets', $scopes, true)) {
            foreach (self::ALLOWED_WIDGET_OPTIONS as $opt) {
                $val = get_option($opt, null);
                if (!is_array($val)) {
                    continue;
                }
                foreach ($val as $inst_id => $inst) {
                    if (!is_array($inst) || !is_numeric($inst_id)) {
                        continue;
                    }
                    foreach (self::ALLOWED_WIDGET_FIELDS as $wf) {
                        if (isset($inst[$wf]) && is_string($inst[$wf]) && trim($inst[$wf]) !== '') {
                            $items[] = [
                                'scope'       => 'widgets',
                                'option'      => $opt,
                                'instance_id' => (int) $inst_id,
                                'field'       => $wf,
                                'value'       => $inst[$wf],
                            ];
                        }
                    }
                }
            }
        }

        if (in_array('theme_mods', $scopes, true)) {
            $stylesheet = function_exists('get_stylesheet') ? (string) get_stylesheet() : 'default';
            $mods = get_option('theme_mods_' . $stylesheet, []);
            if (is_array($mods)) {
                self::walk_theme_mod_strings($mods, $stylesheet, '', 0, $items);
            }
        }

        if (in_array('fse_templates', $scopes, true) && function_exists('get_posts')) {
            $tpls = get_posts([
                'post_type'      => ['wp_template', 'wp_template_part'],
                'post_status'    => ['publish', 'draft'],
                'posts_per_page' => 101,
            ]);
            if (is_array($tpls) && count($tpls) > 100) {
                $truncated = true;
                $tpls = array_slice($tpls, 0, 100);
            }
            foreach ((array) $tpls as $p) {
                if (!($p instanceof \WP_Post)) {
                    continue;
                }
                $items[] = [
                    'scope'     => 'fse_templates',
                    'post_type' => (string) $p->post_type,
                    'id'        => (int) $p->ID,
                    'slug'      => (string) $p->post_name,
                    'title'     => (string) $p->post_title,
                    'content'   => (string) $p->post_content,
                ];
            }
        }

        if (in_array('woo_emails', $scopes, true)) {
            foreach (self::ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS as $gopt) {
                $val = get_option($gopt, null);
                if (is_string($val)) {
                    $items[] = [
                        'scope'  => 'woo_emails',
                        'option' => $gopt,
                        'field'  => 'value',
                        'value'  => $val,
                    ];
                }
            }
            global $wpdb;
            $email_opts = [];
            if (isset($wpdb) && method_exists($wpdb, 'get_results') && method_exists($wpdb, 'prepare')) {
                $rows = $wpdb->get_results(
                    $wpdb->prepare("SELECT option_name, option_value FROM {$wpdb->options} WHERE option_name LIKE %s", 'woocommerce_%_settings'),
                    ARRAY_A
                );
                foreach ((array) $rows as $row) {
                    $oname = (string) ($row['option_name'] ?? '');
                    if (self::is_allowed_woo_email_option($oname)) {
                        $email_opts[] = $oname;
                    }
                }
            }
            $email_opts = array_values(array_unique($email_opts));
            sort($email_opts, SORT_STRING);
            foreach ($email_opts as $eopt) {
                $val = get_option($eopt, null);
                if (!is_array($val)) {
                    continue;
                }
                foreach (self::ALLOWED_WOO_EMAIL_KEYS as $ek) {
                    if (array_key_exists($ek, $val) && is_string($val[$ek])) {
                        $items[] = [
                            'scope'  => 'woo_emails',
                            'option' => $eopt,
                            'field'  => $ek,
                            'value'  => $val[$ek],
                        ];
                    }
                }
            }
            $kt_val = get_option('kt_woomail', null);
            if (is_array($kt_val)) {
                ksort($kt_val, SORT_STRING);
                foreach ($kt_val as $kk => $kv) {
                    $k_str = (string) $kk;
                    if (is_string($kv) && trim($kv) !== '' && self::is_allowed_kt_woomail_key($k_str)) {
                        $items[] = [
                            'scope'  => 'woo_emails',
                            'option' => 'kt_woomail',
                            'field'  => $k_str,
                            'value'  => $kv,
                        ];
                    }
                }
            }
        }

        if (in_array('seo_globals', $scopes, true)) {
            foreach (self::ALLOWED_SEO_GLOBAL_OPTIONS as $sopt) {
                $val = get_option($sopt, null);
                if (!is_array($val)) {
                    continue;
                }
                ksort($val, SORT_STRING);
                foreach ($val as $sk => $sv) {
                    if (!is_string($sk) || !is_string($sv) || trim($sv) === '' || strlen($sv) > 2048) {
                        continue;
                    }
                    if (!self::is_allowed_seo_global_key($sk)) {
                        continue;
                    }
                    $items[] = [
                        'scope'  => 'seo_globals',
                        'option' => $sopt,
                        'key'    => $sk,
                        'value'  => $sv,
                    ];
                }
            }
            foreach (self::ALLOWED_AIOSEO_OPTIONS as $aopt) {
                $raw_a = get_option($aopt, null);
                $decoded_a = is_array($raw_a) ? $raw_a : (is_string($raw_a) && trim($raw_a) !== '' ? json_decode($raw_a, true) : null);
                if (!is_array($decoded_a)) {
                    continue;
                }
                foreach (['breadcrumbs', 'searchAppearance'] as $branch) {
                    if (isset($decoded_a[$branch]) && is_array($decoded_a[$branch])) {
                        self::walk_aioseo_node($decoded_a[$branch], $aopt, $branch, 1, $items);
                    }
                }
            }
        }

        if (in_array('woo_store_strings', $scopes, true)) {
            foreach (self::ALLOWED_WOO_STORE_OPTIONS as $wopt) {
                $val = get_option($wopt, null);
                if (is_string($val)) {
                    $items[] = [
                        'scope'  => 'woo_store_strings',
                        'option' => $wopt,
                        'field'  => 'value',
                        'value'  => $val,
                    ];
                }
            }
            foreach (self::ALLOWED_WC_FIELDS_OPTIONS as $cf_opt) {
                $cf = get_option($cf_opt, null);
                if (!is_array($cf)) {
                    continue;
                }
                ksort($cf, SORT_STRING);
                foreach ($cf as $fkey => $fcfg) {
                    $f_str = (string) $fkey;
                    if (!is_array($fcfg) || preg_match('/^[A-Za-z0-9_-]{1,80}$/', $f_str) !== 1) {
                        continue;
                    }
                    foreach (['label', 'placeholder'] as $subk) {
                        if (isset($fcfg[$subk]) && is_string($fcfg[$subk]) && trim($fcfg[$subk]) !== '') {
                            $items[] = [
                                'scope'  => 'woo_store_strings',
                                'option' => $cf_opt,
                                'field'  => $f_str . '.' . $subk,
                                'value'  => $fcfg[$subk],
                            ];
                        }
                    }
                }
            }
            $fk_val = get_option('fkcart_settings', null);
            if (is_array($fk_val)) {
                foreach (self::ALLOWED_FKCART_KEYS as $fkk) {
                    if (isset($fk_val[$fkk]) && is_string($fk_val[$fkk]) && trim($fk_val[$fkk]) !== '') {
                        $items[] = [
                            'scope'  => 'woo_store_strings',
                            'option' => 'fkcart_settings',
                            'field'  => $fkk,
                            'value'  => $fk_val[$fkk],
                        ];
                    }
                }
            }
            global $wpdb;
            if (isset($wpdb) && !empty($wpdb->postmeta) && method_exists($wpdb, 'get_col') && method_exists($wpdb, 'prepare')) {
                $wapf_pids = $wpdb->get_col(
                    $wpdb->prepare("SELECT DISTINCT post_id FROM {$wpdb->postmeta} WHERE meta_key = %s ORDER BY post_id ASC LIMIT 200", '_wapf_fieldgroup')
                );
                foreach ((array) $wapf_pids as $wpid) {
                    $pid_int = (int) $wpid;
                    if ($pid_int <= 0 || !function_exists('get_post_meta')) {
                        continue;
                    }
                    $grp = get_post_meta($pid_int, '_wapf_fieldgroup', true);
                    self::walk_wapf_group($pid_int, $grp, $items);
                }
            }
        }

        return $items;
    }

    public static function handle_site_strings_get(WP_REST_Request $request): WP_REST_Response {
        $scope = sanitize_key((string) ($request->get_param('scope') ?? 'all'));
        if ($scope === '') {
            $scope = 'all';
        }
        if (!in_array($scope, self::ALLOWED_SITE_SCOPES, true)) {
            return self::error_response('invalid_scope', 'Unsupported site-strings scope.', 400);
        }
        $truncated = false;
        $items = self::collect_site_strings($scope, $truncated);
        $total = count($items);
        return new WP_REST_Response([
            'ok'            => true,
            'scope'         => $scope,
            'before_sha256' => self::canonical_sha256($items),
            'count'         => $total,
            'total'         => $total,
            'truncated'     => $truncated,
            'items'         => $items,
        ], 200);
    }

    public static function handle_site_strings_apply(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON payload.', 400);
        }
        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (!preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id.', 400);
        }
        $scope = sanitize_key((string) ($payload['scope'] ?? 'all'));
        if ($scope === '') {
            $scope = 'all';
        }
        if (!in_array($scope, self::ALLOWED_SITE_SCOPES, true)) {
            return self::error_response('invalid_scope', 'Unsupported site-strings scope.', 400);
        }
        $updates = $payload['updates'] ?? null;
        if (!is_array($updates) || empty($updates)) {
            return self::error_response('invalid_updates', 'updates must be a non-empty array.', 400);
        }
        if (count($updates) > self::MAX_SITE_STRING_UPDATES) {
            return self::error_response('too_many_updates', 'Maximum 200 site-string updates per request.', 400);
        }

        $before_items = self::collect_site_strings($scope);
        $before_sha = self::canonical_sha256($before_items);
        $expected_sha = strtolower(trim((string) ($payload['expected_before_sha256'] ?? '')));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return self::error_response(
                'stale_digest',
                'Site strings changed before apply; expected_before_sha256 mismatch.',
                409,
                false,
                ['before_sha256' => $before_sha]
            );
        }

        // Pre-validate EVERY update before mutating state.
        $validated = [];
        $stylesheet = function_exists('get_stylesheet') ? (string) get_stylesheet() : 'default';
        foreach ($updates as $upd) {
            if (!is_array($upd)) {
                return self::error_response('invalid_update', 'Each update must be an object.', 400);
            }
            $u_scope = sanitize_key((string) ($upd['scope'] ?? ($scope === 'all' ? '' : $scope)));
            if (!in_array($u_scope, ['menus', 'widgets', 'theme_mods', 'fse_templates', 'woo_emails', 'seo_globals', 'woo_store_strings'], true)) {
                return self::error_response('invalid_scope', 'Update specifies unsupported scope.', 400);
            }
            if ($scope !== 'all' && $u_scope !== $scope) {
                return self::error_response('scope_mismatch', 'Update scope does not match request scope.', 400);
            }
            if (!array_key_exists('value', $upd) || !is_string($upd['value']) || strpos($upd['value'], "\0") !== false) {
                return self::error_response('invalid_value', 'Update value must be a valid string.', 400);
            }
            $raw_val = $upd['value'];

            if ($u_scope === 'theme_mods') {
                $k = trim((string) ($upd['key'] ?? ''));
                if (self::is_forbidden_theme_mod_key($k)) {
                    return self::error_response('forbidden_theme_mod', 'Theme mod key is forbidden or secret-bearing.', 403, false, ['key' => $k]);
                }
                $validated[] = ['scope' => 'theme_mods', 'stylesheet' => $stylesheet, 'key' => $k, 'value' => self::sanitize_text_value($raw_val)];
            } elseif ($u_scope === 'seo_globals') {
                $opt = trim((string) ($upd['option'] ?? ''));
                $k = trim((string) ($upd['key'] ?? ''));
                if (in_array($opt, self::ALLOWED_AIOSEO_OPTIONS, true)) {
                    if (!self::is_allowed_aioseo_key($k)) {
                        return self::error_response('forbidden_seo_global_key', 'AIOSEO global key is forbidden or secret-bearing.', 403, false, ['option' => $opt, 'key' => $k]);
                    }
                    $validated[] = ['scope' => 'seo_globals', 'kind' => 'aioseo_json', 'option' => $opt, 'key' => $k, 'value' => self::sanitize_text_value($raw_val)];
                } else {
                    if (!in_array($opt, self::ALLOWED_SEO_GLOBAL_OPTIONS, true)) {
                        return self::error_response('forbidden_seo_global_option', 'SEO global option is not allowlisted.', 403, false, ['option' => $opt]);
                    }
                    if (!self::is_allowed_seo_global_key($k)) {
                        return self::error_response('forbidden_seo_global_key', 'SEO global key is forbidden or secret-bearing.', 403, false, ['option' => $opt, 'key' => $k]);
                    }
                    $validated[] = ['scope' => 'seo_globals', 'option' => $opt, 'key' => $k, 'value' => self::sanitize_text_value($raw_val)];
                }
            } elseif ($u_scope === 'woo_store_strings') {
                $opt = trim((string) ($upd['option'] ?? ''));
                $field = trim((string) ($upd['field'] ?? 'value'));
                if ($opt === '_wapf_fieldgroup') {
                    $pid = absint($upd['post_id'] ?? 0);
                    if ($pid <= 0 || !self::is_allowed_wapf_field_path($field)) {
                        return self::error_response('forbidden_woo_store_option', 'WAPF update requires positive post_id and allowlisted field path.', 403, false, ['option' => $opt, 'field' => $field]);
                    }
                    $clean_wapf = strpos($field, '.description') !== false ? self::sanitize_html_value($raw_val) : self::sanitize_text_value($raw_val);
                    $validated[] = ['scope' => 'woo_store_strings', 'kind' => 'wapf_meta', 'option' => $opt, 'post_id' => $pid, 'field' => $field, 'value' => $clean_wapf];
                } elseif (in_array($opt, self::ALLOWED_WC_FIELDS_OPTIONS, true)) {
                    if (!self::is_allowed_wc_fields_key($field)) {
                        return self::error_response('forbidden_woo_store_option', 'Checkout field update key is not allowlisted.', 403, false, ['option' => $opt, 'field' => $field]);
                    }
                    $validated[] = ['scope' => 'woo_store_strings', 'kind' => 'nested_option', 'option' => $opt, 'field' => $field, 'value' => self::sanitize_text_value($raw_val)];
                } elseif ($opt === 'fkcart_settings') {
                    if (!self::is_allowed_fkcart_key($field)) {
                        return self::error_response('forbidden_woo_store_option', 'FunnelKit Cart field key is not allowlisted.', 403, false, ['option' => $opt, 'field' => $field]);
                    }
                    $validated[] = ['scope' => 'woo_store_strings', 'kind' => 'option_key', 'option' => $opt, 'field' => $field, 'value' => self::sanitize_text_value($raw_val)];
                } else {
                    if (!in_array($opt, self::ALLOWED_WOO_STORE_OPTIONS, true)) {
                        return self::error_response('forbidden_woo_store_option', 'WooCommerce store string option is not allowlisted.', 403, false, ['option' => $opt]);
                    }
                    $validated[] = ['scope' => 'woo_store_strings', 'option' => $opt, 'field' => 'value', 'value' => self::sanitize_html_value($raw_val)];
                }
            } elseif ($u_scope === 'woo_emails') {
                $opt = trim((string) ($upd['option'] ?? ''));
                $field = trim((string) ($upd['field'] ?? ''));
                if (!self::is_allowed_woo_email_option($opt)) {
                    return self::error_response('forbidden_woo_email_option', 'WooCommerce email option is not allowlisted.', 403, false, ['option' => $opt]);
                }
                if ($opt === 'kt_woomail') {
                    if (!self::is_allowed_kt_woomail_key($field)) {
                        return self::error_response('forbidden_woo_email_field', 'Kadence Woo email field is not allowlisted.', 403, false, ['option' => $opt, 'field' => $field]);
                    }
                    $clean_kt = function_exists('sanitize_textarea_field') ? (string) sanitize_textarea_field(str_replace("\0", '', $raw_val)) : self::sanitize_text_value($raw_val);
                    $validated[] = ['scope' => 'woo_emails', 'option' => $opt, 'field' => $field, 'value' => $clean_kt];
                } elseif (in_array($opt, self::ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS, true)) {
                    $validated[] = ['scope' => 'woo_emails', 'option' => $opt, 'field' => 'value', 'value' => self::sanitize_text_value($raw_val)];
                } else {
                    if (!in_array($field, self::ALLOWED_WOO_EMAIL_KEYS, true)) {
                        return self::error_response('forbidden_woo_email_field', 'WooCommerce email field is not allowlisted.', 403, false, ['option' => $opt, 'field' => $field]);
                    }
                    $validated[] = ['scope' => 'woo_emails', 'option' => $opt, 'field' => $field, 'value' => self::sanitize_text_value($raw_val)];
                }
            } elseif ($u_scope === 'widgets') {
                $opt = trim((string) ($upd['option'] ?? ''));
                $inst_id = (int) ($upd['instance_id'] ?? -1);
                $field = trim((string) ($upd['field'] ?? ''));
                if (!in_array($opt, self::ALLOWED_WIDGET_OPTIONS, true)) {
                    return self::error_response('forbidden_widget_option', 'Widget option is not allowlisted.', 403, false, ['option' => $opt]);
                }
                if ($inst_id < 0 || !in_array($field, self::ALLOWED_WIDGET_FIELDS, true)) {
                    return self::error_response('invalid_widget_update', 'Widget update requires valid instance_id and allowlisted field.', 400);
                }
                if ($field === 'title') {
                    $clean_v = self::sanitize_text_value($raw_val);
                } elseif ($opt === 'widget_block') {
                    $block_clean = self::sanitize_block_html_value($raw_val);
                    if (is_wp_error($block_clean)) {
                        return self::error_response((string) $block_clean->get_error_code(), $block_clean->get_error_message(), 400);
                    }
                    $clean_v = $block_clean;
                } else {
                    $clean_v = self::sanitize_html_value($raw_val);
                }
                $validated[] = ['scope' => 'widgets', 'option' => $opt, 'instance_id' => $inst_id, 'field' => $field, 'value' => $clean_v];
            } elseif ($u_scope === 'menus' || $u_scope === 'fse_templates') {
                $pid = absint($upd['id'] ?? 0);
                $field = trim((string) ($upd['field'] ?? ''));
                $post = $pid > 0 ? get_post($pid) : null;
                if (!($post instanceof \WP_Post)) {
                    return self::error_response('post_not_found', 'Target post not found.', 404, false, ['id' => $pid]);
                }
                $allowed_types = $u_scope === 'menus' ? ['nav_menu_item', 'wp_navigation'] : ['wp_template', 'wp_template_part'];
                if (!in_array($post->post_type, $allowed_types, true)) {
                    return self::error_response('invalid_post_type', 'Target post type does not match scope.', 400, false, ['id' => $pid]);
                }
                $allowed_fields = $u_scope === 'menus' ? ['title', 'attr_title', 'url', 'content'] : ['title', 'content'];
                if (!in_array($field, $allowed_fields, true)) {
                    return self::error_response('invalid_field', 'Field is not allowlisted for this scope.', 400, false, ['field' => $field]);
                }
                if ($field === 'url' && !self::is_safe_i18n_url($raw_val)) {
                    return self::error_response('invalid_url', 'Menu URL must be relative, https, #anchor, mailto:, or tel:.', 400);
                }
                if ($field === 'content') {
                    $block_clean = self::sanitize_block_html_value($raw_val);
                    if (is_wp_error($block_clean)) {
                        return self::error_response((string) $block_clean->get_error_code(), $block_clean->get_error_message(), 400);
                    }
                    $clean_v = $block_clean;
                } else {
                    $clean_v = self::sanitize_text_value($raw_val);
                }
                $validated[] = ['scope' => $u_scope, 'id' => $pid, 'post_type' => $post->post_type, 'field' => $field, 'value' => $clean_v];
            }
        }

        $dry_run = !empty($payload['dry_run']);
        if ($dry_run) {
            return new WP_REST_Response([
                'ok'              => true,
                'dry_run'         => true,
                'change_id'       => $change_id,
                'scope'           => $scope,
                'updates_count'   => count($validated),
                'before_sha256'   => $before_sha,
                'would_write'     => true,
            ], 200);
        }

        // Capture exact pre-state for rollback.
        $rollback_records = [];
        foreach ($validated as $v) {
            if ($v['scope'] === 'theme_mods') {
                $opt = 'theme_mods_' . $v['stylesheet'];
                $mods = get_option($opt, []);
                $prev = is_array($mods) ? self::get_nested_array_key($mods, $v['key']) : ['existed' => false, 'value' => null];
                $rollback_records[] = [
                    'kind'    => 'option_key',
                    'option'  => $opt,
                    'key'     => $v['key'],
                    'existed' => $prev['existed'],
                    'value'   => $prev['value'],
                ];
            } elseif ($v['scope'] === 'seo_globals') {
                if (($v['kind'] ?? '') === 'aioseo_json') {
                    $raw_a = get_option($v['option'], '');
                    $was_string = is_string($raw_a);
                    $decoded_a = is_array($raw_a) ? $raw_a : ($was_string && trim($raw_a) !== '' ? json_decode($raw_a, true) : []);
                    $prev = is_array($decoded_a) ? self::get_nested_array_key($decoded_a, $v['key']) : ['existed' => false, 'value' => null];
                    $rollback_records[] = [
                        'kind'       => 'json_option_key',
                        'option'     => $v['option'],
                        'key'        => $v['key'],
                        'existed'    => $prev['existed'],
                        'value'      => $prev['value'],
                        'was_string' => $was_string,
                    ];
                } else {
                    $arr = get_option($v['option'], []);
                    $rollback_records[] = [
                        'kind'    => 'option_key',
                        'option'  => $v['option'],
                        'key'     => $v['key'],
                        'existed' => is_array($arr) && array_key_exists($v['key'], $arr),
                        'value'   => is_array($arr) ? ($arr[$v['key']] ?? null) : null,
                    ];
                }
            } elseif ($v['scope'] === 'woo_store_strings') {
                $wk = (string) ($v['kind'] ?? '');
                if ($wk === 'wapf_meta') {
                    $wpid = (int) $v['post_id'];
                    $grp = function_exists('get_post_meta') ? get_post_meta($wpid, '_wapf_fieldgroup', true) : [];
                    $rollback_records[] = [
                        'kind'     => 'post_meta_serialized',
                        'post_id'  => $wpid,
                        'meta_key' => '_wapf_fieldgroup',
                        'value'    => $grp,
                    ];
                } elseif ($wk === 'nested_option') {
                    $arr = get_option($v['option'], []);
                    $prev = is_array($arr) ? self::get_nested_array_key($arr, $v['field']) : ['existed' => false, 'value' => null];
                    $rollback_records[] = [
                        'kind'    => 'option_key',
                        'option'  => $v['option'],
                        'key'     => $v['field'],
                        'existed' => $prev['existed'],
                        'value'   => $prev['value'],
                    ];
                } elseif ($wk === 'option_key') {
                    $arr = get_option($v['option'], []);
                    $rollback_records[] = [
                        'kind'    => 'option_key',
                        'option'  => $v['option'],
                        'key'     => $v['field'],
                        'existed' => is_array($arr) && array_key_exists($v['field'], $arr),
                        'value'   => is_array($arr) ? ($arr[$v['field']] ?? null) : null,
                    ];
                } else {
                    $rollback_records[] = [
                        'kind'   => 'option',
                        'option' => $v['option'],
                        'value'  => get_option($v['option'], ''),
                    ];
                }
            } elseif ($v['scope'] === 'woo_emails') {
                if (in_array($v['option'], self::ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS, true)) {
                    $rollback_records[] = [
                        'kind'   => 'option',
                        'option' => $v['option'],
                        'value'  => get_option($v['option'], ''),
                    ];
                } else {
                    $arr = get_option($v['option'], []);
                    $rollback_records[] = [
                        'kind'   => 'option_key',
                        'option' => $v['option'],
                        'key'    => $v['field'],
                        'existed' => is_array($arr) && array_key_exists($v['field'], $arr),
                        'value'  => is_array($arr) ? ($arr[$v['field']] ?? null) : null,
                    ];
                }
            } elseif ($v['scope'] === 'widgets') {
                $arr = get_option($v['option'], []);
                $inst = (is_array($arr) && isset($arr[$v['instance_id']]) && is_array($arr[$v['instance_id']]))
                    ? $arr[$v['instance_id']]
                    : [];
                $rollback_records[] = [
                    'kind'        => 'widget_field',
                    'option'      => $v['option'],
                    'instance_id' => $v['instance_id'],
                    'field'       => $v['field'],
                    'existed'     => array_key_exists($v['field'], $inst),
                    'value'       => $inst[$v['field']] ?? null,
                ];
            } else {
                $p = get_post((int) $v['id']);
                $rollback_records[] = [
                    'kind'         => 'post_field',
                    'id'           => (int) $v['id'],
                    'field'        => $v['field'],
                    'post_title'   => $p ? (string) $p->post_title : '',
                    'post_excerpt' => $p ? (string) $p->post_excerpt : '',
                    'post_content' => $p ? (string) $p->post_content : '',
                    'menu_url'     => function_exists('get_post_meta') ? (string) get_post_meta((int) $v['id'], '_menu_item_url', true) : '',
                ];
            }
        }

        $snap_res = self::persist_snapshot($change_id, [
            'change_id'     => $change_id,
            'kind'          => 'site_strings',
            'scope'         => $scope,
            'before_sha256' => $before_sha,
            'records'       => $rollback_records,
            'recorded_gmt'  => gmdate('Y-m-d\TH:i:s\Z'),
        ]);
        if (is_wp_error($snap_res)) {
            $code = (string) $snap_res->get_error_code();
            return self::error_response($code, $snap_res->get_error_message(), $code === 'duplicate_change_id' ? 409 : 500);
        }

        foreach ($validated as $v) {
            if ($v['scope'] === 'theme_mods') {
                $opt = 'theme_mods_' . $v['stylesheet'];
                $mods = get_option($opt, []);
                if (!is_array($mods)) {
                    $mods = [];
                }
                self::set_nested_array_key($mods, $v['key'], $v['value'], false);
                update_option($opt, $mods);
            } elseif ($v['scope'] === 'seo_globals') {
                if (($v['kind'] ?? '') === 'aioseo_json') {
                    $raw_a = get_option($v['option'], '');
                    $was_string = !is_array($raw_a);
                    $arr = is_array($raw_a) ? $raw_a : (is_string($raw_a) && trim($raw_a) !== '' ? json_decode($raw_a, true) : []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    self::set_nested_array_key($arr, $v['key'], $v['value'], false);
                    update_option($v['option'], $was_string ? (string) wp_json_encode($arr, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES) : $arr);
                } else {
                    $arr = get_option($v['option'], []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    $arr[$v['key']] = $v['value'];
                    update_option($v['option'], $arr);
                }
            } elseif ($v['scope'] === 'woo_store_strings') {
                $wk = (string) ($v['kind'] ?? '');
                if ($wk === 'wapf_meta') {
                    $wpid = (int) $v['post_id'];
                    $grp = function_exists('get_post_meta') ? get_post_meta($wpid, '_wapf_fieldgroup', true) : [];
                    if (!is_array($grp)) {
                        $grp = [];
                    }
                    self::set_nested_array_key($grp, $v['field'], $v['value'], false);
                    update_post_meta($wpid, '_wapf_fieldgroup', $grp);
                    if (function_exists('clean_post_cache')) {
                        clean_post_cache($wpid);
                    }
                } elseif ($wk === 'nested_option') {
                    $arr = get_option($v['option'], []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    self::set_nested_array_key($arr, $v['field'], $v['value'], false);
                    update_option($v['option'], $arr);
                } elseif ($wk === 'option_key') {
                    $arr = get_option($v['option'], []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    $arr[$v['field']] = $v['value'];
                    update_option($v['option'], $arr);
                } else {
                    update_option($v['option'], $v['value']);
                }
            } elseif ($v['scope'] === 'woo_emails') {
                if (in_array($v['option'], self::ALLOWED_WOO_EMAIL_GLOBAL_OPTIONS, true)) {
                    update_option($v['option'], $v['value']);
                } else {
                    $arr = get_option($v['option'], []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    $arr[$v['field']] = $v['value'];
                    update_option($v['option'], $arr);
                }
            } elseif ($v['scope'] === 'widgets') {
                $arr = get_option($v['option'], []);
                if (!is_array($arr)) {
                    $arr = [];
                }
                if (!isset($arr[$v['instance_id']]) || !is_array($arr[$v['instance_id']])) {
                    $arr[$v['instance_id']] = [];
                }
                $arr[$v['instance_id']][$v['field']] = $v['value'];
                update_option($v['option'], $arr);
            } else {
                $pid = (int) $v['id'];
                if ($v['field'] === 'url') {
                    update_post_meta($pid, '_menu_item_url', $v['value']);
                } else {
                    $col = $v['field'] === 'title' ? 'post_title' : ($v['field'] === 'attr_title' ? 'post_excerpt' : 'post_content');
                    wp_update_post([
                        'ID' => $pid,
                        $col => function_exists('wp_slash') ? wp_slash($v['value']) : $v['value'],
                    ], true);
                }
                if (function_exists('clean_post_cache')) {
                    clean_post_cache($pid);
                }
            }
        }

        Azom_Ops_Bridge_Ops::flush_all_caches();
        $after_items = self::collect_site_strings($scope);
        $after_sha = self::canonical_sha256($after_items);
        $probe = Azom_Ops_Bridge_Ops::probe_canary_paths(['/'], Azom_Ops_Bridge_Ops::build_probe_headers());

        return new WP_REST_Response([
            'ok'            => true,
            'dry_run'       => false,
            'change_id'     => $change_id,
            'scope'         => $scope,
            'updates_count' => count($validated),
            'before_sha256' => $before_sha,
            'after_sha256'  => $after_sha,
            'canary_ok'     => !empty($probe['ok']),
            'canary_results' => is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [],
        ], 200);
    }

    // -----------------------------------------------------------------------
    // 3. Language Packs (wp-content/languages/ inventory & pure-PHP install)
    // -----------------------------------------------------------------------

    private static function scan_lang_dir_files(string $scan_dir, string $prefix, array &$files, int $limit = 500): void {
        if ($scan_dir === '' || !is_dir($scan_dir) || is_link($scan_dir) || count($files) >= $limit) {
            return;
        }
        $entries = @scandir($scan_dir) ?: [];
        sort($entries, SORT_STRING);
        foreach ($entries as $name) {
            if ($name === '.' || $name === '..' || $name[0] === '.') {
                continue;
            }
            $full = $scan_dir . '/' . $name;
            if (is_link($full) || !is_file($full)) {
                continue;
            }
            $lower = strtolower($name);
            if (
                substr($lower, -3) !== '.po'
                && substr($lower, -3) !== '.mo'
                && substr($lower, -4) !== '.pot'
                && substr($lower, -5) !== '.json'
                && substr($lower, -9) !== '.l10n.php'
            ) {
                continue;
            }
            $sz = @filesize($full);
            $sha = ($sz !== false && $sz <= 10485760) ? @hash_file('sha256', $full) : '';
            $files[] = [
                'path'   => ($prefix === '' ? $name : ($prefix . '/' . $name)),
                'bytes'  => $sz !== false ? (int) $sz : 0,
                'sha256' => is_string($sha) ? $sha : '',
            ];
            if (count($files) >= $limit) {
                return;
            }
        }
    }

    public static function handle_packs_get(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $wplang = (string) get_option('WPLANG', '');
        $active_locale = $wplang !== '' ? $wplang : (function_exists('get_locale') ? (string) get_locale() : 'en_US');
        $lang_dir = self::lang_root_dir();

        $files = [];
        $scan_limit = 2500;
        $active_theme_slug = function_exists('get_stylesheet') ? trim((string) get_stylesheet()) : '';
        $active_theme_text_domain = '';
        if (function_exists('wp_get_theme')) {
            $th = wp_get_theme();
            if (is_object($th) && method_exists($th, 'get')) {
                $active_theme_text_domain = trim((string) $th->get('TextDomain'));
            }
        }

        // 1. Scan active theme (and parent theme) bundled languages/ FIRST so theme .po files are never truncated.
        if (function_exists('get_theme_root')) {
            $theme_root = rtrim(str_replace('\\', '/', (string) get_theme_root()), '/');
            $theme_slugs = [];
            if ($active_theme_slug !== '') {
                $theme_slugs[] = $active_theme_slug;
            }
            if (function_exists('wp_get_theme')) {
                $th = wp_get_theme();
                if (is_object($th) && method_exists($th, 'get_template')) {
                    $tpl = trim((string) $th->get_template());
                    if ($tpl !== '' && !in_array($tpl, $theme_slugs, true)) {
                        $theme_slugs[] = $tpl;
                    }
                }
            }
            foreach ($theme_slugs as $tslug) {
                if (preg_match('/^[a-z0-9][a-z0-9_-]{0,63}$/i', $tslug) !== 1) {
                    continue;
                }
                self::scan_lang_dir_files($theme_root . '/' . $tslug . '/languages', 'theme/' . $tslug . '/languages', $files, $scan_limit);
            }
        }

        // 2. Scan custom Loco / WP_LANG_DIR trees (custom/themes first before generic plugin translations).
        $subdirs = ['loco/themes', 'loco/plugins', 'themes', '', 'plugins'];
        if ($lang_dir !== '' && is_dir($lang_dir) && !is_link($lang_dir)) {
            foreach ($subdirs as $sub) {
                $scan = $sub === '' ? $lang_dir : ($lang_dir . '/' . $sub);
                self::scan_lang_dir_files($scan, $sub, $files, $scan_limit);
                if (count($files) >= $scan_limit) {
                    break;
                }
            }
        }

        if (count($files) < $scan_limit && defined('WP_PLUGIN_DIR')) {
            $plugins_root = rtrim(str_replace('\\', '/', (string) WP_PLUGIN_DIR), '/');
            $active_plugins = (array) get_option('active_plugins', []);
            sort($active_plugins, SORT_STRING);
            foreach ($active_plugins as $pf) {
                if (!is_string($pf) || strpos($pf, '/') === false) {
                    continue;
                }
                $pslug = dirname($pf);
                if (preg_match('/^[a-z0-9][a-z0-9_-]{0,63}$/i', $pslug) !== 1) {
                    continue;
                }
                self::scan_lang_dir_files($plugins_root . '/' . $pslug . '/languages', 'plugin/' . $pslug . '/languages', $files, $scan_limit);
                if (count($files) >= $scan_limit) {
                    break;
                }
            }
        }

        $available_updates = [];
        if (function_exists('wp_get_translation_updates')) {
            foreach ((array) wp_get_translation_updates() as $upd) {
                if (is_object($upd)) {
                    $available_updates[] = [
                        'type'     => (string) ($upd->type ?? ''),
                        'slug'     => (string) ($upd->slug ?? ''),
                        'language' => (string) ($upd->language ?? ''),
                        'version'  => (string) ($upd->version ?? ''),
                    ];
                }
            }
        }

        return new WP_REST_Response([
            'ok'                       => true,
            'active_locale'            => $active_locale,
            'active_theme_slug'        => $active_theme_slug,
            'active_theme_text_domain' => $active_theme_text_domain,
            'allowed_locales'          => self::ALLOWED_LOCALES,
            'lang_dir_exists'          => ($lang_dir !== '' && is_dir($lang_dir) && !is_link($lang_dir)),
            'files_count'              => count($files),
            'files'                    => $files,
            'available_updates'        => $available_updates,
        ], 200);
    }

    /**
     * Resolve a real WordPress.org translation pack object containing a non-empty `package` ZIP URL
     * from wp_get_translation_updates() or translations_api().
     *
     * @return object|null
     */
    private static function resolve_language_pack_object(string $type, string $slug, string $locale) {
        if (function_exists('wp_get_translation_updates')) {
            foreach ((array) wp_get_translation_updates() as $upd) {
                if (!is_object($upd)) {
                    continue;
                }
                $u_type = (string) ($upd->type ?? '');
                $u_slug = (string) ($upd->slug ?? '');
                $u_lang = (string) ($upd->language ?? '');
                $u_pkg = trim((string) ($upd->package ?? ''));
                if ($u_type === $type && $u_lang === $locale && $u_pkg !== '' && ($slug === '' || $u_slug === $slug)) {
                    return $upd;
                }
            }
        }

        if (function_exists('translations_api')) {
            $api_type = $type === 'core' ? 'core' : ($type . 's');
            $args = [];
            if ($type === 'core') {
                global $wp_version;
                $args['version'] = is_string($wp_version ?? null) ? $wp_version : '';
            } else {
                if ($slug === '') {
                    return null;
                }
                $args['slug'] = $slug;
            }
            $api = translations_api($api_type, $args);
            if (!is_wp_error($api) && is_array($api) && !empty($api['translations']) && is_array($api['translations'])) {
                foreach ($api['translations'] as $tr) {
                    if (!is_array($tr)) {
                        continue;
                    }
                    $t_lang = (string) ($tr['language'] ?? '');
                    $t_pkg = trim((string) ($tr['package'] ?? ''));
                    if ($t_lang === $locale && $t_pkg !== '') {
                        return (object) [
                            'type'       => $type,
                            'slug'       => $slug !== '' ? $slug : 'default',
                            'language'   => $locale,
                            'version'    => (string) ($tr['version'] ?? ''),
                            'package'    => $t_pkg,
                            'autoupdate' => true,
                        ];
                    }
                }
            }
        }

        return null;
    }

    public static function handle_packs_install(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON payload.', 400);
        }
        $locale = trim((string) ($payload['locale'] ?? ''));
        if (!in_array($locale, self::ALLOWED_LOCALES, true)) {
            return self::error_response('invalid_locale', 'Locale must be one of: ' . implode(', ', self::ALLOWED_LOCALES), 400);
        }
        $type = sanitize_key((string) ($payload['type'] ?? 'core'));
        if (!in_array($type, self::ALLOWED_PACK_TYPES, true)) {
            return self::error_response('invalid_pack_type', 'Pack type must be core, plugin, or theme.', 400);
        }
        $slug = trim((string) ($payload['slug'] ?? ''));
        if ($slug !== '' && preg_match('/^[a-z0-9][a-z0-9_-]{0,60}$/', $slug) !== 1) {
            return self::error_response('invalid_slug', 'Invalid component slug.', 400);
        }
        if ($type !== 'core' && $slug === '') {
            return self::error_response('invalid_slug', 'Plugin and theme language packs require a component slug.', 400);
        }
        $switch_locale = !empty($payload['switch_locale']);
        $dry_run = !empty($payload['dry_run']);

        if ($dry_run) {
            return new WP_REST_Response([
                'ok'            => true,
                'dry_run'       => true,
                'locale'        => $locale,
                'type'          => $type,
                'slug'          => $slug,
                'switch_locale' => $switch_locale,
                'would_install' => true,
            ], 200);
        }

        if (defined('ABSPATH')) {
            foreach (['wp-admin/includes/file.php', 'wp-admin/includes/misc.php', 'wp-admin/includes/class-wp-upgrader.php', 'wp-admin/includes/translation-install.php'] as $inc) {
                $fp = ABSPATH . $inc;
                if (is_file($fp)) {
                    require_once $fp;
                }
            }
        }

        $installed = false;
        $upgrader_used = false;
        $package_url = '';
        if ($type === 'core' && function_exists('wp_download_language_pack')) {
            $upgrader_used = true;
            $res = wp_download_language_pack($locale);
            $installed = is_string($res) && $res !== '';
        }

        if (!$installed) {
            $pack = self::resolve_language_pack_object($type, $slug, $locale);
            if ($pack === null || trim((string) ($pack->package ?? '')) === '') {
                return self::error_response(
                    'pack_unavailable',
                    'No downloadable translation pack ZIP URL found for requested type/slug/locale.',
                    404,
                    false,
                    ['type' => $type, 'slug' => $slug, 'locale' => $locale]
                );
            }
            $package_url = (string) $pack->package;
            if (!class_exists('Language_Pack_Upgrader') || !method_exists('Language_Pack_Upgrader', 'bulk_upgrade')) {
                return self::error_response(
                    'upgrader_unavailable',
                    'WordPress Language_Pack_Upgrader is unavailable.',
                    500
                );
            }
            $skin = class_exists('Automatic_Upgrader_Skin') ? new \Automatic_Upgrader_Skin() : null;
            $upgrader = new \Language_Pack_Upgrader($skin);
            $upgrader_used = true;
            $res = $upgrader->bulk_upgrade([$pack]);
            $installed = ($res !== false && !is_wp_error($res));
        }

        $previous_wplang = (string) get_option('WPLANG', '');
        if ($switch_locale) {
            update_option('WPLANG', $locale);
        }
        Azom_Ops_Bridge_Ops::flush_all_caches();

        return new WP_REST_Response([
            'ok'              => true,
            'dry_run'         => false,
            'locale'          => $locale,
            'type'            => $type,
            'slug'            => $slug,
            'installed'       => $installed,
            'upgrader_used'   => $upgrader_used,
            'package_resolved' => $package_url !== '',
            'switch_locale'   => $switch_locale,
            'previous_wplang' => $previous_wplang,
            'active_locale'   => $switch_locale ? $locale : ($previous_wplang !== '' ? $previous_wplang : $locale),
        ], 200);
    }

    // -----------------------------------------------------------------------
    // 4. Gettext Catalogs (.po -> .mo + .l10n.php + Jed .json)
    // -----------------------------------------------------------------------

    private static function resolve_catalog_dir(string $scope, string $domain, bool $create = false) {
        if (!in_array($scope, self::ALLOWED_CATALOG_SCOPES, true)) {
            return new WP_Error('invalid_scope', 'Unsupported catalog scope.');
        }
        if (preg_match('/^[a-z0-9][a-z0-9_-]{0,63}$/', $domain) !== 1) {
            return new WP_Error('invalid_domain', 'Invalid text domain.');
        }

        if ($scope === 'theme' || $scope === 'plugin') {
            $root_info = Azom_Ops_Bridge_Snapshots::resolve_component_root_readonly($scope, $domain);
            if (is_wp_error($root_info)) {
                return $root_info;
            }
            if (empty($root_info['root_exists']) || $root_info['root_dir'] === '') {
                return new WP_Error('missing_component', 'Component directory not found.');
            }
            $base = rtrim(str_replace('\\', '/', (string) $root_info['root_dir']), '/');
            $target = $base . '/languages';
            if (is_link($target)) {
                return new WP_Error('symlink_blocked', 'Symlinked languages directory refused.');
            }
            if ($create && !is_dir($target) && !(function_exists('wp_mkdir_p') ? wp_mkdir_p($target) : @mkdir($target, 0755, true))) {
                return new WP_Error('dir_create_failed', 'Failed to create languages directory.');
            }
            return $target;
        }

        $lang_root = self::lang_root_dir();
        if ($lang_root === '' || is_link($lang_root)) {
            return new WP_Error('symlink_blocked', 'WP_LANG_DIR unavailable or symlinked.');
        }
        if ($create && !is_dir($lang_root) && !(function_exists('wp_mkdir_p') ? wp_mkdir_p($lang_root) : @mkdir($lang_root, 0755, true))) {
            return new WP_Error('dir_create_failed', 'Failed to create WP_LANG_DIR.');
        }
        $sub_map = [
            'loco_plugin' => 'loco/plugins',
            'loco_theme'  => 'loco/themes',
            'wp_plugin'   => 'plugins',
            'wp_theme'    => 'themes',
        ];
        $sub = $sub_map[$scope];
        $cursor = $lang_root;
        foreach (explode('/', $sub) as $part) {
            $cursor .= '/' . $part;
            if (is_link($cursor)) {
                return new WP_Error('symlink_blocked', 'Symlinked language subdirectory refused.');
            }
            if ($create && !is_dir($cursor) && !(function_exists('wp_mkdir_p') ? wp_mkdir_p($cursor) : @mkdir($cursor, 0755, true))) {
                return new WP_Error('dir_create_failed', 'Failed to create language subdirectory.');
            }
        }
        return $cursor;
    }

    private static function parse_po_string(string $raw): array {
        $entries = [];
        $lines = preg_split("/\r\n|\n|\r/", $raw) ?: [];
        $cur = ['context' => '', 'msgid' => null, 'msgid_plural' => null, 'msgstr' => null, 'msgstr_plural' => []];
        $active_field = '';
        $active_plural_idx = -1;

        $flush = static function () use (&$cur, &$entries): void {
            if ($cur['msgid'] !== null && $cur['msgid'] !== '') {
                $row = [
                    'context' => (string) $cur['context'],
                    'msgid'   => (string) $cur['msgid'],
                    'msgstr'  => (string) ($cur['msgstr'] ?? ''),
                ];
                if ($cur['msgid_plural'] !== null && $cur['msgid_plural'] !== '') {
                    ksort($cur['msgstr_plural'], SORT_NUMERIC);
                    $plurals = array_values($cur['msgstr_plural']);
                    $row['msgid_plural'] = (string) $cur['msgid_plural'];
                    $row['msgstr_plural'] = $plurals;
                    if (isset($plurals[0])) {
                        $row['msgstr'] = (string) $plurals[0];
                    }
                }
                $entries[] = $row;
            }
            $cur = ['context' => '', 'msgid' => null, 'msgid_plural' => null, 'msgstr' => null, 'msgstr_plural' => []];
        };

        $unquote = static function (string $s): string {
            $s = trim($s);
            if (strlen($s) >= 2 && $s[0] === '"' && substr($s, -1) === '"') {
                $inner = substr($s, 1, -1);
                return (string) preg_replace_callback('/\\\\([nrt"\\\\])/', static function (array $m): string {
                    $map = ['n' => "\n", 'r' => "\r", 't' => "\t", '"' => '"', '\\' => '\\'];
                    return $map[$m[1]] ?? $m[0];
                }, $inner);
            }
            return $s;
        };

        foreach ($lines as $line) {
            $t = trim($line);
            if ($t === '') {
                $flush();
                $active_field = '';
                $active_plural_idx = -1;
                continue;
            }
            if ($t[0] === '#') {
                continue;
            }
            if (strpos($t, 'msgctxt ') === 0) {
                $cur['context'] = $unquote(substr($t, 8));
                $active_field = 'context';
                $active_plural_idx = -1;
            } elseif (strpos($t, 'msgid_plural ') === 0) {
                $cur['msgid_plural'] = $unquote(substr($t, 13));
                $active_field = 'msgid_plural';
                $active_plural_idx = -1;
            } elseif (strpos($t, 'msgid ') === 0) {
                $cur['msgid'] = $unquote(substr($t, 6));
                $active_field = 'msgid';
                $active_plural_idx = -1;
            } elseif (preg_match('/^msgstr\[(\d+)\]\s+(.*)$/', $t, $pm)) {
                $pidx = (int) $pm[1];
                $cur['msgstr_plural'][$pidx] = $unquote($pm[2]);
                $active_field = 'msgstr_plural';
                $active_plural_idx = $pidx;
            } elseif (strpos($t, 'msgstr ') === 0) {
                $cur['msgstr'] = $unquote(substr($t, 7));
                $active_field = 'msgstr';
                $active_plural_idx = -1;
            } elseif ($t[0] === '"' && $active_field !== '') {
                if ($active_field === 'msgstr_plural' && $active_plural_idx >= 0) {
                    $cur['msgstr_plural'][$active_plural_idx] = (string) ($cur['msgstr_plural'][$active_plural_idx] ?? '') . $unquote($t);
                } else {
                    $cur[$active_field] = (string) ($cur[$active_field] ?? '') . $unquote($t);
                }
            }
        }
        $flush();
        return $entries;
    }

    private static function build_po_string(array $entries, string $domain, string $locale): string {
        $escape = static function (string $s): string {
            return str_replace(['\\', '"', "\r", "\n", "\t"], ['\\\\', '\\"', '\\r', '\\n', '\\t'], $s);
        };
        $out = "msgid \"\"\nmsgstr \"\"\n"
            . "\"Project-Id-Version: {$domain}\\n\"\n"
            . "\"Language: {$locale}\\n\"\n"
            . "\"MIME-Version: 1.0\\n\"\n"
            . "\"Content-Type: text/plain; charset=UTF-8\\n\"\n"
            . "\"Content-Transfer-Encoding: 8bit\\n\"\n"
            . "\"Plural-Forms: nplurals=2; plural=(n != 1);\\n\"\n\n";
        foreach ($entries as $e) {
            $ctx = (string) ($e['context'] ?? '');
            $id = (string) ($e['msgid'] ?? '');
            $id_plural = (string) ($e['msgid_plural'] ?? '');
            $str = (string) ($e['msgstr'] ?? '');
            if ($id === '') {
                continue;
            }
            if ($ctx !== '') {
                $out .= 'msgctxt "' . $escape($ctx) . "\"\n";
            }
            $out .= 'msgid "' . $escape($id) . "\"\n";
            if ($id_plural !== '') {
                $out .= 'msgid_plural "' . $escape($id_plural) . "\"\n";
                $plurals = isset($e['msgstr_plural']) && is_array($e['msgstr_plural']) && !empty($e['msgstr_plural'])
                    ? array_values($e['msgstr_plural'])
                    : [$str, $str];
                foreach ($plurals as $pidx => $pval) {
                    $out .= 'msgstr[' . (int) $pidx . '] "' . $escape((string) $pval) . "\"\n";
                }
                $out .= "\n";
            } else {
                $out .= 'msgstr "' . $escape($str) . "\"\n\n";
            }
        }
        return $out;
    }

    /**
     * Pure-PHP GNU Gettext MO binary compiler (or WP 6.5+ WP_Translation_File_MO when available).
     */
    private static function compile_mo_bytes(array $entries, string $locale, string $po_path = ''): string {
        if (
            $po_path !== ''
            && class_exists('WP_Translation_File_PO')
            && class_exists('WP_Translation_File_MO')
            && method_exists('WP_Translation_File_MO', 'export')
        ) {
            try {
                $po = new \WP_Translation_File_PO($po_path);
                $mo = new \WP_Translation_File_MO('');
                if (method_exists($mo, 'import') && $mo->import($po)) {
                    $exported = $mo->export();
                    if (is_string($exported) && strlen($exported) >= 28) {
                        return $exported;
                    }
                }
            } catch (\Throwable $e) {
                // Fall back to deterministic pure-PHP MO encoder below.
            }
        }

        $map = [
            '' => "Language: {$locale}\nMIME-Version: 1.0\nContent-Type: text/plain; charset=UTF-8\nContent-Transfer-Encoding: 8bit\nPlural-Forms: nplurals=2; plural=(n != 1);\n",
        ];
        foreach ($entries as $e) {
            $id = (string) ($e['msgid'] ?? '');
            $id_plural = (string) ($e['msgid_plural'] ?? '');
            $str = (string) ($e['msgstr'] ?? '');
            $ctx = (string) ($e['context'] ?? '');
            if ($id === '') {
                continue;
            }
            if ($id_plural !== '') {
                $plurals = isset($e['msgstr_plural']) && is_array($e['msgstr_plural'])
                    ? array_map('strval', array_values($e['msgstr_plural']))
                    : ($str !== '' ? [$str, $str] : []);
                if (empty($plurals) || implode('', $plurals) === '') {
                    continue;
                }
                $key = ($ctx !== '' ? ($ctx . "\x04") : '') . $id . "\0" . $id_plural;
                $map[$key] = implode("\0", $plurals);
            } else {
                if ($str === '') {
                    continue;
                }
                $key = $ctx !== '' ? ($ctx . "\x04" . $id) : $id;
                $map[$key] = $str;
            }
        }
        ksort($map, SORT_STRING);

        $count = count($map);
        $orig_table_offset = 28;
        $trans_table_offset = $orig_table_offset + ($count * 8);
        $strings_offset = $trans_table_offset + ($count * 8);

        $orig_table = '';
        $trans_table = '';
        $orig_strings = '';
        $trans_strings = '';

        $cur_orig_offset = $strings_offset;
        foreach (array_keys($map) as $orig) {
            $len = strlen($orig);
            $orig_table .= pack('VV', $len, $cur_orig_offset);
            $orig_strings .= $orig . "\0";
            $cur_orig_offset += $len + 1;
        }
        $cur_trans_offset = $cur_orig_offset;
        foreach ($map as $trans) {
            $len = strlen($trans);
            $trans_table .= pack('VV', $len, $cur_trans_offset);
            $trans_strings .= $trans . "\0";
            $cur_trans_offset += $len + 1;
        }

        $header = pack('V*', 0x950412de, 0, $count, $orig_table_offset, $trans_table_offset, 0, 0);
        return $header . $orig_table . $trans_table . $orig_strings . $trans_strings;
    }

    /**
     * Pure-PHP WP 6.5+ .l10n.php exporter (safe var_export array only, zero code exec).
     */
    private static function compile_l10n_php(array $entries, string $locale, string $po_path = ''): string {
        if (
            $po_path !== ''
            && class_exists('WP_Translation_File_PO')
            && class_exists('WP_Translation_File_PHP')
            && method_exists('WP_Translation_File_PHP', 'export')
        ) {
            try {
                $po = new \WP_Translation_File_PO($po_path);
                $php = new \WP_Translation_File_PHP('');
                if (method_exists($php, 'import') && $php->import($po)) {
                    $exported = $php->export();
                    if (is_string($exported) && strpos($exported, '<?php') === 0) {
                        return $exported;
                    }
                }
            } catch (\Throwable $e) {
                // Fall back to safe var_export emitter below.
            }
        }

        $messages = [];
        foreach ($entries as $e) {
            $id = (string) ($e['msgid'] ?? '');
            $id_plural = (string) ($e['msgid_plural'] ?? '');
            $str = (string) ($e['msgstr'] ?? '');
            $ctx = (string) ($e['context'] ?? '');
            if ($id === '') {
                continue;
            }
            $key = $ctx !== '' ? ($ctx . "\x04" . $id) : $id;
            if ($id_plural !== '') {
                $plurals = isset($e['msgstr_plural']) && is_array($e['msgstr_plural'])
                    ? array_map('strval', array_values($e['msgstr_plural']))
                    : ($str !== '' ? [$str, $str] : []);
                if (empty($plurals) || implode('', $plurals) === '') {
                    continue;
                }
                $messages[$key] = implode("\0", $plurals);
            } else {
                if ($str === '') {
                    continue;
                }
                $messages[$key] = $str;
            }
        }
        ksort($messages, SORT_STRING);
        $data = [
            'language'     => $locale,
            'mime-version' => '1.0',
            'content-type' => 'text/plain; charset=UTF-8',
            'plural-forms' => 'nplurals=2; plural=(n != 1);',
            'messages'     => $messages,
        ];
        return "<?php\nreturn " . var_export($data, true) . ";\n";
    }

    public static function handle_catalog_get(WP_REST_Request $request): WP_REST_Response {
        $scope = sanitize_key((string) ($request->get_param('scope') ?? 'loco_plugin'));
        $domain = trim((string) ($request->get_param('domain') ?? ''));
        $locale = trim((string) ($request->get_param('locale') ?? 'da_DK'));
        $format = sanitize_key((string) ($request->get_param('format') ?? 'po'));
        if (!in_array($format, ['po', 'pot'], true)) {
            return self::error_response('invalid_format', 'Format must be po or pot.', 400);
        }
        if ($format === 'po' && preg_match('/^[a-z]{2,3}_[A-Z]{2}$/', $locale) !== 1) {
            return self::error_response('invalid_locale', 'Invalid locale format.', 400);
        }

        $dir = self::resolve_catalog_dir($scope, $domain, false);
        if (is_wp_error($dir)) {
            return self::error_response((string) $dir->get_error_code(), $dir->get_error_message(), 400);
        }

        $filename = $format === 'pot' ? ($domain . '.pot') : ($domain . '-' . $locale . '.po');
        $target = rtrim((string) $dir, '/') . '/' . $filename;
        if ($scope === 'theme' && $format === 'po' && !is_file($target)) {
            $bare_filename = $locale . '.po';
            $bare_target = rtrim((string) $dir, '/') . '/' . $bare_filename;
            if (is_file($bare_target)) {
                $filename = $bare_filename;
                $target = $bare_target;
            }
        }
        if (is_link($target)) {
            return self::error_response('symlink_blocked', 'Symlinked catalog file refused.', 400);
        }
        $exists = is_file($target);
        $raw = '';
        if ($exists) {
            $sz = @filesize($target);
            if ($sz === false || $sz > self::MAX_CATALOG_BYTES) {
                return self::error_response('file_too_large', 'Catalog file exceeds 512 KiB limit.', 413);
            }
            $read = @file_get_contents($target);
            if (!is_string($read)) {
                return self::error_response('read_failed', 'Failed to read catalog file.', 500, true);
            }
            $raw = $read;
        }
        $text_domain = '';
        if ($raw !== '' && preg_match('/"X-Domain:\s*([a-z0-9][a-z0-9_-]{0,63})/i', $raw, $xd_m) === 1) {
            $text_domain = (string) $xd_m[1];
        }
        $entries = $raw !== '' ? self::parse_po_string($raw) : [];

        return new WP_REST_Response([
            'ok'            => true,
            'scope'         => $scope,
            'domain'        => $domain,
            'text_domain'   => $text_domain,
            'locale'        => $format === 'pot' ? '' : $locale,
            'format'        => $format,
            'filename'      => $filename,
            'exists'        => $exists,
            'bytes'         => strlen($raw),
            'before_sha256' => hash('sha256', $raw),
            'entry_count'   => count($entries),
            'entries'       => $entries,
            'raw_po'        => $raw,
        ], 200);
    }

    public static function handle_catalog_apply(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON payload.', 400);
        }
        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (!preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id.', 400);
        }
        $scope = sanitize_key((string) ($payload['scope'] ?? 'loco_plugin'));
        $domain = trim((string) ($payload['domain'] ?? ''));
        $locale = trim((string) ($payload['locale'] ?? ''));
        if (!in_array($locale, self::ALLOWED_LOCALES, true)) {
            return self::error_response('invalid_locale', 'Locale must be one of: ' . implode(', ', self::ALLOWED_LOCALES), 400);
        }
        $dry_run = !empty($payload['dry_run']);

        $dir = self::resolve_catalog_dir($scope, $domain, !$dry_run);
        if (is_wp_error($dir)) {
            return self::error_response((string) $dir->get_error_code(), $dir->get_error_message(), 400);
        }

        $po_content = '';
        $entries = [];
        if (isset($payload['po_content']) && is_string($payload['po_content'])) {
            $po_content = $payload['po_content'];
            if (strpos($po_content, "\0") !== false) {
                return self::error_response('invalid_po', 'Null byte refused in po_content.', 400);
            }
            if (strlen($po_content) > self::MAX_CATALOG_BYTES) {
                return self::error_response('payload_too_large', 'PO catalog exceeds 512 KiB limit.', 413);
            }
            $entries = self::parse_po_string($po_content);
        } elseif (isset($payload['entries']) && is_array($payload['entries'])) {
            foreach ($payload['entries'] as $row) {
                if (!is_array($row) || !isset($row['msgid']) || !is_string($row['msgid'])) {
                    return self::error_response('invalid_entries', 'Each entry requires a string msgid.', 400);
                }
                $item_entry = [
                    'context' => isset($row['context']) && is_string($row['context']) ? $row['context'] : '',
                    'msgid'   => $row['msgid'],
                    'msgstr'  => isset($row['msgstr']) && is_string($row['msgstr']) ? $row['msgstr'] : '',
                ];
                if (isset($row['msgid_plural']) && is_string($row['msgid_plural']) && $row['msgid_plural'] !== '') {
                    $item_entry['msgid_plural'] = $row['msgid_plural'];
                    if (isset($row['msgstr_plural']) && is_array($row['msgstr_plural'])) {
                        $item_entry['msgstr_plural'] = array_map('strval', array_values($row['msgstr_plural']));
                        if ($item_entry['msgstr'] === '' && isset($item_entry['msgstr_plural'][0])) {
                            $item_entry['msgstr'] = $item_entry['msgstr_plural'][0];
                        }
                    }
                }
                $entries[] = $item_entry;
            }
            $po_content = self::build_po_string($entries, $domain, $locale);
            if (strlen($po_content) > self::MAX_CATALOG_BYTES) {
                return self::error_response('payload_too_large', 'Compiled PO catalog exceeds 512 KiB limit.', 413);
            }
        } else {
            return self::error_response('missing_catalog', 'Provide po_content or entries.', 400);
        }

        $jed_json = null;
        $jed_hash = '';
        if (array_key_exists('jed_json', $payload) && $payload['jed_json'] !== null) {
            if (is_array($payload['jed_json'])) {
                $encoded_jed = wp_json_encode($payload['jed_json'], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
                if (!is_string($encoded_jed)) {
                    return self::error_response('invalid_jed_json', 'Failed to encode jed_json.', 400);
                }
                $jed_json = $encoded_jed;
            } elseif (is_string($payload['jed_json'])) {
                $decoded_jed = json_decode($payload['jed_json'], true);
                if (json_last_error() !== JSON_ERROR_NONE || !is_array($decoded_jed)) {
                    return self::error_response('invalid_jed_json', 'jed_json must be valid JSON.', 422);
                }
                $jed_json = $payload['jed_json'];
            } else {
                return self::error_response('invalid_jed_json', 'jed_json must be a JSON string or object.', 400);
            }
            if (strlen($jed_json) > self::MAX_CATALOG_BYTES) {
                return self::error_response('payload_too_large', 'jed_json exceeds 512 KiB limit.', 413);
            }
            $jed_hash = strtolower(trim((string) ($payload['jed_hash'] ?? '')));
            if ($jed_hash === '' || preg_match('/^[a-f0-9]{32}$/', $jed_hash) !== 1) {
                return self::error_response('invalid_jed_hash', 'jed_hash must be a 32-char lowercase hex MD5 script hash.', 400);
            }
        }

        $base = rtrim((string) $dir, '/') . '/' . $domain . '-' . $locale;
        $po_path = $base . '.po';
        $mo_path = $base . '.mo';
        $php_path = $base . '.l10n.php';
        $json_path = $jed_json !== null ? ($base . '-' . $jed_hash . '.json') : '';

        foreach (array_filter([$po_path, $mo_path, $php_path, $json_path]) as $chk) {
            if (is_link($chk)) {
                return self::error_response('symlink_blocked', 'Symlinked catalog target refused.', 400);
            }
        }

        $prev_po = is_file($po_path) ? (string) @file_get_contents($po_path) : '';
        $before_sha = hash('sha256', $prev_po);
        $expected_sha = strtolower(trim((string) ($payload['expected_before_sha256'] ?? '')));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return self::error_response(
                'stale_digest',
                'PO catalog changed before apply; expected_before_sha256 mismatch.',
                409,
                false,
                ['before_sha256' => $before_sha]
            );
        }

        $after_sha = hash('sha256', $po_content);
        if ($dry_run) {
            return new WP_REST_Response([
                'ok'            => true,
                'dry_run'       => true,
                'change_id'     => $change_id,
                'scope'         => $scope,
                'domain'        => $domain,
                'locale'        => $locale,
                'entry_count'   => count($entries),
                'before_sha256' => $before_sha,
                'after_sha256'  => $after_sha,
                'would_write'   => true,
            ], 200);
        }

        // Snapshot prior files before mutating disk.
        $snap_files = [];
        foreach (array_filter([$po_path, $mo_path, $php_path, $json_path]) as $f_path) {
            $ex = is_file($f_path);
            $snap_files[$f_path] = [
                'existed' => $ex,
                'b64'     => $ex ? base64_encode((string) @file_get_contents($f_path)) : '',
            ];
        }
        $snap_res = self::persist_snapshot($change_id, [
            'change_id'     => $change_id,
            'kind'          => 'i18n_catalog',
            'scope'         => $scope,
            'domain'        => $domain,
            'locale'        => $locale,
            'before_sha256' => $before_sha,
            'files'         => $snap_files,
            'recorded_gmt'  => gmdate('Y-m-d\TH:i:s\Z'),
        ]);
        if (is_wp_error($snap_res)) {
            $code = (string) $snap_res->get_error_code();
            return self::error_response($code, $snap_res->get_error_message(), $code === 'duplicate_change_id' ? 409 : 500);
        }

        if (!self::atomic_write_file($po_path, $po_content, 0644)) {
            return self::error_response('write_failed', 'Failed to write .po file.', 500, true);
        }
        $mo_bytes = self::compile_mo_bytes($entries, $locale, $po_path);
        $l10n_php = self::compile_l10n_php($entries, $locale, $po_path);
        if (!self::atomic_write_file($mo_path, $mo_bytes, 0644) || !self::atomic_write_file($php_path, $l10n_php, 0644)) {
            return self::error_response('write_failed', 'Failed to write compiled .mo/.l10n.php files.', 500, true);
        }
        $written = [basename($po_path), basename($mo_path), basename($php_path)];
        if ($jed_json !== null && $json_path !== '') {
            if (!self::atomic_write_file($json_path, $jed_json, 0644)) {
                return self::error_response('write_failed', 'Failed to write Jed .json file.', 500, true);
            }
            $written[] = basename($json_path);
        }

        Azom_Ops_Bridge_Ops::flush_all_caches();

        return new WP_REST_Response([
            'ok'            => true,
            'dry_run'       => false,
            'change_id'     => $change_id,
            'scope'         => $scope,
            'domain'        => $domain,
            'locale'        => $locale,
            'entry_count'   => count($entries),
            'files_written' => $written,
            'before_sha256' => $before_sha,
            'after_sha256'  => $after_sha,
        ], 200);
    }

    // -----------------------------------------------------------------------
    // 5. Vault Rollback Dispatch for elementor / site_strings / i18n_catalog
    // -----------------------------------------------------------------------

    private static function is_allowed_catalog_rollback_path(string $fpath): bool {
        if ($fpath === '' || strpos($fpath, "\0") !== false) {
            return false;
        }
        $norm = str_replace('\\', '/', $fpath);
        if (strpos($norm, '..') !== false || is_link($fpath)) {
            return false;
        }
        $lower = strtolower(basename($norm));
        if (
            substr($lower, -3) !== '.po'
            && substr($lower, -3) !== '.mo'
            && substr($lower, -9) !== '.l10n.php'
            && substr($lower, -5) !== '.json'
        ) {
            return false;
        }
        $parent = dirname($norm);
        if (is_link($parent)) {
            return false;
        }
        $lang_root = self::lang_root_dir();
        if ($lang_root !== '' && strpos($norm, $lang_root . '/') === 0) {
            return true;
        }
        if (defined('WP_CONTENT_DIR')) {
            $content = rtrim(str_replace('\\', '/', (string) WP_CONTENT_DIR), '/');
            if ($content !== '' && strpos($norm, $content . '/') === 0) {
                $rel = substr($norm, strlen($content) + 1);
                if (preg_match('#^(?:themes|plugins)/[a-z0-9][a-z0-9_-]{0,63}/languages/[^/]+$#i', $rel) === 1) {
                    return true;
                }
            }
        }
        return false;
    }

    public static function rollback_snapshot(string $change_id, array $snap_data, array $payload): WP_REST_Response {
        $kind = (string) ($snap_data['kind'] ?? '');
        $probe_health = !empty($payload['probe_health']);

        if ($kind === 'elementor') {
            $post_id = (int) ($snap_data['post_id'] ?? 0);
            if ($post_id <= 0 || !array_key_exists('before_raw', $snap_data)) {
                return self::error_response('snapshot_corrupt', 'Elementor snapshot missing post_id or before_raw.', 500);
            }
            $raw = (string) $snap_data['before_raw'];
            if ($raw === '') {
                delete_post_meta($post_id, '_elementor_data');
            } else {
                update_post_meta($post_id, '_elementor_data', function_exists('wp_slash') ? wp_slash($raw) : $raw);
            }
            self::clear_elementor_cache($post_id);
        } elseif ($kind === 'site_strings') {
            $records = $snap_data['records'] ?? null;
            if (!is_array($records)) {
                return self::error_response('snapshot_corrupt', 'Site-strings snapshot missing records.', 500);
            }
            foreach (array_reverse($records) as $rec) {
                if (!is_array($rec)) {
                    continue;
                }
                $rk = (string) ($rec['kind'] ?? '');
                if ($rk === 'option') {
                    update_option((string) $rec['option'], $rec['value']);
                } elseif ($rk === 'option_key') {
                    $opt_name = (string) $rec['option'];
                    $key_name = (string) $rec['key'];
                    $arr = get_option($opt_name, []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    if (strpos($key_name, '.') !== false) {
                        self::set_nested_array_key($arr, $key_name, $rec['value'], empty($rec['existed']));
                    } elseif (empty($rec['existed'])) {
                        unset($arr[$key_name]);
                    } else {
                        $arr[$key_name] = $rec['value'];
                    }
                    update_option($opt_name, $arr);
                } elseif ($rk === 'json_option_key') {
                    $opt_name = (string) $rec['option'];
                    $key_name = (string) $rec['key'];
                    $raw_a = get_option($opt_name, '');
                    $arr = is_array($raw_a) ? $raw_a : (is_string($raw_a) && trim($raw_a) !== '' ? json_decode($raw_a, true) : []);
                    if (!is_array($arr)) {
                        $arr = [];
                    }
                    self::set_nested_array_key($arr, $key_name, $rec['value'], empty($rec['existed']));
                    $was_str = !array_key_exists('was_string', $rec) || !empty($rec['was_string']);
                    update_option($opt_name, $was_str ? (string) wp_json_encode($arr, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES) : $arr);
                } elseif ($rk === 'post_meta_serialized') {
                    $wpid = (int) ($rec['post_id'] ?? 0);
                    $mkey = (string) ($rec['meta_key'] ?? '');
                    if ($wpid > 0 && $mkey === '_wapf_fieldgroup') {
                        update_post_meta($wpid, $mkey, $rec['value']);
                        if (function_exists('clean_post_cache')) {
                            clean_post_cache($wpid);
                        }
                    }
                } elseif ($rk === 'widget_field') {
                    $arr = get_option((string) $rec['option'], []);
                    $iid = (int) ($rec['instance_id'] ?? -1);
                    if (is_array($arr) && isset($arr[$iid]) && is_array($arr[$iid])) {
                        if (empty($rec['existed'])) {
                            unset($arr[$iid][(string) $rec['field']]);
                        } else {
                            $arr[$iid][(string) $rec['field']] = $rec['value'];
                        }
                        update_option((string) $rec['option'], $arr);
                    }
                } elseif ($rk === 'post_field') {
                    $pid = (int) ($rec['id'] ?? 0);
                    if ($pid > 0) {
                        if (($rec['field'] ?? '') === 'url') {
                            update_post_meta($pid, '_menu_item_url', (string) ($rec['menu_url'] ?? ''));
                        } else {
                            wp_update_post([
                                'ID'           => $pid,
                                'post_title'   => function_exists('wp_slash') ? wp_slash((string) ($rec['post_title'] ?? '')) : (string) ($rec['post_title'] ?? ''),
                                'post_excerpt' => function_exists('wp_slash') ? wp_slash((string) ($rec['post_excerpt'] ?? '')) : (string) ($rec['post_excerpt'] ?? ''),
                                'post_content' => function_exists('wp_slash') ? wp_slash((string) ($rec['post_content'] ?? '')) : (string) ($rec['post_content'] ?? ''),
                            ], true);
                        }
                        if (function_exists('clean_post_cache')) {
                            clean_post_cache($pid);
                        }
                    }
                }
            }
            Azom_Ops_Bridge_Ops::flush_all_caches();
        } elseif ($kind === 'i18n_catalog') {
            $files = $snap_data['files'] ?? null;
            if (!is_array($files)) {
                return self::error_response('snapshot_corrupt', 'i18n_catalog snapshot missing files.', 500);
            }
            foreach (array_keys($files) as $fpath_chk) {
                if (!is_string($fpath_chk) || !self::is_allowed_catalog_rollback_path($fpath_chk)) {
                    return self::error_response(
                        'invalid_rollback_path',
                        'Catalog rollback path outside allowed WP_LANG_DIR or theme/plugin languages directory.',
                        403
                    );
                }
            }
            foreach ($files as $fpath => $st) {
                if (!is_string($fpath) || !is_array($st) || is_link($fpath)) {
                    continue;
                }
                if (empty($st['existed'])) {
                    if (is_file($fpath)) {
                        @unlink($fpath);
                        if (substr(strtolower($fpath), -4) === '.php') {
                            Azom_Ops_Bridge_Snapshots::invalidate_opcache($fpath);
                        }
                    }
                } else {
                    $decoded = base64_decode((string) ($st['b64'] ?? ''), true);
                    if ($decoded !== false) {
                        self::atomic_write_file($fpath, $decoded, 0644);
                    }
                }
            }
            Azom_Ops_Bridge_Ops::flush_all_caches();
        } else {
            return self::error_response('snapshot_corrupt', 'Unsupported i18n snapshot kind.', 500);
        }

        $http_status = 200;
        $canary_results = [];
        if ($probe_health) {
            $probe = Azom_Ops_Bridge_Ops::probe_canary_paths(['/'], Azom_Ops_Bridge_Ops::build_probe_headers());
            $http_status = (int) ($probe['http_status'] ?? 500);
            $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
        }

        $resp = [
            'ok'          => true,
            'change_id'   => $change_id,
            'kind'        => $kind,
            'restored'    => true,
            'http_status' => $http_status,
        ];
        if ($probe_health) {
            $resp['canary_results'] = $canary_results;
        }
        return new WP_REST_Response($resp, 200);
    }
}
