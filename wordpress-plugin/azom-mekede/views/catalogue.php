<?php
declare(strict_types=1);

namespace Azom\Mekede;

use Throwable;

defined('ABSPATH') || exit;

global $wpdb;
$pricing = self::$tab === 'pricing';
$drafts = self::$tab === 'drafts' || $pricing;
$filters = Admin::filters($query + ['kind' => $drafts || isset($query['state']) || !empty($query['mine']) ? '' : 'player']);
$saved = Workbench::saved();
$planToken = $pricing && is_string($query['plan'] ?? null) ? $query['plan'] : '';
$page = min(100000, max(1, (int) ($query['pg'] ?? 1)));
$size = 24;
$selection = Store::selection($filters);
$n = Store::browse($selection, $size, 0, true);
$pages = max(1, (int) ceil($n / $size));
$page = min($pages, $page);
$rows = Store::browse($selection, $size, ($page - 1) * $size);
$shared = $pricing ? [] : Store::sharedTitles($rows);
$signals = $drafts && !$pricing && $rows ? Workbench::signals(array_column($rows, 'id')) : [];
$table = Store::table('items');
$brands = Store::brands();
$categories = $wpdb->get_col("SELECT DISTINCT category FROM $table WHERE category<>'' ORDER BY category");
$context = array_diff_key($filters, ['wc' => true]) + ['pg' => $page];
$base = ['tab' => self::$tab] + $context;
$metrics = [
    ['player', 'Bilspelare', 'kind', 'car'],
    ['accessory', 'Tillbehör', 'kind', 'admin-tools'],
    ['review', 'Att granska', 'state', 'visibility'],
    ['changed', 'Ändrade källor', 'state', 'update'],
];
if (!$drafts && is_string($query['compare_ids'] ?? null) && $query['compare_ids'] !== '') {
    try {
        $comparison = Workbench::compare($query['compare_ids']);
        require __DIR__ . '/compare.php';
    } catch (Throwable $e) {
        self::alert(Worker::message($e), 'warning');
    }
}
?>
<?php if (!$drafts) { ?>
<div class="mk-metrics">
    <?php foreach ($metrics as [$value, $label, $key, $icon]) { ?>
        <a class="mk-metric" href="<?= self::link([$key => $value]) ?>">
            <span class="mk-symbol"><span class="dashicons dashicons-<?= esc_attr($icon) ?>" aria-hidden="true"></span></span>
            <span><?= esc_html($label) ?><strong data-mk="<?= esc_attr('counts.' . $value) ?>"><?= esc_html(number_format((int) $counts[$value], 0, ',', ' ')) ?></strong></span>
        </a>
    <?php } ?>
</div>
<?php } ?>
<?php if (!$drafts && $counts['unknown'] && $filters['kind'] !== 'unknown') { ?>
    <div class="mk-info"><span>Osorterade källor ligger utanför automatiken. Kontrollera produkttypen före import.</span>
        <a href="<?= self::link(['kind' => 'unknown']) ?>">Granska osorterade (<?= (int) $counts['unknown'] ?>) →</a></div>
<?php } ?>
<?php if ($progress['open']) { ?>
    <div class="mk-progress">
        <div class="mk-split"><strong><?= $paused ? 'Pausad inventering' : 'Inventerar MEKEDE' ?></strong><a href="<?= self::link(['tab' => 'queue']) ?>">Visa kön →</a></div>
        <progress aria-label="Behandlade källsidor" data-scan value="<?= (int) ($progress['completed'] + $progress['errors']) ?>" max="<?= (int) ($progress['indexes'] + $progress['products']) ?>"></progress>
        <span><span data-mk="scan.completed"><?= (int) $progress['completed'] ?></span> sidor avlästa · <span data-mk="scan.open"><?= (int) $progress['open'] ?></span> kvar just nu. Fler sidor kan tillkomma.</span>
    </div>
<?php } ?>
<section class="mk-panel mk-list" id="mk-catalogue">
    <div class="mk-split mk-listhead">
        <div><h2><?= $pricing ? 'Pris & lager' : ($drafts ? 'Utkast & granskning' : 'Leverantörskatalog') ?> <span class="mk-count"><?= (int) $n ?></span></h2>
        <p><?= $pricing ? 'Ändra flera utkast i två steg. Granska först och bekräfta sedan. Inga produkter publiceras.'
            : ($drafts ? 'Se vad som saknas i utkasten. Öppna en produkt för fullständig kontroll.'
            : 'En rad per källsida. Välj bilspelare först eller öppna tillbehören separat.') ?></p></div>
        <div class="mk-actions">
        <?php if ($rows && !$planToken) { ?>
            <a class="mk-result-link" href="#mk-results"><?= $pricing ? 'Till tabellen' : 'Till träffarna' ?> ↓</a>
        <?php } ?>
        <?php if ($drafts && !$planToken) { ?>
            <a class="mk-button mk-secondary" href="<?= self::link(['tab' => $pricing ? 'drafts' : 'pricing'] + $context) ?>"><?= $pricing ? 'Granska utkast' : 'Redigera pris & lager' ?></a>
        <?php } ?>
        <?php if ($n && !$drafts) { ?>
            <a class="mk-button mk-secondary" href="<?= self::link(['photos' => $filters['photos'] ? '' : '1'] + $base) ?>">
                <span class="dashicons dashicons-format-gallery" aria-hidden="true"></span>
                <?= $filters['photos'] ? 'Dölj källbilder' : 'Visa bilder från MEKEDE' ?>
            </a>
        <?php } ?>
        <?php if ($n && !$planToken && !$pricing) {
            self::start('export');
            self::hidden($context, 'context');
            self::submit('Exportera CSV', 'secondary');
            echo '</form>';
        } ?>
        </div>
    </div>
    <?php if ($counts['total'] && !$planToken) { ?>
        <nav class="mk-quick" aria-label="Snabburval">
            <a href="<?= self::link(['mine' => $filters['mine'] ? '' : '1', 'pg' => 1] + $base) ?>" <?= $filters['mine'] ? 'aria-current="true"' : '' ?>>
                <span aria-hidden="true" class="dashicons dashicons-star-<?= $filters['mine'] ? 'filled' : 'empty' ?>"></span>Min lista (<?= count($saved) ?>)</a>
            <?php foreach ($drafts ? Workbench::NEEDS : ['variants' => 'Flera varianter', 'fit' => 'Osäker passform',
                'unmapped' => 'Saknar serie', 'recent' => 'Senaste veckan'] as $value => $label) {
                    $key = $drafts ? 'need' : 'focus';
                    $current = $filters[$key] === $value; ?>
                <a href="<?= self::link([$key => $current ? '' : $value, 'pg' => 1] + $base) ?>" <?= $current ? 'aria-current="true"' : '' ?>><?= esc_html($label) ?></a>
            <?php } ?>
        </nav>
        <?php $extraFilters = count(array_filter([
            $filters['brand'], $filters['category'], $filters['focus'], $filters['state'], $filters['sort'],
            $filters['kind'] !== ($drafts ? '' : 'player') ? 'kind' : '',
        ])); ?>
        <form class="mk-filters" method="get" action="<?= esc_url(admin_url('admin.php')) ?>" id="mk-search">
            <?php self::hidden(['page' => MENU, 'tab' => self::$tab, 'photos' => $filters['photos'], 'mine' => $filters['mine'], 'need' => $filters['need']]); ?>
            <label class="mk-field mk-search"><span><?= $drafts ? 'Sök i utkasten' : 'Sök i katalogen' ?> <kbd>/</kbd></span><input type="search" autocomplete="off" aria-keyshortcuts="/" name="q" value="<?= esc_attr($filters['q']) ?>" placeholder="<?= $drafts ? 'Titel, SKU eller #MEKEDE-ID' : 'BMW E87 eller #3480' ?>" maxlength="190"></label>
            <label class="mk-field"><span>Årsmodell</span><input type="text" name="year" inputmode="numeric" pattern="(19|20)[0-9]{2}" title="Ange år med fyra siffror" value="<?= esc_attr($filters['year']) ?>" placeholder="T.ex. 2008" maxlength="4"></label>
            <?php
            self::select('kind', 'Produkttyp', self::KINDS, $filters['kind'], 'Alla typer');
            self::select('brand', 'Bilmärke', array_combine($brands, $brands), $filters['brand'], 'Alla märken');
            self::select('state', 'Status', Store::STATES, $filters['state'], 'Alla statusar');
            self::select('category', 'Källkategori', array_combine($categories, $categories), $filters['category'], 'Alla kategorier');
            self::select('focus', 'Urval', $drafts ? array_diff_key(Workbench::FOCUS, ['refine' => true]) : Workbench::FOCUS, $filters['focus'], 'Alla produkter');
            self::select('sort', 'Sortering', ['' => 'Nyast först', 'oldest' => 'Äldst först', 'vehicle' => 'Märke och modell', 'changed' => 'Senast ändrad', 'title' => 'Namn A–Ö'], $filters['sort']);
            ?>
            <div class="mk-filter-actions">
                <?php self::submit('Filtrera', 'secondary'); ?>
                <button type="button" class="mk-filter-toggle" aria-expanded="false" aria-controls="mk-search" hidden>Fler filter<?= $extraFilters ? ' (' . $extraFilters . ')' : '' ?></button>
                <a class="mk-reset" href="<?= self::link(['tab' => self::$tab]) ?>">Rensa</a>
            </div>
        </form>
        <?php if ($filters['year'] !== '') { ?>
            <p class="mk-query-note"><?= $filters['year'] === '0' ? 'Skriv årsmodellen med fyra siffror.' : 'Träffar i avlästa årsintervall. Kontrollera alltid bilens originalsystem och kontakter.' ?></p>
        <?php } ?>
    <?php } ?>
    <div id="mk-results" tabindex="-1">
    <?php if ($filters['focus'] === 'refine') { ?>
        <div class="mk-sheet-intro">
            <h3>Ny tolkning av sparade titlar</h3>
            <p>Granska skillnaderna för nya, orörda spelare. Aktuella värden står först. Det föreslagna värdet visas under varje ändrat fält. Ingen ny hämtning behövs och inga WooCommerce-produkter ändras.</p>
        </div>
    <?php } ?>
    <?php if ($pricing && ($planToken || $rows)) {
        require __DIR__ . '/pricing.php';
    } elseif (!$rows) { ?>
        <div class="mk-empty">
            <span class="dashicons dashicons-<?= $drafts ? 'edit-page' : 'search' ?>" aria-hidden="true"></span>
            <?php if (!$counts['total']) { ?>
                <h3><?= $active ? 'De första produkterna är på väg' : 'Hämta sortimentet från MEKEDE' ?></h3>
                <p>Inventeringen samlar länkar, passform och specifikationer. Du väljer sedan vilka produkter som ska bli utkast.</p>
                <?php if (!$active && !$paused) { self::action('scan', 'Starta inventering', 'primary'); } ?>
            <?php } elseif ($drafts && !$counts['linked']) { ?>
                <h3>Inga utkast ännu</h3><p>Välj en spelare i katalogen och öppna dess underlag för att börja.</p>
                <a class="mk-button mk-primary" href="<?= self::link(['kind' => 'player']) ?>">Visa spelare</a>
            <?php } else { ?>
                <h3>Inga produkter matchar filtren</h3><p>Prova ett kortare modellnamn eller rensa dina val.</p>
                <a class="mk-button mk-secondary" href="<?= self::link(['tab' => self::$tab]) ?>">Visa alla</a>
            <?php } ?>
        </div>
    <?php } else {
        if (!$drafts) {
            self::start('bulk', [], '', 'mk-bulk');
            self::hidden(['settings_pin' => Settings::snapshot($settings)]);
            self::hidden($context, 'context'); ?>
            <div class="mk-selection">
                <label class="mk-check"><input type="checkbox" data-all><span data-selection>Markera sidan</span></label>
                <select aria-label="Åtgärd för markerade produkter" name="mode">
                    <?php if ($admin && $filters['focus'] === 'refine') { ?><option value="refine">Uppdatera passform</option><?php } ?>
                    <option value="template">Skapa mallutkast</option>
                    <option value="compare">Jämför källsidor</option>
                    <?php if ($settings['ai']) { ?><option value="ai">Förbered AI-utkast</option><?php } ?>
                    <option value="save">Spara i min lista</option>
                    <option value="drop">Ta bort från min lista</option>
                    <option value="series">Ange AZOM-serie</option>
                    <option value="park">Parkera valda</option>
                </select>
                <label class="mk-field mk-series"><span>Verifierad serie</span><input name="group_series" maxlength="40" type="text" autocomplete="off"></label>
                <?php if ($admin && $filters['focus'] === 'refine') { self::check('fit_checked', 'Jag har granskat ändringarna'); } ?>
                <?php self::submit('Utför', 'small'); ?>
                <span class="mk-hint" data-batch-cost="<?= $settings['ai'] ? (int) Budget::quote($settings) : 0 ?>"
                      data-batch-capacity="<?= $settings['ai'] ? (int) Workbench::capacity($settings) : 0 ?>"
                      data-batch-text="<?= $settings['text_auth'] !== 'api' ? '1' : '0' ?>"
                      data-batch-image="<?= AI::usesCodexImage($settings) ? '1' : '0' ?>" role="status"><?php
                    if ($settings['ai']) {
                        $charges = [];
                        if ($settings['text_auth'] !== 'api') { $charges[] = 'ett textjobb'; }
                        if ($settings['generate'] && $settings['image_auth'] === 'codex') { $charges[] = 'ett bildförsök med Codex'; }
                        if ($amount = Budget::quote($settings)) { $charges[] = self::usd($amount, 4) . ' för API'; }
                        echo 'Per AI-utkast reserveras upp till ' . esc_html(implode(' och ', $charges)) . '.';
                    } else { echo 'Mallutkast använder inga AI-anrop.'; }
                ?></span>
            </div>
        <?php } ?>
        <div class="mk-scroll">
            <table class="mk-table mk-products">
                <caption class="screen-reader-text">MEKEDE-produkter, sida <?= (int) $page ?></caption>
                <thead><tr>
                    <?php if (!$drafts) { ?><th scope="col" class="mk-cell-check"><span class="screen-reader-text">Val</span></th><?php } ?>
                    <th scope="col">Produkt</th><th scope="col">Passform</th><th scope="col">AZOM-serie</th>
                    <th scope="col">Status</th><th scope="col"><?= $drafts ? 'WooCommerce' : 'Avläst' ?></th><th scope="col"><span class="screen-reader-text">Granska produkt</span></th>
                </tr></thead>
                <tbody>
                <?php foreach ($rows as $row) {
                    $url = self::link(['item' => (int) $row['id']] + $base);
                    $group = $shared[mb_strtolower($row['title'])] ?? null;
                    $selectable = !$row['wc_id'] && !in_array($row['state'], ['ignored', 'queued'], true)
                        && $row['kind'] === ($filters['kind'] === 'accessory' ? 'accessory' : 'player');
                    $vehicle = trim($row['brand'] . ' ' . $row['model']);
                    $refLabel = self::KINDS[$row['kind']] . ' #' . $row['external_id'] . ' · ' . $row['title'];
                    $savedHere = in_array((int) $row['id'], $saved, true);
                    $openLabel = $row['wc_id'] ? 'Granska' : 'Öppna';
                    $photo = $row['wc_id'] ? get_post_thumbnail_id((int) $row['wc_id']) : 0;
                    $thumb = $photo ? wp_get_attachment_image_url($photo, 'thumbnail') : ($row['preview'] ?? '');
                    ?>
                    <tr>
                        <?php if (!$drafts) { ?><td class="mk-cell-check">
                            <input type="checkbox" name="rows[<?= (int) $row['id'] ?>]" value="<?= (int) $row['revision'] ?>" aria-label="<?= esc_attr('Välj ' . $refLabel) ?>" data-row data-eligible="<?= $selectable ? '1' : '0' ?>" data-saved="<?= $savedHere ? '1' : '0' ?>" data-mapped="<?= $row['series'] !== '' ? '1' : '0' ?>" <?= disabled(!$selectable, true, false) ?>>
                        </td><?php } ?>
                        <th scope="row"><a class="mk-name" href="<?= $url ?>">
                            <?php if ($thumb) { ?><img src="<?= esc_url($thumb) ?>" width="48" height="48" referrerpolicy="no-referrer" loading="lazy" decoding="async" alt=""><?php } else { ?>
                                <span class="mk-tile" aria-hidden="true"><span class="dashicons dashicons-<?= $row['kind'] === 'player' ? 'desktop' : ($row['kind'] === 'accessory' ? 'admin-tools' : 'category') ?>"></span></span>
                            <?php } ?>
                            <span><?= esc_html($drafts ? get_the_title((int) $row['wc_id']) : $row['title']) ?>
                                <small><?php if ($savedHere) { ?><span class="mk-star"><span class="dashicons dashicons-star-filled" aria-hidden="true"></span><span class="screen-reader-text">I min lista · </span></span><?php } ?>#<?= esc_html($row['external_id']) ?> · <?= esc_html(self::KINDS[$row['kind']]) ?><?= $row['category'] ? ' · ' . esc_html($row['category']) : '' ?></small>
                            </span>
                        </a>
                        <?php if ($group) {
                            $otherKind = $row['kind'] === 'player' && $group['accessories'] ? 'Även som tillbehör'
                                : ($row['kind'] === 'accessory' && $group['players'] ? 'Även som spelare' : '');
                            $compare = self::link(['item' => (int) $row['id'], 'compare' => '1'] + $base); ?>
                            <a class="mk-compare-link" href="<?= $compare ?>#mk-compare"
                               aria-label="<?= esc_attr('Jämför ' . $group['pages'] . ' sidor för ' . $refLabel) ?>">
                                <?= $otherKind ? esc_html($otherKind) . ' · ' : '' ?>Jämför <?= (int) $group['pages'] ?> sidor</a>
                        <?php } ?></th>
                        <td data-label="Passform"><?= esc_html($vehicle ?: 'Ej verifierad') ?><small><?= esc_html($row['years']) ?></small>
                            <?php if (isset($selection['_updates'][$row['id']])) {
                                $proposal = $selection['_updates'][$row['id']];
                                foreach (['brand' => 'Märke', 'model' => 'Modell', 'years' => 'År'] as $name => $label) {
                                    if ($row[$name] === $proposal[$name]) { continue; } ?>
                                    <small><strong><?= esc_html($label) ?> → <?= esc_html($proposal[$name] ?: 'Ej verifierad') ?></strong></small>
                                <?php }
                            } ?>
                        </td>
                        <td data-label="AZOM-serie"><?= $row['series'] ? esc_html($row['series']) : '<span class="mk-muted">Ej kopplad</span>' ?></td>
                        <td data-label="Status"><?php self::state($row['state']);
                            if (!empty($signals[$row['id']])) { ?>
                                <ul class="mk-needs">
                                    <?php foreach ($signals[$row['id']] as $need) {
                                        $target = match ($need) {
                                            'price', 'stock' => in_array($row['state'], ['draft', 'review'], true)
                                                && !in_array('proposal', $signals[$row['id']], true)
                                                    ? self::link(['tab' => 'pricing', 'q' => '#' . $row['external_id'], 'kind' => '']) : $url,
                                            'configuration' => $url . '#mk-editor',
                                            'cover' => $url . '#mk-cover',
                                            default => $url,
                                        }; ?>
                                        <li><a href="<?= $target ?>"><?= esc_html(Workbench::NEEDS[$need]) ?></a></li>
                                    <?php } ?>
                                </ul>
                            <?php } ?></td>
                        <td data-label="<?= $drafts ? 'WooCommerce' : 'Avläst' ?>"><?php if ($drafts) { ?>
                            <a href="<?= esc_url(get_edit_post_link((int) $row['wc_id'], 'raw')) ?>">#<?= (int) $row['wc_id'] ?></a>
                        <?php } else { echo esc_html(wp_date('Y-m-d', (int) $row['last_seen'])); } ?></td>
                        <td><a class="mk-open" aria-label="<?= esc_attr($openLabel . ' ' . $refLabel) ?>" href="<?= $url ?>"><?= $openLabel ?> <span aria-hidden="true">→</span></a></td>
                    </tr>
                <?php } ?>
                </tbody>
            </table>
        </div>
        <?php if (!$drafts) { echo '</form>'; } ?>
    <?php }
    if ($rows && !$planToken) { ?>
        <nav class="mk-paging" aria-label="Bläddra i sortimentet">
            <span>Visar <?= ($page - 1) * $size + 1 ?>–<?= min($page * $size, $n) ?> av <?= (int) $n ?></span>
            <?php if ($page > 1) { ?><a href="<?= self::link(['pg' => $page - 1] + $base) ?>">← Föregående</a><?php } ?>
            <span>Sida <?= (int) $page ?> av <?= (int) $pages ?></span>
            <?php if ($page < $pages) { ?><a href="<?= self::link(['pg' => $page + 1] + $base) ?>">Nästa →</a><?php } ?>
        </nav>
    <?php } ?>
    </div>
</section>
<?php if (!$drafts) { ?>
    <details class="mk-panel mk-details"><summary>Hämta en enskild produkt via länk</summary>
        <?php self::start('single', [], '', 'mk-line'); ?>
        <label class="mk-field"><span>Produktlänk från MEKEDE</span><input type="url" name="url" required autocomplete="off" spellcheck="false" maxlength="1024" placeholder="https://www.mekede.com/…"></label>
        <?php self::submit('Hämta underlag', 'secondary'); ?></form>
    </details>
<?php } ?>
