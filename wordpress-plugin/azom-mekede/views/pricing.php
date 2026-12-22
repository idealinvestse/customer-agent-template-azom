<?php
declare(strict_types=1);

namespace Azom\Mekede;

use Throwable;

defined('ABSPATH') || exit;

$review = [];
$revise = is_string($query['revise'] ?? null) ? $query['revise'] : '';
$money = static fn(string $v) => $v === '' ? 'Ej angivet' : str_replace('.', ',', $v) . ' DKK';
if ($planToken || $revise) {
    try {
        $review = Pricing::plan($planToken ?: $revise, $planToken === '');
    } catch (Throwable $e) {
        self::alert(Worker::message($e), 'warning');
        if ($planToken) { ?>
            <div class="mk-pad"><a class="mk-button mk-secondary" href="<?= self::link($base) ?>">Till aktuella priser</a></div>
            <?php return;
        }
    }
}
if ($planToken) { ?>
    <div class="mk-sheet-intro">
        <span class="mk-kicker">Steg 2 av 2 · Gäller till <?= esc_html(wp_date('Y-m-d H:i T', $review['until'])) ?></span>
        <h3>Kontrollera <?= count($review['rows']) === 1 ? 'utkastet' : count($review['rows']) . ' utkast' ?></h3>
        <p>Kontrollera vilken konfiguration priset gäller. Ändrade utkast hoppas över när du sparar. Noll i saldo betyder att varan är slut.</p>
    </div>
    <div class="mk-scroll">
        <table class="mk-table mk-products mk-sheet">
            <caption class="screen-reader-text">Ändringar i utkast, ordinarie pris i DKK och saldo i stycken</caption>
            <thead><tr><th scope="col">Produkt</th><th scope="col">Ordinarie pris</th><th scope="col">Lagersaldo</th></tr></thead>
            <tbody>
            <?php foreach ($review['rows'] as $id => $row) {
                $difference = $row['before_price'] !== '' && (float) $row['before_price'] > 0
                    ? (((float) $row['price'] / (float) $row['before_price']) - 1) * 100 : null; ?>
                <tr><th scope="row"><strong><?= esc_html($row['title']) ?></strong>
                    <small>MEKEDE #<?= esc_html($row['external']) ?> · Woo #<?= (int) $row['wc'] ?></small>
                    <small><?= esc_html($row['configuration'] ?: 'Ingen konfiguration angiven') ?></small></th>
                    <td data-label="Ordinarie pris"><?= esc_html($money($row['before_price'])) ?> → <strong><?= esc_html($money($row['price'])) ?></strong>
                        <?php if ($difference !== null && abs($difference) >= 25) { ?>
                            <small class="mk-attention">Kontrollera prisändringen (<?= $difference > 0 ? '+' : '' ?><?= esc_html(number_format($difference, 1, ',', ' ')) ?> %)</small>
                        <?php } ?></td>
                    <td data-label="Lagersaldo"><?= esc_html((string) ($row['before_stock'] ?? 'Ej angivet')) ?> → <strong><?= (int) $row['stock'] ?> st</strong>
                        <?php if (!$row['stock']) { ?><small class="mk-attention">Slut i lager</small><?php } ?></td>
                </tr>
            <?php } ?>
            </tbody>
        </table>
    </div>
    <div class="mk-price-confirm">
    <?php self::start('price_apply', [], $planToken);
    self::hidden($context, 'context');
    self::check('consent', 'Jag har kontrollerat pris och saldo för de här utkasten.', false, true); ?>
    <div class="mk-actions">
        <?php self::submit('Spara på ' . count($review['rows']) . ' utkast'); ?>
    </div>
    </form>
    <div class="mk-actions">
        <?php foreach (['price_revise' => 'Ändra urvalet', 'price_cancel' => 'Avbryt'] as $action => $label) {
            self::start($action, [], $planToken);
            self::hidden($context, 'context');
            self::submit($label, 'secondary');
            echo '</form>';
        } ?>
    </div>
    </div>
<?php return;
}
$available = 0;
?>
<?php if ($receipt = Pricing::receipt()) {
    $states = ['saved' => 'Sparad', 'skipped' => 'Hoppades över', 'pending' => 'Ej påbörjad', 'check' => 'Kontrollera utkastet'];
    $uncertain = array_intersect(['pending', 'check'], array_column($receipt['rows'], 'state')); ?>
    <details class="mk-details mk-receipt" <?= $uncertain ? 'open' : '' ?>>
        <summary>Senaste priskvittot · <?= esc_html(self::when($receipt['at'])) ?></summary>
        <p>Visas för dig i sex timmar. Beloppen är de granskade värdena. Kontrollera aktuella värden på utkastet om arbetet avbröts.</p>
        <ul><?php foreach ($receipt['rows'] as $id => $entry) { ?>
            <li><a href="<?= self::link(['item' => $id, 'tab' => 'pricing']) ?>">MEKEDE #<?= esc_html($entry['external']) ?></a>
                · <?= esc_html($money($entry['before_price'])) ?> → <?= esc_html($money($entry['price'])) ?>
                · <?= esc_html((string) ($entry['before_stock'] ?? 'Ej angivet')) ?> → <?= (int) $entry['stock'] ?> st
                · <strong><?= esc_html($states[$entry['state']]) ?></strong></li>
        <?php } ?></ul>
    </details>
<?php } ?>
<div class="mk-sheet-intro">
    <span class="mk-kicker">Steg 1 av 2 · DKK</span>
    <h3>Ange pris och lagersaldo</h3>
    <p>Välj rader på den här sidan. Lämna osäkra uppgifter tomma och avmarkera raden. Skriv 0 i saldo om produkten är slut.</p>
    <details class="mk-paste" data-paste hidden>
        <summary>Klistra in från Excel eller hämta en CSV-mall</summary>
        <p>Använd tre kolumner i ordningen MEKEDE-ID, pris och saldo. Tabbar och semikolon fungerar. Alla ID:n måste matcha redigerbara rader på den här sidan.</p>
        <label class="mk-field"><span>MEKEDE-ID · Pris i DKK · Saldo</span>
            <textarea rows="4" data-paste-rows maxlength="4096" autocomplete="off" spellcheck="false" placeholder="3480;2495,00;4"></textarea></label>
        <div class="mk-actions">
            <button type="button" class="mk-button mk-secondary" data-paste-apply>Fyll i tabellen</button>
            <button type="button" class="mk-button mk-secondary" data-paste-file>Hämta CSV för sidan</button>
        </div>
        <div role="status" data-paste-status></div>
    </details>
</div>
<?php self::start('price_preview', [], '', 'mk-prices mk-track');
self::hidden($context, 'context'); ?>
<div class="mk-scroll">
    <table class="mk-table mk-products mk-sheet">
        <caption class="screen-reader-text">Välj utkast, ange ordinarie pris i DKK och lagersaldo</caption>
        <thead><tr><th class="mk-cell-check" scope="col"><span class="screen-reader-text">Urval</span></th>
            <th scope="col">Produkt</th><th scope="col">Konfiguration</th><th scope="col">Pris i DKK</th><th scope="col">Saldo i st</th></tr></thead>
        <tbody>
        <?php foreach ($rows as $row) {
            $id = (int) $row['id'];
            $external = $row['external_id'];
            $target = self::link(['item' => $id] + $base);
            $woo = null;
            $error = '';
            try {
                $woo = Pricing::read(Store::one($id, (int) $row['revision']));
            } catch (Throwable $e) {
                $error = Worker::message($e);
            }
            $previous = $review['rows'][$id] ?? null;
            $restore = $woo && $previous && $previous['revision'] === (int) $row['revision'] && hash_equals($woo['hash'], $previous['hash']);
            if ($woo) { $available++; } ?>
            <tr <?= $woo ? 'data-price-id="' . esc_attr($external) . '"' : '' ?>>
                <td class="mk-cell-check">
                    <?php if ($woo) { ?>
                        <input type="checkbox" name="selected[<?= $id ?>]" value="<?= (int) $row['revision'] ?>" data-price-check
                            aria-label="<?= esc_attr('Välj MEKEDE #' . $external) ?>" <?= checked($restore, true, false) ?>>
                        <?php self::hidden(['hash' => $woo['hash']], 'prices[' . $id . ']'); ?>
                    <?php } ?>
                </td>
                <th scope="row"><a href="<?= $target ?>"><strong><?= esc_html($woo['title'] ?? $row['title']) ?></strong></a>
                    <small>MEKEDE #<?= esc_html($external) ?> · Woo #<?= (int) $row['wc_id'] ?></small>
                    <?php if ($previous && !$restore) { ?><small class="mk-attention">Utkastet har ändrats. Ange nya värden igen.</small><?php } ?>
                </th>
                <?php if ($woo) {
                    $price = $restore ? $previous['price'] : $woo['price'];
                    $stock = $restore ? $previous['stock'] : $woo['stock']; ?>
                    <td data-label="Konfiguration"><?= esc_html($woo['configuration'] ?: 'Ej angiven') ?></td>
                    <td><label class="mk-field"><span>Pris i DKK <span class="screen-reader-text">för #<?= esc_html($external) ?></span></span>
                        <input type="text" name="prices[<?= $id ?>][price]" data-price inputmode="decimal" maxlength="11" autocomplete="off"
                            value="<?= esc_attr(str_replace('.', ',', $price)) ?>" placeholder="Ej angivet"></label></td>
                    <td><label class="mk-field"><span>Saldo i st <span class="screen-reader-text">för #<?= esc_html($external) ?></span></span>
                        <input type="text" name="prices[<?= $id ?>][stock]" data-stock inputmode="numeric" maxlength="8" autocomplete="off"
                            value="<?= esc_attr((string) $stock) ?>" placeholder="Ej angivet"></label></td>
                <?php } else { ?>
                    <td colspan="3"><span class="mk-muted"><?= esc_html($error) ?></span> <a href="<?= $target ?>">Granska →</a></td>
                <?php } ?>
            </tr>
        <?php } ?>
        </tbody>
    </table>
</div>
<div class="mk-actions mk-price-bar">
    <span data-price-count role="status"><?= $available ?> redigerbara utkast på sidan</span>
    <?php self::submit('Förhandsgranska ändringar', 'primary', !$available); ?>
</div>
</form>
