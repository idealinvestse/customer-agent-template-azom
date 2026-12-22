<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

$source = $item['source'];
$work = $item['work'];
$copy = $work['copy'] ?? [];
$wc = (int) $item['wc_id'];
$woo = $wc ? Woo::inspect($wc, $item['external_id']) : [];
$hash = $woo['hash'] ?? '';
$issues = $woo ? Studio::blockers($item, $woo) : [];
$proposed = !empty($work['proposed']) && $item['state'] === 'review';
$locked = $item['state'] === 'queued' || ($woo && $woo['status'] !== 'draft');
$canEdit = !$wc || current_user_can('edit_post', $wc);
$activeDraft = $wc && !$locked && $canEdit;
$photoLinks = $source['gallery'] ?? [];
$warnings = array_unique(array_merge($source['warnings'], $work['warnings'] ?? [], $copy['warnings'] ?? [], array_values($work['errors'] ?? [])));
$events = Store::events((int) $item['id'], 12);
$hero = !empty($woo['image_id']) ? wp_get_attachment_image_url($woo['image_id'], 'large') : '';
$cover = (int) ($woo['image_id'] ?? 0);
$original = (string) ($photoLinks[0] ?? '');
$original = $original && Source::asset($original) === $original ? $original : '';
$matched = (int) ($work['duplicate'] ?? 0);
$related = self::related($item);
$peers = Store::sameTitle($item);
$backTab = in_array(self::$tab, ['drafts', 'pricing'], true) ? self::$tab : 'catalogue';
$back = ['tab' => $backTab] + self::$context;
$saved = in_array((int) $item['id'], Workbench::saved(), true);
$near = self::$context ? Store::neighbours((int) $item['id'], Admin::filters($back)) : [];
?>
<div class="mk-product-nav">
    <a class="mk-back" href="<?= self::link($back) ?>">← Tillbaka till <?= match ($backTab) { 'drafts' => 'utkasten', 'pricing' => 'pristabellen', default => 'katalogen' } ?></a>
    <?php if ($near) { ?>
        <nav class="mk-actions" aria-label="Bläddra i urvalet">
            <?php foreach (['previous' => ['Föregående', 'k', -1], 'next' => ['Nästa', 'j', 1]] as $key => [$text, $shortcut, $delta]) {
                if ($key === 'next') { ?><span class="mk-muted"><?= (int) $near['position'] ?> av <?= (int) $near['total'] ?></span><?php }
                if (!empty($near[$key])) {
                    $dest = ['item' => $near[$key], 'pg' => (int) ceil(($near['position'] + $delta) / 24)] + $back; ?>
                    <a href="<?= self::link($dest) ?>" data-near="<?= $shortcut ?>" aria-keyshortcuts="<?= $shortcut ?>"><?= $text ?> <kbd><?= strtoupper($shortcut) ?></kbd></a>
                <?php }
            } ?>
        </nav>
    <?php } ?>
    <?php self::action($saved ? 'drop_item' : 'save_item', $saved ? 'Ta bort från min lista' : 'Spara i min lista', 'secondary', $item); ?>
</div>
<div class="mk-split mk-intro">
    <div><span class="mk-kicker">MEKEDE #<?= esc_html($item['external_id']) ?> · <?= esc_html(self::KINDS[$item['kind']]) ?></span>
        <h2><?= esc_html($woo['title'] ?? $item['title']) ?></h2></div>
    <?php self::state($item['state']); ?>
</div>
<?php if ($item['note']) { self::alert($item['note'], in_array($item['state'], ['changed', 'failed'], true) ? 'warning' : 'info'); }
if ($matched && current_user_can('edit_post', $matched)) { ?>
    <div class="mk-note mk-warning">Möjlig dubblett. <a href="<?= esc_url(get_edit_post_link($matched, 'raw')) ?>">Jämför med WooCommerce #<?= $matched ?></a> innan du går vidare.</div>
<?php } ?>
<?php if ($item['state'] === 'queued') {
    $job = Workbench::progress($item); ?>
    <section class="mk-panel mk-pad mk-split" data-mk-item="<?= (int) $item['id'] ?>">
        <div role="status"><h3 data-step><?= esc_html($job['label']) ?></h3>
            <p data-step-detail><?= (int) $job['photos'] ?> av <?= (int) $job['total'] ?> originalfoton har sparats.</p></div>
        <div class="mk-actions"><a data-step-link class="mk-button mk-secondary" href="<?= self::link(['item' => $item['id']] + $back) ?>">Uppdatera</a>
        <?php if ($canEdit) { self::action('cancel', 'Stoppa återstående jobb', 'secondary', $item); } ?></div>
    </section>
<?php } ?>
<?php if ($peers) {
    $list = [['url' => $source['url']] + $item, ...$peers];
    $types = array_column($list, 'kind');
    $both = in_array('player', $types, true) && in_array('accessory', $types, true);
    $more = count($peers) === 12;
    ?>
    <details class="mk-panel mk-details mk-names" id="mk-compare" <?= ($query['compare'] ?? '') === '1' ? 'open' : '' ?>>
        <summary>Jämför källsidor med samma namn<?= $both ? ' · Både spelare och tillbehör' : '' ?></summary>
        <p>MEKEDE använder namnet <strong><?= esc_html($item['title']) ?></strong> på flera sidor.
            Jämför typ, serie och anslutningar. Varje källnummer får ett eget utkast.</p>
        <ul>
        <?php foreach ($list as $entry) {
            $here = (int) $entry['id'] === (int) $item['id'];
            $path = $entry['url'] ? rawurldecode(trim(dirname((string) parse_url($entry['url'], PHP_URL_PATH)), '/')) : '';
            $category = $entry['category'] ?: 'Kategori saknas';
            $showPath = $path !== '' && mb_strtolower($path) !== mb_strtolower($category);
            ?>
            <li <?= $here ? 'aria-current="true"' : '' ?>>
                <div><strong>#<?= esc_html($entry['external_id']) ?> · <?= esc_html(self::KINDS[$entry['kind']]) ?></strong>
                    <small><?= esc_html($category) ?><?= $showPath ? ' · ' . esc_html($path) : '' ?></small></div>
                <div><?php self::state($entry['state']); ?>
                    <?php if ($entry['series']) { ?><small>AZOM <?= esc_html($entry['series']) ?></small><?php } ?>
                    <?php if (!$here && hash_equals($entry['source_hash'], $item['source_hash'])) { ?>
                        <small>Samma uppgifter och bildlänkar</small>
                    <?php } ?>
                </div>
                <div class="mk-actions">
                    <?php if ($entry['url']) { ?><a href="<?= esc_url($entry['url']) ?>" target="_blank" rel="noopener noreferrer"
                         aria-label="<?= esc_attr('Öppna MEKEDE ' . $entry['external_id'] . ' i en ny flik') ?>">MEKEDE ↗</a><?php } ?>
                    <?php if ($here) { ?><strong>Du är här</strong>
                    <?php } else { ?><a href="<?= self::link(['item' => (int) $entry['id'], 'compare' => '1'] + $back) ?>#mk-compare"
                        target="_blank" rel="noopener noreferrer"
                        aria-label="<?= esc_attr('Granska ' . $entry['external_id'] . ' i en ny flik') ?>">Granska ↗</a><?php } ?>
                </div>
            </li>
        <?php } ?>
        </ul>
        <?php if ($more) { ?><p>Här visas upp till tolv andra sidor.
            <a href="<?= self::link(['kind' => '', 'q' => $item['title']]) ?>">Sök på namnet i hela katalogen</a></p><?php } ?>
    </details>
<?php } ?>
<div class="mk-columns mk-product">
    <div class="mk-stack">
        <?php if ($woo) { require __DIR__ . '/review.php'; } ?>
        <section class="mk-panel mk-pad">
            <div class="mk-split"><h3>Källunderlag</h3><a href="<?= esc_url($source['url']) ?>" rel="noreferrer noopener" target="_blank">Öppna MEKEDE ↗</a></div>
            <div class="mk-source">
                <?php if ($original) { ?><a href="<?= esc_url($original) ?>" target="_blank" rel="noreferrer noopener"><img width="220" height="180" referrerpolicy="no-referrer" src="<?= esc_url($original) ?>" alt="Leverantörens första bild"></a><?php } ?>
                <dl class="mk-data">
                    <dt>Källtitel</dt><dd><?= esc_html($source['title']) ?></dd>
                    <dt>Kategori</dt><dd><?= esc_html($source['category'] ?: 'Saknas') ?></dd>
                    <dt>Bilmodell</dt><dd><?= esc_html(trim($item['brand'] . ' ' . $item['model']) ?: 'Ej verifierad') ?></dd>
                    <dt>Årsmodell</dt><dd><?= esc_html($item['years'] ?: 'Ej verifierad') ?></dd>
                    <dt>Först hittad</dt><dd><?= esc_html(self::when((int) $item['first_seen'])) ?></dd>
                    <dt>Senast avläst</dt><dd><?= esc_html(self::when((int) $item['last_seen'])) ?></dd>
                </dl>
            </div>
            <?php if ($source['specs'] || !empty($copy['extracted_specs'])) { ?>
                <h4>Specifikationer och belägg</h4>
                <dl class="mk-data">
                    <?php foreach (Studio::source($item)['specs'] as $key => $value) {
                        $ref = (int) ($copy['spec_sources'][$key] ?? 0);
                        $link = $ref ? Source::asset($work['refs'][$ref - 1] ?? '') : ''; ?>
                        <dt><?= esc_html($key) ?></dt><dd><?= esc_html($value) ?><?php if ($link) { ?> · <a target="_blank" rel="noreferrer noopener" href="<?= esc_url($link) ?>">Bild <?= $ref ?> ↗</a><?php } elseif (!empty($work['manual_specs']) || ($copy['route'] ?? '') === 'editorial') { ?> · Granskningsunderlag<?php } ?></dd>
                    <?php } ?>
                </dl>
            <?php } else { ?><p>Inga entydiga tekniska värden hittades i sidtexten. Kontrollera bildmaterialet nedan.</p><?php } ?>
            <?php foreach (['gallery' => 'Originalfoton', 'spec_images' => 'Specifikationer och passform', 'detail_images' => 'Detaljbilder'] as $key => $label) {
                if (empty($source[$key])) { continue; } ?>
                <details class="mk-group"><summary><?= esc_html($label) ?> (<?= count($source[$key]) ?>)</summary>
                    <div class="mk-sources">
                        <?php foreach ($source[$key] as $i => $url) {
                            if (Source::asset($url) !== $url) { continue; } ?>
                            <a href="<?= esc_url($url) ?>" rel="noreferrer noopener" target="_blank">
                                <?php if ($i < 8) { ?><img src="<?= esc_url($url) ?>" width="120" height="100" alt="" referrerpolicy="no-referrer" loading="lazy"><?php } ?>
                                <span>Bild <?= $i + 1 ?> ↗</span>
                            </a>
                        <?php } ?>
                    </div>
                </details>
            <?php } ?>
            <details class="mk-group"><summary>Källtext och versionsnummer</summary>
                <p class="mk-pre"><?= esc_html($source['text']) ?></p><code><?= esc_html($item['source_hash']) ?></code>
            </details>
            <?php if ($item['previous']) { ?>
                <details class="mk-group" <?= $item['state'] === 'changed' ? 'open' : '' ?>><summary>Vad har ändrats hos MEKEDE?</summary>
                    <?php foreach (['title' => 'Titel', 'brand' => 'Märke', 'model' => 'Bilmodell', 'years' => 'Årsmodell', 'category' => 'Kategori', 'specs' => 'Specifikationer', 'text' => 'Källtext', 'gallery' => 'Originalfoton', 'spec_images' => 'Faktabilder', 'detail_images' => 'Detaljbilder'] as $key => $label) {
                        $old = $item['previous'][$key] ?? '';
                        $new = $source[$key] ?? '';
                        if ($old === $new) { continue; } ?>
                        <h4><?= esc_html($label) ?></h4>
                        <div class="mk-pair"><del><strong>Tidigare</strong><br><?= esc_html(is_array($old) ? Store::json($old) : $old) ?></del><ins><strong>Nytt</strong><br><?= esc_html(is_array($new) ? Store::json($new) : $new) ?></ins></div>
                    <?php } ?>
                </details>
            <?php } ?>
            <?php if (!$paused) { self::action('single', 'Läs om källan', 'secondary', $item, ['url' => $source['url']]); } ?>
        </section>
        <details class="mk-panel mk-details"><summary>Produkthistorik</summary><?php require __DIR__ . '/events.php'; ?></details>
    </div>
    <aside class="mk-stack">
        <?php if ($related) { ?>
        <details class="mk-panel mk-details" open>
            <summary>Liknande i butiken (<?= count($related) ?>)</summary>
            <p>Träffar på märke och modell i redan publicerade titlar. Jämför innan du skapar en ny produkt. Ingen koppling görs automatiskt.</p>
            <ul><?php foreach ($related as $relatedId => $relatedTitle) { ?>
                <li><a href="<?= esc_url(get_edit_post_link($relatedId, 'raw')) ?>" target="_blank" rel="noopener noreferrer">#<?= $relatedId ?> · <?= esc_html($relatedTitle) ?> ↗</a></li>
            <?php } ?></ul>
        </details>
        <?php } ?>
        <?php if ($warnings) { ?>
        <section class="mk-panel mk-pad mk-caution">
            <h3>Kontrollera underlaget</h3><ul><?php foreach ($warnings as $warning) { ?><li><?= esc_html($warning) ?></li><?php } ?></ul>
        </section>
        <?php } ?>
        <?php if ($activeDraft && !$proposed) { ?>
        <section class="mk-panel mk-pad">
            <h3>Pris & lager</h3><p>Ange vad som gäller för exakt den konfiguration du tänker sälja.</p>
            <?php self::start('commercial', $item, $hash, 'mk-track'); ?>
            <div class="mk-pair">
                <label class="mk-field"><span>Ordinarie pris, DKK</span><input type="text" name="price" inputmode="decimal" autocomplete="off" required maxlength="11" value="<?= esc_attr(str_replace('.', ',', $woo['price'])) ?>" placeholder="Ej angivet"></label>
                <label class="mk-field"><span>Lagersaldo, st</span><input type="number" name="stock" inputmode="numeric" min="0" max="99999999" required value="<?= esc_attr((string) ($woo['stock'] ?? '')) ?>" placeholder="Okänt"></label>
            </div>
            <?php self::submit('Spara pris och lager', 'secondary'); ?></form>
        </section>
        <?php } ?>
        <?php if (!$locked && $canEdit && !$proposed) { ?>
        <section class="mk-panel mk-pad">
            <h3>Modellkoppling</h3>
            <p>En sida blir ett enkelt utkast. Ange AZOM-serie bara när du känner till motsvarigheten.</p>
            <?php self::start('mapping', $item, '', 'mk-track');
            self::select('kind', 'Produkttyp', ['player' => 'Bilspelare', 'accessory' => 'Tillbehör'], $item['kind'], 'Välj produkttyp'); ?>
            <label class="mk-field"><span>AZOM-serie</span><input type="text" maxlength="40" name="series" autocomplete="off" value="<?= esc_attr($item['series']) ?>" placeholder="Ej kopplad"></label>
            <?php self::select('category_id', 'Butikskategori', [0 => 'Automatisk'] + Settings::categories(), $item['category_id']);
            self::submit('Spara koppling', 'secondary'); ?></form>
        </section>
        <?php if (!$paused && $item['state'] !== 'ignored') { ?>
        <section class="mk-panel mk-pad">
            <h3><?= $wc ? 'Nytt förslag' : 'Skapa utkast' ?></h3>
            <p><?= $wc ? 'Du får jämföra innan du ändrar WooCommerce. En ny körning kan kosta på nytt.' : 'Utkastet är dolt i butiken. Priset och saldot lämnas tomma.' ?></p>
            <?php if ($settings['ai']) {
                $codexImages = $settings['generate'] && $settings['image_auth'] === 'codex';
                $reservation = Budget::quote($settings);
                self::start('prepare', $item, Settings::snapshot($settings)); ?>
                <?php if ($photoLinks) { self::select('photo', 'Första originalfoto', array_map(static fn($v) => 'Bild ' . ($v + 1), array_keys($photoLinks)), Studio::preferred($photoLinks)); } ?>
                <?php if ($reservation) { ?><p>Reserverar upp till <?= esc_html(self::usd($reservation, 4)) ?> för API-anrop.</p><?php } ?>
                <?php if ($settings['text_auth'] !== 'api') { ?><p>Ett textjobb med <?= $settings['text_auth'] === 'codex' ? 'Codex' : 'ChatGPT' ?>.</p><?php } ?>
                <?php if ($codexImages) { ?><p class="mk-hint">Om det finns ett användbart originalfoto tillkommer ett bildförsök med Codex. Du väljer huvudbild vid granskningen.</p><?php } ?>
                <?php self::submit($wc ? 'Skapa nytt AI-förslag' : 'Skapa AI-utkast', 'primary', $item['kind'] === 'unknown'); ?></form>
                <?php if ($wc && $settings['generate'] && !empty($work['photos']) && $item['state'] !== 'changed') {
                    self::start('image', $item, Settings::snapshot($settings)); ?>
                    <div class="mk-choices"><?php foreach ($work['photos'] as $i => $picture) { ?>
                        <label><img width="80" height="80" loading="lazy" src="<?= esc_url(wp_get_attachment_image_url($picture, 'thumbnail')) ?>" alt=""><span><input type="radio" name="photo" value="<?= (int) $i ?>" <?= checked($i, 0, false) ?>>Foto <?= $i + 1 ?></span></label>
                    <?php } ?></div>
                    <p class="mk-hint"><?= $codexImages ? 'Ett bildförsök med Codex. Jämför förslaget med originalet innan du byter huvudbild.'
                        : 'Bildjobbet reserverar upp till ' . esc_html(self::usd(Budget::imageQuote($settings), 4)) . '.' ?></p>
                    <?php self::submit('Föreslå en ny huvudbild', 'secondary'); ?></form>
                <?php } ?>
            <?php } else { ?><p class="mk-hint">AI är avstängd. Du kan ändå skapa ett redigerbart mallutkast med originalbilder.</p><?php } ?>
            <?php self::action('template', $wc ? 'Föreslå ny malltext' : 'Skapa kostnadsfritt mallutkast', 'secondary', $item); ?>
        </section>
        <?php } ?>
        <?php if (!$wc) { self::action('park', $item['state'] === 'ignored' ? 'Återför till katalogen' : 'Parkera produkten', 'secondary', $item); } ?>
        <?php } ?>
        <?php if ($activeDraft && !$proposed) { ?>
        <section class="mk-panel mk-pad">
            <h3>Granskning för publicering</h3>
            <dl class="mk-data">
                <dt>Konfiguration</dt><dd lang="da"><?= esc_html($woo['configuration'] ?: '–') ?></dd>
                <dt>Pris</dt><dd><?= $woo['price'] !== '' ? esc_html(str_replace('.', ',', $woo['price']) . ' DKK') : 'Ej angivet' ?></dd>
                <dt>Lager</dt><dd><?= isset($woo['stock']) ? (int) $woo['stock'] . ' st' : 'Ej angivet' ?></dd>
            </dl>
            <?php if ($item['kind'] === 'player' && empty($woo['configuration']) && $canShow) { ?>
                <a href="#mk-editor" data-configure>Välj konfiguration i textredigeraren</a>
            <?php } ?>
            <?php if ($issues) { ?><ul class="mk-blockers"><?php foreach ($issues as $issue) { ?><li><?= esc_html($issue) ?></li><?php } ?></ul><?php } ?>
            <?php if (!$canPublish) { self::alert('Butiken är låst till utkast. Ingen produkt kan publiceras från studion nu.'); }
            elseif (!$issues && $admin && current_user_can('publish_products')) {
                if ($hero) { ?>
                    <figure class="mk-compare"><img width="220" height="160" src="<?= esc_url($hero) ?>" alt="">
                        <figcaption>Huvudbild som ska publiceras</figcaption></figure>
                <?php }
                self::start('publish', $item, $hash);
                self::check('fit', 'Jag har kontrollerat rätt system, kontakt och årsmodell.', false, true);
                self::check('images', 'Vald huvudbild och galleri visar rätt produkt utan missvisande detaljer.', false, true);
                self::check('facts', 'Dansk text, SEO, specifikationer och eventuell dubblett är kontrollerade.', false, true);
                self::check('consent', 'Jag godkänner pris och lager och vill publicera den här versionen nu.', false, true);
                self::submit('Godkänn och publicera'); ?></form>
            <?php } elseif (!$issues) { self::alert('En administratör med rätt att publicera produkter behöver slutföra granskningen.'); } ?>
        </section>
        <?php } ?>
    </aside>
</div>
