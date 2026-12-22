<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

/** Use the existing Danish sizes of the byte-identical home hero. Send one preload per viewport. */
function hero_image(): void {
    $files = [
        ['(max-width: 600px)', '-600x585'],
        ['(min-width: 601px) and (max-width: 768px)', '-768x749'],
        ['(min-width: 769px) and (max-width: 1024px)', '-1024x998'],
        ['(min-width: 1025px) and (max-width: 1536px)', '-1536x1498'],
        ['(min-width: 1537px) and (max-width: 2048px)', '-2048x1997'],
        ['(min-width: 2049px)', ''],
    ];
    $assets = wp_get_upload_dir();
    $base = '/2026/01/background';
    if (!is_file($assets['basedir'] . $base . '.jpg')) {
        return;
    }
    $css = '';
    foreach ($files as [$media, $suffix]) {
        $file = $base . $suffix . '.jpg';
        $url = $assets['baseurl'] . (is_file($assets['basedir'] . $file) ? $file : $base . '.jpg');
        echo '<link rel="preload" as="image" fetchpriority="high" media="' . esc_attr($media) . '" href="' . esc_url($url) . '">' . "\n";
        $css .= '@media ' . $media . '{body.home .main .header_1_container-copy{background-image:url("' . esc_url($url) . '")}}';
    }
    echo '<style id="azdk-hero">' . $css . '</style>' . "\n";
}

function visible_trail(string $html, array $state): string {
    if (!$state['archive'] && !$state['product']) {
        return $html;
    }
    return preg_replace_callback('~<ul role="list" class="breadcrumbs (?:static )?w-list-unstyled">.*?</ul>~s', static function ($match) {
        $path = trail();
        $body = '';
        foreach ($path as $i => [$label, $url]) {
            $last = $i === count($path) - 1;
            if ($i > 0) {
                $body .= '<li class="breadcrumbs-part-2" aria-hidden="true"><div class="breadcrumbs-separator">/</div></li>';
            }
            $body .= $last
                ? '<li class="breadcrumbs-part-3" aria-current="page"><div class="breadcrumbs-current-info">' . esc_html($label) . '</div></li>'
                : '<li class="breadcrumbs-part-1">' . link_to($url, $label, 'breadcrumbs-back-link w-button') . '</li>';
        }
        return substr($match[0], 0, strpos($match[0], '>') + 1) . $body . '</ul>';
    }, $html, 1) ?? $html;
}

/** Supply only tags missing from the theme or AIOSEO, particularly taxonomy sharing cards. */
function head_fallback(string $html): string {
    $end = stripos($html, '</head>');
    $data = seo_copy();
    if ($end === false || !$data) {
        return $html;
    }
    $head = substr($html, 0, $end);
    $p = new \WP_HTML_Tag_Processor($head);
    $found = [];
    while ($p->next_tag('meta')) {
        $key = strtolower((string) ($p->get_attribute('property') ?: $p->get_attribute('name')));
        $found[$key] = (string) $p->get_attribute('content');
    }
    $title = $data[0];
    if (preg_match('~<title[^>]*>([^<]*)</title>~i', $head, $m)) {
        $title = text($m[1]);
    }
    $description = $found['description'] ?? $data[1];
    $url = canonical_page();
    $img = $found['og:image'] ?? '';
    if (!$img && is_file(WP_PLUGIN_DIR . '/azom-instruktioner/assets/bilradio.webp')) {
        $img = plugins_url('azom-instruktioner/assets/bilradio.webp');
    }
    $values = [
        'description' => $description, 'og:title' => $title, 'og:description' => $description, 'og:url' => $url,
        'og:site_name' => 'AZOM Danmark', 'og:locale' => 'da_DK', 'og:type' => 'website', 'og:image' => $img,
        'twitter:card' => $img ? 'summary_large_image' : 'summary', 'twitter:title' => $title,
        'twitter:description' => $description, 'twitter:image' => $img,
    ];
    $extra = '';
    foreach (array_diff_key($values, $found) as $key => $value) {
        if ($value !== '') {
            $extra .= '<meta ' . (str_starts_with($key, 'og:') ? 'property' : 'name')
                . '="' . esc_attr($key) . '" content="' . esc_attr($value) . '">' . "\n";
        }
    }
    return $extra ? substr_replace($html, $extra, $end, 0) : $html;
}

function guide_active(): bool {
    $post = get_post(3038);
    return $post && $post->post_type === 'page' && $post->post_status === 'publish' && $post->post_name === 'afspillere'
        && !$post->post_password && fingerprint($post) === '00faf912f743dbdf514f';
}

function archive_markup(string $html, array $state): string {
    $row = $state['shop'] ? shop_copy() : collection($state['id']);
    if (!$row) {
        return $html;
    }
    $page = $state['page'];
    $h1 = '<h1 class="archive-title-1 azdk-archive-title">' . esc_html($row[0]);
    if ($page > 1) {
        $h1 .= ' <span>· Side ' . $page . '</span>';
    }
    $h1 .= '</h1>';
    $text = '<p class="archive-description-1 azdk-archive-intro">' . esc_html($row[2]);
    if (guide_active()) {
        $text .= ' ' . local_link('/afspillere/', 'Hjælp til at vælge bilradio');
    }
    $text .= '</p>';
    $html = preg_replace_callback('~<h1 class="archive-title-1">[^<]*</h1>~i', static fn() => $h1, $html, 1) ?? $html;
    $html = preg_replace_callback('~<p class="archive-description-1">.*?</p>~si', static fn() => $text, $html, 1) ?? $html;
    global $wp_query;
    $html = numbered_pages($html, $page, (int) ($wp_query->max_num_pages ?? 0), $state['noindex']);
    if ($page === 1 && isset($row[6]) && ($row[5] !== '/afspillere/' || guide_active())) {
        $section = '<section class="azdk-tip"><div><h2>' . esc_html($row[3]) . '</h2><p>'
            . esc_html($row[4]) . '</p>' . local_link($row[5], $row[6]) . '</div></section>';
        $html = insert_before_banner($html, $section);
    }
    return $html;
}

/** Leave filtered results and the theme's next/previous handlers intact. */
function numbered_pages(string $html, int $current, int $total, bool $excluded): string {
    if ($excluded || $total < 2 || $current < 1 || $current > $total || str_contains($html, 'class="azdk-pages"')) {
        return $html;
    }
    foreach (array_keys($_GET) as $key) {
        if (!preg_match('/\A(?:utm_[a-z0-9_]+|gclid|gbraid|wbraid|msclkid|fbclid|ttclid|srsltid)\z/i', (string) $key)) {
            return $html;
        }
    }
    $at = strpos($html, '<div class="w-pagination-wrapper wrap-1 pagination">');
    if ($at === false) {
        return $html;
    }
    return substr_replace($html, page_strip($current, $total), $at, 0);
}

function banner_offset(string $html, int $from = 0): int|false {
    return preg_match('~<div (?:data-w-id="[a-zA-Z0-9-]+" )?class="tag">~', $html, $m, PREG_OFFSET_CAPTURE, $from)
        ? $m[0][1] : false;
}

function insert_before_banner(string $html, string $block): string {
    $at = banner_offset($html);
    return $at === false ? $html : substr_replace($html, $block, $at, 0);
}

function product_markup(string $html, int $id): string {
    $copy = seo_copy();
    if (!$copy) {
        return $html;
    }
    // Keep the theme's two-line typography while including model and year in the visible primary heading.
    $distinction = empty($copy[2]) ? '' : [
        3374 => '7″ · Intel Sofia', 3376 => '7″ · MTK MT8127', 3430 => '7″ · PX3', 9378 => '9″ · 1-DIN og 2-DIN',
        3391 => '9″', 3395 => '8″', 3423 => '7″', 5795 => '9″', 6132 => '7″ IPS', 6168 => '9″ QLED', 7259 => '7″ QLED',
    ][$id] ?? '';
    $html = preg_replace_callback('~<h1 class="azp-title">([^<]+)</h1>\s*<p class="azp-sub">([^<]+)</p>~u',
        static fn($m) => '<h1 class="azp-title">' . $m[1] . ' <span class="azp-sub">' . $m[2]
            . ($distinction ? ' · ' . esc_html($distinction) : '') . '</span></h1>', $html, 1) ?? $html;
    $html = str_replace([
        '<h1 class="azp-title">Q AZOM', '<span id="azp-dock-product">Q AZOM',
        '<span class="azp-extra-copy"><strong>Q AZOM',
    ], [
        '<h1 class="azp-title">AZOM', '<span id="azp-dock-product">AZOM',
        '<span class="azp-extra-copy"><strong>AZOM',
    ], $html);
    $html = preg_replace('~(<h3 id="azp-quick-title-[0-9]+">)Q AZOM\b~', '$1AZOM', $html) ?? $html;
    $html = review_links($html, $id, $copy[0]);
    if (!str_contains($html, 'id="azp-description"')) {
        return $html;
    }
    $term = product_term($id);
    $links = [];
    if ($term) {
        $links[] = term_link($term->term_id, collection($term->term_id)[0] ?? text($term->name));
    }
    if ($term && $term->term_id !== 341 && guide_active()) {
        $links[] = local_link('/afspillere/', 'Tjek bilens udstyr');
    }
    $links[] = local_link('/instruktioner/?vare=' . $id . '#montering', 'Få hjælp til montering');
    // Product edits invalidate the reviewed introduction, never the navigation or installation help.
    $intro = empty($copy[2]) ? '' : '<p>' . esc_html($copy[1]) . '</p>';
    $note = '<div class="azdk-product-intro">' . $intro . '<div>' . implode(' · ', $links) . '</div></div>';
    $slot = '<div class="azp-copy-body">';
    $point = strpos($html, $slot, strpos($html, 'id="azp-description"'));
    return $point === false ? $html : substr_replace($html, $note, $point, 0);
}

/** Only the product label of a review with a verified WooCommerce slug. Keep the review itself intact. */
function review_links(string $html, int $id, string $label): string {
    if (!str_contains($html, 'class="review-product-link"')) {
        return $html;
    }
    $url = get_permalink($id);
    if (!$url) {
        return $html;
    }
    $verified = [$url => true];
    foreach ((array) get_post_meta($id, '_wp_old_slug', false) as $slug) {
        if (is_string($slug) && preg_match('~^[a-z0-9%_-]+$~iD', $slug)) {
            $verified[home_url('/produkt/' . $slug . '/')] = true;
        }
    }
    return preg_replace_callback('~(<div class="review-product">)<a href="([^"]+)" class="review-product-link">(?:[^<]++|</?strong>)*</a>~i',
        static function ($match) use ($verified, $url, $label) {
            return isset($verified[$match[2]]) ? $match[1] . link_to($url, $label, 'review-product-link') : $match[0];
        }, $html) ?? $html;
}

function guide_markup(string $html): string {
    return replace_card_section($html, buyer());
}

function replace_card_section(string $html, string $replacement): string {
    $main = strpos($html, '<div class="main">');
    $start = $main === false ? false : strpos($html, '<div class="section-20">', $main);
    $end = $start === false ? false : banner_offset($html, $start);
    if ($start === false || $end === false || !str_contains(substr($html, $start, $end - $start), 'collection-item__card-blog')) {
        return $html;
    }
    return substr_replace($html, $replacement, $start, $end - $start);
}

/** Leave any real tracking integration or future page edit in charge. */
function tracking_help(): bool {
    $post = get_post(3898);
    return $post && $post->post_type === 'page' && !$post->post_password
        && fingerprint($post) === 'ecefc75019fe4e6a5532' && !get_page_template_slug(3898)
        && !get_post_meta(3898, '_elementor_data', true)
        && preg_match('/^\[([a-z_-]+)\]$/D', trim($post->post_content), $m) && !shortcode_exists($m[1]);
}

function common_markup(string $html, array $state): string {
    global $wp_query;
    if ($wp_query instanceof \WP_Query && shop_search($wp_query)) {
        $html = search_markup($html, $wp_query);
    } elseif ($state['buyer']) {
        $html = guide_markup($html);
    } elseif ($state['archive']) {
        $html = archive_markup($html, $state);
    } elseif ($state['product']) {
        $html = product_markup($html, $state['id']);
    } elseif (is_front_page()) {
        $html = str_replace([
            '<h1 class="h08_h1">Ikke bare en <br>almindelig bilradio</h1>',
            '<h1 class="head-text-home-v2">Gør din stil unik</h1>',
        ], [
            '<h1 class="h08_h1">Find en bilradio <br>til din bil</h1>',
            '<h2 class="head-text-home-v2">Gør din stil unik</h2>',
        ], $html);
        if (guide_active()) {
            $html = str_replace([
                'Gå direkte til bilradioer, der passer til netop din bilmodel. De fleste bilradioer har en tydelig liste over kompatible bilmodeller i produktbeskrivelsen.',
                'Vælg det tilbehør, du ønsker eller har brug for til netop din bilradio og bilmodel. Mange i Danmark vælger at tilføje DAB+ (Digital Audio Broadcasting) for krystalklar digitalradio.',
                'De fleste installerer selv bilradioerne, fordi de er det <strong><em>Plug & Play</em></strong> men det er også meget praktisk at bede det lokale værksted om en hurtig montering!',
            ], [
                'Find mærke, model og årgang. Sammenlign radioens ramme og knapper med billederne i vores ' . local_link('/afspillere/', 'købsguide til bilradioer') . '.',
                'Tjek, hvad der følger med din radio. Vælg f.eks. ' . local_link('/instruktioner/#guide-dab', 'DAB+ med antenne') . ', og se, om det originale bakkamera kræver en adapter.',
                'Følg vores ' . local_link('/instruktioner/', 'monteringsguide med billeder') . ' til stik, CAN-bus og ratbetjening. Få hjælp på et værksted, hvis du er i tvivl om bilens ledningsnet.',
            ], $html);
        }
    } elseif (is_page(3898) && tracking_help()) {
        $html = replace_card_section($html, '<main class="azdk-tip azdk-delivery"><div><h1>Sådan sporer du din pakke</h1>'
            . '<p>Åbn den e-mail, du fik, da vi sendte din ordre. Følg sporingslinket i beskeden for at se, hvor pakken er.</p>'
            . '<h2>Mangler du et sporingslink?</h2><p>Tjek først din mappe med uønsket post. Har du kun fået en ordrebekræftelse, kan pakken stadig være på vej til at blive sendt.</p>'
            . '<p>Vælg <strong>Ordre &amp; levering</strong> i kontaktformularen, og skriv dit ordrenummer, så vi kan hjælpe dig.</p>'
            . local_link('/contact/#azc-form-heading', 'Få hjælp til din levering') . '</div></main>');
    } elseif (is_page(3923) && tracking_help()) {
        $html = str_replace('og kan følge pakken direkte på siden Pakkesporing.', 'og kan følge pakken via linket i beskeden. '
            . local_link('/pakkesporing/', 'Få hjælp til at spore din pakke'), $html);
    } elseif (is_page(3926)) {
        $html = str_replace([
            '<h1 class="terms-head title-hide">Vilkår og betingelser</h1>',
            '<h2 class="terms-head h2"><span>4. Personoplysninger',
        ], [
            '<div class="terms-head title-hide">Vilkår og betingelser</div>',
            '<h2 id="personoplysninger" class="terms-head h2"><span>4. Personoplysninger',
        ], $html);
    } elseif (is_page(3922)) {
        $html = about_markup($html);
    }
    $html = storefront_copy(support_details($html));
    if (guide_active()) {
        $html = preg_replace_callback('~<a href="' . preg_quote(home_url('/blog/'), '~') . '" (?:aria-current="page" )?class="f01_link hide(?: w--current)?">Nyheder / blog</a>~',
            static fn() => local_link('/afspillere/', 'Købsguide til bilradioer', 'f01_link'), $html, 1) ?? $html;
    }
    // The Q prefix is an import marker on accessory labels. Avoid touching order data or customer text.
    $html = preg_replace('~(<a href="' . preg_quote(home_url('/produkt/'), '~') . 'q-azom-[^"]+/"(?: class="wrapper--text__title")?>)Q AZOM\b~', '$1AZOM', $html) ?? $html;
    // A hidden template link advertised an unrelated spreadsheet document on a nonexistent host.
    $html = preg_replace('~<a href="https://en\.azom\.no" class="dropdown-link en w-inline-block">(?:(?!</a>).){1,650}Dokumentation til Excel</div>\s*</div>\s*</a>~s', '', $html, 1) ?? $html;
    return is_search() ? $html : visible_trail($html, $state);
}

function card_image(\WP_HTML_Tag_Processor $p, int $id, string $label, int $index): void {
    $src = (string) $p->get_attribute('src');
    if ($label === '' || $src === '') {
        return;
    }
    $logo = str_contains($src, 'thumbnail_pastedImage') || str_contains($src, 'woocommerce-placeholder');
    if (!$p->get_attribute('alt') || $logo || preg_match('~(?:<[^>]*>|\[jgm|^Q AZOM )~i', (string) $p->get_attribute('alt'))) {
        $p->set_attribute('alt', $logo ? '' : $label);
    }
    if (!$p->get_attribute('decoding')) {
        $p->set_attribute('decoding', 'async');
    }
    if (!$p->get_attribute('loading') && !$p->get_attribute('fetchpriority') && $index > 4) {
        $p->set_attribute('loading', 'lazy');
    }
    $thumb = get_post_thumbnail_id($id);
    if (!$thumb || $p->get_attribute('srcset')) {
        return;
    }
    $full = wp_get_attachment_image_src($thumb, 'full');
    if (!$full || wp_parse_url($src, PHP_URL_PATH) !== wp_parse_url($full[0], PHP_URL_PATH)) {
        return;
    }
    $target = wp_get_attachment_image_src($thumb, 'woocommerce_single') ?: $full;
    if (!$target[1] || !$target[2] || abs($target[1] / $target[2] - $full[1] / max(1, $full[2])) > .02) {
        return;
    }
    $p->set_attribute('width', (string) $target[1]);
    $p->set_attribute('height', (string) $target[2]);
    $set = wp_get_attachment_image_srcset($thumb, 'woocommerce_single');
    if ($set && !$p->get_attribute('sizes')) {
        $p->set_attribute('src', $target[0]);
        $p->set_attribute('srcset', $set);
        $p->set_attribute('sizes', '(max-width: 479px) 90vw, (max-width: 767px) 45vw, (max-width: 991px) 31vw, (max-width: 1440px) 24vw, 350px');
    }
}

/** Update only known attributes on real tags, never inside JS, JSON, CSS, templates or text. */
function attributes(string $html, array $state): string {
    $p = new \WP_HTML_Tag_Processor($html);
    $contact = is_page(3923);
    $privacy = get_privacy_policy_url() ?: home_url('/terms-of-use/#personoplysninger');
    $setup_link = $contact && is_placeholder(4531) ? home_url('/opsaetningsvejledning/') : '';
    $privacy_link = $contact ? home_url('/privatlivspolitik/') : '';
    $id = 0;
    $label = '';
    $index = 0;
    $main_label = $state['product'] ? (seo_copy()[0] ?? '') : '';
    $controls = [];
    while ($p->next_tag()) {
        storefront_controls($p, $controls);
        switch ($p->get_tag()) {
            case 'DIV':
                if ($p->has_class('product') && preg_match('~\bpost-(\d+)\b~', (string) $p->get_attribute('class'), $m)) {
                    $id = (int) $m[1];
                    $post = get_post($id);
                    $label = $post && $post->post_type === 'product' && !in_array($id, restricted(), true) ? product_copy($post)[0] : '';
                }
                break;
            case 'A':
                $href = $p->get_attribute('href');
                if ($p->has_class('nav02_email') && is_string($href) && str_starts_with($href, 'mailto:?body')) {
                    $p->set_attribute('href', 'mailto:info@azom.dk');
                } elseif ($p->has_class('contact_link') && is_page(3922) && $href === 'mailto:info@azom.no') {
                    $p->set_attribute('href', 'mailto:info@azom.dk');
                } elseif ($p->has_class('social-link-footer') && $href === 'mailto:info@azom.dk?subject=Nytt%20meddelande!') {
                    $p->set_attribute('href', 'mailto:info@azom.dk');
                } elseif ($p->has_class('dropdown-link') && $href === 'https://no.azom.se') {
                    $p->set_attribute('href', 'https://azom.no');
                } elseif ($href === 'https://help.webflow.com/courses/getting-started' && $p->has_class('faq01_paragraph_link') && is_page(3926)) {
                    $p->set_attribute('href', home_url('/contact/'));
                    $p->remove_attribute('target');
                } elseif ($setup_link && $href === $setup_link) {
                    $p->set_attribute('href', home_url('/instruktioner/'));
                } elseif ($privacy_link && $href === $privacy_link) {
                    $p->set_attribute('href', $privacy);
                } elseif ($href === 'privacy-policy') {
                    $p->set_attribute('href', $p->has_class('coming_soon') ? home_url('/instruktioner/') : $privacy);
                } elseif ($href === 'https://azom.dk/account/register/') {
                    $p->set_attribute('href', home_url('/register/'));
                } elseif ($state['product'] && in_array($state['id'], [5927,7554], true)
                    && is_string($href) && str_starts_with($href, home_url('/produkt/')) && str_contains($href, 'fiber')
                    && in_array((int) url_to_postid($href), [7178,7025], true)) {
                    // The two approved fibre-kit links are still needed by owners ordering with a matching radio.
                    $rel = preg_split('/\s+/', trim((string) $p->get_attribute('rel')), -1, PREG_SPLIT_NO_EMPTY) ?: [];
                    $p->set_attribute('rel', implode(' ', array_unique(array_merge($rel, ['nofollow']))));
                } elseif ($label !== '' && ($p->has_class('card-product_wrapper-image') || ($p->has_class('button-azom') && $p->has_class('ghost')))
                    && str_starts_with((string) $href, home_url('/produkt/'))) {
                    $p->set_attribute('aria-label', 'Se ' . $label);
                }
                break;
            case 'INPUT':
                if ($p->get_attribute('placeholder') === 'Sök…') {
                    $p->set_attribute('placeholder', 'Søg…');
                }
                break;
            case 'IMG':
                if ($id && $p->has_class('wrapper-image__img')) {
                    card_image($p, $id, $label, ++$index);
                } elseif ($p->has_class('azp-main-img') && $main_label !== '') {
                    $src = (string) $p->get_attribute('src');
                    $p->set_attribute('alt', str_contains($src, 'thumbnail_pastedImage') ? 'AZOM' : $main_label);
                } elseif ($p->has_class('logo_image_2') || $p->has_class('logo-image') || $p->has_class('nav02_logo_image')) {
                    if (!$p->get_attribute('alt')) {
                        $p->set_attribute('alt', 'AZOM Danmark – forside');
                    }
                } elseif ($p->has_class('c11_image_01') && !$p->get_attribute('alt')) {
                    $p->set_attribute('alt', 'AZOM bilradioer i forskellige størrelser');
                } elseif (null === $p->get_attribute('alt') && $p->has_class('list-menu-item_image')) {
                    $p->set_attribute('alt', '');
                }
                break;
        }
    }
    return $p->get_updated_html();
}

function enhance(string $html): string {
    if (!str_contains($html, '</body>') || !class_exists('\WP_HTML_Tag_Processor')) {
        return $html;
    }
    try {
        $state = context();
        if ($state['id'] === 3920 && str_contains($html, 'paypal-checkout-form')) {
            return attributes(support_footer($html), $state);
        }
        if (!str_contains($html, '<div class="main">')) {
            return support_footer($html);
        }
        $result = common_markup($html, $state);
        $result = head_fallback($result);
        return attributes($result, $state);
    } catch (\Throwable $e) {
        // Never log a request body, URL, product, or exception string.
        if (defined('WP_DEBUG') && WP_DEBUG) {
            error_log('AZOM DK SEO skipped a template enhancement (' . get_class($e) . ').');
        }
        return $html;
    }
}
