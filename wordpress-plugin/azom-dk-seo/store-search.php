<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

/** The Danish search template has product cards only. Use the same set for counts and pages. */
function shop_search(\WP_Query $query): bool {
    return $query->is_main_query() && $query->is_search() && !$query->is_feed()
        && in_array($query->get('post_type'), ['', 'any', 'product', null, false], true)
        && is_string($query->get('s'));
}

/** A variant can have its own number. Always show the public parent card. */
function sku_product(string $term): int {
    if (!preg_match('/\A[A-Za-z0-9._-]{2,64}\z/', $term) || !preg_match('/[0-9]/', $term)) {
        return 0;
    }
    $id = (int) wc_get_product_id_by_sku($term);
    if (!$id || get_post_status($id) !== 'publish') {
        return 0;
    }
    $item = wc_get_product($id);
    if (!$item || strcasecmp((string) $item->get_sku(), $term) !== 0) {
        return 0;
    }
    $parent = (int) ($item->get_parent_id() ?: $id);
    $card = $parent === $id ? $item : wc_get_product($parent);
    if (!$card || get_post_status($parent) !== 'publish'
        || !in_array($card->get_catalog_visibility(), ['visible','search'], true)
        || in_array($parent, restricted(), true) || in_array($parent, retired(), true)) {
        return 0;
    }
    return $parent;
}

function prepare_search(\WP_Query $query, array $only): array {
    $query->set('post_type', 'product');
    $query->set('post_status', 'publish');
    $visibility = wc_get_product_visibility_term_ids();
    $excluded = [(int) ($visibility['exclude-from-search'] ?? 0)];
    if (get_option('woocommerce_hide_out_of_stock_items') === 'yes') {
        $excluded[] = (int) ($visibility['outofstock'] ?? 0);
    }
    if ($terms = array_filter($excluded)) {
        $clause = ['taxonomy'=>'product_visibility', 'field'=>'term_taxonomy_id', 'terms'=>array_values($terms), 'operator'=>'NOT IN'];
        $tax = $query->get('tax_query');
        $query->set('tax_query', $tax ? ['relation'=>'AND', $tax, $clause] : [$clause]);
    }
    $id = sku_product(trim($query->get('s')));
    if (!$id) {
        return $only;
    }
    // WooCommerce SKUs live outside the text columns. Limit only this query, keeping all other filters.
    $allow = !$only || in_array($id, array_map('intval', $only), true);
    add_filter('posts_search', static function ($search, $target) use ($query, $id) {
        if ($target !== $query || $target->get('post__in') !== [$id]) {
            return $search;
        }
        global $wpdb;
        return $wpdb->prepare(" AND {$wpdb->posts}.ID = %d AND {$wpdb->posts}.post_password = '' ", $id);
    }, 99, 2);
    return [$allow ? $id : 0];
}

function search_text(): string {
    $raw = get_query_var('s');
    return is_string($raw) ? trim(wp_strip_all_tags($raw, true)) : '';
}

/** Keep query data out of links except for the actual search, ordering and recognised shop filters. */
function page_href(int $page, bool $search): string {
    $url = get_pagenum_link($page, false);
    if (!str_contains($url, '?')) {
        return $url;
    }
    [$base, $query] = explode('?', $url, 2);
    $pairs = [];
    foreach (explode('&', $query) as $pair) {
        $key = urldecode(explode('=', $pair, 2)[0]);
        if (($search && ($key === 's' || $pair === 'post_type=product'))
            || preg_match('/\A(?:paged|page_id|orderby|order|min_price|max_price|rating_filter|filtering|product_cat|product_tag|(?:filter|query_type)_[a-z0-9_-]+)\z/i', $key)) {
            $pairs[] = $pair;
        }
    }
    return $base . ($pairs ? '?' . implode('&', $pairs) : '');
}

function page_strip(int $current, int $total, bool $search = false): string {
    if ($total < 2 || $current < 1 || $current > $total) {
        return '';
    }
    $pages = $total <= 10 ? range(1, $total) :
        array_values(array_unique(array_merge([1], range(max(1, $current - 2), min($total, $current + 2)), [$total])));
    $label = $search ? 'Søgeresultater' : 'Produktsider';
    $nav = '<nav class="azdk-pages" aria-label="' . $label . '"><span>Side ' . $current . ' af ' . $total . '</span><div>';
    $prev = 0;
    foreach ($pages as $page) {
        if ($prev && $page > $prev + 1) {
            $nav .= '<span aria-hidden="true">…</span>';
        }
        $nav .= $page === $current
            ? '<span aria-current="page">' . $page . '</span>'
            : '<a href="' . esc_url(page_href($page, $search)) . '" aria-label="Side ' . $page . '">' . $page . '</a>';
        $prev = $page;
    }
    return $nav . '</div></nav>';
}

function result_header(string $query, int $total): string {
    $term = esc_html(excerpt($query, 90));
    $heading = $term !== '' ? 'Søgning efter <span>“' . $term . '”</span>' : 'Søg i butikken';
    $count = match ($total) { 0 => 'Ingen produkter fundet', 1 => '1 produkt fundet', default => $total . ' produkter fundet' };
    $result = '<div class="azdk-find"><div><h1>' . $heading . '</h1>'
        . '<form action="' . esc_url(home_url('/')) . '" method="get" role="search" aria-label="Søg igen">'
        . '<input type="search" name="s" aria-label="Bilmodel, produkt eller varenummer" placeholder="Bilmodel, produkt eller varenummer" maxlength="256" required value="'
        . esc_attr($query) . '"><button type="submit">Søg</button></form><p>' . esc_html($count) . '</p>';
    if (!$total) {
        $result .= '<p>Prøv et andet modelnavn, et kortere søgeord eller det fulde varenummer.</p>';
    }
    $help = local_link('/instruktioner/', 'Find en vejledning');
    if (retired() && preg_match('/\b(?:XC\s*60|VLX|102017-1-1)\b/i', $query)) {
        $help = local_link('/instruktioner/?vare=6717#montering', 'Har du en AZOM VLX til Volvo XC60? Se vigtig information');
    }
    return $result . '<div class="azdk-find-links">' . link_to(wc_get_page_permalink('shop'), 'Se alle produkter') . $help
        . local_link('/contact/#azc-form-heading', 'Spørg kundeservice') . '</div></div></div>';
}

/** Both the theme's search template and WooCommerce's product archive can serve a search. */
function search_markup(string $html, \WP_Query $query): string {
    if (!preg_match('~<div class="category-hero(?: search)?">~', $html, $match, PREG_OFFSET_CAPTURE)) {
        return $html;
    }
    $start = $match[0][1];
    $end = strpos($html, '<div class="section-20">', $start);
    if (!$end || $end - $start > 8000 || !str_contains(substr($html, $start, $end - $start), 'class="archive-top-wrapper-1')) {
        return $html;
    }
    $html = substr_replace($html, result_header(search_text(), (int) $query->found_posts), $start, $end - $start);
    if (!$query->found_posts) {
        // The two templates have different empty wrappers. Only remove the stock text
        // now repeated in the heading, preserving breadcrumbs and any other notices.
        $empty = '~<div (?:bind="[a-f0-9-]+" )?class="w-dyn-empty">\s*'
            . '<div>Der blev ikke fundet nogen varer\.</div>\s*</div>~';
        $at = strpos($html, '<div class="section-20">', $start);
        $stop = banner_offset($html, $at);
        if ($stop !== false) {
            $section = substr($html, $at, $stop - $at);
            $body = preg_replace($empty, '', $section, 1, $count);
            if ($body !== null && $count) {
                if (preg_match('~\A(?:\s*<div [^>]+>){2}\s*</div>\s*</div>\s*\z~', $body)) {
                    $body = '';
                }
                $html = substr_replace($html, $body, $at, $stop - $at);
            }
        }
        return $html;
    }
    $nav = page_strip(max(1,(int) $query->get('paged')), (int) $query->max_num_pages, true);
    if (!$nav || str_contains($html, 'class="azdk-pages"')) {
        return $html;
    }
    $at = strpos($html, '<div class="w-pagination-wrapper wrap-1 pagination">');
    if ($at === false) {
        $at = banner_offset($html);
    }
    return $at === false ? $html : substr_replace($html, $nav, $at, 0);
}
