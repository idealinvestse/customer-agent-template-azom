<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;
$displayCopy = $proposed ? ($work['restore']['work']['copy'] ?? []) : $copy;
$editUrl = get_edit_post_link($wc, 'raw');
$previewUrl = $woo['status'] === 'publish' ? get_permalink($wc) : get_preview_post_link($wc);
$canShow = $activeDraft && !$proposed && ($work['source_hash'] ?? '') === $item['source_hash'];
$images = array_unique(array_filter(array_merge([$cover], $woo['gallery_ids'],
    [$canShow ? (int) ($work['generated'] ?? 0) : 0])));
?>
<section class="mk-panel mk-pad">
    <div class="mk-split"><h3><?= $woo['status'] === 'publish' ? 'Publicerad produkt' : 'Danskt utkast' ?></h3>
        <span class="mk-chip"><?= esc_html($woo['sku']) ?></span></div>
    <div class="mk-actions mk-links">
        <?php if ($canEdit && $previewUrl) { ?><a href="<?= esc_url($previewUrl) ?>" target="_blank" rel="noopener noreferrer">Förhandsvisa i butiken ↗</a><?php } ?>
        <?php if ($editUrl) { ?><a href="<?= esc_url($editUrl) ?>">WooCommerce #<?= $wc ?> →</a><?php } ?>
    </div>
    <?php if ($hero) { ?><a class="mk-hero" href="<?= esc_url(wp_get_attachment_url($cover)) ?>" target="_blank" rel="noopener noreferrer">
        <img width="520" height="340" src="<?= esc_url($hero) ?>" alt="<?= esc_attr(get_post_meta($cover, '_wp_attachment_image_alt', true) ?: $woo['title']) ?>">
    </a><?php } ?>
    <?php if ($images) {
        if ($canShow) { self::start('cover', $item, $hash, 'mk-track mk-cover'); } ?>
        <fieldset id="mk-cover"><legend><?= $canShow ? 'Välj huvudbild' : 'Produktbilder' ?></legend>
            <div class="mk-choices">
            <?php foreach ($images as $picture) {
                $ai = get_post_meta($picture, '_azmk_origin', true) === 'generated';
                $thumbnail = wp_get_attachment_image_url($picture, 'medium');
                if (!$thumbnail) { continue; } ?>
                <label><img width="118" height="100" loading="lazy" src="<?= esc_url($thumbnail) ?>" alt="">
                    <span><?php if ($canShow) { ?><input type="radio" name="attachment" required value="<?= (int) $picture ?>" <?= checked($cover, $picture, false) ?>><?php } ?>
                    <?= $ai ? 'AI-förslag' : 'Foto' ?> <?= (int) array_search($picture, array_values($images), true) + 1 ?></span>
                </label>
            <?php } ?>
            </div>
        </fieldset>
        <?php if ($canShow) { ?>
            <p class="mk-hint" data-cover-status aria-live="polite"><?= ($work['confirmed_cover'] ?? 0) === $cover && $cover ? 'Huvudbilden är bekräftad.' : 'Bekräfta ditt val även om du behåller bilden ovan.' ?></p>
            <?php if (!empty($work['generated'])) { ?>
                <p class="mk-hint">Jämför skärm, knappar, kontakter och fästen med originalet. Väljer du originalet visas bildförslaget bara här.</p>
            <?php } ?>
            <?php self::submit('Använd vald huvudbild', 'secondary'); ?></form>
        <?php }
    } ?>
    <div class="mk-copy mk-group" lang="da">
        <h3><?= esc_html($woo['title']) ?></h3>
        <p><strong><?= esc_html(html_entity_decode(wp_strip_all_tags($woo['short']), ENT_QUOTES | ENT_HTML5, 'UTF-8')) ?></strong></p>
        <?= wp_kses($woo['description'], ['p' => [], 'h2' => [], 'h3' => [], 'h4' => [], 'em' => [], 'strong' => [], 'li' => [], 'ul' => [], 'ol' => [], 'br' => []]) ?>
    </div>
    <div class="mk-group">
        <h4>Sökförhandsvisning</h4>
        <div class="mk-serp" lang="da"><small><?= esc_html(wp_parse_url(home_url(), PHP_URL_HOST)) ?> › <?= esc_html($woo['slug']) ?></small>
            <strong><?= esc_html($woo['seo_title']) ?></strong>
            <p><?= esc_html($woo['seo_description']) ?></p>
        </div>
        <p class="mk-hint">Textkälla · <?= esc_html(match ($displayCopy['route'] ?? '') {
            'template' => 'Dansk mall', 'template_failed' => 'Mall efter misslyckat AI-anrop',
            'manual' => 'Manuell redigering', 'editorial' => 'Redaktionellt underlag',
            default => $displayCopy['route'] ?? 'WooCommerce',
        }) ?></p>
    </div>
</section>
<?php if ($proposed) {
    $imageOnly = $work['mode'] === 'image';
    ?>
<section class="mk-panel mk-pad mk-proposal">
    <span class="mk-kicker">Förslag väntar på beslut</span>
    <h3><?= $imageOnly ? 'Jämför huvudbild' : 'Jämför med utkastet ovan' ?></h3>
    <p>Inga befintliga fält ändras förrän du bekräftar. Kontrollera även manuella ändringar i WooCommerce.</p>
    <?php if ($work['generated']) { ?>
        <p class="mk-hint">Kontrollera att skärm, knappar, kontakter och fästen stämmer med originalet.</p>
        <div class="mk-pair">
            <?php foreach (['Original' => $work['photos'][$work['reference_index'] ?? 0] ?? 0, 'AI-förslag' => $work['generated']] as $name => $picture) {
                if (!$picture) { continue; } ?>
                <a href="<?= esc_url(wp_get_attachment_url($picture)) ?>" target="_blank" rel="noreferrer noopener" class="mk-compare">
                    <img width="300" height="200" src="<?= esc_url(wp_get_attachment_image_url($picture, 'medium_large')) ?>" alt=""><?= esc_html($name) ?> ↗
                </a>
            <?php } ?>
        </div>
    <?php } ?>
    <?php if (!$imageOnly) {
        $proposal = Woo::editorContent(Studio::source($item), $copy);
        $proposedValues = ['description' => $proposal['description']] + $copy;
        $proposedCategories = array_values(array_unique(array_filter([(int) $item['category_id'], (int) ($copy['brand_category_id'] ?? 0)])));
        $categoryNames = static function (array $ids): string {
            $names = [];
            foreach ($ids as $termId) {
                $term = get_term($termId, 'product_cat');
                $names[] = $term instanceof \WP_Term ? $term->name : '#' . $termId;
            }
            return implode(', ', $names) ?: '–';
        };
        ?>
        <?php foreach (Editor::FIELDS as $key => [$name]) { ?>
            <h4><?= esc_html($name) ?></h4>
            <?php if (!empty($woo['seo_locked'][$key])) { ?><p class="mk-hint">Ditt värde i All in One SEO fortsätter att visas i butiken.</p><?php } ?>
            <div class="mk-pair mk-diff" lang="da">
                <del><strong lang="sv">Nuvarande</strong><br><?= esc_html(html_entity_decode(wp_strip_all_tags((string) ($woo[$key] ?? '')), ENT_QUOTES | ENT_HTML5, 'UTF-8')) ?></del>
                <ins><strong lang="sv">Förslag</strong><br><?= esc_html(html_entity_decode(wp_strip_all_tags((string) ($proposedValues[$key] ?? '–')), ENT_QUOTES | ENT_HTML5, 'UTF-8')) ?></ins>
            </div>
        <?php } ?>
        <?php if ($proposedCategories) { ?>
            <h4>Kategorier</h4>
            <div class="mk-pair mk-diff">
                <del><strong>Nuvarande</strong><br><?= esc_html($categoryNames($woo['category_ids'])) ?></del>
                <ins><strong>Förslag</strong><br><?= esc_html($categoryNames($proposedCategories)) ?></ins>
            </div>
        <?php } ?>
        <?php foreach (array_keys($woo['attributes'] + $proposal['values']) as $name) {
            if ($name === 'Konfiguration') { continue; }
            $from = array_key_exists($name, $woo['attributes']) ? ($woo['attributes'][$name] ?? 'Egen WooCommerce-egenskap') : '–';
            $to = $proposal['values'][$name] ?? 'Tas bort';
            if ($from === $to) { continue; } ?>
            <h4><?= esc_html($name) ?></h4>
            <div class="mk-pair mk-diff">
                <del><strong>Nuvarande</strong><br><?= esc_html($from) ?></del>
                <ins><strong>Förslag</strong><br><?= esc_html($to) ?></ins>
            </div>
        <?php } ?>
        <p><?= Studio::images($work) ? 'Förslaget använder ' . count(Studio::images($work)) . ' bilder.' : 'Befintliga bilder behålls.' ?>
            Produktlänk, artikelnummer, pris och lagersaldo behålls.</p>
    <?php } ?>
    <?php if ($canEdit) {
        self::start('apply', $item, $hash);
        self::check('consent', $imageOnly ? 'Ersätt huvudbilden i utkastet med det här förslaget.' : 'Ersätt utkastets innehåll, egenskaper, kategori och föreslagna bilder. Behåll pris och saldo.', false, true);
        self::submit('Använd förslaget'); ?></form>
        <?php self::action('discard', 'Behåll tidigare utkast', 'secondary', $item);
    } ?>
</section>
<?php } elseif ($canShow) {
    ['values' => $values, 'source' => $currentSource, 'conflicts' => $conflicts, 'readonly' => $readonly] = Editor::draft($item, $woo);
    $specs = $currentSource['specs'];
    ?>
<details class="mk-panel mk-details" id="mk-editor">
    <summary>Redigera dansk text, konfiguration & SEO</summary>
    <p>Välj ett utförande. Bara ändrade fält sparas. Produktlänk, kategorier, övriga egenskaper, pris och lager behålls.</p>
    <?php self::start('edit', $item, $hash, 'mk-track mk-editor-form'); ?>
    <?php if ($conflicts) { ?>
        <div class="mk-note mk-warning mk-editor-conflicts">
            <strong>Egna ändringar i WooCommerce</strong>
            <ul><?php foreach ($conflicts as $field => $explanation) { ?>
                <li data-editor-conflict="<?= esc_attr($field) ?>"><?= esc_html($explanation) ?></li>
            <?php } ?></ul>
            <p>Du kan ändra andra fält utan att ersätta det som skiljer sig. Kontrollera alltid den aktuella butiksversionen ovan.</p>
        </div>
    <?php } ?>
    <label class="mk-field"><span>AZOM-serie, om fastställd</span><input type="text" name="series" data-editor-label="AZOM-serie" autocomplete="off" maxlength="40" value="<?= esc_attr($item['series']) ?>"></label>
    <?php foreach (Editor::FIELDS as $key => [$name, $max]) {
        $attr = isset($readonly[$key]) ? 'readonly' : ($key !== 'configuration' ? 'required' : '');
        ?>
        <label class="mk-field"><span><?= esc_html($name) ?> <small data-editor-count>högst <?= (int) $max ?> tecken</small></span>
            <?php if (in_array($key, ['short', 'description', 'seo_description'], true)) { ?>
                <textarea lang="da" name="<?= esc_attr($key) ?>" data-editor-label="<?= esc_attr($name) ?>" rows="<?= $key === 'description' ? 8 : 3 ?>" maxlength="<?= (int) $max ?>" <?= $attr ?>><?= esc_textarea($values[$key] ?? '') ?></textarea>
            <?php } else { ?>
                <input type="text" lang="da" name="<?= esc_attr($key) ?>" data-editor-label="<?= esc_attr($name) ?>" autocomplete="off" value="<?= esc_attr($values[$key] ?? '') ?>" maxlength="<?= (int) $max ?>" <?= $attr ?> <?= $key === 'configuration' ? 'placeholder="Originalsystem, kontakt, RAM och lagring…"' : '' ?>>
            <?php } ?>
            <?php if (isset($readonly[$key])) { ?><span class="mk-hint"><?= esc_html($readonly[$key]) ?></span><?php } ?>
            <?php if ($key === 'description') { ?><span class="mk-hint">Studions brödtext. Passform och tekniska specifikationer läggs till automatiskt.</span><?php } ?>
        </label>
        <?php if ($key === 'seo_description') { ?>
            <div class="mk-editor-serp" hidden>
                <h4>Förhandsvisning av sökresultat</h4>
                <div class="mk-serp" lang="da"><small><?= esc_html(wp_parse_url(home_url(), PHP_URL_HOST)) ?> › <?= esc_html($woo['slug']) ?></small>
                    <strong data-editor-seo="seo_title"></strong><p data-editor-seo="seo_description"></p>
                </div>
            </div>
        <?php } ?>
    <?php } ?>
    <fieldset><legend>Passform för vald konfiguration</legend>
        <p>Kontrollera årsintervallet för just det utförande du ska sälja. Ändringarna gäller utkastet. Ursprungskällan finns kvar.</p>
        <div class="mk-pair"><?php foreach (Editor::VEHICLE as $key => [$label, $limit]) { ?>
            <label class="mk-field"><span><?= esc_html($label) ?></span>
                <input type="text" name="vehicle[<?= esc_attr($key) ?>]" data-editor-label="<?= esc_attr($label) ?>" autocomplete="off" maxlength="<?= (int) $limit ?>" value="<?= esc_attr($currentSource[$key]) ?>">
            </label>
        <?php } ?></div>
    </fieldset>
    <fieldset><legend>Specifikationer på danska</legend>
        <p>Jämför med den valda konfigurationen i faktabilden. Lämna osäkra värden tomma.</p>
        <div class="mk-pair"><?php foreach (Editor::SPECS as $key) { ?>
            <label class="mk-field"><span lang="da"><?= esc_html($key) ?></span>
            <input lang="da" type="text" name="specs[<?= esc_attr($key) ?>]" data-editor-label="<?= esc_attr($key) ?>" autocomplete="off" maxlength="90" value="<?= esc_attr($specs[$key] ?? '') ?>"></label>
        <?php } ?></div>
    </fieldset>
    <div class="mk-editor-checks" hidden>
        <h4>Kontrollera före sparning</h4>
        <ul data-editor-hints data-kind="<?= esc_attr($item['kind']) ?>"></ul>
    </div>
    <section class="mk-editor-review" hidden>
        <h4 aria-live="polite" data-editor-summary></h4>
        <div data-editor-diff></div>
    </section>
    <?php if ($conflicts) { ?>
        <div data-editor-replace class="mk-note mk-warning">
            <strong>Separat godkännande för ersättning</strong>
            <p data-editor-affected>Behövs bara om du ändrar ett fält som påverkar en egen WooCommerce-ändring ovan.</p>
            <?php self::check('replace_conflicts', 'Jag godkänner att de berörda WooCommerce-ändringarna och deras formatering ersätts.'); ?>
        </div>
    <?php }
    self::check('consent', 'Jag har granskat ändringarna och bekräftar den valda konfigurationen.', false, true);
    self::submit('Uppdatera det danska utkastet'); ?></form>
</details>
<?php } ?>
