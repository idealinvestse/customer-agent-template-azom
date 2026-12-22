<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

function product_term(int $id): ?\WP_Term {
    $terms = get_the_terms($id, 'product_cat');
    if (!$terms || is_wp_error($terms)) {
        return null;
    }
    foreach ($terms as $term) {
        if (!in_array($term->term_id, [15,31], true)) {
            return $term;
        }
    }
    return $terms[0];
}

/** Navigation and structured breadcrumbs share the same destination and display names. */
function trail(): array {
    $s = context();
    $items = [['Forside', home_url('/')]];
    if (is_front_page()) {
        return $items;
    }
    if ($s['archive'] || $s['product']) {
        $items[] = ['Webshop', wc_get_page_permalink('shop')];
    }
    $term = $s['category'] ? get_queried_object() : ($s['product'] ? product_term($s['id']) : null);
    if ($term instanceof \WP_Term) {
        $link = get_term_link($term);
        if (!is_wp_error($link)) {
            $items[] = [collection($term->term_id)[0] ?? text($term->name), $link];
        }
    }
    if (!$s['archive']) {
        $name = match ($s['id']) {
            3038 => 'Købsguide til bilradioer', 12762 => 'Montering og vejledninger',
            3926 => 'Handelsbetingelser', 3923 => 'Kontakt', 3922 => 'Om AZOM',
            default => seo_copy()[0] ?? text(get_the_title($s['id'])),
        };
        $items[] = [$name, canonical_page()];
    } elseif ($s['page'] > 1) {
        $items[] = ['Side ' . $s['page'], canonical_page()];
    }
    return $items;
}

function has_breadcrumb(bool $set = false): bool {
    static $found = false;
    $found = $found || $set;
    return $found;
}

function graph($graph): array {
    if (!is_array($graph) || context()['private'] || context()['system'] || is_search()) {
        return [];
    }
    $s = context();
    $root = home_url('/');
    $copy = seo_copy();
    $target = $copy ? canonical_page() : '';
    $items = [];
    foreach ($graph as $item) {
        if (!is_array($item)) {
            continue;
        }
        $type = $item['@type'] ?? '';
        if ('Organization' === $type && ($item['@id'] ?? '') === $root . '#organization') {
            $item['@type'] = 'OnlineStore';
            $item['name'] = 'AZOM Danmark';
            $item['url'] = $root;
            $item['description'] = 'Bilradioer, skærme, tilbehør og monteringsvejledninger til danske bilister.';
            $item['contactPoint'] = [
                '@type' => 'ContactPoint', 'contactType' => 'customer support', 'availableLanguage' => 'da',
                'email' => 'info@azom.dk', 'url' => home_url('/contact/'),
            ];
            $logo = get_site_icon_url(512);
            if ($logo && wp_parse_url($logo, PHP_URL_HOST) === wp_parse_url($root, PHP_URL_HOST)) {
                $item['logo'] = ['@type'=>'ImageObject', '@id'=>$root . '#logo', 'url'=>$logo];
                $item['image'] = ['@id'=>$root . '#logo'];
            }
        } elseif ('WebSite' === $type) {
            $item['name'] = 'AZOM Danmark';
            $item['alternateName'] = 'AZOM';
            $item['inLanguage'] = 'da-DK';
            $item['description'] = 'Find bilradioer, skærme, tilbehør og hjælp til montering hos AZOM Danmark.';
        } elseif ('BreadcrumbList' === $type) {
            if (!$copy) {
                has_breadcrumb(true);
            } else {
                $path = trail();
                if (count($path) < 2) {
                    continue;
                }
                $item['@id'] = $target . '#breadcrumblist';
                $item['itemListElement'] = [];
                foreach ($path as $i => [$label, $href]) {
                    $item['itemListElement'][] = ['@type'=>'ListItem', 'position'=>$i + 1, 'name'=>$label, 'item'=>$href];
                }
                has_breadcrumb(true);
            }
        } elseif ($copy && in_array($type, ['WebPage','ContactPage','AboutPage','ItemPage','CollectionPage'], true)) {
            $item['name'] = title($item['name'] ?? $copy[0]);
            $item['description'] = description($item['description'] ?? $copy[1]);
            $item['url'] = $target;
            $item['inLanguage'] = 'da-DK';
            if ($s['product']) {
                $item['mainEntity'] = ['@id'=>$target . '#product'];
                if (!product_photo($item['image']['url'] ?? '', $s['id'])) {
                    unset($item['image'], $item['primaryImageOfPage']);
                }
            } elseif ($s['id'] === 3923) {
                $item['@type'] = 'ContactPage';
            } elseif ($s['id'] === 3922) {
                $item['@type'] = 'AboutPage';
            }
            if ($s['buyer'] || $s['id'] === 12762) {
                $asset = 'azom-instruktioner/assets/bilradio.webp';
                if (is_file(WP_PLUGIN_DIR . '/' . $asset)) {
                    $item['image'] = ['@type'=>'ImageObject', '@id'=>$target . '#mainImage',
                        'url'=>plugins_url($asset), 'width'=>2098, 'height'=>749];
                    $item['primaryImageOfPage'] = ['@id'=>$target . '#mainImage'];
                }
            }
            if ($s['buyer']) {
                unset($item['datePublished'], $item['dateModified']);
            } elseif (!empty($item['dateModified']) && substr($item['dateModified'], 0, 10) <= '2026-12-18') {
                $item['dateModified'] = '2026-12-18';
            }
            if (is_front_page()) {
                unset($item['breadcrumb']);
            } else {
                $item['breadcrumb'] = ['@id'=>$target . '#breadcrumblist'];
            }
        }
        $items[] = $item;
    }
    return $items;
}

function schema_types(array $types): array {
    if (context()['private'] || context()['system']) {
        return array_diff($types, ['product','review','breadcrumblist']);
    }
    return has_breadcrumb() ? array_diff($types, ['breadcrumblist']) : $types;
}

function product_photo($url, int $id): bool {
    return is_string($url) && $url !== '' && !str_contains($url, 'thumbnail_pastedImage')
        && !str_contains($url, 'woocommerce-placeholder')
        && !($id === 9172 && str_contains($url, 'Fiat-Ducato-Tjock-RAM'));
}

function product_schema(array $data, $product): array {
    $s = context();
    if (!$s['product'] || $s['private'] || (int) $product->get_id() !== $s['id'] || !$data) {
        return $data;
    }
    $copy = seo_copy();
    $original = text($product->get_name());
    $data['name'] = $copy[0] ?? $original;
    $data['description'] = $copy[1] ?? text($data['description'] ?? '');
    $data['@id'] = canonical_page() . '#product';
    if (preg_match('/\bAZOM\b/iu', $original) && empty($data['brand'])) {
        $data['brand'] = ['@type'=>'Brand', 'name'=>'AZOM'];
    }
    // Woo otherwise substitutes a local database ID for a missing merchant SKU.
    if (trim((string) $product->get_sku()) === '' && (string) ($data['sku'] ?? '') === (string) $s['id']) {
        unset($data['sku']);
    }
    if ($term = product_term($s['id'])) {
        $data['category'] = collection($term->term_id)[0] ?? text($term->name);
    }
    if (isset($data['image'])) {
        $images = array_values(array_filter((array) $data['image'], static fn($src) => product_photo($src, $s['id'])));
        if ($images) {
            $data['image'] = $images;
        } else {
            unset($data['image']);
        }
    }
    // WooCommerce is authoritative for price, VAT, stock, currency, variants and reviews.
    if (isset($data['offers'][0]['seller']['url']) && untrailingslashit($data['offers'][0]['seller']['url']) === untrailingslashit(home_url())) {
        $data['offers'][0]['seller']['@id'] = home_url('/#organization');
        $data['offers'][0]['seller']['name'] = 'AZOM Danmark';
    }
    return $data;
}
