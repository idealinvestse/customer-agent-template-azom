<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Seo {
    private const ALLOWED_OBJECT_TYPES = ['product', 'page', 'post'];
    private const ALLOWED_TERM_TAXONOMIES = ['product_cat', 'product_tag'];
    private const MAX_BATCH_ITEMS = 50;
    private const MAX_REDIRECTS_ITEMS = 100;
    private const MAX_REDIRECTS_READ = 200;
    private const ALLOWED_REDIRECT_CODES = [301, 302, 307, 308, 410, 451];
    private const ALLOWED_META_FIELDS = [
        'meta_title',
        'meta_description',
        'focus_keyphrase',
        'canonical',
        'robots',
        'og_title',
        'og_description',
        'schema_type',
        'slug',
        'title',
        'excerpt',
    ];
    private const ALLOWED_MEDIA_FIELDS = [
        'alt_text',
        'title',
        'caption',
        'description',
    ];
    private const ALLOWED_ROBOTS_TOKENS = [
        'index',
        'noindex',
        'follow',
        'nofollow',
        'noarchive',
        'nosnippet',
        'noimageindex',
    ];

    /**
     * Strict allowlist of writable postmeta/termmeta keys per detected SEO plugin.
     * Never writes arbitrary user-supplied meta keys.
     */
    private const PLUGIN_META_MAP = [
        'yoast' => [
            'meta_title'       => '_yoast_wpseo_title',
            'meta_description' => '_yoast_wpseo_metadesc',
            'focus_keyphrase'  => '_yoast_wpseo_focuskw',
            'canonical'        => '_yoast_wpseo_canonical',
            'og_title'         => '_yoast_wpseo_opengraph-title',
            'og_description'   => '_yoast_wpseo_opengraph-description',
            'schema_type'      => '_yoast_wpseo_schema_article_type',
        ],
        'rankmath' => [
            'meta_title'       => 'rank_math_title',
            'meta_description' => 'rank_math_description',
            'focus_keyphrase'  => 'rank_math_focus_keyword',
            'canonical'        => 'rank_math_canonical_url',
            'og_title'         => 'rank_math_facebook_title',
            'og_description'   => 'rank_math_facebook_description',
            'schema_type'      => 'rank_math_rich_snippet',
        ],
        'aioseo' => [
            'meta_title'       => '_aioseo_title',
            'meta_description' => '_aioseo_description',
            'focus_keyphrase'  => '_aioseo_keywords',
            'canonical'        => '_aioseo_canonical_url',
            'og_title'         => '_aioseo_og_title',
            'og_description'   => '_aioseo_og_description',
            'schema_type'      => '_aioseo_schema_type',
        ],
        'seopress' => [
            'meta_title'       => '_seopress_titles_title',
            'meta_description' => '_seopress_titles_desc',
            'focus_keyphrase'  => '_seopress_analysis_target_kw',
            'canonical'        => '_seopress_robots_canonical',
            'og_title'         => '_seopress_social_fb_title',
            'og_description'   => '_seopress_social_fb_desc',
            'schema_type'      => '_seopress_pro_rich_snippets_type',
        ],
        'none' => [
            'meta_title'       => '_azom_seo_title',
            'meta_description' => '_azom_seo_description',
            'focus_keyphrase'  => '_azom_seo_focus_keyphrase',
            'canonical'        => '_azom_seo_canonical',
            'og_title'         => '_azom_seo_og_title',
            'og_description'   => '_azom_seo_og_description',
            'schema_type'      => '_azom_seo_schema_type',
        ],
    ];

    private static array $table_columns_cache = [];

    private static function error_response(
        string $error_code,
        string $message,
        int $status = 400,
        bool $retryable = false,
        array $extra = []
    ): WP_REST_Response {
        if (class_exists('Azom_Ops_Bridge_Auth') && method_exists(Azom_Ops_Bridge_Auth::class, 'error_response')) {
            return Azom_Ops_Bridge_Auth::error_response($error_code, $message, $status, $retryable, $extra);
        }
        return new WP_REST_Response(array_merge([
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ], $extra), $status);
    }

    public static function detect_seo_plugin(): array {
        if (defined('WPSEO_VERSION') || class_exists('WPSEO_Meta')) {
            return [
                'slug'    => 'yoast',
                'version' => defined('WPSEO_VERSION') ? (string) WPSEO_VERSION : '',
            ];
        }
        if (defined('RANK_MATH_VERSION') || class_exists('RankMath')) {
            return [
                'slug'    => 'rankmath',
                'version' => defined('RANK_MATH_VERSION') ? (string) RANK_MATH_VERSION : '',
            ];
        }
        if (defined('AIOSEO_VERSION') || function_exists('aioseo')) {
            return [
                'slug'    => 'aioseo',
                'version' => defined('AIOSEO_VERSION') ? (string) AIOSEO_VERSION : '',
            ];
        }
        if (defined('SEOPRESS_VERSION')) {
            return [
                'slug'    => 'seopress',
                'version' => (string) SEOPRESS_VERSION,
            ];
        }
        return [
            'slug'    => 'none',
            'version' => '',
        ];
    }

    public static function handle_overview(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $detected = self::detect_seo_plugin();
        $home = trailingslashit((string) home_url('/'));

        $sitemap_urls = [];
        if ($detected['slug'] === 'yoast' || $detected['slug'] === 'rankmath') {
            $sitemap_urls[] = $home . 'sitemap_index.xml';
        } elseif ($detected['slug'] === 'aioseo' || $detected['slug'] === 'seopress') {
            $sitemap_urls[] = $home . 'sitemap.xml';
        }
        $sitemap_urls[] = $home . 'wp-sitemap.xml';
        $sitemap_urls = array_values(array_unique($sitemap_urls));

        $counts = [
            'products' => self::count_post_type('product'),
            'pages'    => self::count_post_type('page'),
            'posts'    => self::count_post_type('post'),
            'media'    => self::count_attachments(),
        ];
        if (taxonomy_exists('product_cat')) {
            $counts['product_cat'] = self::count_taxonomy_terms('product_cat');
        }
        if (taxonomy_exists('product_tag')) {
            $counts['product_tag'] = self::count_taxonomy_terms('product_tag');
        }

        return new WP_REST_Response([
            'ok'                  => true,
            'seo_plugin'          => $detected['slug'],
            'seo_plugin_version'  => $detected['version'],
            'blog_public'         => (string) get_option('blog_public', '1') !== '0',
            'permalink_structure' => (string) get_option('permalink_structure', ''),
            'home_url'            => rtrim($home, '/'),
            'sitemap_urls'        => $sitemap_urls,
            'robots_url'          => $home . 'robots.txt',
            'multilingual'        => Azom_Ops_Bridge_Translations::detect_provider(),
            'counts'              => $counts,
        ], 200);
    }

    public static function handle_entities(WP_REST_Request $request): WP_REST_Response {
        $detected = self::detect_seo_plugin();
        $plugin = $detected['slug'];

        $raw_type = strtolower(trim((string) ($request->get_param('object_type') ?? 'all')));
        $home_host = (string) wp_parse_url((string) home_url('/'), PHP_URL_HOST);
        $search = trim((string) ($request->get_param('search') ?? ''));
        $missing_meta_raw = $request->get_param('missing_meta_only');
        $missing_meta_only = in_array(strtolower(trim((string) ($missing_meta_raw ?? ''))), ['1', 'true', 'yes'], true);
        $limit = max(1, min(100, (int) ($request->get_param('limit') ?? 50)));
        $page = max(1, (int) ($request->get_param('page') ?? 1));

        if ($raw_type === 'term') {
            return self::handle_term_entities(
                $request,
                $plugin,
                $home_host,
                $search,
                $missing_meta_only,
                $limit,
                $page
            );
        }

        if ($raw_type === '' || $raw_type === 'all') {
            $post_types = [];
            foreach (self::ALLOWED_OBJECT_TYPES as $pt) {
                if (post_type_exists($pt)) {
                    $post_types[] = $pt;
                }
            }
            if (!$post_types) {
                $post_types = ['page', 'post'];
            }
        } elseif (in_array($raw_type, self::ALLOWED_OBJECT_TYPES, true)) {
            $post_types = [$raw_type];
        } else {
            return self::error_response('unsupported_object_type', 'Unsupported object_type', 400);
        }

        $object_id_raw = $request->get_param('object_id');
        if ($object_id_raw !== null && trim((string) $object_id_raw) !== '') {
            $object_id = absint($object_id_raw);
            if ($object_id <= 0) {
                return self::error_response('invalid_object_id', 'Invalid object_id', 400);
            }
            $post = get_post($object_id);
            $entities = [];
            if (
                $post instanceof WP_Post
                && in_array($post->post_type, $post_types, true)
                && in_array($post->post_status, ['publish', 'draft', 'private'], true)
            ) {
                self::prime_post_entity_caches([$post]);
                $entities[] = self::build_entity_row($post, $plugin, $home_host);
            }
            return new WP_REST_Response([
                'ok'         => true,
                'seo_plugin' => $plugin,
                'entities'   => $entities,
                'total'      => count($entities),
            ], 200);
        }

        if ($missing_meta_only) {
            $query_args = [
                'post_type'              => $post_types,
                'post_status'            => ['publish', 'draft', 'private'],
                'posts_per_page'         => 500,
                'paged'                  => 1,
                'orderby'                => 'ID',
                'order'                  => 'ASC',
                'no_found_rows'          => true,
                'update_post_term_cache' => false,
            ];
            if ($search !== '') {
                $query_args['s'] = $search;
            }
            $query = new WP_Query($query_args);
            $posts = array_values(array_filter($query->posts, static function ($p): bool {
                return $p instanceof WP_Post;
            }));
            self::prime_post_entity_caches($posts);
            $filtered = [];
            foreach ($posts as $post) {
                $row = self::build_entity_row($post, $plugin, $home_host);
                if (trim((string) $row['meta_title']) === '' || trim((string) $row['meta_description']) === '') {
                    $filtered[] = $row;
                }
            }
            $offset = ($page - 1) * $limit;
            return new WP_REST_Response([
                'ok'         => true,
                'seo_plugin' => $plugin,
                'entities'   => array_slice($filtered, $offset, $limit),
                'total'      => count($filtered),
            ], 200);
        }

        $query_args = [
            'post_type'              => $post_types,
            'post_status'            => ['publish', 'draft', 'private'],
            'posts_per_page'         => $limit,
            'paged'                  => $page,
            'orderby'                => 'ID',
            'order'                  => 'ASC',
            'no_found_rows'          => false,
            'update_post_term_cache' => false,
        ];
        if ($search !== '') {
            $query_args['s'] = $search;
        }
        $query = new WP_Query($query_args);

        $posts = array_values(array_filter($query->posts, static function ($p): bool {
            return $p instanceof WP_Post;
        }));
        self::prime_post_entity_caches($posts);

        $entities = [];
        foreach ($posts as $post) {
            $entities[] = self::build_entity_row($post, $plugin, $home_host);
        }

        return new WP_REST_Response([
            'ok'         => true,
            'seo_plugin' => $plugin,
            'entities'   => $entities,
            'total'      => (int) $query->found_posts,
        ], 200);
    }

    private static function handle_term_entities(
        WP_REST_Request $request,
        string $plugin,
        string $home_host,
        string $search,
        bool $missing_meta_only,
        int $limit,
        int $page
    ): WP_REST_Response {
        $taxonomy = sanitize_key((string) ($request->get_param('taxonomy') ?? 'product_cat'));
        if ($taxonomy === '') {
            $taxonomy = 'product_cat';
        }
        if (!in_array($taxonomy, self::ALLOWED_TERM_TAXONOMIES, true)) {
            return self::error_response('unsupported_taxonomy', 'Unsupported taxonomy; allowed: product_cat, product_tag', 400);
        }
        if (!taxonomy_exists($taxonomy)) {
            return new WP_REST_Response([
                'ok'         => true,
                'seo_plugin' => $plugin,
                'taxonomy'   => $taxonomy,
                'entities'   => [],
                'total'      => 0,
            ], 200);
        }

        $object_id_raw = $request->get_param('object_id');
        if ($object_id_raw !== null && trim((string) $object_id_raw) !== '') {
            $term_id = absint($object_id_raw);
            if ($term_id <= 0) {
                return self::error_response('invalid_object_id', 'Invalid object_id', 400);
            }
            $term = get_term($term_id, $taxonomy);
            $entities = [];
            if ($term instanceof WP_Term && !is_wp_error($term)) {
                self::prime_term_entity_caches([$term]);
                $entities[] = self::build_term_row($term, $taxonomy, $plugin, $home_host);
            }
            return new WP_REST_Response([
                'ok'         => true,
                'seo_plugin' => $plugin,
                'taxonomy'   => $taxonomy,
                'entities'   => $entities,
                'total'      => count($entities),
            ], 200);
        }

        $term_args = [
            'taxonomy'   => $taxonomy,
            'hide_empty' => false,
            'orderby'    => 'term_id',
            'order'      => 'ASC',
        ];
        if ($search !== '') {
            $term_args['search'] = $search;
        }

        if ($missing_meta_only) {
            $term_args['number'] = 500;
            $term_args['offset'] = 0;
            $raw_terms = get_terms($term_args);
            $terms = is_array($raw_terms) ? array_values(array_filter($raw_terms, static function ($t): bool {
                return $t instanceof WP_Term;
            })) : [];
            self::prime_term_entity_caches($terms);
            $filtered = [];
            foreach ($terms as $term) {
                $row = self::build_term_row($term, $taxonomy, $plugin, $home_host);
                if (trim((string) $row['meta_title']) === '' || trim((string) $row['meta_description']) === '') {
                    $filtered[] = $row;
                }
            }
            $offset = ($page - 1) * $limit;
            return new WP_REST_Response([
                'ok'         => true,
                'seo_plugin' => $plugin,
                'taxonomy'   => $taxonomy,
                'entities'   => array_slice($filtered, $offset, $limit),
                'total'      => count($filtered),
            ], 200);
        }

        $count_args = ['taxonomy' => $taxonomy, 'hide_empty' => false];
        if ($search !== '') {
            $count_args['search'] = $search;
        }
        $total_raw = wp_count_terms($count_args);
        $total = is_wp_error($total_raw) ? 0 : (int) $total_raw;

        $term_args['number'] = $limit;
        $term_args['offset'] = ($page - 1) * $limit;
        $raw_terms = get_terms($term_args);
        $terms = is_array($raw_terms) ? array_values(array_filter($raw_terms, static function ($t): bool {
            return $t instanceof WP_Term;
        })) : [];
        self::prime_term_entity_caches($terms);

        $entities = [];
        foreach ($terms as $term) {
            $entities[] = self::build_term_row($term, $taxonomy, $plugin, $home_host);
        }

        return new WP_REST_Response([
            'ok'         => true,
            'seo_plugin' => $plugin,
            'taxonomy'   => $taxonomy,
            'entities'   => $entities,
            'total'      => $total,
        ], 200);
    }

    public static function handle_update_meta(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($change_id === '' || strlen($change_id) > 80 || !preg_match('/^[A-Za-z0-9._-]+$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }

        $detected = self::detect_seo_plugin();
        $plugin = $detected['slug'];

        $prepared = self::prepare_meta_update_item($payload, $plugin);
        if (is_wp_error($prepared)) {
            $data = $prepared->get_error_data();
            $status = is_array($data) && isset($data['status']) ? (int) $data['status'] : 400;
            $extra = is_array($data) ? $data : [];
            unset($extra['status']);
            return self::error_response((string) $prepared->get_error_code(), $prepared->get_error_message(), $status, false, $extra);
        }

        $applied = self::apply_prepared_meta_update($prepared, $plugin);
        if (!$applied['ok']) {
            return self::error_response(
                (string) ($applied['error_code'] ?? 'meta_update_failed'),
                (string) ($applied['error'] ?? 'SEO meta update failed'),
                500
            );
        }

        Azom_Ops_Bridge_Ops::flush_all_caches();

        $after_info = self::reload_meta_snapshot($prepared, $plugin);
        if ($after_info === null) {
            return self::error_response('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', 500);
        }

        $resp = [
            'ok'            => true,
            'change_id'     => $change_id,
            'seo_plugin'    => $plugin,
            'object_type'   => $prepared['object_type'],
            'object_id'     => $prepared['object_id'],
            'before'        => $prepared['before'],
            'after'         => $after_info['snapshot'],
            'before_sha256' => $prepared['before_sha256'],
            'after_sha256'  => $after_info['sha256'],
        ];
        if ($prepared['object_type'] === 'term') {
            $resp['taxonomy'] = $prepared['taxonomy'];
        }
        return new WP_REST_Response($resp, 200);
    }

    public static function handle_batch_update_meta(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($change_id === '' || strlen($change_id) > 80 || !preg_match('/^[A-Za-z0-9._-]+$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }

        $items = $payload['items'] ?? null;
        if (!is_array($items) || empty($items)) {
            return self::error_response('missing_items', 'Missing items array', 400);
        }
        if (count($items) > self::MAX_BATCH_ITEMS) {
            return self::error_response('batch_limit_exceeded', 'Batch size exceeds maximum of ' . self::MAX_BATCH_ITEMS . ' items.', 400);
        }

        $detected = self::detect_seo_plugin();
        $plugin = $detected['slug'];

        // Phase 1: Validate ALL items and ALL expected_before_sha256 digests BEFORE any DB write.
        $prepared_items = [];
        foreach ($items as $idx => $item) {
            if (!is_array($item)) {
                return self::error_response('invalid_item', 'Invalid item entry at index ' . (int) $idx, 400);
            }
            $prepared = self::prepare_meta_update_item($item, $plugin);
            if (is_wp_error($prepared)) {
                $data = $prepared->get_error_data();
                $status = is_array($data) && isset($data['status']) ? (int) $data['status'] : 400;
                $extra = is_array($data) ? $data : [];
                unset($extra['status']);
                $extra['index'] = (int) $idx;
                return self::error_response((string) $prepared->get_error_code(), $prepared->get_error_message(), $status, false, $extra);
            }
            $prepared_items[] = $prepared;
        }

        // Phase 2 & 3: Apply validated updates.
        $results = [];
        $updated_post_ids = [];
        $updated_terms = [];
        $succeeded = 0;
        $failed = 0;

        foreach ($prepared_items as $prepared) {
            $applied = self::apply_prepared_meta_update($prepared, $plugin);
            if (!$applied['ok']) {
                $failed++;
                $results[] = [
                    'object_type'   => $prepared['object_type'],
                    'object_id'     => $prepared['object_id'],
                    'ok'            => false,
                    'before'        => $prepared['before'],
                    'after'         => $prepared['before'],
                    'before_sha256' => $prepared['before_sha256'],
                    'after_sha256'  => $prepared['before_sha256'],
                    'error'         => (string) ($applied['error'] ?? 'Update failed'),
                ];
                continue;
            }
            if ($prepared['object_type'] === 'term') {
                $updated_terms[] = [$prepared['object_id'], $prepared['taxonomy']];
            } else {
                $updated_post_ids[] = $prepared['object_id'];
            }
            $after_info = self::reload_meta_snapshot($prepared, $plugin);
            $after_snap = $after_info !== null ? $after_info['snapshot'] : $prepared['before'];
            $after_sha = $after_info !== null ? $after_info['sha256'] : null;
            if ($after_sha === null) {
                $failed++;
                $results[] = [
                    'object_type'   => $prepared['object_type'],
                    'object_id'     => $prepared['object_id'],
                    'ok'            => false,
                    'before'        => $prepared['before'],
                    'after'         => $after_snap,
                    'before_sha256' => $prepared['before_sha256'],
                    'after_sha256'  => null,
                    'error'         => 'Failed to compute after_sha256',
                ];
                continue;
            }
            $succeeded++;
            $results[] = [
                'object_type'   => $prepared['object_type'],
                'object_id'     => $prepared['object_id'],
                'ok'            => true,
                'before'        => $prepared['before'],
                'after'         => $after_snap,
                'before_sha256' => $prepared['before_sha256'],
                'after_sha256'  => $after_sha,
                'error'         => null,
            ];
        }

        // Single targeted cache flush at end.
        self::flush_targeted_caches($updated_post_ids, $updated_terms);

        return new WP_REST_Response([
            'ok'         => $failed === 0,
            'change_id'  => $change_id,
            'seo_plugin' => $plugin,
            'processed'  => count($results),
            'succeeded'  => $succeeded,
            'failed'     => $failed,
            'results'    => $results,
        ], 200);
    }

    public static function handle_media_inventory(WP_REST_Request $request): WP_REST_Response {
        $media_id_raw = $request->get_param('media_id');
        if ($media_id_raw !== null && trim((string) $media_id_raw) !== '') {
            $media_id = absint($media_id_raw);
            if ($media_id <= 0) {
                return self::error_response('invalid_media_id', 'Invalid media_id', 400);
            }
            $att = get_post($media_id);
            $items = [];
            if ($att instanceof WP_Post && $att->post_type === 'attachment') {
                if (function_exists('update_meta_cache')) {
                    update_meta_cache('post', [$media_id]);
                }
                $items[] = self::build_media_row($att);
            }
            return new WP_REST_Response([
                'ok'    => true,
                'media' => $items,
                'total' => count($items),
            ], 200);
        }

        $limit = max(1, min(100, (int) ($request->get_param('limit') ?? 100)));
        $page = max(1, (int) ($request->get_param('page') ?? 1));

        $query = new WP_Query([
            'post_type'              => 'attachment',
            'post_status'            => 'inherit',
            'posts_per_page'         => $limit,
            'paged'                  => $page,
            'orderby'                => 'ID',
            'order'                  => 'ASC',
            'no_found_rows'          => false,
            'update_post_term_cache' => false,
        ]);

        $attachments = array_values(array_filter($query->posts, static function ($att): bool {
            return $att instanceof WP_Post;
        }));
        if ($attachments && function_exists('update_meta_cache')) {
            $att_ids = array_map(static function (WP_Post $att): int {
                return (int) $att->ID;
            }, $attachments);
            update_meta_cache('post', $att_ids);
        }

        $items = [];
        foreach ($attachments as $att) {
            $items[] = self::build_media_row($att);
        }

        return new WP_REST_Response([
            'ok'    => true,
            'media' => $items,
            'total' => (int) $query->found_posts,
        ], 200);
    }

    public static function handle_update_media(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($change_id === '' || strlen($change_id) > 80 || !preg_match('/^[A-Za-z0-9._-]+$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }

        $prepared = self::prepare_media_update_item($payload);
        if (is_wp_error($prepared)) {
            $data = $prepared->get_error_data();
            $status = is_array($data) && isset($data['status']) ? (int) $data['status'] : 400;
            $extra = is_array($data) ? $data : [];
            unset($extra['status']);
            return self::error_response((string) $prepared->get_error_code(), $prepared->get_error_message(), $status, false, $extra);
        }

        $applied = self::apply_prepared_media_update($prepared);
        if (!$applied['ok']) {
            return self::error_response(
                (string) ($applied['error_code'] ?? 'media_update_failed'),
                (string) ($applied['error'] ?? 'Media update failed'),
                500
            );
        }

        Azom_Ops_Bridge_Ops::flush_all_caches();

        $reloaded = get_post($prepared['media_id']);
        $after = ($reloaded instanceof WP_Post)
            ? self::read_media_snapshot($reloaded)
            : $prepared['before'];
        $after_sha = self::canonical_sha256($after);
        if ($after_sha === null) {
            return self::error_response('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', 500);
        }

        return new WP_REST_Response([
            'ok'            => true,
            'change_id'     => $change_id,
            'media_id'      => $prepared['media_id'],
            'before'        => $prepared['before'],
            'after'         => $after,
            'before_sha256' => $prepared['before_sha256'],
            'after_sha256'  => $after_sha,
        ], 200);
    }

    public static function handle_batch_update_media(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($change_id === '' || strlen($change_id) > 80 || !preg_match('/^[A-Za-z0-9._-]+$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }

        $items = $payload['items'] ?? null;
        if (!is_array($items) || empty($items)) {
            return self::error_response('missing_items', 'Missing items array', 400);
        }
        if (count($items) > self::MAX_BATCH_ITEMS) {
            return self::error_response('batch_limit_exceeded', 'Batch size exceeds maximum of ' . self::MAX_BATCH_ITEMS . ' items.', 400);
        }

        // Phase 1: Validate ALL media items BEFORE any DB write.
        $prepared_items = [];
        foreach ($items as $idx => $item) {
            if (!is_array($item)) {
                return self::error_response('invalid_item', 'Invalid item entry at index ' . (int) $idx, 400);
            }
            $prepared = self::prepare_media_update_item($item);
            if (is_wp_error($prepared)) {
                $data = $prepared->get_error_data();
                $status = is_array($data) && isset($data['status']) ? (int) $data['status'] : 400;
                $extra = is_array($data) ? $data : [];
                unset($extra['status']);
                $extra['index'] = (int) $idx;
                return self::error_response((string) $prepared->get_error_code(), $prepared->get_error_message(), $status, false, $extra);
            }
            $prepared_items[] = $prepared;
        }

        $results = [];
        $updated_ids = [];
        $succeeded = 0;
        $failed = 0;

        foreach ($prepared_items as $prepared) {
            $applied = self::apply_prepared_media_update($prepared);
            if (!$applied['ok']) {
                $failed++;
                $results[] = [
                    'media_id'      => $prepared['media_id'],
                    'ok'            => false,
                    'before'        => $prepared['before'],
                    'after'         => $prepared['before'],
                    'before_sha256' => $prepared['before_sha256'],
                    'after_sha256'  => $prepared['before_sha256'],
                    'error'         => (string) ($applied['error'] ?? 'Media update failed'),
                ];
                continue;
            }
            $mid = (int) $prepared['media_id'];
            $updated_ids[] = $mid;
            $reloaded = get_post($mid);
            $after = ($reloaded instanceof WP_Post)
                ? self::read_media_snapshot($reloaded)
                : $prepared['before'];
            $after_sha = self::canonical_sha256($after);
            if ($after_sha === null) {
                $failed++;
                $results[] = [
                    'media_id'      => $mid,
                    'ok'            => false,
                    'before'        => $prepared['before'],
                    'after'         => $after,
                    'before_sha256' => $prepared['before_sha256'],
                    'after_sha256'  => null,
                    'error'         => 'Failed to compute after_sha256',
                ];
                continue;
            }
            $succeeded++;
            $results[] = [
                'media_id'      => $mid,
                'ok'            => true,
                'before'        => $prepared['before'],
                'after'         => $after,
                'before_sha256' => $prepared['before_sha256'],
                'after_sha256'  => $after_sha,
                'error'         => null,
            ];
        }

        self::flush_targeted_caches($updated_ids, []);

        return new WP_REST_Response([
            'ok'        => $failed === 0,
            'change_id' => $change_id,
            'processed' => count($results),
            'succeeded' => $succeeded,
            'failed'    => $failed,
            'results'   => $results,
        ], 200);
    }

    public static function handle_get_redirects(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $snap = self::read_redirects_snapshot();
        $sha = self::canonical_sha256($snap);
        if ($sha === null) {
            return self::error_response('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', 500);
        }
        $robots_info = self::read_virtual_robots_txt();
        return new WP_REST_Response([
            'ok'                  => true,
            'provider'            => $snap['provider'],
            'redirects'           => $snap['redirects'],
            'total'               => count($snap['redirects']),
            'before_sha256'       => $sha,
            'robots_txt'          => $robots_info['content'],
            'robots_txt_physical' => $robots_info['physical'],
        ], 200);
    }

    public static function handle_apply_redirects(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if ($change_id === '' || strlen($change_id) > 80 || !preg_match('/^[A-Za-z0-9._-]+$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }

        $redirects_in = $payload['redirects'] ?? null;
        if (!is_array($redirects_in)) {
            return self::error_response('missing_redirects', 'Missing redirects array', 400);
        }
        if (count($redirects_in) > self::MAX_REDIRECTS_ITEMS) {
            return self::error_response('batch_limit_exceeded', 'Redirects batch exceeds maximum of ' . self::MAX_REDIRECTS_ITEMS . ' items.', 400);
        }

        // Validate every redirect item before checking/applying.
        $validated = [];
        foreach ($redirects_in as $idx => $entry) {
            if (!is_array($entry)) {
                return self::error_response('invalid_redirect_entry', 'Invalid redirect entry at index ' . (int) $idx, 400);
            }
            $op = strtolower(trim((string) ($entry['op'] ?? 'upsert')));
            if (!in_array($op, ['upsert', 'delete'], true)) {
                return self::error_response('invalid_redirect_op', 'Unsupported redirect op at index ' . (int) $idx, 400);
            }
            $raw_source = $entry['source'] ?? null;
            if (!is_string($raw_source)) {
                return self::error_response('invalid_field_type', 'Redirect source must be a string', 400);
            }
            $source = self::normalize_redirect_source($raw_source);
            if ($source === null) {
                return self::error_response('invalid_redirect_source', 'Invalid redirect source path at index ' . (int) $idx, 400);
            }

            $status_code = isset($entry['status_code']) ? (int) $entry['status_code'] : 301;
            if (!in_array($status_code, self::ALLOWED_REDIRECT_CODES, true)) {
                return self::error_response('invalid_redirect_status', 'Unsupported redirect status code at index ' . (int) $idx, 400);
            }

            $raw_target = $entry['target'] ?? '';
            if (!is_scalar($raw_target) || is_bool($raw_target)) {
                return self::error_response('invalid_field_type', 'Redirect target must be a string', 400);
            }
            $target = trim((string) $raw_target);
            if ($op !== 'delete') {
                if (in_array($status_code, [410, 451], true)) {
                    $target = '';
                } else {
                    $clean_target = self::validate_redirect_target($target);
                    if ($clean_target === null) {
                        return self::error_response('invalid_redirect_target', 'Invalid redirect target at index ' . (int) $idx, 400);
                    }
                    $target = $clean_target;
                    $target_path = (strpos($target, '/') === 0)
                        ? strtok($target, '?')
                        : (string) wp_parse_url($target, PHP_URL_PATH);
                    $source_path = strtok($source, '?');
                    if ($target_path !== '' && rtrim($target_path, '/') === rtrim((string) $source_path, '/') && strpos($target, '/') === 0) {
                        return self::error_response('redirect_self_loop', 'Redirect source and target cannot match at index ' . (int) $idx, 400);
                    }
                }
            }

            $enabled = !array_key_exists('enabled', $entry) || (bool) $entry['enabled'];
            $validated[] = [
                'op'          => $op,
                'source'      => $source,
                'target'      => $target,
                'status_code' => $status_code,
                'enabled'     => $enabled,
            ];
        }

        $before = self::read_redirects_snapshot();
        $before_sha = self::canonical_sha256($before);
        if ($before_sha === null) {
            return self::error_response('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', 500);
        }

        $expected_sha = trim((string) ($payload['expected_before_sha256'] ?? ''));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return self::error_response('stale_digest', 'Stale redirects digest mismatch', 409, false, [
                'before_sha256' => $before_sha,
            ]);
        }

        $mode = strtolower(trim((string) ($payload['mode'] ?? 'merge')));
        if (!in_array($mode, ['merge', 'replace'], true)) {
            return self::error_response('invalid_mode', 'mode must be merge or replace', 400);
        }

        $apply_res = self::write_redirects($before['provider'], $validated, $mode);
        if (is_wp_error($apply_res)) {
            return self::error_response((string) $apply_res->get_error_code(), $apply_res->get_error_message(), 500);
        }

        Azom_Ops_Bridge_Ops::flush_all_caches();

        $after = self::read_redirects_snapshot();
        $after_sha = self::canonical_sha256($after);
        if ($after_sha === null) {
            return self::error_response('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', 500);
        }
        $robots_info = self::read_virtual_robots_txt();

        return new WP_REST_Response([
            'ok'            => true,
            'change_id'     => $change_id,
            'provider'      => $after['provider'],
            'mode'          => $mode,
            'before'        => $before,
            'after'         => $after,
            'before_sha256' => $before_sha,
            'after_sha256'  => $after_sha,
            'robots_txt'    => $robots_info['content'],
        ], 200);
    }

    public static function handle_seo_diagnostics(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $detected = self::detect_seo_plugin();
        $plugin = $detected['slug'];
        $blog_public = (string) get_option('blog_public', '1') !== '0';
        $permalink_structure = (string) get_option('permalink_structure', '');
        $home_url = (string) home_url('/');
        $site_url = (string) site_url('/');

        $woo_permalinks_raw = get_option('woocommerce_permalinks', []);
        $woo_permalinks = [];
        if (is_array($woo_permalinks_raw)) {
            foreach (['product_base', 'category_base', 'tag_base', 'attribute_base'] as $pk) {
                $woo_permalinks[$pk] = (string) ($woo_permalinks_raw[$pk] ?? '');
            }
            $woo_permalinks['use_verbose_page_rules'] = !empty($woo_permalinks_raw['use_verbose_page_rules']);
        }

        // Schema emitters detection (Woo core vs Yoast vs RankMath vs AIOSEO vs SEOPress)
        $woo_schema_active = class_exists('WC_Structured_Data') || has_action('woocommerce_structured_data') !== false;
        $yoast_schema_active = ($plugin === 'yoast') && (
            has_filter('wpseo_json_ld_output') !== false
            || class_exists('Yoast\\WP\\SEO\\Presenters\\Schema_Presenter')
            || defined('WPSEO_VERSION')
        );
        $rankmath_schema_active = ($plugin === 'rankmath') && (
            has_filter('rank_math/json_ld') !== false
            || class_exists('RankMath\\Schema\\JsonLD')
            || defined('RANK_MATH_VERSION')
        );
        $aioseo_schema_active = false;
        if ($plugin === 'aioseo' && defined('AIOSEO_VERSION')) {
            $aioseo_schema_active = true;
            $aio_raw = get_option('aioseo_options', '');
            if (is_string($aio_raw) && $aio_raw !== '') {
                $aio_dec = json_decode($aio_raw, true);
                if (is_array($aio_dec)) {
                    if (isset($aio_dec['searchAppearance']['global']['schema']['enable'])
                        && !$aio_dec['searchAppearance']['global']['schema']['enable']) {
                        $aioseo_schema_active = false;
                    } elseif (isset($aio_dec['schema']['enable']) && !$aio_dec['schema']['enable']) {
                        $aioseo_schema_active = false;
                    }
                }
            }
        }
        $seopress_schema_active = ($plugin === 'seopress') && defined('SEOPRESS_VERSION');

        $active_emitters = [];
        if ($woo_schema_active) {
            $active_emitters[] = 'woocommerce_core';
        }
        if ($yoast_schema_active) {
            $active_emitters[] = 'yoast';
        }
        if ($rankmath_schema_active) {
            $active_emitters[] = 'rankmath';
        }
        if ($aioseo_schema_active) {
            $active_emitters[] = 'aioseo';
        }
        if ($seopress_schema_active) {
            $active_emitters[] = 'seopress';
        }
        $duplicate_schema_risk = count($active_emitters) > 1;

        // Sitemap settings
        $wp_core_sitemap_enabled = function_exists('wp_sitemaps_get_server')
            ? (bool) apply_filters('wp_sitemaps_enabled', true)
            : false;
        $plugin_sitemap_enabled = null;
        if ($plugin === 'yoast') {
            $wpseo_opts = get_option('wpseo', []);
            $plugin_sitemap_enabled = is_array($wpseo_opts) ? !empty($wpseo_opts['enable_xml_sitemap']) : null;
        } elseif ($plugin === 'rankmath') {
            $rm_opts = get_option('rank-math-options-sitemap', []);
            $plugin_sitemap_enabled = is_array($rm_opts) && !empty($rm_opts);
        } elseif ($plugin === 'seopress') {
            $sp_opts = get_option('seopress_xml_sitemap_option_name', []);
            $plugin_sitemap_enabled = is_array($sp_opts) && !empty($sp_opts['seopress_xml_sitemap_general_enable']);
        } elseif ($plugin === 'aioseo') {
            $aio_raw = get_option('aioseo_options', '');
            if (is_string($aio_raw) && $aio_raw !== '') {
                $aio_dec = json_decode($aio_raw, true);
                if (is_array($aio_dec) && isset($aio_dec['sitemap']['general']['enable'])) {
                    $plugin_sitemap_enabled = (bool) $aio_dec['sitemap']['general']['enable'];
                }
            }
        }

        // Canonical & host consistency
        $home_parts = wp_parse_url($home_url);
        $site_parts = wp_parse_url($site_url);
        $home_host = is_array($home_parts) ? strtolower((string) ($home_parts['host'] ?? '')) : '';
        $site_host = is_array($site_parts) ? strtolower((string) ($site_parts['host'] ?? '')) : '';
        $home_scheme = is_array($home_parts) ? strtolower((string) ($home_parts['scheme'] ?? '')) : '';
        $site_scheme = is_array($site_parts) ? strtolower((string) ($site_parts['scheme'] ?? '')) : '';

        // Scan up to 100 published entities for canonical vs get_permalink() mismatches
        $mismatches = [];
        $checked_count = 0;
        $post_types = array_values(array_filter(self::ALLOWED_OBJECT_TYPES, static function (string $pt): bool {
            return post_type_exists($pt);
        }));
        if (!$post_types) {
            $post_types = ['page', 'post'];
        }
        $q = new WP_Query([
            'post_type'              => $post_types,
            'post_status'            => 'publish',
            'posts_per_page'         => 100,
            'paged'                  => 1,
            'orderby'                => 'ID',
            'order'                  => 'ASC',
            'no_found_rows'          => true,
            'update_post_term_cache' => false,
        ]);
        $posts = array_values(array_filter($q->posts, static function ($p): bool {
            return $p instanceof WP_Post;
        }));
        if ($posts && function_exists('update_meta_cache')) {
            $pids = array_map(static function (WP_Post $p): int {
                return (int) $p->ID;
            }, $posts);
            update_meta_cache('post', $pids);
        }
        foreach ($posts as $post) {
            $checked_count++;
            $snap = self::read_entity_seo_snapshot($post, $plugin);
            $canonical = trim((string) $snap['canonical']);
            if ($canonical === '') {
                continue;
            }
            $permalink = (string) (get_permalink($post->ID) ?: '');
            if ($permalink === '') {
                continue;
            }
            $reason = self::classify_canonical_mismatch($canonical, $permalink);
            if ($reason !== '') {
                $mismatches[] = [
                    'object_type' => (string) $post->post_type,
                    'object_id'   => (int) $post->ID,
                    'title'       => (string) $post->post_title,
                    'permalink'   => $permalink,
                    'canonical'   => $canonical,
                    'reason'      => $reason,
                ];
            }
        }

        $robots_info = self::read_virtual_robots_txt();
        $issues = [];
        if (!$blog_public) {
            $issues[] = [
                'code'     => 'blog_public_disabled',
                'severity' => 'critical',
                'message'  => 'Search engine visibility is discouraged (blog_public=0).',
            ];
        }
        if ($permalink_structure === '') {
            $issues[] = [
                'code'     => 'plain_permalinks',
                'severity' => 'high',
                'message'  => 'Permalink structure is set to Plain (query-based URLs).',
            ];
        }
        if ($duplicate_schema_risk) {
            $issues[] = [
                'code'     => 'duplicate_schema_emitters',
                'severity' => 'medium',
                'message'  => 'Multiple structured data schema emitters detected: ' . implode(', ', $active_emitters),
            ];
        }
        if ($home_host !== '' && $site_host !== '' && $home_host !== $site_host) {
            $issues[] = [
                'code'     => 'home_site_host_mismatch',
                'severity' => 'medium',
                'message'  => 'home_url host differs from site_url host.',
            ];
        }
        if (!empty($mismatches)) {
            $issues[] = [
                'code'     => 'canonical_mismatches_found',
                'severity' => 'medium',
                'message'  => count($mismatches) . ' published entities have custom canonicals differing from permalink.',
            ];
        }

        return new WP_REST_Response([
            'ok'                  => true,
            'seo_plugin'          => $plugin,
            'seo_plugin_version'  => $detected['version'],
            'blog_public'         => $blog_public,
            'permalink_structure' => $permalink_structure,
            'woo_permalinks'      => $woo_permalinks,
            'schema_emitters'     => [
                'active_emitters'             => $active_emitters,
                'duplicate_risk'              => $duplicate_schema_risk,
                'woocommerce_structured_data' => $woo_schema_active,
                'yoast_schema'                => $yoast_schema_active,
                'rankmath_schema'             => $rankmath_schema_active,
                'aioseo_schema'               => $aioseo_schema_active,
                'seopress_schema'             => $seopress_schema_active,
            ],
            'sitemap_settings'    => [
                'wp_core_enabled'      => $wp_core_sitemap_enabled,
                'plugin_enabled'       => $plugin_sitemap_enabled,
                'home_url'             => rtrim($home_url, '/'),
            ],
            'canonical_settings'  => [
                'home_url'                 => rtrim($home_url, '/'),
                'site_url'                 => rtrim($site_url, '/'),
                'home_scheme'              => $home_scheme,
                'site_scheme'              => $site_scheme,
                'redirect_canonical_hook'  => has_filter('redirect_canonical') !== false,
            ],
            'canonical_mismatches' => [
                'checked_count'  => $checked_count,
                'mismatch_count' => count($mismatches),
                'items'          => $mismatches,
            ],
            'robots_txt_physical' => $robots_info['physical'],
            'issues'              => $issues,
        ], 200);
    }

    private static function prepare_meta_update_item(array $payload, string $plugin) {
        $object_type = strtolower(trim((string) ($payload['object_type'] ?? '')));
        $is_term = ($object_type === 'term');
        if (!$is_term && !in_array($object_type, self::ALLOWED_OBJECT_TYPES, true)) {
            return new WP_Error('unsupported_object_type', 'Unsupported object_type', ['status' => 400]);
        }

        $taxonomy = '';
        if ($is_term) {
            $taxonomy = sanitize_key((string) ($payload['taxonomy'] ?? 'product_cat'));
            if ($taxonomy === '') {
                $taxonomy = 'product_cat';
            }
            if (!in_array($taxonomy, self::ALLOWED_TERM_TAXONOMIES, true)) {
                return new WP_Error('unsupported_taxonomy', 'Unsupported taxonomy', ['status' => 400]);
            }
        }

        $object_id = absint($payload['object_id'] ?? 0);
        if ($object_id <= 0) {
            return new WP_Error('invalid_object_id', 'Invalid object_id', ['status' => 400]);
        }

        $fields = $payload['fields'] ?? null;
        if (!is_array($fields) || !$fields) {
            return new WP_Error('missing_fields', 'Missing fields object', ['status' => 400]);
        }

        foreach ($fields as $key => $raw_val) {
            $key_str = (string) $key;
            if (!in_array($key_str, self::ALLOWED_META_FIELDS, true)) {
                return new WP_Error('disallowed_meta_field', 'Disallowed SEO meta field: ' . $key_str, ['status' => 400]);
            }
            if (!is_scalar($raw_val)) {
                return new WP_Error('invalid_field_type', 'Field value must be scalar: ' . $key_str, ['status' => 400]);
            }
        }

        if ($is_term) {
            $term = get_term($object_id, $taxonomy);
            if (!($term instanceof WP_Term) || is_wp_error($term)) {
                return new WP_Error('entity_not_found', 'Target term not found', ['status' => 404]);
            }
            $before = self::read_term_seo_snapshot($term, $taxonomy, $plugin);
        } else {
            $post = get_post($object_id);
            if (!($post instanceof WP_Post) || $post->post_type !== $object_type) {
                return new WP_Error('entity_not_found', 'Target entity not found', ['status' => 404]);
            }
            $before = self::read_entity_seo_snapshot($post, $plugin);
        }

        $before_sha = self::canonical_sha256($before);
        if ($before_sha === null) {
            return new WP_Error('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', ['status' => 500]);
        }

        $expected_sha = trim((string) ($payload['expected_before_sha256'] ?? ''));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return new WP_Error('stale_digest', 'Stale SEO meta digest mismatch', [
                'status'        => 409,
                'object_id'     => $object_id,
                'before_sha256' => $before_sha,
            ]);
        }

        $meta_map = self::PLUGIN_META_MAP[$plugin] ?? self::PLUGIN_META_MAP['none'];
        $core_updates = [];
        $has_core_update = false;
        $meta_writes = [];
        $semantic_writes = [];
        $robots_tokens = null;

        // Phase 1: Validate and sanitize every field BEFORE any DB write.
        foreach ($fields as $field => $raw_val) {
            $field_name = (string) $field;
            $val = (string) $raw_val;

            if ($field_name === 'slug') {
                $clean_slug = sanitize_title($val);
                if ($clean_slug === '') {
                    return new WP_Error('invalid_slug', 'Invalid slug', ['status' => 400]);
                }
                if ($is_term) {
                    $core_updates['slug'] = $clean_slug;
                } else {
                    $core_updates['post_name'] = $clean_slug;
                }
                $has_core_update = true;
                continue;
            }
            if ($field_name === 'title') {
                if ($is_term) {
                    $core_updates['name'] = sanitize_text_field($val);
                } else {
                    $core_updates['post_title'] = sanitize_text_field($val);
                }
                $has_core_update = true;
                continue;
            }
            if ($field_name === 'excerpt') {
                if ($is_term) {
                    $core_updates['description'] = sanitize_textarea_field($val);
                } else {
                    $core_updates['post_excerpt'] = sanitize_textarea_field($val);
                }
                $has_core_update = true;
                continue;
            }
            if ($field_name === 'robots') {
                $parsed_tokens = self::parse_robots_tokens($val);
                if (is_wp_error($parsed_tokens)) {
                    return $parsed_tokens;
                }
                $robots_tokens = $parsed_tokens;
                continue;
            }
            if ($field_name === 'canonical') {
                $trimmed_canonical = trim($val);
                if ($trimmed_canonical !== '') {
                    $clean_url = self::validate_canonical_url($trimmed_canonical);
                    if ($clean_url === null) {
                        return new WP_Error('invalid_canonical_url', 'Invalid canonical URL; must be a valid http(s) URL.', ['status' => 400]);
                    }
                    $clean_val = $clean_url;
                } else {
                    $clean_val = '';
                }
            } else {
                $clean_val = sanitize_text_field($val);
            }

            $semantic_writes[$field_name] = $clean_val;
            $meta_key = $field_name === 'schema_type'
                ? self::schema_type_meta_key($plugin, $object_type)
                : ($meta_map[$field_name] ?? '');
            if ($meta_key !== '') {
                $meta_writes[] = [$meta_key, $clean_val];
            }
        }

        return [
            'object_type'     => $object_type,
            'taxonomy'        => $taxonomy,
            'object_id'       => $object_id,
            'before'          => $before,
            'before_sha256'   => $before_sha,
            'core_updates'    => $core_updates,
            'has_core_update' => $has_core_update,
            'meta_writes'     => $meta_writes,
            'semantic_writes' => $semantic_writes,
            'robots_tokens'   => $robots_tokens,
        ];
    }

    private static function apply_prepared_meta_update(array $prepared, string $plugin): array {
        $object_id = (int) $prepared['object_id'];
        $is_term = ($prepared['object_type'] === 'term');

        if ($is_term) {
            $taxonomy = (string) $prepared['taxonomy'];
            if ($prepared['has_core_update']) {
                $res = wp_update_term($object_id, $taxonomy, $prepared['core_updates']);
                if (is_wp_error($res)) {
                    return ['ok' => false, 'error_code' => 'term_update_failed', 'error' => 'Term update failed: ' . $res->get_error_message()];
                }
            }
            if ($plugin === 'yoast') {
                self::write_yoast_term_meta($object_id, $taxonomy, $prepared['semantic_writes'], $prepared['robots_tokens']);
            } else {
                foreach ($prepared['meta_writes'] as $entry) {
                    [$meta_key, $clean_val] = $entry;
                    if ($clean_val === '') {
                        delete_term_meta($object_id, $meta_key);
                    } else {
                        $slashed = function_exists('wp_slash') ? wp_slash($clean_val) : $clean_val;
                        update_term_meta($object_id, $meta_key, $slashed);
                    }
                }
                if ($prepared['robots_tokens'] !== null) {
                    self::write_term_robots_meta($object_id, $plugin, $prepared['robots_tokens']);
                }
                if ($plugin === 'aioseo' && self::aioseo_terms_table_exists()) {
                    self::write_aioseo_term_row($object_id, $prepared['semantic_writes'], $prepared['robots_tokens']);
                }
            }
            if (function_exists('clean_term_cache')) {
                clean_term_cache($object_id, $taxonomy);
            }
            return ['ok' => true];
        }

        // Phase 2: Run wp_update_post BEFORE postmeta writes so failures never leave partial meta writes.
        if ($prepared['has_core_update']) {
            $post_updates = array_merge(['ID' => $object_id], $prepared['core_updates']);
            $slashed_updates = function_exists('wp_slash') ? wp_slash($post_updates) : $post_updates;
            $updated_id = wp_update_post($slashed_updates, true);
            if (is_wp_error($updated_id)) {
                return ['ok' => false, 'error_code' => 'post_update_failed', 'error' => 'Post update failed: ' . $updated_id->get_error_message()];
            }
        }

        // Phase 3: Apply postmeta and robots writes with wp_slash() so backslashes are preserved.
        foreach ($prepared['meta_writes'] as $entry) {
            [$meta_key, $clean_val] = $entry;
            if ($clean_val === '') {
                delete_post_meta($object_id, $meta_key);
            } else {
                $slashed = function_exists('wp_slash') ? wp_slash($clean_val) : $clean_val;
                update_post_meta($object_id, $meta_key, $slashed);
            }
        }
        if ($prepared['robots_tokens'] !== null) {
            self::write_robots_meta($object_id, $plugin, implode(',', $prepared['robots_tokens']));
        }
        if ($plugin === 'aioseo' && self::aioseo_posts_table_exists()) {
            self::write_aioseo_post_row($object_id, $prepared['semantic_writes'], $prepared['robots_tokens']);
        }

        // Phase 4: Trigger Yoast 14+ indexables rebuild on meta-only updates.
        if ($plugin === 'yoast' && !$prepared['has_core_update']) {
            self::refresh_yoast_indexable($object_id);
        }

        return ['ok' => true];
    }

    private static function reload_meta_snapshot(array $prepared, string $plugin): ?array {
        $object_id = (int) $prepared['object_id'];
        if ($prepared['object_type'] === 'term') {
            $reloaded = get_term($object_id, (string) $prepared['taxonomy']);
            $after = ($reloaded instanceof WP_Term && !is_wp_error($reloaded))
                ? self::read_term_seo_snapshot($reloaded, (string) $prepared['taxonomy'], $plugin)
                : $prepared['before'];
        } else {
            $reloaded = get_post($object_id);
            $after = ($reloaded instanceof WP_Post)
                ? self::read_entity_seo_snapshot($reloaded, $plugin)
                : $prepared['before'];
        }
        $after_sha = self::canonical_sha256($after);
        if ($after_sha === null) {
            return null;
        }
        return ['snapshot' => $after, 'sha256' => $after_sha];
    }

    private static function prepare_media_update_item(array $payload) {
        $media_id = absint($payload['media_id'] ?? 0);
        if ($media_id <= 0) {
            return new WP_Error('invalid_media_id', 'Invalid media_id', ['status' => 400]);
        }

        $fields = $payload['fields'] ?? null;
        if (!is_array($fields) || !$fields) {
            return new WP_Error('missing_fields', 'Missing fields object', ['status' => 400]);
        }

        foreach ($fields as $key => $raw_val) {
            $key_str = (string) $key;
            if (!in_array($key_str, self::ALLOWED_MEDIA_FIELDS, true)) {
                return new WP_Error('disallowed_media_field', 'Disallowed media field: ' . $key_str, ['status' => 400]);
            }
            if (!is_scalar($raw_val)) {
                return new WP_Error('invalid_field_type', 'Media field value must be scalar: ' . $key_str, ['status' => 400]);
            }
        }

        $att = get_post($media_id);
        if (!($att instanceof WP_Post) || $att->post_type !== 'attachment') {
            return new WP_Error('media_not_found', 'Media attachment not found', ['status' => 404]);
        }

        $before = self::read_media_snapshot($att);
        $before_sha = self::canonical_sha256($before);
        if ($before_sha === null) {
            return new WP_Error('json_encode_failed', 'Failed to compute canonical SHA-256 digest.', ['status' => 500]);
        }

        $expected_sha = trim((string) ($payload['expected_before_sha256'] ?? ''));
        if ($expected_sha !== '' && !hash_equals($before_sha, $expected_sha)) {
            return new WP_Error('stale_digest', 'Stale media digest mismatch', [
                'status'        => 409,
                'media_id'      => $media_id,
                'before_sha256' => $before_sha,
            ]);
        }

        $alt_update = null;
        if (array_key_exists('alt_text', $fields)) {
            $alt_update = sanitize_text_field((string) $fields['alt_text']);
        }

        $post_updates = ['ID' => $media_id];
        $has_post_update = false;
        if (array_key_exists('title', $fields)) {
            $post_updates['post_title'] = sanitize_text_field((string) $fields['title']);
            $has_post_update = true;
        }
        if (array_key_exists('caption', $fields)) {
            $post_updates['post_excerpt'] = sanitize_textarea_field((string) $fields['caption']);
            $has_post_update = true;
        }
        if (array_key_exists('description', $fields)) {
            $post_updates['post_content'] = sanitize_textarea_field((string) $fields['description']);
            $has_post_update = true;
        }

        return [
            'media_id'        => $media_id,
            'before'          => $before,
            'before_sha256'   => $before_sha,
            'alt_update'      => $alt_update,
            'post_updates'    => $post_updates,
            'has_post_update' => $has_post_update,
        ];
    }

    private static function apply_prepared_media_update(array $prepared): array {
        $media_id = (int) $prepared['media_id'];
        if ($prepared['has_post_update']) {
            $slashed_updates = function_exists('wp_slash') ? wp_slash($prepared['post_updates']) : $prepared['post_updates'];
            $updated_id = wp_update_post($slashed_updates, true);
            if (is_wp_error($updated_id)) {
                return [
                    'ok'         => false,
                    'error_code' => 'media_update_failed',
                    'error'      => 'Media update failed: ' . $updated_id->get_error_message(),
                ];
            }
        }
        if ($prepared['alt_update'] !== null) {
            $slashed_alt = function_exists('wp_slash') ? wp_slash($prepared['alt_update']) : $prepared['alt_update'];
            update_post_meta($media_id, '_wp_attachment_image_alt', $slashed_alt);
        }
        return ['ok' => true];
    }

    private static function validate_canonical_url(string $url): ?string {
        $parsed = wp_parse_url($url);
        if (!is_array($parsed)) {
            return null;
        }
        $scheme = strtolower((string) ($parsed['scheme'] ?? ''));
        $host = trim((string) ($parsed['host'] ?? ''));
        if (!in_array($scheme, ['http', 'https'], true) || $host === '') {
            return null;
        }
        $clean = esc_url_raw($url, ['http', 'https']);
        if ($clean === '' || filter_var($clean, FILTER_VALIDATE_URL) === false) {
            return null;
        }
        return $clean;
    }

    private static function parse_robots_tokens(string $raw_value) {
        $trimmed = trim($raw_value);
        if ($trimmed === '') {
            return [];
        }
        $parts = array_filter(array_map(static function (string $tok): string {
            return strtolower(trim($tok));
        }, explode(',', $trimmed)), static function (string $tok): bool {
            return $tok !== '';
        });

        if (empty($parts)) {
            return new WP_Error('invalid_robots', 'Robots directive string contains no valid tokens.', ['status' => 400]);
        }

        foreach ($parts as $tok) {
            if (!in_array($tok, self::ALLOWED_ROBOTS_TOKENS, true)) {
                return new WP_Error('invalid_robots', 'Invalid robots directive token: ' . $tok, ['status' => 400]);
            }
        }

        $tokens = array_values(array_unique($parts));
        if (in_array('index', $tokens, true) && in_array('noindex', $tokens, true)) {
            return new WP_Error('invalid_robots', 'Contradictory robots directives: index and noindex cannot both be set.', ['status' => 400]);
        }
        if (in_array('follow', $tokens, true) && in_array('nofollow', $tokens, true)) {
            return new WP_Error('invalid_robots', 'Contradictory robots directives: follow and nofollow cannot both be set.', ['status' => 400]);
        }
        return $tokens;
    }

    private static function prime_post_entity_caches(array $posts): void {
        if (empty($posts)) {
            return;
        }
        $post_ids = [];
        foreach ($posts as $post) {
            if ($post instanceof WP_Post) {
                $post_ids[] = (int) $post->ID;
            }
        }
        if (empty($post_ids)) {
            return;
        }
        if (function_exists('_prime_post_caches')) {
            _prime_post_caches($post_ids, false, true);
        } elseif (function_exists('update_meta_cache')) {
            update_meta_cache('post', $post_ids);
        }

        $thumb_ids = [];
        foreach ($post_ids as $pid) {
            $tid = function_exists('get_post_thumbnail_id')
                ? (int) get_post_thumbnail_id($pid)
                : (int) get_post_meta($pid, '_thumbnail_id', true);
            if ($tid > 0) {
                $thumb_ids[] = $tid;
            }
        }
        $thumb_ids = array_values(array_unique($thumb_ids));
        if ($thumb_ids) {
            if (function_exists('_prime_post_caches')) {
                _prime_post_caches($thumb_ids, false, true);
            }
            if (function_exists('update_meta_cache')) {
                update_meta_cache('post', $thumb_ids);
            }
        }
    }

    private static function prime_term_entity_caches(array $terms): void {
        if (empty($terms)) {
            return;
        }
        $term_ids = [];
        foreach ($terms as $term) {
            if ($term instanceof WP_Term) {
                $term_ids[] = (int) $term->term_id;
            }
        }
        if (empty($term_ids)) {
            return;
        }
        if (function_exists('update_meta_cache')) {
            update_meta_cache('term', $term_ids);
        }
        $thumb_ids = [];
        foreach ($term_ids as $tid) {
            $att_id = (int) get_term_meta($tid, 'thumbnail_id', true);
            if ($att_id > 0) {
                $thumb_ids[] = $att_id;
            }
        }
        $thumb_ids = array_values(array_unique($thumb_ids));
        if ($thumb_ids && function_exists('update_meta_cache')) {
            update_meta_cache('post', $thumb_ids);
        }
    }

    private static function flush_targeted_caches(array $post_ids, array $terms): void {
        $unique_posts = array_values(array_unique(array_filter(array_map('intval', $post_ids), static function (int $id): bool {
            return $id > 0;
        })));
        foreach ($unique_posts as $pid) {
            if (function_exists('clean_post_cache')) {
                clean_post_cache($pid);
            }
            if (function_exists('wc_delete_product_transients')) {
                wc_delete_product_transients($pid);
            }
            if (function_exists('rocket_clean_post')) {
                rocket_clean_post($pid);
            }
            if (defined('LSCWP_V') && has_action('litespeed_purge_post')) {
                do_action('litespeed_purge_post', $pid);
            }
        }
        foreach ($terms as $pair) {
            if (is_array($pair) && count($pair) === 2) {
                $tid = (int) $pair[0];
                $tax = (string) $pair[1];
                if ($tid > 0 && $tax !== '' && function_exists('clean_term_cache')) {
                    clean_term_cache($tid, $tax);
                }
            }
        }
        if (function_exists('wp_cache_flush')) {
            wp_cache_flush();
        }
    }

    private static function build_entity_row(WP_Post $post, string $plugin, string $home_host): array {
        $snap = self::read_entity_seo_snapshot($post, $plugin);
        $content = (string) $post->post_content;
        $el_stats = self::extract_elementor_seo_stats((int) $post->ID, $home_host);
        $combined_html = $el_stats['html'] !== '' ? ($content . "\n" . $el_stats['html']) : $content;
        $plain = trim(wp_strip_all_tags(strip_shortcodes($combined_html)));
        if ($el_stats['text'] !== '') {
            $plain = trim($plain . ' ' . $el_stats['text']);
        }
        $words = $plain !== '' ? preg_split('/\s+/u', $plain, -1, PREG_SPLIT_NO_EMPTY) : [];
        $word_count = is_array($words) ? count($words) : 0;

        $internal_links = array_values(array_unique(array_merge(
            self::extract_internal_links($combined_html, $home_host),
            $el_stats['links']
        )));
        $img_stats = self::count_content_images((int) $post->ID, $combined_html);
        $img_total = $img_stats['total'] + $el_stats['images_total'];
        $img_missing = $img_stats['missing_alt'] + $el_stats['images_missing_alt'];

        return [
            'object_type'        => (string) $post->post_type,
            'object_id'          => (int) $post->ID,
            'title'              => $snap['title'],
            'slug'               => $snap['slug'],
            'url'                => (string) (get_permalink($post->ID) ?: ''),
            'status'             => (string) $post->post_status,
            'word_count'         => $word_count,
            'excerpt'            => $snap['excerpt'],
            'meta_title'         => $snap['meta_title'],
            'meta_description'   => $snap['meta_description'],
            'focus_keyphrase'    => $snap['focus_keyphrase'],
            'canonical'          => $snap['canonical'],
            'robots'             => $snap['robots'],
            'og_title'           => $snap['og_title'],
            'og_description'     => $snap['og_description'],
            'schema_type'        => $snap['schema_type'],
            'internal_links'     => $internal_links,
            'images_total'       => $img_total,
            'images_missing_alt' => $img_missing,
            'before_sha256'      => self::canonical_sha256($snap),
        ];
    }

    private static function extract_elementor_seo_stats(int $post_id, string $home_host): array {
        $out = ['text' => '', 'html' => '', 'links' => [], 'images_total' => 0, 'images_missing_alt' => 0];
        if ($post_id <= 0 || !function_exists('get_post_meta')) {
            return $out;
        }
        $raw = get_post_meta($post_id, '_elementor_data', true);
        if (is_string($raw)) {
            $trimmed = trim($raw);
            if ($trimmed === '') {
                return $out;
            }
            $data = json_decode($trimmed, true);
        } elseif (is_array($raw)) {
            $data = $raw;
        } else {
            return $out;
        }
        if (!is_array($data)) {
            return $out;
        }

        $text_parts = [];
        $html_parts = [];
        $links = [];
        $img_total = 0;
        $img_missing = 0;

        $walk = static function ($node) use (&$walk, &$text_parts, &$html_parts, &$links, &$img_total, &$img_missing, $home_host): void {
            if (!is_array($node)) {
                return;
            }
            if (isset($node['settings']) && is_array($node['settings'])) {
                $s = $node['settings'];
                foreach (['editor', 'html'] as $hk) {
                    if (!empty($s[$hk]) && is_string($s[$hk])) {
                        $html_parts[] = $s[$hk];
                    }
                }
                foreach (['title', 'title_text', 'description_text', 'text', 'caption', 'heading'] as $tk) {
                    if (!empty($s[$tk]) && is_string($s[$tk])) {
                        $text_parts[] = wp_strip_all_tags($s[$tk]);
                    }
                }
                if (isset($s['link']['url']) && is_string($s['link']['url'])) {
                    $u = trim($s['link']['url']);
                    if (strpos($u, '/') === 0 && strpos($u, '//') !== 0) {
                        $links[] = $u;
                    } elseif ($home_host !== '' && strcasecmp((string) wp_parse_url($u, PHP_URL_HOST), $home_host) === 0) {
                        $links[] = (string) (wp_parse_url($u, PHP_URL_PATH) ?: '/');
                    }
                }
                if (isset($s['image']) && is_array($s['image']) && (!empty($s['image']['url']) || !empty($s['image']['id']))) {
                    $img_total++;
                    $alt = trim((string) ($s['image']['alt'] ?? ''));
                    if ($alt === '' && !empty($s['image']['id']) && function_exists('get_post_meta')) {
                        $alt = trim((string) get_post_meta((int) $s['image']['id'], '_wp_attachment_image_alt', true));
                    }
                    if ($alt === '') {
                        $img_missing++;
                    }
                }
            }
            foreach ($node as $v) {
                if (is_array($v)) {
                    $walk($v);
                }
            }
        };
        $walk($data);

        $out['text'] = trim(implode(' ', $text_parts));
        $out['html'] = implode("\n", $html_parts);
        $out['links'] = array_values(array_unique($links));
        $out['images_total'] = $img_total;
        $out['images_missing_alt'] = $img_missing;
        return $out;
    }

    private static function build_term_row(WP_Term $term, string $taxonomy, string $plugin, string $home_host): array {
        $snap = self::read_term_seo_snapshot($term, $taxonomy, $plugin);
        $desc = (string) $term->description;
        $plain = trim(wp_strip_all_tags(strip_shortcodes($desc)));
        $words = $plain !== '' ? preg_split('/\s+/u', $plain, -1, PREG_SPLIT_NO_EMPTY) : [];
        $word_count = is_array($words) ? count($words) : 0;

        $link = get_term_link($term, $taxonomy);
        $url = is_string($link) ? $link : '';
        $internal_links = self::extract_internal_links($desc, $home_host);

        $total_img = 0;
        $missing_alt = 0;
        $thumb_id = (int) get_term_meta((int) $term->term_id, 'thumbnail_id', true);
        if ($thumb_id > 0) {
            $total_img = 1;
            $alt = trim((string) get_post_meta($thumb_id, '_wp_attachment_image_alt', true));
            if ($alt === '') {
                $missing_alt = 1;
            }
        }

        return [
            'object_type'        => 'term',
            'taxonomy'           => $taxonomy,
            'object_id'          => (int) $term->term_id,
            'title'              => $snap['title'],
            'slug'               => $snap['slug'],
            'url'                => $url,
            'status'             => 'publish',
            'count'              => (int) $term->count,
            'word_count'         => $word_count,
            'excerpt'            => $snap['excerpt'],
            'meta_title'         => $snap['meta_title'],
            'meta_description'   => $snap['meta_description'],
            'focus_keyphrase'    => $snap['focus_keyphrase'],
            'canonical'          => $snap['canonical'],
            'robots'             => $snap['robots'],
            'og_title'           => $snap['og_title'],
            'og_description'     => $snap['og_description'],
            'schema_type'        => $snap['schema_type'],
            'internal_links'     => $internal_links,
            'images_total'       => $total_img,
            'images_missing_alt' => $missing_alt,
            'before_sha256'      => self::canonical_sha256($snap),
        ];
    }

    private static function schema_type_meta_key(string $plugin, string $object_type): string {
        if ($plugin === 'yoast' && $object_type === 'page') {
            return '_yoast_wpseo_schema_page_type';
        }
        $map = self::PLUGIN_META_MAP[$plugin] ?? self::PLUGIN_META_MAP['none'];
        return (string) ($map['schema_type'] ?? '');
    }

    private static function refresh_yoast_indexable(int $post_id): void {
        if ($post_id <= 0) {
            return;
        }
        if (function_exists('clean_post_cache')) {
            clean_post_cache($post_id);
        }
        if (function_exists('wp_cache_delete')) {
            wp_cache_delete($post_id, 'posts');
            wp_cache_delete($post_id, 'post_meta');
        }
        if (function_exists('YoastSEO')) {
            try {
                $yoast = YoastSEO();
                if (is_object($yoast) && isset($yoast->classes) && is_object($yoast->classes) && method_exists($yoast->classes, 'get')) {
                    $repo = $yoast->classes->get('Yoast\\WP\\SEO\\Repositories\\Indexable_Repository');
                    if (is_object($repo) && method_exists($repo, 'find_by_id_and_type')) {
                        $repo->find_by_id_and_type($post_id, 'post', false);
                    }
                }
            } catch (\Throwable $e) {
                return;
            }
        }
    }

    private static function get_table_columns(string $table): array {
        global $wpdb;
        if (isset(self::$table_columns_cache[$table])) {
            return self::$table_columns_cache[$table];
        }
        if (!isset($wpdb) || !method_exists($wpdb, 'get_var') || !method_exists($wpdb, 'prepare')) {
            self::$table_columns_cache[$table] = [];
            return [];
        }
        $exists = $wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $table));
        if ((string) $exists !== $table) {
            self::$table_columns_cache[$table] = [];
            return [];
        }
        $cols = method_exists($wpdb, 'get_col') ? (array) $wpdb->get_col("SHOW COLUMNS FROM `{$table}`", 0) : [];
        $clean = array_map('strval', $cols);
        self::$table_columns_cache[$table] = $clean;
        return $clean;
    }

    private static function aioseo_posts_table(): string {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        return $prefix . 'aioseo_posts';
    }

    private static function aioseo_terms_table(): string {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        return $prefix . 'aioseo_terms';
    }

    private static function aioseo_posts_table_exists(): bool {
        return !empty(self::get_table_columns(self::aioseo_posts_table()));
    }

    private static function aioseo_terms_table_exists(): bool {
        return !empty(self::get_table_columns(self::aioseo_terms_table()));
    }

    private static function read_aioseo_row(string $table, string $id_col, int $object_id): ?array {
        global $wpdb;
        $cols = self::get_table_columns($table);
        if (empty($cols) || !in_array($id_col, $cols, true)) {
            return null;
        }
        $row = $wpdb->get_row(
            $wpdb->prepare("SELECT * FROM `{$table}` WHERE `{$id_col}` = %d LIMIT 1", $object_id),
            ARRAY_A
        );
        return is_array($row) ? $row : null;
    }

    private static function extract_aioseo_focus_keyphrase(array $row): string {
        if (!empty($row['keyphrases'])) {
            $decoded = json_decode((string) $row['keyphrases'], true);
            if (is_array($decoded) && isset($decoded['focus']['keyphrase'])) {
                return (string) $decoded['focus']['keyphrase'];
            }
        }
        if (!empty($row['keywords'])) {
            $raw = (string) $row['keywords'];
            $decoded = json_decode($raw, true);
            if (is_array($decoded)) {
                if (isset($decoded['focus']['keyphrase'])) {
                    return (string) $decoded['focus']['keyphrase'];
                }
                if (isset($decoded[0]) && is_scalar($decoded[0])) {
                    return (string) $decoded[0];
                }
            }
            return $raw;
        }
        return '';
    }

    private static function read_aioseo_robots_from_row(array $row, string $post_type = ''): string {
        if (isset($row['robots_default']) && (string) $row['robots_default'] === '1') {
            if ($post_type !== '') {
                $aio_raw = get_option('aioseo_options', '');
                if (is_string($aio_raw) && $aio_raw !== '') {
                    $aio_dec = json_decode($aio_raw, true);
                    if (is_array($aio_dec)
                        && isset($aio_dec['searchAppearance']['dynamic'][$post_type]['show'])
                        && !$aio_dec['searchAppearance']['dynamic'][$post_type]['show']) {
                        return 'noindex,follow';
                    }
                }
            }
            return 'index,follow';
        }
        $tokens = [
            !empty($row['robots_noindex']) ? 'noindex' : 'index',
            !empty($row['robots_nofollow']) ? 'nofollow' : 'follow',
        ];
        if (!empty($row['robots_noarchive'])) {
            $tokens[] = 'noarchive';
        }
        if (!empty($row['robots_nosnippet'])) {
            $tokens[] = 'nosnippet';
        }
        if (!empty($row['robots_noimageindex'])) {
            $tokens[] = 'noimageindex';
        }
        return implode(',', $tokens);
    }

    private static function write_aioseo_row(string $table, string $id_col, int $object_id, array $semantic_writes, ?array $robots_tokens): void {
        global $wpdb;
        $cols = self::get_table_columns($table);
        if (empty($cols) || !in_array($id_col, $cols, true)) {
            return;
        }

        $existing = self::read_aioseo_row($table, $id_col, $object_id);
        $data = [];

        $col_map = [
            'meta_title'       => 'title',
            'meta_description' => 'description',
            'canonical'        => 'canonical_url',
            'og_title'         => 'og_title',
            'og_description'   => 'og_description',
            'schema_type'      => 'schema_type',
        ];
        foreach ($col_map as $field => $col) {
            if (array_key_exists($field, $semantic_writes) && in_array($col, $cols, true)) {
                $val = (string) $semantic_writes[$field];
                $data[$col] = ($val === '') ? null : $val;
            }
        }
        if (array_key_exists('schema_type', $semantic_writes) && !in_array('schema_type', $cols, true) && in_array('schema', $cols, true)) {
            $st_val = trim((string) $semantic_writes['schema_type']);
            $existing_schema = is_array($existing) && !empty($existing['schema'])
                ? json_decode((string) $existing['schema'], true)
                : [];
            if (!is_array($existing_schema)) {
                $existing_schema = [];
            }
            if ($st_val === '') {
                unset($existing_schema['default']);
            } else {
                $existing_schema['default'] = is_array($existing_schema['default'] ?? null) ? $existing_schema['default'] : [];
                $existing_schema['default']['graphName'] = $st_val;
            }
            $encoded_schema = wp_json_encode($existing_schema, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if (is_string($encoded_schema)) {
                $data['schema'] = $encoded_schema;
            }
        }
        if (array_key_exists('focus_keyphrase', $semantic_writes)) {
            $kp = (string) $semantic_writes['focus_keyphrase'];
            if (in_array('keyphrases', $cols, true)) {
                $existing_kp = is_array($existing) && !empty($existing['keyphrases'])
                    ? json_decode((string) $existing['keyphrases'], true)
                    : [];
                if (!is_array($existing_kp)) {
                    $existing_kp = [];
                }
                if ($kp === '') {
                    unset($existing_kp['focus']);
                } else {
                    $existing_kp['focus'] = ['keyphrase' => $kp, 'score' => 0, 'analysis' => []];
                }
                $encoded_kp = wp_json_encode($existing_kp, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
                if (is_string($encoded_kp)) {
                    $data['keyphrases'] = $encoded_kp;
                }
            }
            if (in_array('keywords', $cols, true)) {
                $data['keywords'] = ($kp === '') ? null : $kp;
            }
        }

        if ($robots_tokens !== null) {
            $is_default = empty($robots_tokens) || $robots_tokens === ['index', 'follow'];
            if (in_array('robots_default', $cols, true)) {
                $data['robots_default'] = $is_default ? 1 : 0;
            }
            $flag_map = [
                'noindex'      => 'robots_noindex',
                'nofollow'     => 'robots_nofollow',
                'noarchive'    => 'robots_noarchive',
                'nosnippet'    => 'robots_nosnippet',
                'noimageindex' => 'robots_noimageindex',
            ];
            foreach ($flag_map as $tok => $col) {
                if (in_array($col, $cols, true)) {
                    $data[$col] = (!$is_default && in_array($tok, $robots_tokens, true)) ? 1 : 0;
                }
            }
        }

        if (empty($data)) {
            return;
        }
        $now_gmt = gmdate('Y-m-d H:i:s');
        if (in_array('updated', $cols, true)) {
            $data['updated'] = $now_gmt;
        }

        if ($existing !== null) {
            $sets = [];
            $vals = [];
            foreach ($data as $col => $val) {
                if ($val === null) {
                    $sets[] = "`{$col}` = NULL";
                } elseif (is_int($val)) {
                    $sets[] = "`{$col}` = %d";
                    $vals[] = $val;
                } else {
                    $sets[] = "`{$col}` = %s";
                    $vals[] = (string) $val;
                }
            }
            $vals[] = $object_id;
            $sql = "UPDATE `{$table}` SET " . implode(', ', $sets) . " WHERE `{$id_col}` = %d";
            $wpdb->query($wpdb->prepare($sql, $vals));
            return;
        }

        $data[$id_col] = $object_id;
        if (in_array('created', $cols, true)) {
            $data['created'] = $now_gmt;
        }
        $ins_cols = [];
        $placeholders = [];
        $vals = [];
        foreach ($data as $col => $val) {
            $ins_cols[] = "`{$col}`";
            if ($val === null) {
                $placeholders[] = 'NULL';
            } elseif (is_int($val)) {
                $placeholders[] = '%d';
                $vals[] = $val;
            } else {
                $placeholders[] = '%s';
                $vals[] = (string) $val;
            }
        }
        $sql = "INSERT INTO `{$table}` (" . implode(', ', $ins_cols) . ") VALUES (" . implode(', ', $placeholders) . ")";
        $wpdb->query($wpdb->prepare($sql, $vals));
    }

    private static function write_aioseo_post_row(int $post_id, array $semantic_writes, ?array $robots_tokens): void {
        self::write_aioseo_row(self::aioseo_posts_table(), 'post_id', $post_id, $semantic_writes, $robots_tokens);
    }

    private static function write_aioseo_term_row(int $term_id, array $semantic_writes, ?array $robots_tokens): void {
        self::write_aioseo_row(self::aioseo_terms_table(), 'term_id', $term_id, $semantic_writes, $robots_tokens);
    }

    private static function meta_to_string($raw): string {
        if ($raw === null || $raw === false) {
            return '';
        }
        if (is_scalar($raw)) {
            return (string) $raw;
        }
        if (is_array($raw)) {
            if (isset($raw['focus']['keyphrase']) && is_scalar($raw['focus']['keyphrase'])) {
                return (string) $raw['focus']['keyphrase'];
            }
            if (isset($raw['keyphrase']) && is_scalar($raw['keyphrase'])) {
                return (string) $raw['keyphrase'];
            }
            foreach ($raw as $v) {
                if (is_scalar($v) && trim((string) $v) !== '') {
                    return (string) $v;
                }
            }
            return '';
        }
        return '';
    }

    private static function read_aioseo_schema_type(array $row): string {
        if (isset($row['schema_type']) && (string) $row['schema_type'] !== '') {
            return (string) $row['schema_type'];
        }
        if (!empty($row['schema'])) {
            $raw = is_array($row['schema']) ? $row['schema'] : json_decode((string) $row['schema'], true);
            if (is_array($raw)) {
                if (isset($raw['default']['graphName']) && is_scalar($raw['default']['graphName'])) {
                    return (string) $raw['default']['graphName'];
                }
                if (isset($raw['@type']) && is_scalar($raw['@type'])) {
                    return (string) $raw['@type'];
                }
            }
        }
        return '';
    }

    private static function read_entity_seo_snapshot(WP_Post $post, string $plugin): array {
        $pid = (int) $post->ID;
        $map = self::PLUGIN_META_MAP[$plugin] ?? self::PLUGIN_META_MAP['none'];
        $schema_key = self::schema_type_meta_key($plugin, (string) $post->post_type);

        $snap = [
            'title'            => (string) $post->post_title,
            'slug'             => (string) $post->post_name,
            'excerpt'          => (string) $post->post_excerpt,
            'meta_title'       => self::meta_to_string(get_post_meta($pid, $map['meta_title'], true)),
            'meta_description' => self::meta_to_string(get_post_meta($pid, $map['meta_description'], true)),
            'focus_keyphrase'  => self::meta_to_string(get_post_meta($pid, $map['focus_keyphrase'], true)),
            'canonical'        => self::meta_to_string(get_post_meta($pid, $map['canonical'], true)),
            'robots'           => self::read_robots_meta($pid, $plugin),
            'og_title'         => self::meta_to_string(get_post_meta($pid, $map['og_title'], true)),
            'og_description'   => self::meta_to_string(get_post_meta($pid, $map['og_description'], true)),
            'schema_type'      => $schema_key !== '' ? self::meta_to_string(get_post_meta($pid, $schema_key, true)) : '',
        ];

        if ($plugin === 'aioseo' && self::aioseo_posts_table_exists()) {
            $row = self::read_aioseo_row(self::aioseo_posts_table(), 'post_id', $pid);
            if ($row !== null) {
                if (isset($row['title']) && (string) $row['title'] !== '') {
                    $snap['meta_title'] = (string) $row['title'];
                }
                if (isset($row['description']) && (string) $row['description'] !== '') {
                    $snap['meta_description'] = (string) $row['description'];
                }
                $kp = self::extract_aioseo_focus_keyphrase($row);
                if ($kp !== '') {
                    $snap['focus_keyphrase'] = $kp;
                }
                if (isset($row['canonical_url']) && (string) $row['canonical_url'] !== '') {
                    $snap['canonical'] = (string) $row['canonical_url'];
                }
                if (isset($row['og_title']) && (string) $row['og_title'] !== '') {
                    $snap['og_title'] = (string) $row['og_title'];
                }
                if (isset($row['og_description']) && (string) $row['og_description'] !== '') {
                    $snap['og_description'] = (string) $row['og_description'];
                }
                $st = self::read_aioseo_schema_type($row);
                if ($st !== '') {
                    $snap['schema_type'] = $st;
                }
                $snap['robots'] = self::read_aioseo_robots_from_row($row, (string) $post->post_type);
            }
        }

        return $snap;
    }

    private static function read_term_seo_snapshot(WP_Term $term, string $taxonomy, string $plugin): array {
        $tid = (int) $term->term_id;
        $map = self::PLUGIN_META_MAP[$plugin] ?? self::PLUGIN_META_MAP['none'];

        if ($plugin === 'yoast') {
            $tax_meta = get_option('wpseo_taxonomy_meta', []);
            $tmeta = (is_array($tax_meta) && isset($tax_meta[$taxonomy][$tid]) && is_array($tax_meta[$taxonomy][$tid]))
                ? $tax_meta[$taxonomy][$tid]
                : [];
            $noindex = (string) ($tmeta['wpseo_noindex'] ?? 'default');
            $robots = ($noindex === 'noindex') ? 'noindex,follow' : 'index,follow';
            return [
                'title'            => (string) $term->name,
                'slug'             => (string) $term->slug,
                'excerpt'          => (string) $term->description,
                'meta_title'       => (string) ($tmeta['wpseo_title'] ?? ''),
                'meta_description' => (string) ($tmeta['wpseo_desc'] ?? ''),
                'focus_keyphrase'  => (string) ($tmeta['wpseo_focuskw'] ?? ''),
                'canonical'        => (string) ($tmeta['wpseo_canonical'] ?? ''),
                'robots'           => $robots,
                'og_title'         => (string) ($tmeta['wpseo_opengraph-title'] ?? ''),
                'og_description'   => (string) ($tmeta['wpseo_opengraph-description'] ?? ''),
                'schema_type'      => '',
            ];
        }

        $robots = 'index,follow';
        if ($plugin === 'rankmath') {
            $raw = get_term_meta($tid, 'rank_math_robots', true);
            if (is_array($raw) && $raw) {
                $clean = array_values(array_intersect(array_map('strtolower', array_map('strval', $raw)), self::ALLOWED_ROBOTS_TOKENS));
                if ($clean) {
                    $robots = implode(',', $clean);
                }
            }
        } elseif ($plugin === 'seopress') {
            $noindex = (string) get_term_meta($tid, '_seopress_robots_index', true);
            $nofollow = (string) get_term_meta($tid, '_seopress_robots_follow', true);
            $robots = (($noindex === 'yes') ? 'noindex' : 'index') . ',' . (($nofollow === 'yes') ? 'nofollow' : 'follow');
        } elseif ($plugin === 'aioseo') {
            $val = trim((string) get_term_meta($tid, '_aioseo_robots_meta', true));
            $robots = $val !== '' ? $val : 'index,follow';
        } else {
            $val = trim((string) get_term_meta($tid, '_azom_seo_robots', true));
            $robots = $val !== '' ? $val : 'index,follow';
        }

        $snap = [
            'title'            => (string) $term->name,
            'slug'             => (string) $term->slug,
            'excerpt'          => (string) $term->description,
            'meta_title'       => self::meta_to_string(get_term_meta($tid, $map['meta_title'], true)),
            'meta_description' => self::meta_to_string(get_term_meta($tid, $map['meta_description'], true)),
            'focus_keyphrase'  => self::meta_to_string(get_term_meta($tid, $map['focus_keyphrase'], true)),
            'canonical'        => self::meta_to_string(get_term_meta($tid, $map['canonical'], true)),
            'robots'           => $robots,
            'og_title'         => self::meta_to_string(get_term_meta($tid, $map['og_title'], true)),
            'og_description'   => self::meta_to_string(get_term_meta($tid, $map['og_description'], true)),
            'schema_type'      => self::meta_to_string(get_term_meta($tid, $map['schema_type'], true)),
        ];

        if ($plugin === 'aioseo' && self::aioseo_terms_table_exists()) {
            $row = self::read_aioseo_row(self::aioseo_terms_table(), 'term_id', $tid);
            if ($row !== null) {
                if (isset($row['title']) && (string) $row['title'] !== '') {
                    $snap['meta_title'] = (string) $row['title'];
                }
                if (isset($row['description']) && (string) $row['description'] !== '') {
                    $snap['meta_description'] = (string) $row['description'];
                }
                $kp = self::extract_aioseo_focus_keyphrase($row);
                if ($kp !== '') {
                    $snap['focus_keyphrase'] = $kp;
                }
                if (isset($row['canonical_url']) && (string) $row['canonical_url'] !== '') {
                    $snap['canonical'] = (string) $row['canonical_url'];
                }
                $st = self::read_aioseo_schema_type($row);
                if ($st !== '') {
                    $snap['schema_type'] = $st;
                }
                $snap['robots'] = self::read_aioseo_robots_from_row($row);
            }
        }

        return $snap;
    }

    private static function write_yoast_term_meta(int $term_id, string $taxonomy, array $semantic_writes, ?array $robots_tokens): void {
        $tax_meta = get_option('wpseo_taxonomy_meta', []);
        if (!is_array($tax_meta)) {
            $tax_meta = [];
        }
        if (!isset($tax_meta[$taxonomy]) || !is_array($tax_meta[$taxonomy])) {
            $tax_meta[$taxonomy] = [];
        }
        if (!isset($tax_meta[$taxonomy][$term_id]) || !is_array($tax_meta[$taxonomy][$term_id])) {
            $tax_meta[$taxonomy][$term_id] = [];
        }
        $yoast_term_map = [
            'meta_title'       => 'wpseo_title',
            'meta_description' => 'wpseo_desc',
            'focus_keyphrase'  => 'wpseo_focuskw',
            'canonical'        => 'wpseo_canonical',
            'og_title'         => 'wpseo_opengraph-title',
            'og_description'   => 'wpseo_opengraph-description',
        ];
        foreach ($yoast_term_map as $field => $ykey) {
            if (array_key_exists($field, $semantic_writes)) {
                $val = (string) $semantic_writes[$field];
                if ($val === '') {
                    unset($tax_meta[$taxonomy][$term_id][$ykey]);
                } else {
                    $tax_meta[$taxonomy][$term_id][$ykey] = $val;
                }
            }
        }
        if ($robots_tokens !== null) {
            if (in_array('noindex', $robots_tokens, true)) {
                $tax_meta[$taxonomy][$term_id]['wpseo_noindex'] = 'noindex';
            } elseif (in_array('index', $robots_tokens, true)) {
                $tax_meta[$taxonomy][$term_id]['wpseo_noindex'] = 'index';
            } else {
                unset($tax_meta[$taxonomy][$term_id]['wpseo_noindex']);
            }
        }
        update_option('wpseo_taxonomy_meta', $tax_meta);
    }

    private static function write_term_robots_meta(int $term_id, string $plugin, array $tokens): void {
        if ($plugin === 'rankmath') {
            if ($tokens) {
                update_term_meta($term_id, 'rank_math_robots', $tokens);
            } else {
                delete_term_meta($term_id, 'rank_math_robots');
            }
            return;
        }
        if ($plugin === 'seopress') {
            if (in_array('noindex', $tokens, true)) {
                update_term_meta($term_id, '_seopress_robots_index', 'yes');
            } else {
                delete_term_meta($term_id, '_seopress_robots_index');
            }
            if (in_array('nofollow', $tokens, true)) {
                update_term_meta($term_id, '_seopress_robots_follow', 'yes');
            } else {
                delete_term_meta($term_id, '_seopress_robots_follow');
            }
            return;
        }
        $key = ($plugin === 'aioseo') ? '_aioseo_robots_meta' : '_azom_seo_robots';
        if ($tokens) {
            update_term_meta($term_id, $key, implode(',', $tokens));
        } else {
            delete_term_meta($term_id, $key);
        }
    }

    private static function read_robots_meta(int $post_id, string $plugin): string {
        if ($plugin === 'yoast') {
            $noindex = (string) get_post_meta($post_id, '_yoast_wpseo_meta-robots-noindex', true);
            $nofollow = (string) get_post_meta($post_id, '_yoast_wpseo_meta-robots-nofollow', true);
            $tokens = [
                ($noindex === '1') ? 'noindex' : 'index',
                ($nofollow === '1') ? 'nofollow' : 'follow',
            ];
            $adv_raw = trim((string) get_post_meta($post_id, '_yoast_wpseo_meta-robots-adv', true));
            if ($adv_raw !== '' && $adv_raw !== 'none' && $adv_raw !== '-') {
                foreach (explode(',', $adv_raw) as $tok) {
                    $clean = strtolower(trim($tok));
                    if (in_array($clean, ['noarchive', 'nosnippet', 'noimageindex'], true) && !in_array($clean, $tokens, true)) {
                        $tokens[] = $clean;
                    }
                }
            }
            return implode(',', $tokens);
        }
        if ($plugin === 'rankmath') {
            $raw = get_post_meta($post_id, 'rank_math_robots', true);
            if (is_array($raw) && $raw) {
                $clean = array_values(array_intersect(array_map('strtolower', array_map('strval', $raw)), self::ALLOWED_ROBOTS_TOKENS));
                if ($clean) {
                    return implode(',', $clean);
                }
            }
            return 'index,follow';
        }
        if ($plugin === 'seopress') {
            $noindex = (string) get_post_meta($post_id, '_seopress_robots_index', true);
            $nofollow = (string) get_post_meta($post_id, '_seopress_robots_follow', true);
            $tokens = [
                ($noindex === 'yes') ? 'noindex' : 'index',
                ($nofollow === 'yes') ? 'nofollow' : 'follow',
            ];
            if ((string) get_post_meta($post_id, '_seopress_robots_archive', true) === 'yes') {
                $tokens[] = 'noarchive';
            }
            if ((string) get_post_meta($post_id, '_seopress_robots_snippet', true) === 'yes') {
                $tokens[] = 'nosnippet';
            }
            if ((string) get_post_meta($post_id, '_seopress_robots_imageindex', true) === 'yes') {
                $tokens[] = 'noimageindex';
            }
            return implode(',', $tokens);
        }
        if ($plugin === 'aioseo') {
            $val = trim((string) get_post_meta($post_id, '_aioseo_robots_meta', true));
            return $val !== '' ? $val : 'index,follow';
        }
        $val = trim((string) get_post_meta($post_id, '_azom_seo_robots', true));
        return $val !== '' ? $val : 'index,follow';
    }

    private static function write_robots_meta(int $post_id, string $plugin, string $raw_value) {
        $tokens = self::parse_robots_tokens($raw_value);
        if (is_wp_error($tokens)) {
            return $tokens;
        }

        if ($plugin === 'yoast') {
            if (in_array('noindex', $tokens, true)) {
                update_post_meta($post_id, '_yoast_wpseo_meta-robots-noindex', '1');
            } else {
                delete_post_meta($post_id, '_yoast_wpseo_meta-robots-noindex');
            }
            if (in_array('nofollow', $tokens, true)) {
                update_post_meta($post_id, '_yoast_wpseo_meta-robots-nofollow', '1');
            } else {
                delete_post_meta($post_id, '_yoast_wpseo_meta-robots-nofollow');
            }
            $adv_tokens = array_values(array_intersect($tokens, ['noarchive', 'nosnippet', 'noimageindex']));
            if ($adv_tokens) {
                update_post_meta($post_id, '_yoast_wpseo_meta-robots-adv', implode(',', $adv_tokens));
            } else {
                delete_post_meta($post_id, '_yoast_wpseo_meta-robots-adv');
            }
            return true;
        }
        if ($plugin === 'rankmath') {
            if ($tokens) {
                update_post_meta($post_id, 'rank_math_robots', $tokens);
            } else {
                delete_post_meta($post_id, 'rank_math_robots');
            }
            return true;
        }
        if ($plugin === 'seopress') {
            if (in_array('noindex', $tokens, true)) {
                update_post_meta($post_id, '_seopress_robots_index', 'yes');
            } else {
                delete_post_meta($post_id, '_seopress_robots_index');
            }
            if (in_array('nofollow', $tokens, true)) {
                update_post_meta($post_id, '_seopress_robots_follow', 'yes');
            } else {
                delete_post_meta($post_id, '_seopress_robots_follow');
            }
            $seopress_adv = [
                'noarchive'    => '_seopress_robots_archive',
                'nosnippet'    => '_seopress_robots_snippet',
                'noimageindex' => '_seopress_robots_imageindex',
            ];
            foreach ($seopress_adv as $tok => $meta_key) {
                if (in_array($tok, $tokens, true)) {
                    update_post_meta($post_id, $meta_key, 'yes');
                } else {
                    delete_post_meta($post_id, $meta_key);
                }
            }
            return true;
        }
        $key = ($plugin === 'aioseo') ? '_aioseo_robots_meta' : '_azom_seo_robots';
        if ($tokens) {
            update_post_meta($post_id, $key, implode(',', $tokens));
        } else {
            delete_post_meta($post_id, $key);
        }
        return true;
    }

    private static function detect_redirect_provider(): string {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        if (!empty(self::get_table_columns($prefix . 'aioseo_redirects'))) {
            return 'aioseo';
        }
        if (!empty(self::get_table_columns($prefix . 'redirection_items'))) {
            return 'redirection';
        }
        if (!empty(self::get_table_columns($prefix . 'rank_math_redirections'))) {
            return 'rankmath';
        }
        if (defined('WPSEO_PREMIUM_FILE') || get_option('wpseo-premium-redirects-base', null) !== null) {
            return 'yoast';
        }
        return 'azom_option';
    }

    public static function resolve_option_redirect_for_path(string $request_path): ?array {
        if (self::detect_redirect_provider() !== 'azom_option') {
            return null;
        }
        $norm_req = '/' . trim((string) strtok($request_path, '?'), '/');
        if ($norm_req !== '/') {
            $norm_req .= '/';
        }
        $raw = get_option('azom_ops_seo_redirects', []);
        if (!is_array($raw) || empty($raw)) {
            return null;
        }
        foreach ($raw as $entry) {
            if (!is_array($entry) || empty($entry['source']) || empty($entry['target'])) {
                continue;
            }
            if (array_key_exists('enabled', $entry) && !$entry['enabled']) {
                continue;
            }
            $src = '/' . trim((string) $entry['source'], '/');
            if ($src !== '/') {
                $src .= '/';
            }
            if ($src !== $norm_req) {
                continue;
            }
            $target = self::validate_redirect_target((string) $entry['target']);
            if ($target === null) {
                continue;
            }
            $target_path = '/' . trim((string) (wp_parse_url($target, PHP_URL_PATH) ?: '/'), '/');
            if ($target_path !== '/') {
                $target_path .= '/';
            }
            if ($target_path === $norm_req && strpos($target, '://') === false) {
                continue;
            }
            $code = (int) ($entry['status_code'] ?? 301);
            if (!in_array($code, [301, 302, 307, 308], true)) {
                $code = 301;
            }
            return ['target' => $target, 'status_code' => $code];
        }
        return null;
    }

    public static function maybe_serve_option_redirects(): void {
        if ((function_exists('is_admin') && is_admin())
            || (function_exists('wp_doing_ajax') && wp_doing_ajax())
            || Azom_Ops_Bridge_Auth::is_bridge_request_path()) {
            return;
        }
        $uri = (isset($_SERVER['REQUEST_URI']) && is_string($_SERVER['REQUEST_URI'])) ? $_SERVER['REQUEST_URI'] : '';
        if ($uri === '') {
            return;
        }
        $match = self::resolve_option_redirect_for_path($uri);
        if ($match === null) {
            return;
        }
        if (function_exists('wp_safe_redirect')) {
            wp_safe_redirect($match['target'], (int) $match['status_code']);
        } elseif (function_exists('status_header') && !headers_sent()) {
            status_header((int) $match['status_code']);
            header('Location: ' . $match['target']);
        }
        if (PHP_SAPI !== 'cli') {
            exit;
        }
    }

    private static function read_redirects_snapshot(): array {
        global $wpdb;
        $provider = self::detect_redirect_provider();
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';
        $items = [];

        if ($provider === 'aioseo' && isset($wpdb) && method_exists($wpdb, 'get_results')) {
            $table = $prefix . 'aioseo_redirects';
            $cols = self::get_table_columns($table);
            $sel = ['id', 'source_url', 'target_url', 'type', 'enabled'];
            $avail = array_values(array_intersect($sel, $cols));
            if (in_array('source_url', $avail, true) && in_array('target_url', $avail, true)) {
                $col_sql = implode(', ', array_map(static fn (string $c): string => "`{$c}`", $avail));
                $rows = $wpdb->get_results(
                    $wpdb->prepare("SELECT {$col_sql} FROM `{$table}` ORDER BY id ASC LIMIT %d", self::MAX_REDIRECTS_READ),
                    ARRAY_A
                );
                foreach ((array) $rows as $row) {
                    if (!is_array($row)) {
                        continue;
                    }
                    $items[] = [
                        'source'      => (string) ($row['source_url'] ?? ''),
                        'target'      => (string) ($row['target_url'] ?? ''),
                        'status_code' => (int) ($row['type'] ?? 301),
                        'match_type'  => 'exact',
                        'enabled'     => !array_key_exists('enabled', $row) || !empty($row['enabled']),
                    ];
                }
            }
        } elseif ($provider === 'redirection' && isset($wpdb) && method_exists($wpdb, 'get_results')) {
            $table = $prefix . 'redirection_items';
            $rows = $wpdb->get_results(
                $wpdb->prepare(
                    "SELECT id, url, action_type, action_code, action_data, match_type, status FROM `{$table}` ORDER BY id ASC LIMIT %d",
                    self::MAX_REDIRECTS_READ
                ),
                ARRAY_A
            );
            foreach ((array) $rows as $row) {
                if (!is_array($row)) {
                    continue;
                }
                $items[] = [
                    'source'      => (string) ($row['url'] ?? ''),
                    'target'      => (string) ($row['action_data'] ?? ''),
                    'status_code' => (int) ($row['action_code'] ?? 301),
                    'match_type'  => (string) ($row['match_type'] ?? 'url'),
                    'enabled'     => ((string) ($row['status'] ?? 'enabled')) === 'enabled',
                ];
            }
        } elseif ($provider === 'rankmath' && isset($wpdb) && method_exists($wpdb, 'get_results')) {
            $table = $prefix . 'rank_math_redirections';
            $rows = $wpdb->get_results(
                $wpdb->prepare(
                    "SELECT id, sources, url_to, header_code, status FROM `{$table}` ORDER BY id ASC LIMIT %d",
                    self::MAX_REDIRECTS_READ
                ),
                ARRAY_A
            );
            foreach ((array) $rows as $row) {
                if (!is_array($row)) {
                    continue;
                }
                $parsed_sources = self::parse_rankmath_sources((string) ($row['sources'] ?? ''));
                $first = $parsed_sources[0] ?? ['pattern' => '', 'comparison' => 'exact'];
                $items[] = [
                    'source'      => (string) ($first['pattern'] ?? ''),
                    'target'      => (string) ($row['url_to'] ?? ''),
                    'status_code' => (int) ($row['header_code'] ?? 301),
                    'match_type'  => (string) ($first['comparison'] ?? 'exact'),
                    'enabled'     => ((string) ($row['status'] ?? 'active')) === 'active',
                ];
            }
        } elseif ($provider === 'yoast') {
            $raw = get_option('wpseo-premium-redirects-base', []);
            if (is_array($raw)) {
                foreach (array_slice($raw, 0, self::MAX_REDIRECTS_READ) as $entry) {
                    if (!is_array($entry)) {
                        continue;
                    }
                    $items[] = [
                        'source'      => '/' . ltrim((string) ($entry['origin'] ?? ''), '/'),
                        'target'      => (string) ($entry['url'] ?? ''),
                        'status_code' => (int) ($entry['type'] ?? 301),
                        'match_type'  => (string) ($entry['format'] ?? 'plain'),
                        'enabled'     => true,
                    ];
                }
            }
        } else {
            $raw = get_option('azom_ops_seo_redirects', []);
            if (is_array($raw)) {
                foreach (array_slice($raw, 0, self::MAX_REDIRECTS_READ) as $entry) {
                    if (!is_array($entry)) {
                        continue;
                    }
                    $items[] = [
                        'source'      => (string) ($entry['source'] ?? ''),
                        'target'      => (string) ($entry['target'] ?? ''),
                        'status_code' => (int) ($entry['status_code'] ?? 301),
                        'match_type'  => (string) ($entry['match_type'] ?? 'exact'),
                        'enabled'     => !array_key_exists('enabled', $entry) || (bool) $entry['enabled'],
                    ];
                }
            }
        }

        usort($items, static function (array $a, array $b): int {
            $cmp = strcmp((string) $a['source'], (string) $b['source']);
            if ($cmp !== 0) {
                return $cmp;
            }
            return strcmp((string) $a['target'], (string) $b['target']);
        });

        return [
            'provider'  => $provider,
            'redirects' => array_values($items),
        ];
    }

    private static function write_redirects(string $provider, array $validated, string $mode) {
        global $wpdb;
        $prefix = isset($wpdb->prefix) ? (string) $wpdb->prefix : 'wp_';

        if ($provider === 'aioseo') {
            $table = $prefix . 'aioseo_redirects';
            $cols = self::get_table_columns($table);
            if (empty($cols) || !in_array('source_url', $cols, true) || !in_array('target_url', $cols, true)) {
                return new WP_Error('table_missing', 'AIOSEO redirects table missing or unsupported.');
            }
            $existing_rows = (array) $wpdb->get_results("SELECT id, source_url FROM `{$table}` LIMIT 500", ARRAY_A);
            $by_source = [];
            foreach ($existing_rows as $er) {
                if (!empty($er['source_url'])) {
                    $by_source[(string) $er['source_url']] = (int) $er['id'];
                }
            }
            if ($mode === 'replace') {
                $wpdb->query("DELETE FROM `{$table}`");
                $by_source = [];
            }
            $now_gmt = gmdate('Y-m-d H:i:s');
            foreach ($validated as $item) {
                $source = (string) $item['source'];
                if ($item['op'] === 'delete') {
                    if (isset($by_source[$source])) {
                        $wpdb->query($wpdb->prepare("DELETE FROM `{$table}` WHERE id = %d", $by_source[$source]));
                    }
                    continue;
                }
                $row_data = [
                    'source_url' => $source,
                    'target_url' => (string) $item['target'],
                ];
                if (in_array('type', $cols, true)) {
                    $row_data['type'] = (int) $item['status_code'];
                }
                if (in_array('enabled', $cols, true)) {
                    $row_data['enabled'] = $item['enabled'] ? 1 : 0;
                }
                if (in_array('query_params', $cols, true)) {
                    $row_data['query_params'] = 'ignore';
                }
                if (in_array('updated', $cols, true)) {
                    $row_data['updated'] = $now_gmt;
                }
                if (isset($by_source[$source])) {
                    $sets = [];
                    $vals = [];
                    foreach ($row_data as $c => $v) {
                        $sets[] = is_int($v) ? "`{$c}` = %d" : "`{$c}` = %s";
                        $vals[] = $v;
                    }
                    $vals[] = $by_source[$source];
                    $wpdb->query($wpdb->prepare("UPDATE `{$table}` SET " . implode(', ', $sets) . " WHERE id = %d", $vals));
                } else {
                    if (in_array('source_url_hash', $cols, true)) {
                        $row_data['source_url_hash'] = sha1($source);
                    }
                    if (in_array('created', $cols, true)) {
                        $row_data['created'] = $now_gmt;
                    }
                    $ins_cols = [];
                    $ph = [];
                    $vals = [];
                    foreach ($row_data as $c => $v) {
                        $ins_cols[] = "`{$c}`";
                        $ph[] = is_int($v) ? '%d' : '%s';
                        $vals[] = $v;
                    }
                    $wpdb->query($wpdb->prepare(
                        "INSERT INTO `{$table}` (" . implode(', ', $ins_cols) . ") VALUES (" . implode(', ', $ph) . ")",
                        $vals
                    ));
                }
            }
            return true;
        }

        if ($provider === 'redirection') {
            $table = $prefix . 'redirection_items';
            $cols = self::get_table_columns($table);
            if (empty($cols)) {
                return new WP_Error('table_missing', 'Redirection table missing.');
            }
            if ($mode === 'replace') {
                $wpdb->query("DELETE FROM `{$table}` WHERE match_type = 'url'");
            }
            foreach ($validated as $item) {
                $source = (string) $item['source'];
                if ($item['op'] === 'delete') {
                    $wpdb->query($wpdb->prepare("DELETE FROM `{$table}` WHERE url = %s", $source));
                    continue;
                }
                $existing_id = $wpdb->get_var($wpdb->prepare("SELECT id FROM `{$table}` WHERE url = %s LIMIT 1", $source));
                $status = $item['enabled'] ? 'enabled' : 'disabled';
                $action_type = in_array((int) $item['status_code'], [410, 451], true) ? 'error' : 'url';
                if ($existing_id !== null) {
                    $wpdb->query($wpdb->prepare(
                        "UPDATE `{$table}` SET match_url = %s, action_type = %s, action_code = %d, action_data = %s, status = %s WHERE id = %d",
                        $source,
                        $action_type,
                        (int) $item['status_code'],
                        (string) $item['target'],
                        $status,
                        (int) $existing_id
                    ));
                } else {
                    $wpdb->query($wpdb->prepare(
                        "INSERT INTO `{$table}` (url, match_url, regex, action_type, action_code, action_data, match_type, status, group_id) VALUES (%s, %s, 0, %s, %d, %s, 'url', %s, 1)",
                        $source,
                        $source,
                        $action_type,
                        (int) $item['status_code'],
                        (string) $item['target'],
                        $status
                    ));
                }
            }
            return true;
        }

        if ($provider === 'rankmath') {
            $table = $prefix . 'rank_math_redirections';
            $cols = self::get_table_columns($table);
            if (empty($cols)) {
                return new WP_Error('table_missing', 'RankMath redirections table missing.');
            }
            $existing_rows = (array) $wpdb->get_results("SELECT id, sources FROM `{$table}` LIMIT 500", ARRAY_A);
            $by_source = [];
            foreach ($existing_rows as $er) {
                $srcs = self::parse_rankmath_sources((string) ($er['sources'] ?? ''));
                if (!empty($srcs[0]['pattern'])) {
                    $by_source[(string) $srcs[0]['pattern']] = (int) $er['id'];
                }
            }
            if ($mode === 'replace') {
                $wpdb->query("DELETE FROM `{$table}`");
                $by_source = [];
            }
            foreach ($validated as $item) {
                $source = (string) $item['source'];
                if ($item['op'] === 'delete') {
                    if (isset($by_source[$source])) {
                        $wpdb->query($wpdb->prepare("DELETE FROM `{$table}` WHERE id = %d", $by_source[$source]));
                    }
                    continue;
                }
                $sources_payload = serialize([['pattern' => $source, 'comparison' => 'exact', 'ignore' => '']]);
                $status = $item['enabled'] ? 'active' : 'inactive';
                $now_gmt = gmdate('Y-m-d H:i:s');
                if (isset($by_source[$source])) {
                    $wpdb->query($wpdb->prepare(
                        "UPDATE `{$table}` SET url_to = %s, header_code = %d, status = %s, updated = %s WHERE id = %d",
                        (string) $item['target'],
                        (int) $item['status_code'],
                        $status,
                        $now_gmt,
                        $by_source[$source]
                    ));
                } else {
                    $wpdb->query($wpdb->prepare(
                        "INSERT INTO `{$table}` (sources, url_to, header_code, status, created, updated) VALUES (%s, %s, %d, %s, %s, %s)",
                        $sources_payload,
                        (string) $item['target'],
                        (int) $item['status_code'],
                        $status,
                        $now_gmt,
                        $now_gmt
                    ));
                }
            }
            return true;
        }

        if ($provider === 'yoast') {
            $raw = $mode === 'replace' ? [] : get_option('wpseo-premium-redirects-base', []);
            if (!is_array($raw)) {
                $raw = [];
            }
            $map = [];
            foreach ($raw as $entry) {
                if (is_array($entry) && !empty($entry['origin'])) {
                    $origin = '/' . ltrim((string) $entry['origin'], '/');
                    $map[$origin] = $entry;
                }
            }
            foreach ($validated as $item) {
                $source = (string) $item['source'];
                if ($item['op'] === 'delete') {
                    unset($map[$source]);
                    continue;
                }
                $map[$source] = [
                    'origin' => ltrim($source, '/'),
                    'url'    => (string) $item['target'],
                    'type'   => (int) $item['status_code'],
                    'format' => 'plain',
                ];
            }
            update_option('wpseo-premium-redirects-base', array_values($map));
            return true;
        }

        $existing = $mode === 'replace' ? [] : get_option('azom_ops_seo_redirects', []);
        if (!is_array($existing)) {
            $existing = [];
        }
        $map = [];
        foreach ($existing as $entry) {
            if (is_array($entry) && !empty($entry['source'])) {
                $map[(string) $entry['source']] = $entry;
            }
        }
        foreach ($validated as $item) {
            $source = (string) $item['source'];
            if ($item['op'] === 'delete') {
                unset($map[$source]);
                continue;
            }
            $map[$source] = [
                'source'      => $source,
                'target'      => (string) $item['target'],
                'status_code' => (int) $item['status_code'],
                'match_type'  => 'exact',
                'enabled'     => (bool) $item['enabled'],
            ];
        }
        update_option('azom_ops_seo_redirects', array_values($map), false);
        return true;
    }

    private static function parse_rankmath_sources(string $raw): array {
        $trimmed = trim($raw);
        if ($trimmed === '') {
            return [];
        }
        $json = json_decode($trimmed, true);
        if (is_array($json)) {
            return $json;
        }
        // Safe regex extraction for PHP-serialized RankMath sources without calling unserialize().
        $out = [];
        if (preg_match_all('/"pattern";s:\d+:"([^"]*)";(?:[^}]*"comparison";s:\d+:"([^"]*)")?/', $trimmed, $m, PREG_SET_ORDER)) {
            foreach ($m as $match) {
                $out[] = [
                    'pattern'    => (string) $match[1],
                    'comparison' => isset($match[2]) && $match[2] !== '' ? (string) $match[2] : 'exact',
                ];
            }
        }
        return $out;
    }

    private static function normalize_redirect_source(string $raw): ?string {
        $source = trim($raw);
        if ($source === '' || strlen($source) > 512) {
            return null;
        }
        if (strpos($source, "\0") !== false || strpos($source, '..') !== false || strpos($source, '://') !== false) {
            return null;
        }
        if ($source[0] !== '/') {
            $source = '/' . $source;
        }
        if (strpos($source, '//') === 0) {
            return null;
        }
        return $source;
    }

    private static function validate_redirect_target(string $target): ?string {
        if ($target === '' || strlen($target) > 1024 || strpos($target, "\0") !== false) {
            return null;
        }
        if ($target[0] === '/' && strpos($target, '//') !== 0) {
            if (strpos($target, '..') !== false) {
                return null;
            }
            return $target;
        }
        return self::validate_canonical_url($target);
    }

    private static function read_virtual_robots_txt(): array {
        $physical_path = trailingslashit(ABSPATH) . 'robots.txt';
        if (is_file($physical_path) && !is_link($physical_path) && is_readable($physical_path)) {
            $bytes = @file_get_contents($physical_path, false, null, 0, 32768);
            return [
                'physical' => true,
                'content'  => is_string($bytes) ? $bytes : '',
            ];
        }
        $public = (string) get_option('blog_public', '1');
        $site_url = wp_parse_url((string) site_url());
        $path = (is_array($site_url) && !empty($site_url['path'])) ? (string) $site_url['path'] : '';
        $output = "User-agent: *\n";
        if ($public === '0') {
            $output .= "Disallow: /\n";
        } else {
            $output .= "Disallow: {$path}/wp-admin/\n";
            $output .= "Allow: {$path}/wp-admin/admin-ajax.php\n";
        }
        if (function_exists('apply_filters')) {
            ob_start();
            $filtered = apply_filters('robots_txt', $output, $public);
            ob_end_clean();
            if (is_string($filtered)) {
                $output = $filtered;
            }
        }
        if (strlen($output) > 32768) {
            $output = substr($output, 0, 32768);
        }
        return [
            'physical' => false,
            'content'  => $output,
        ];
    }

    private static function classify_canonical_mismatch(string $canonical, string $permalink): string {
        $c_parts = wp_parse_url($canonical);
        $p_parts = wp_parse_url($permalink);
        if (!is_array($c_parts) || !is_array($p_parts)) {
            return 'invalid_canonical';
        }
        $c_scheme = strtolower((string) ($c_parts['scheme'] ?? ''));
        $p_scheme = strtolower((string) ($p_parts['scheme'] ?? ''));
        if ($c_scheme !== $p_scheme) {
            return 'scheme_mismatch';
        }
        $c_host = strtolower((string) ($c_parts['host'] ?? ''));
        $p_host = strtolower((string) ($p_parts['host'] ?? ''));
        if ($c_host !== $p_host) {
            return 'host_mismatch';
        }
        $c_path = '/' . trim((string) ($c_parts['path'] ?? ''), '/');
        $p_path = '/' . trim((string) ($p_parts['path'] ?? ''), '/');
        if ($c_path !== $p_path) {
            return 'path_mismatch';
        }
        return '';
    }

    private static function read_media_snapshot(WP_Post $att): array {
        return [
            'alt_text'    => (string) get_post_meta((int) $att->ID, '_wp_attachment_image_alt', true),
            'title'       => (string) $att->post_title,
            'caption'     => (string) $att->post_excerpt,
            'description' => (string) $att->post_content,
        ];
    }

    private static function build_media_row(WP_Post $att): array {
        $mid = (int) $att->ID;
        $snap = self::read_media_snapshot($att);
        $url = (string) (wp_get_attachment_url($mid) ?: '');
        $file_path = function_exists('get_attached_file') ? (string) get_attached_file($mid) : '';
        $filename = $file_path !== '' ? basename($file_path) : basename((string) wp_parse_url($url, PHP_URL_PATH));
        $meta = function_exists('wp_get_attachment_metadata') ? wp_get_attachment_metadata($mid) : [];
        $meta_arr = is_array($meta) ? $meta : [];
        $width = isset($meta_arr['width']) ? (int) $meta_arr['width'] : 0;
        $height = isset($meta_arr['height']) ? (int) $meta_arr['height'] : 0;
        $filesize = isset($meta_arr['filesize']) ? (int) $meta_arr['filesize'] : 0;
        if ($filesize <= 0 && $file_path !== '' && is_file($file_path)) {
            $filesize = (int) @filesize($file_path);
        }
        $parent = (int) $att->post_parent;

        return [
            'media_id'         => $mid,
            'filename'         => $filename,
            'url'              => $url,
            'mime_type'        => (string) $att->post_mime_type,
            'alt_text'         => $snap['alt_text'],
            'title'            => $snap['title'],
            'caption'          => $snap['caption'],
            'description'      => $snap['description'],
            'width'            => $width,
            'height'           => $height,
            'filesize'         => $filesize,
            'attached_post_id' => $parent > 0 ? $parent : null,
            'before_sha256'    => self::canonical_sha256($snap),
        ];
    }

    private static function extract_internal_links(string $html, string $home_host): array {
        if ($html === '' || !preg_match_all('/<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\']/i', $html, $matches)) {
            return [];
        }
        $links = [];
        foreach ($matches[1] as $href) {
            $href = trim((string) $href);
            if ($href === '' || strpos($href, '#') === 0 || strpos($href, 'mailto:') === 0 || strpos($href, 'tel:') === 0) {
                continue;
            }
            if (strpos($href, '/') === 0 && strpos($href, '//') !== 0) {
                $links[] = $href;
                continue;
            }
            $host = (string) wp_parse_url($href, PHP_URL_HOST);
            if ($host !== '' && $home_host !== '' && strcasecmp($host, $home_host) === 0) {
                $path = (string) (wp_parse_url($href, PHP_URL_PATH) ?: '/');
                $links[] = $path;
            }
        }
        return array_values(array_unique($links));
    }

    private static function count_content_images(int $post_id, string $html): array {
        $total = 0;
        $missing = 0;
        if ($html !== '' && preg_match_all('/<img\b[^>]*>/i', $html, $matches)) {
            foreach ($matches[0] as $tag) {
                $total++;
                if (!preg_match('/\balt\s*=\s*["\']([^"\']*)["\']/i', $tag, $alt_m) || trim((string) $alt_m[1]) === '') {
                    $missing++;
                }
            }
        }
        if (function_exists('get_post_thumbnail_id')) {
            $thumb_id = (int) get_post_thumbnail_id($post_id);
            if ($thumb_id > 0) {
                $total++;
                $thumb_alt = trim((string) get_post_meta($thumb_id, '_wp_attachment_image_alt', true));
                if ($thumb_alt === '') {
                    $missing++;
                }
            }
        }
        return ['total' => $total, 'missing_alt' => $missing];
    }

    private static function count_post_type(string $post_type): int {
        if (!post_type_exists($post_type)) {
            return 0;
        }
        $counts = wp_count_posts($post_type);
        if (!is_object($counts)) {
            return 0;
        }
        return (int) ($counts->publish ?? 0) + (int) ($counts->draft ?? 0) + (int) ($counts->private ?? 0);
    }

    private static function count_taxonomy_terms(string $taxonomy): int {
        if (!taxonomy_exists($taxonomy)) {
            return 0;
        }
        $count = wp_count_terms(['taxonomy' => $taxonomy, 'hide_empty' => false]);
        return is_wp_error($count) ? 0 : (int) $count;
    }

    private static function count_attachments(): int {
        $counts = wp_count_posts('attachment');
        if (!is_object($counts)) {
            return 0;
        }
        return (int) ($counts->inherit ?? 0);
    }

    private static function canonical_sha256(array $snapshot): ?string {
        ksort($snapshot, SORT_STRING);
        $encoded = wp_json_encode($snapshot, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($encoded)) {
            return null;
        }
        return hash('sha256', $encoded);
    }
}
