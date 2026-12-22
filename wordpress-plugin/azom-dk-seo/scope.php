<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

// Payment links, shipping increments and bespoke orders verified in the Danish inventory.
// The ID list also protects historical URLs whose public title looks like a normal part.
const ORDER_PAGES = [
    4701,5266,5680,6130,6207,6208,6287,6563,6714,6872,6986,7025,7052,7178,7274,7699,
    7959,8135,8630,8644,8653,8921,9273,9307,9314,9352,9395,9404,9407,9613,9615,9626,
    9662,9678,9694,9703,9726,9729,9745,9752,9799,9828,10010,10018,10051,10178,10252,
    10257,10267,10268,10270,10329,10343,10358,10372,10374,10390,10414,10420,10449,
    10458,10509,10538,10547,10561,10567,10591,10600,10659,10664,10698,10750,10778,
    10792,10815,10877,10894,11180,11202,11308,11324,11339,11394,11433,11444,11465,
    11541,11587,11593,11690,11727,11758,11762,11794,11957,12119,12184,12279,12303,
    12369,12421,12480,12496,12539,
];
const SYSTEM_PAGES = [8,9,10,3898,3919,3920,3928,3929,3930,3931,3932];
const EMPTY_PAGES = [
    7 => '0e37260f96fb1013d5c4', 2983 => '8900085c6281c44b0ab3',
    3011 => 'd3b46a4f7beee1b85849', 3671 => 'f20276dbf9a4b22d023b',
    3924 => '5f2f6d62af9cc640ea97', 3927 => '9ca4b4e45678f83b64df',
    4530 => '78b0d1ac8476f96a5871', 4531 => '4ea4ae5d7490965f6c0e',
    6235 => '5dcc8247817d6152bbb1', 9222 => 'f15f1966c4cd4abde163',
];

/** Once an editor supplies content or a template, leave indexability to the WordPress editor. */
function is_placeholder(int $id): bool {
    if (!isset(EMPTY_PAGES[$id])) {
        return false;
    }
    $post = get_post($id);
    return $post && fingerprint($post) === EMPTY_PAGES[$id]
        && !get_page_template_slug($id) && !get_post_meta($id, '_elementor_data', true);
}

function empty_pages(): array {
    static $cache;
    return $cache ??= array_values(array_filter(array_keys(EMPTY_PAGES), __NAMESPACE__ . '\is_placeholder'));
}

function public_request(): bool {
    return in_array($_SERVER['REQUEST_METHOD'] ?? '', ['GET','HEAD'], true)
        && !is_admin() && !wp_doing_ajax() && !wp_doing_cron() && !wp_is_json_request()
        && !(defined('REST_REQUEST') && REST_REQUEST) && !isset($_GET['rest_route'])
        && !(defined('WP_CLI') && WP_CLI) && !(defined('XMLRPC_REQUEST') && XMLRPC_REQUEST);
}

/** Never load order records, option secrets or customer data. Query only published catalog IDs. */
function restricted(): array {
    static $ids = null;
    if (isset($ids)) {
        return $ids;
    }
    global $wpdb;
    $extra = $wpdb->get_col(
        "SELECT ID FROM {$wpdb->posts} WHERE post_type = 'product' AND post_status = 'publish'
        AND (post_password <> '' OR post_name REGEXP 'bestilling|betalingslink|kundeordre|faktura|payment-link|custom-order|ekspresfragt'
        OR post_title REGEXP 'specialbestilling|kundebestilling|betaling for|betalingslink|kundeordre|ekspresfragt'
        OR LEFT(post_content, 640) REGEXP 'aftalte specialbestilling|betaling (af|for) den aftalte|dette er betaling for|azom-specialbestilling')"
    );
    $visibility = wc_get_product_visibility_term_ids();
    $hidden = [];
    if (!empty($visibility['exclude-from-catalog']) && !empty($visibility['exclude-from-search'])) {
        $hidden = $wpdb->get_col($wpdb->prepare(
            "SELECT object_id FROM {$wpdb->term_relationships} WHERE term_taxonomy_id IN (%d, %d)
            GROUP BY object_id HAVING COUNT(*) = 2",
            $visibility['exclude-from-catalog'], $visibility['exclude-from-search']
        ));
    }
    $ids = array_values(array_unique(array_merge(ORDER_PAGES, array_map('intval', $extra ?: []), array_map('intval', $hidden ?: []))));
    return $ids;
}

function retired(): array {
    $post = get_post(6717);
    return $post && $post->post_type === 'product' && str_contains(strtoupper($post->post_title), 'SALGSSTOP') ? [6717] : [];
}

/** One radio moved from the old last page to page six during the sales hold.
 * Leave real pages, searches, filters and every other 404 alone.
 */
function previous_radio_page(): void {
    if (!is_404() || !public_request() || headers_sent()
        || rtrim((string) wp_parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH), '/') !== '/product-category/universal/spillere/page/7') {
        return;
    }
    foreach (array_keys($_GET) as $key) {
        if (!preg_match('/\A(?:utm_[a-z0-9_]+|gclid|fbclid|msclkid)\z/i', $key)) {
            return;
        }
    }
    $term = get_term(15, 'product_cat');
    if (!$term || is_wp_error($term) || $term->slug !== 'spillere' || !retired()) {
        return;
    }
    $url = get_term_link($term);
    if (!$url || is_wp_error($url)) {
        return;
    }
    // At 97 items, the theme shows 96 public radios at 16 per page.
    if ((int) $term->count === 97 && (int) get_query_var('posts_per_page') === 16) {
        $url = trailingslashit($url) . 'page/6/';
    }
    if (wp_safe_redirect($url, 302, 'AZOM Danish catalogue')) {
        exit;
    }
}

function excluded_posts($ids): array {
    $system = [wc_get_page_id('cart'), wc_get_page_id('checkout'), wc_get_page_id('myaccount')];
    return array_values(array_unique(array_merge((array) $ids, restricted(), retired(), array_filter($system, static fn($i) => $i > 0), SYSTEM_PAGES, empty_pages())));
}

/** The day this edition changed the main copy and structured data. Never use the request date. */
function release_stamp(array $entry): array {
    $stamp = (string) ($entry['lastmod'] ?? '');
    if (!$stamp || substr($stamp, 0, 10) <= '2026-12-18') {
        $entry['lastmod'] = '2026-12-18';
    }
    return $entry;
}

function sitemap_entry($entry, $id, $type) {
    if (empty($entry['loc'])) {
        return $entry;
    }
    $id = (int) $id;
    if ($type === 'product' && isset(catalogue()[$id])) {
        $entry = release_stamp($entry);
        if (isset($entry['images']) && is_array($entry['images'])) {
            $images = [];
            $refresh = false;
            foreach ($entry['images'] as $image) {
                $src = (string) (((array) $image)['image:loc'] ?? '');
                if (!product_photo($src, $id)) {
                    $refresh = true;
                    continue;
                }
                $images[] = $image;
            }
            // AIOSEO can still have the original import's cached logo even after a new photo is selected.
            if ($refresh) {
                $src = (string) get_the_post_thumbnail_url($id, 'full');
                $path = (string) wp_parse_url($src, PHP_URL_PATH);
                $paths = array_map(static fn($img) => wp_parse_url(((array) $img)['image:loc'] ?? '', PHP_URL_PATH), $images);
                if (product_photo($src, $id) && $path && !in_array($path, $paths, true)) {
                    array_unshift($images, (object) ['image:loc' => $path]);
                }
            }
            $entry['images'] = $images;
        }
    } elseif ($type === 'page' && (isset(main_pages()[$id]) || $id === wc_get_page_id('shop'))) {
        $entry = release_stamp($entry);
        if (isset($entry['images']) && (($id === 3038 && guide_active()) || $id === 12762)) {
            $files = ['bilradio', 'radio', 'skaerm', 'dax3'];
            if ($id === 12762) {
                $files = array_merge($files, ['xp90','bag-a','bag-b','bag-c','bag-d','bag-e','rca','can-box','can-guide','rat-guide','iso','iso-bro','xbo-ramme','kamera-kabel']);
            } else {
                $entry['images'] = [];
            }
            foreach ($files as $name) {
                $file = 'azom-instruktioner/assets/' . $name . '.webp';
                if (is_file(WP_PLUGIN_DIR . '/' . $file)) {
                    $entry['images'][] = (object) ['image:loc' => wp_parse_url(plugins_url($file), PHP_URL_PATH)];
                }
            }
        }
    }
    return $entry;
}

/** Remove the archive entry only. Excluding term IDs in AIOSEO also removes associated products. */
function sitemap_term($entry, $id, $taxonomy) {
    if ($taxonomy === 'category' && (int) $id === 1) {
        return [];
    }
    if ($taxonomy === 'product_tag') {
        $term = get_term((int) $id, 'product_tag');
        if ($term && !is_wp_error($term) && trim($term->description) === '') {
            return [];
        }
    }
    if ($taxonomy === 'product_cat' && isset(categories()[$id]) && !empty($entry['loc'])) {
        return release_stamp($entry);
    }
    return $entry;
}

function sitemap_terms(array $rows): array {
    return array_values(array_filter($rows));
}

function sitemap_indexes(array $rows): array {
    global $wpdb;
    $curated = (bool) $wpdb->get_var("SELECT 1 FROM {$wpdb->term_taxonomy} WHERE taxonomy='product_tag' AND TRIM(description)<>'' AND count>0 LIMIT 1");
    $rows = array_values(array_filter($rows, static function ($row) use ($curated) {
        $part = basename((string) wp_parse_url($row['loc'] ?? '', PHP_URL_PATH));
        if (!$curated && preg_match('~^product_tag-sitemap\d*\.xml$~', $part)) {
            return false;
        }
        if ($part === 'category-sitemap.xml') {
            return (int) wp_count_terms(['taxonomy'=>'category', 'hide_empty'=>true, 'exclude'=>[1]]) > 0;
        }
        return true;
    }));
    foreach ($rows as $i => $row) {
        if (preg_match('~/(?:post|page|product|product_cat)-sitemap\.xml$~', $row['loc'] ?? '')) {
            $rows[$i] = release_stamp($row);
        }
    }
    return $rows;
}

function sitemap_posts(array $rows, string $post_type = ''): array {
    // WordPress points its empty blog archive at the WooCommerce shop. Keep one discovery URL.
    if ($post_type === 'post' && (int) get_option('page_for_posts') === wc_get_page_id('shop')) {
        $shop = wc_get_page_permalink('shop');
        if ($shop && !in_array($shop, array_column($rows, 'loc'), true)) {
            $rows[] = release_stamp(['loc' => $shop]);
        }
        foreach ($rows as $i => $row) {
            if ($shop && ($row['loc'] ?? '') === $shop) {
                $rows[$i] = release_stamp($row);
            }
        }
    }
    return $rows;
}

function public_lists(\WP_Query $query): void {
    if (!public_request() || $query->is_singular() || $query->is_preview() || $query->get('p') || $query->get('page_id')
        || $query->get('name') || $query->get('wc-ajax') || isset($_GET['wc-ajax'])) {
        return;
    }
    $products = (array) $query->get('post_type');
    $archive = $query->is_post_type_archive('product') || $query->is_tax(['product_cat','product_tag']);
    if (!$archive && !$query->is_search() && !$query->is_feed() && !in_array('product', $products, true)) {
        return;
    }
    $skip = array_merge((array) $query->get('post__not_in'), restricted());
    if ($query->is_search() || $query->is_feed()) {
        $skip = array_merge($skip, SYSTEM_PAGES, empty_pages());
    }
    $included = $query->get('post__in');
    $only = $included === '' ? [] : (array) $included;
    if ($query->is_main_query() && ($archive || shop_search($query))) {
        $skip = array_merge($skip, retired());
    }
    if (shop_search($query) && get_template() === 'azom-no-woocommerce-26-1-5') {
        $only = prepare_search($query, $only);
    }
    if ($query->is_main_query() && $query->is_tax('product_cat', 'universal')) {
        // This is a parent of both the radio and accessory categories. Its children made it a second /shop/.
        $direct = get_objects_in_term(31, 'product_cat');
        if (is_array($direct) && $direct) {
            $only = $only ? (array_intersect($only, $direct) ?: [0]) : $direct;
        }
    }
    if ($only) {
        $query->set('post__in', array_values(array_diff($only, $skip)) ?: [0]);
    } else {
        $query->set('post__not_in', array_values(array_unique(array_map('intval', $skip))));
    }
}

function related($ids): array {
    return public_request() ? array_values(array_diff((array) $ids, restricted(), retired())) : (array) $ids;
}

function filtered_request(): bool {
    foreach (array_keys($_GET) as $key) {
        if (preg_match('~^(?:filter_|query_type_|filtering$|min_price$|max_price$|rating_filter$|orderby$|product_cat$|product_tag$|s$|add-to-cart$|wc-ajax$|preview$|wc-api$)~i', (string) $key)) {
            return true;
        }
    }
    return false;
}

function context(): array {
    static $state;
    if (isset($state)) {
        return $state;
    }
    $obj = get_queried_object();
    $id = (int) get_queried_object_id();
    $product = is_singular('product');
    $shop = is_shop() || is_post_type_archive('product');
    $category = is_tax('product_cat');
    $tag = is_tax('product_tag');
    $archive = $category || $shop;
    $private = $product && in_array($id, restricted(), true);
    $suspended = $product && in_array($id, retired(), true);
    $system = is_cart() || is_checkout() || is_account_page() || (is_singular() && in_array($id, SYSTEM_PAGES, true));
    $placeholder = (is_singular() && is_placeholder($id)) || is_category(1);
    $buyer = is_page(3038) && $obj instanceof \WP_Post && $obj->post_name === 'afspillere'
        && fingerprint($obj) === '00faf912f743dbdf514f' && !post_password_required($obj);
    $page = max(1, (int) get_query_var('paged'));
    $noindex = $private || $suspended || $system || $placeholder || is_search() || is_author() || is_date()
        || ($tag && empty(trim((string) ($obj->description ?? '')))) || filtered_request()
        || is_attachment() || ($obj instanceof \WP_Post && $obj->post_password !== '');
    $state = compact('id', 'product', 'private', 'suspended', 'shop', 'category', 'tag', 'archive', 'system', 'buyer', 'page', 'noindex');
    return $state;
}

function robots(array $attrs): array {
    $state = context();
    if ($state['noindex']) {
        $attrs['noindex'] = 'noindex';
        if ($state['private'] || $state['system']) {
            $attrs['nofollow'] = 'nofollow';
            $attrs['nosnippet'] = 'nosnippet';
        }
    } elseif ($state['archive'] && $state['page'] > 1 && get_option('blog_public') === '1'
        && wp_get_environment_type() === 'production' && strtolower((string) wp_parse_url(home_url(), PHP_URL_HOST)) === 'azom.dk'
        && aioseo()->options->searchAppearance->advanced->globalRobotsMeta->default
        && !aioseo()->helpers->isSearchEnginesDiscouraged() && !archive_override('robots')) {
        // AIOSEO defaults to noindex,nofollow for all pagination. These paths list different items.
        unset($attrs['noindex'], $attrs['nofollow']);
    }
    return $attrs;
}

function canonical($url): string {
    $s = context();
    if (is_search()) {
        return '';
    }
    if (!$s['archive'] || ($url && archive_override('canonical'))) {
        return (string) $url;
    }
    $base = $s['shop'] ? wc_get_page_permalink('shop') : get_term_link(get_queried_object());
    if (is_wp_error($base) || !$base) {
        return (string) $url;
    }
    if ($s['page'] > 1) {
        global $wp_rewrite;
        return user_trailingslashit(trailingslashit($base) . $wp_rewrite->pagination_base . '/' . $s['page'], 'paged');
    }
    return (string) $base;
}
