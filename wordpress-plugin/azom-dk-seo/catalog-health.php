<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

/** Only apply to Danish feed generation. No writes or account requests. */
function ctx_include($allowed, $product, $config): bool {
    if (!$allowed || !$product instanceof \WC_Product) {
        return false;
    }
    $country = is_callable([$config,'get_feed_country']) ? strtoupper(trim($config->get_feed_country())) : '';
    $currency = is_callable([$config,'get_feed_currency']) ? strtoupper(trim($config->get_feed_currency())) : '';
    if ($country === 'NO' || $currency === 'NOK') {
        return false;
    }
    $id = (int) ($product->get_parent_id() ?: $product->get_id());
    if (in_array($id, restricted(), true) || in_array($id, retired(), true) || get_post_status($id) !== 'publish') {
        return false;
    }
    $image = $product->get_image_id();
    $url = $image ? wp_get_attachment_url($image) : '';
    return product_photo($url, $id);
}

/** Apply only when Google's repository explicitly asks for sync candidates, never a deletion or a dashboard listing. */
function sync_selection(array $clauses): bool {
    foreach ($clauses as $clause) {
        if (!is_array($clause)) {
            continue;
        }
        if (($clause['key'] ?? '') === '_wc_gla_visibility' && ($clause['compare'] ?? '') === '!='
            && ($clause['value'] ?? '') === 'dont-sync-and-show') {
            return true;
        }
        if (!isset($clause['key']) && sync_selection($clause)) {
            return true;
        }
    }
    return false;
}

function google_candidates(array $args): array {
    if (empty($args['meta_query']) || !is_array($args['meta_query']) || !sync_selection($args['meta_query'])) {
        return $args;
    }
    $omit = array_merge(restricted(), retired());
    if (!empty($args['include'])) {
        $args['include'] = array_values(array_diff(wp_parse_id_list($args['include']), $omit)) ?: [0];
    } else {
        $args['exclude'] = array_values(array_unique(array_merge(wp_parse_id_list($args['exclude'] ?? []), $omit)));
    }
    return $args;
}

function can_audit(): bool {
    return current_user_can('manage_woocommerce') && current_user_can('edit_products');
}

function add_health_menu(): void {
    if (can_audit()) {
        $hook = add_submenu_page('edit.php?post_type=product', 'SEO og produktdata', 'SEO og produktdata', 'manage_woocommerce',
            'azom-dk-seo', __NAMESPACE__ . '\render_health');
        if ($hook) {
            add_action('load-' . $hook, static function () {
                wp_enqueue_style('azom-seo-status', plugins_url('assets/status.css', __FILE__), [], VERSION);
                wp_enqueue_script('azom-seo-status', plugins_url('assets/status.js', __FILE__), [], VERSION, true);
            });
        }
    }
}

function health_labels(): array {
    return [
        'copy'=>'Gennemgå tekst', 'image'=>'Mangler produktfoto', 'sku'=>'Mangler varenummer',
        'brand'=>'Tjek mærke', 'variant'=>'Tjek variantnumre', 'offer'=>'Tjek pris eller lagerstatus',
    ];
}

/** Present only published storefront products. No order numbers, customers, account IDs or credentials. */
function inspect_catalog(): array {
    global $wpdb;
    $ids = array_map('intval', $wpdb->get_col("SELECT ID FROM {$wpdb->posts} WHERE post_type='product' AND post_status='publish' ORDER BY ID DESC"));
    $omit = restricted();
    $stop = retired();
    $disabled = array_intersect($ids, $omit);
    $active = array_values(array_diff($ids, $omit, $stop));
    $counts = array_fill_keys(array_keys(health_labels()), 0);
    $rows = [];
    $flagged = 0;
    $exposure = 0;
    $brands = taxonomy_exists('product_brand');
    update_meta_cache('post', $disabled);
    foreach ($disabled as $id) {
        if (get_post_meta($id, '_wc_gla_visibility', true) === 'sync-and-show') {
            $exposure++;
        }
    }
    foreach (array_chunk($active, 100) as $batch) {
        _prime_post_caches($batch, true, true);
        $thumbs = array_filter(array_map('get_post_thumbnail_id', $batch));
        if ($thumbs) {
            _prime_post_caches(array_unique($thumbs), false, true);
        }
        foreach ($batch as $id) {
            $p = get_post($id);
            $product = wc_get_product($id);
            if (!$product || !$p || $p->post_password !== '' || $p->post_status !== 'publish' || !current_user_can('edit_post', $id)) {
                continue;
            }
            [$title,$desc,$custom] = product_copy($p);
            $issues = [];
            $sku = trim((string) $product->get_sku());
            $thumb = $product->get_image_id();
            if (!$custom) {
                $issues[] = 'copy';
            }
            if (!$thumb || !product_photo(wp_get_attachment_url($thumb), $id)) {
                $issues[] = 'image';
            }
            if (!$sku) {
                $issues[] = 'sku';
            }
            if (!preg_match('/\bAZOM\b/iu', text($p->post_title)) && (!$brands || !has_term('', 'product_brand', $id))) {
                $issues[] = 'brand';
            }
            if ($product->is_type('variable')) {
                $seen = [];
                foreach ($product->get_children() as $child) {
                    if (get_post_status($child) !== 'publish') {
                        continue;
                    }
                    $number = trim((string) get_post_meta($child, '_sku', true));
                    if (!$number || isset($seen[$number]) || $number === $sku) {
                        $issues[] = 'variant';
                        break;
                    }
                    $seen[$number] = true;
                }
            }
            if (!is_numeric($product->get_price()) || (float) $product->get_price() <= 0 || !$product->get_stock_status()) {
                $issues[] = 'offer';
            }
            foreach ($issues as $code) {
                ++$counts[$code];
            }
            if ($issues) {
                ++$flagged;
            }
            $rows[] = compact('id', 'title', 'desc', 'sku', 'issues');
        }
    }
    usort($rows, static fn($a,$b)=>count($b['issues']) <=> count($a['issues']) ?: strnatcasecmp($a['title'],$b['title']));
    return ['rows'=>$rows, 'counts'=>$counts, 'flagged'=>$flagged, 'stopped'=>count(array_intersect($ids,$stop)),
        'disabled'=>count($disabled), 'exposure'=>$exposure];
}

function market_warning(): bool {
    $target = get_option('gla_target_audience', []);
    $markets = is_array($target) && isset($target['countries']) && is_array($target['countries']) ? $target['countries'] : [];
    return is_array($target) && ($target['location'] ?? '') === 'selected' && in_array('NO',$markets,true) && !in_array('DK',$markets,true);
}

function health_href(string $filter = 'issues'): string {
    return add_query_arg(['post_type'=>'product', 'page'=>'azom-dk-seo', 'view'=>$filter], admin_url('edit.php'));
}

function render_health(): void {
    if (!can_audit()) {
        wp_die('Adgang nægtet.', '', ['response'=>403]);
    }
    $data = inspect_catalog();
    $labels = health_labels();
    $views = ['issues'=>'Kræver eftersyn','all'=>'Alle produkter'] + $labels;
    $current = isset($_GET['view']) && is_string($_GET['view']) ? sanitize_key(wp_unslash($_GET['view'])) : 'issues';
    if (!isset($views[$current])) {
        $current = 'issues';
    }
    $counts = ['issues'=>$data['flagged'],'all'=>count($data['rows'])] + $data['counts'];
    $filtered = array_filter($data['rows'], static fn($row) => $current === 'all' || ($current === 'issues'
        ? count($row['issues']) > 0 : in_array($current, $row['issues'], true)));
    ?>
    <div class="wrap azdk-admin" lang="da">
        <h1>SEO og produktdata</h1>
        <p>Kontrol af danske produkter lige nu. Tallene viser oplysninger i butikken. Placeringer og klik ses i Search Console.</p>
        <?php if (market_warning()) : ?>
            <div class="notice notice-warning inline"><p><strong>Tjek Google for WooCommerce før synkronisering.</strong>
                Den lokale målgruppe indeholder Norge og mangler Danmark. Bekræft, at konto og domæne tilhører den danske butik, før du forbinder den eller ændrer indstillinger.</p></div>
        <?php endif; ?>
        <?php if (get_option('blog_public') !== '1') : ?>
            <div class="notice notice-warning inline"><p>WordPress beder søgemaskiner om at undlade indeksering.</p></div>
        <?php endif; ?>
        <nav class="azdk-metrics" aria-label="Filtrér produkter">
            <?php foreach ($views as $code=>$name) : ?>
                <a href="<?php echo esc_url(health_href($code)); ?>" <?php if ($current === $code) echo 'aria-current="page"'; ?>>
                    <b><?php echo (int) $counts[$code]; ?></b><?php echo esc_html($name); ?>
                </a>
            <?php endforeach; ?>
        </nav>
        <p>Uden for produktoversigten og XML-sitemap ligger <?php echo (int) $data['disabled']; ?> skjulte varer eller betalingsposter
            og <?php echo (int) $data['stopped']; ?> produkter med salgsstop.</p>
        <?php if ($data['exposure']) : ?>
            <p><strong>Google-kanalen</strong> har stadig <?php echo (int) $data['exposure']; ?> af de skjulte varer eller betalingsposter markeret til synkronisering.
            Kontrollér kanalens synlighed og eventuelle eksterne feeds før lancering. Sidens noindex-indstilling gælder kun for søgemaskiner.</p>
        <?php endif; ?>
        <details class="azdk-help"><summary>Sådan retter du en markering</summary>
            <ul class="ul-disc">
                <li>Åbn produktet, og vælg et foto, der viser selve varen. Skriv en kort beskrivelse af motivet i mediebiblioteket.</li>
                <li>Brug kun dokumenterede varenumre og mærker. Brug et særskilt varenummer til hver variant, hvis det er oplyst af leverandøren.</li>
                <li>På nye og ændrede produkter bruges den aktuelle titel og korte beskrivelse som udgangspunkt. Skriv en konkret tekst om model, årgang, stik og begrænsninger. Redaktørens egne felter i All in One SEO har forrang.</li>
                <li>Tekstmarkeringen betyder, at den gennemgåede AZOM-tekst mangler eller er forældet. Kontrollér sidens kilde efter redigering, også når du har udfyldt egne SEO-felter.</li>
                <li>Åbn produktet i Googles test for udvidede resultater, og kontrollér pris, valuta, lager og foto. Undgå at dele private betalingslinks.</li>
            </ul>
        </details>
        <p class="azdk-tools"><?php
        echo local_link('/sitemap.xml','XML-sitemap') . ' · ' . local_link('/robots.txt','Robots.txt') . ' · ' . local_link('/afspillere/','Købsguide')
            . ' · ' . local_link('/instruktioner/','Instruktioner') . ' · ' . link_to('https://search.google.com/search-console','Google Search Console')
            . ' · ' . link_to('https://search.google.com/test/rich-results','Test af udvidede resultater')
            . ' · ' . link_to('https://www.bing.com/webmasters/','Bing Webmaster Tools');
        ?></p>
        <h2><?php echo esc_html($views[$current]); ?> (<?php echo count($filtered); ?>)</h2>
        <?php if (!$filtered) : ?>
            <p>Ingen produkter i dette valg.</p>
        <?php else : ?>
            <div class="azdk-search" hidden><label for="azdk-lookup">Find model, titel eller varenummer</label>
                <input type="search" class="regular-text" autocomplete="off" id="azdk-lookup">
                <span id="azdk-n" aria-live="polite"></span></div>
            <div class="azdk-list"><table class="widefat striped">
                <thead><tr><th scope="col">Produkt og tekstforslag</th><th scope="col">Varenr.</th><th scope="col">Kontrol</th><th scope="col">Handling</th></tr></thead>
                <tbody>
                <?php foreach ($filtered as $row) : ?>
                    <tr>
                        <td><strong><?php echo link_to(get_permalink($row['id']),$row['title']); ?></strong>
                            <div><?php echo esc_html($row['desc']); ?></div></td>
                        <td><?php echo esc_html($row['sku'] ?: '–'); ?></td>
                        <td><?php
                        if (!$row['issues']) {
                            echo 'Ingen markeringer';
                        } else {
                            foreach ($row['issues'] as $problem) {
                                echo '<span class="azdk-flag">' . esc_html($labels[$problem]) . '</span> ';
                            }
                        }
                        ?></td>
                        <td><?php echo link_to((string) get_edit_post_link($row['id'],'raw'),'Redigér','button'); ?></td>
                    </tr>
                <?php endforeach; ?>
                </tbody>
            </table></div>
        <?php endif; ?>
        <p>Opdatér siden for at kontrollere igen. Denne oversigt ændrer ingen produkter og sender ingen produktdata.</p>
    </div>
    <?php
}
