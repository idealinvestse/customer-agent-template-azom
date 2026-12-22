<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

function text(string $value): string {
    $value = html_entity_decode(wp_strip_all_tags($value, true), ENT_QUOTES | ENT_HTML5, 'UTF-8');
    return trim(preg_replace('/[\s\x{200B}]+/u', ' ', $value) ?? '');
}

function fingerprint(\WP_Post $post): string {
    return substr(hash('sha256', $post->post_title . "\n" . $post->post_excerpt . "\n" . $post->post_content), 0, 20);
}

function catalogue(): array {
    static $data;
    return $data ??= require __DIR__ . '/data/products.php';
}

function categories(): array {
    static $data;
    return $data ??= require __DIR__ . '/data/categories.php';
}

function collection(int $id): array {
    if (isset(categories()[$id])) {
        return categories()[$id];
    }
    $term = get_term($id, 'product_cat');
    if (!$term || is_wp_error($term)) {
        return [];
    }
    $name = text($term->name);
    $summary = text(strip_shortcodes($term->description));
    return [$name, $name . ' | AZOM Danmark', $summary ? excerpt($summary) : "Se udvalget i kategorien $name. Sammenlign modeller og find hjælp til valg af udstyr og montering hos AZOM Danmark."];
}

function shop_copy(): array {
    return [
        'Bilradioer og tilbehør',
        'Bilradioer og tilbehør til din bil | AZOM Danmark',
        'Find en Android-bilradio efter bilmærke, model og årgang. Sammenlign skærme, CarPlay, Android Auto, bakkameraer og tilbehør til montering.',
        'Hvilken bilradio passer til min bil?',
        'Start med bilens model og årgang. Sammenlign derefter formen på den originale radio og placeringen af knapperne. Et foto af midterkonsollen er ofte mere nyttigt end registreringsåret alene.',
        '/afspillere/',
        'Gå til købsguiden for bilradioer',
    ];
}

function excerpt(string $value, int $limit = 155): string {
    if (mb_strlen($value) <= $limit) {
        return $value;
    }
    $cut = mb_substr($value, 0, $limit - 1);
    $space = mb_strrpos($cut, ' ');
    return rtrim($space && $space > $limit * .58 ? mb_substr($cut, 0, $space) : $cut, " \t,.-|") . '…';
}

/** Return the editorial copy only for the precise version of the product that was reviewed. */
function product_copy(\WP_Post $post): array {
    $entry = catalogue()[$post->ID] ?? null;
    if ($entry && hash_equals($entry[0], fingerprint($post))) {
        $numbered = in_array($post->ID, [3375,3430,3391,3394], true);
        $sku = $numbered ? trim((string) get_post_meta($post->ID, '_sku', true)) : '';
        if (!$numbered || ($sku !== '' && str_ends_with($entry[1], ' ' . $sku))) {
            return [$entry[1], $entry[2], true];
        }
    }

    $name = preg_replace('/^Q\s+AZOM\b/iu', 'AZOM', text($post->post_title));
    $parts = array_values(array_filter(array_map('trim', explode('|', $name))));
    $label = implode(' – ', array_slice($parts, 0, 3));
    if (!preg_match('/\bAZOM\b/iu', $label)) {
        $label .= ' | AZOM';
    }
    $summary = text(strip_shortcodes($post->post_excerpt));
    $summary = trim(preg_replace('/\[[^\]]+\]|https?:\/\/\S+|\S+@\S+|\b(?:jgm|wiserrw)[\w-]*\b/iu', '', $summary) ?? '');
    if (mb_strlen($summary) < 24 || preg_match('/\b(?:NOK|SEK|DKK|kr\.?|tilslut bilradioen direkte|tilføj dette)\b/iu', $summary)) {
        $summary = 'Se billeder, specifikationer og muligheder for montering hos AZOM Danmark.';
    }
    return [excerpt($label, 73), excerpt($label . '. ' . $summary), false];
}

function main_pages(): array {
    return [
        3918 => ['Bilradioer med Apple CarPlay og Android Auto | AZOM',
            'Find en bilradio til din bil hos AZOM Danmark. Sammenlign Android-skærme, se muligheder for CarPlay og DAB+, og få hjælp til valg og montering.'],
        3038 => ['Hvilken bilradio passer til min bil? | AZOM købsguide',
            'Vælg mellem ny bilradio, erstatningsskærm og fritstående CarPlay-skærm. Se eksempler til VW, BMW, Audi, Toyota, Volvo og autocampere.'],
        3922 => ['Om AZOM Danmark – bilradioer og hjælp til montering',
            'Lær AZOM at kende. Læs om vores arbejde med bilradioer, skærme og tilbehør, og find hjælp til at vælge en løsning til din bil.'],
        3923 => ['Kontakt AZOM Danmark – hjælp til bilradio og tilbehør',
            'Spørg om valg af bilradio, montering eller en ordre. Se, hvilke oplysninger om bilmodel, årgang og originalradio der hjælper os med at svare.'],
        3926 => ['Fragt, retur, betaling og handelsbetingelser | AZOM',
            'Få gratis hjemmelevering i hele Danmark uden minimumskøb eller tillæg. Læs om betaling, leveringstid, fortrydelsesret, retur og garanti hos AZOM.'],
        3927 => ['Privatlivspolitik og personoplysninger | AZOM Danmark',
            'Læs, hvordan vi behandler dine oplysninger ved køb, kundeservice og brug af azom.dk. Se dine rettigheder, og hvordan du kontakter den dataansvarlige.'],
        12762 => ['Montering af bilradio – stik, CAN-bus og kamera | AZOM',
            'Søg på bilmodel eller varenummer, og få hjælp til ISO-stik, CAN-bus, bakkamera, DAB+ og CarPlay. Se monteringsbilleder og hent manualer til AZOM.'],
    ];
}

/** The front page already has administrator copy. Only replace the audited version. */
function seo_copy(): array {
    static $result;
    if (isset($result)) {
        return $result;
    }
    $s = context();
    if (is_search() || $s['private'] || $s['system'] || ($s['noindex'] && !$s['suspended'] && !$s['archive'])) {
        return $result = [];
    }
    if ($s['product']) {
        $post = get_post($s['id']);
        return $result = $post ? product_copy($post) : [];
    }
    if ($s['archive']) {
        $row = $s['shop'] ? shop_copy() : collection($s['id']);
        if (!$row) {
            return $result = [];
        }
        $title = $row[1];
        $description = $row[2];
        if ($s['page'] > 1) {
            $title = $row[0] . ' – side ' . $s['page'] . ' | AZOM';
            $description = 'Side ' . $s['page'] . ' af ' . mb_strtolower($row[0]) . '. ' . $description;
        }
        return $result = [$title, excerpt($description)];
    }
    return $result = is_page() && ($s['id'] !== 3038 || $s['buyer']) ? (main_pages()[$s['id']] ?? []) : [];
}

function archive_override(string $field): bool {
    $obj = context()['shop'] ? get_post(wc_get_page_id('shop')) : get_queried_object();
    if (!$obj instanceof \WP_Post && !$obj instanceof \WP_Term) {
        return false;
    }
    $meta = aioseo()->meta->metaData->getMetaData($obj);
    return $field === 'canonical'
        ? !empty($meta->canonical_url)
        : (isset($meta->robots_default) && !$meta->robots_default && (!empty($meta->robots_noindex) || !empty($meta->robots_nofollow)));
}

function has_override(string $field): bool {
    static $manual;
    if (!isset($manual)) {
        $manual = [];
        $obj = context()['shop'] ? get_post(wc_get_page_id('shop')) : get_queried_object();
        if ($obj instanceof \WP_Post || $obj instanceof \WP_Term) {
            $meta = aioseo()->meta->metaData->getMetaData($obj);
            foreach (['title','description'] as $name) {
                $value = (string) ($meta->$name ?? '');
                if ($value !== '') {
                    $manual[$name] = $value;
                }
            }
        }
    }
    if (!isset($manual[$field])) {
        return false;
    }
    return context()['id'] !== 3918 || !in_array(text($manual[$field]), [
        'AZOM® | Android-bilradio med Apple CarPlay og Android Auto',
        'Opgrader bilen med en Android-bilradio fra AZOM med Apple CarPlay, Android Auto, DAB+ og GPS. Nem at installere.',
    ], true);
}

function title($default) {
    if (is_search()) {
        $term = search_text();
        return ($term === '' ? 'Søg i butikken' : 'Søgning efter ' . excerpt($term, 64)) . ' | AZOM Danmark';
    }
    $data = seo_copy();
    return !$data || has_override('title') ? $default : $data[0];
}

function description($default) {
    $data = seo_copy();
    return !$data || has_override('description') ? $default : $data[1];
}

function canonical_page(): string {
    $s = context();
    if ($s['archive']) {
        return canonical('');
    }
    return is_front_page() ? home_url('/') : (string) get_permalink($s['id']);
}

function facebook($tags) {
    if (context()['private'] || is_search()) {
        return [];
    }
    if (!is_array($tags) || !seo_copy()) {
        return $tags;
    }
    $tags['og:title'] = title($tags['og:title'] ?? '');
    $tags['og:description'] = description($tags['og:description'] ?? '');
    $tags['og:url'] = canonical_page();
    $tags['og:locale'] = 'da_DK';
    $tags['og:site_name'] = 'AZOM Danmark';
    if (context()['buyer'] || context()['id'] === 12762) {
        $tags['og:type'] = 'website';
        foreach (array_keys($tags) as $key) {
            if (str_starts_with((string) $key, 'article:')) {
                unset($tags[$key]);
            }
        }
    }
    return $tags;
}

function twitter($tags) {
    if (context()['private'] || is_search()) {
        return [];
    }
    if (!is_array($tags) || !seo_copy()) {
        return $tags;
    }
    $tags['twitter:title'] = title($tags['twitter:title'] ?? '');
    $tags['twitter:description'] = description($tags['twitter:description'] ?? '');
    if (!empty($tags['twitter:image'])) {
        $tags['twitter:card'] = 'summary_large_image';
    }
    return $tags;
}
