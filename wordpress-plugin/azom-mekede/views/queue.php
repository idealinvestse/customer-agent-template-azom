<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

global $wpdb;
$jobs = Store::table('jobs');
$ledger = Store::table('ledger');
$taskNames = ['index' => 'Kategori', 'product' => 'Produktsida', 'photo' => 'Originalfoto',
    'copy' => 'Dansk text', 'image' => 'Studiobild', 'image_wait' => 'Väntar på bild från Codex',
    'draft' => 'WooCommerce-utkast'];
$jobsOpen = $wpdb->get_results("SELECT id,task,status,item_id,attempts,due,error,payload FROM $jobs WHERE status IN ('waiting','running') ORDER BY status='running' DESC,priority,due,id LIMIT 12", ARRAY_A);
$jobsFailed = $wpdb->get_results("SELECT id,task,status,item_id,attempts,due,error,payload FROM $jobs WHERE status='error' ORDER BY finished DESC LIMIT 40", ARRAY_A);
$billing = $wpdb->get_results("SELECT * FROM $ledger ORDER BY id DESC LIMIT 40", ARRAY_A);
$events = Store::events();
$usage = Budget::usage();
$billState = ['reserved' => 'Reserverad', 'complete' => 'Klar', 'uncertain' => 'Osäker kostnad', 'rejected' => 'Nekad'];
$next = wp_next_scheduled(DAILY);
?>
<div class="mk-split mk-intro"><div><h2>Kö & historik</h2><p>Här ser du nästa hämtning, avbrott och vad som faktiskt har sparats.</p></div>
    <div class="mk-actions">
        <a class="mk-button mk-secondary" href="<?= self::link(['tab' => 'queue']) ?>">Uppdatera</a>
        <?php if ($admin) {
            if (!$paused) { self::action('run', 'Kör nästa jobb', 'secondary'); }
            self::action($paused ? 'resume' : 'pause', $paused ? 'Fortsätt kön' : 'Pausa kön', 'primary');
        } ?>
    </div>
</div>
<?php if ($batches = Worker::batches()) { ?>
    <section class="mk-panel mk-pad">
        <h3>Pågående grupper med AI-utkast</h3>
        <p>Du kan stoppa återstående produkter i en grupp. Färdig text sparas och redan beställda bilder hämtas klart.</p>
        <?php foreach ($batches as $batchId => $waiting) { ?>
            <div class="mk-split mk-group">
                <strong>Grupp <?= esc_html(substr((string) $batchId, 0, 8)) ?> · <?= (int) $waiting ?> väntande</strong>
                <?php if ($admin) {
                    self::start('stop_batch', [], $batchId);
                    self::submit('Stoppa återstående i gruppen', 'secondary');
                    echo '</form>';
                } ?>
            </div>
        <?php } ?>
    </section>
<?php } ?>
<div class="mk-columns">
    <section class="mk-panel mk-pad">
        <div class="mk-split"><h3>Inventering</h3><span class="mk-chip"><?= $progress['open'] ? ($paused ? 'Pausad' : 'Pågår') : (!$progress['id'] ? 'Ej startad' : ($progress['errors'] ? 'Delvis klar' : 'Avslutad')) ?></span></div>
        <p>En inventering kan hitta fler sidor efter hand. Ett fel raderar aldrig tidigare produkter.</p>
        <progress aria-label="Kontrollerade sidor" data-scan value="<?= (int) ($progress['completed'] + $progress['errors']) ?>" max="<?= (int) max(1, $progress['indexes'] + $progress['products']) ?>"></progress>
        <dl class="mk-data">
            <dt>Starttid</dt><dd><?= esc_html(self::when((int) $progress['started'])) ?></dd>
            <?php foreach (['indexes' => 'Kategorisidor', 'products' => 'Produktsidor', 'completed' => 'Avlästa', 'errors' => 'Misslyckade', 'open' => 'Kvar att läsa'] as $key => $label) { ?>
                <dt><?= esc_html($label) ?></dt><dd data-mk="scan.<?= esc_attr($key) ?>"><?= (int) $progress[$key] ?></dd>
            <?php } ?>
            <dt>Nästa dagliga sökning</dt><dd><?= $next ? esc_html(self::when((int) $next)) : 'Avstängd' ?></dd>
        </dl>
        <?php if (!$progress['open'] && !$paused) { self::action('scan', 'Inventera hela katalogen igen'); } ?>
    </section>
    <section class="mk-panel mk-pad">
        <div class="mk-split"><h3>Bearbetning</h3><span class="mk-chip"><?= $paused ? 'Pausad' : ($active ? 'Aktiv' : 'I vila') ?></span></div>
        <dl class="mk-data">
            <?php foreach (['waiting' => 'Väntar', 'running' => 'Pågår', 'done' => 'Klara jobb', 'error' => 'Jobb med fel'] as $key => $label) { ?>
                <dt><?= esc_html($label) ?></dt><dd data-mk="queue.<?= esc_attr($key) ?>"><?= (int) $queue[$key] ?></dd>
            <?php } ?>
            <dt>Senaste körning</dt><dd><?= esc_html(self::when((int) get_option('azmk_last_tick', 0))) ?></dd>
            <dt>AI-produkter i dag</dt><dd><?= $usage['today'] ?> av <?= (int) $settings['per_day'] ?></dd>
            <dt>Textjobb med ChatGPT i månaden</dt><dd><?= $usage['chat_calls'] ?> av <?= (int) $settings['chat_limit'] ?></dd>
            <?php if ($settings['image_auth'] === 'codex' || $usage['codex_images']) { ?>
                <dt>Bildförsök med Codex i dag</dt><dd><?= (int) $usage['codex_images_today'] ?> av <?= (int) $settings['codex_image_day'] ?></dd>
                <dt>Bildförsök med Codex i månaden</dt><dd><?= (int) $usage['codex_images'] ?> av <?= (int) $settings['codex_image_limit'] ?></dd>
            <?php } ?>
            <dt>Månadens API-kostnad</dt><dd><?= esc_html(self::usd($usage['spent'], 4)) ?></dd>
            <dt>Reserverat i kostnaden</dt><dd><?= esc_html(self::usd($usage['held'], 4)) ?></dd>
        </dl>
        <p class="mk-hint">WP-Cron behöver trafik eller en systemkörning. Vid långa väntetider kan administratören köra nästa jobb här.</p>
        <?php if ($admin && get_option('azmk_ai_stop', '')) { self::action('reset_ai', 'Återställ AI-stopp efter kontroll'); } ?>
    </section>
</div>
<?php if (!wp_next_scheduled(HOOK)) { self::alert('Minutjobbet saknas i WP-Cron. Spara inställningarna för att lägga upp det igen.', 'warning'); } ?>
<?php foreach ([[$jobsFailed, 'Fel att följa upp', false], [$jobsOpen, 'Nästa jobb', true]] as [$rows, $name, $open]) {
    if (!$rows) { continue; } ?>
    <section class="mk-panel">
        <div class="mk-listhead"><h3><?= esc_html($name) ?></h3><p><?= $open ? 'De första tolv jobben i körordning.' : 'Senaste 40 fel. Bara läsningar från MEKEDE kan köras om här. Starta eventuella AI-omförsök på produkten.' ?></p></div>
        <div class="mk-scroll"><table class="mk-table">
            <thead><tr><th>Jobb</th><th>Underlag</th><th>Försök</th><th><?= $open ? 'Tidigast' : 'Orsak' ?></th><th>Åtgärd</th></tr></thead>
            <tbody><?php foreach ($rows as $job) {
                $payload = Store::unpack($job['payload']);
                $url = Source::canonical($payload['url'] ?? '');
                ?>
                <tr><td><?= esc_html($taskNames[$job['task']] ?? 'Övrigt') ?></td>
                <td><?php if ($url) { ?><a href="<?= esc_url($url) ?>" target="_blank" rel="noopener noreferrer"><?= esc_html(rawurldecode((string) wp_parse_url($url, PHP_URL_PATH))) ?> ↗</a>
                <?php } else { ?>Produkt <?= (int) $job['item_id'] ?><?php } ?></td>
                <td><?= (int) $job['attempts'] ?></td><td><?= esc_html($open ? self::when((int) $job['due']) : $job['error']) ?></td>
                <td><?php if ($job['item_id']) { ?><a href="<?= self::link(['item' => $job['item_id']]) ?>">Öppna →</a>
                <?php } elseif (!$open) { self::action('retry', 'Försök igen', 'small', [], ['job' => $job['id']]); } else { echo $job['status'] === 'running' ? 'Pågår' : 'Väntar'; } ?></td></tr>
            <?php } ?></tbody>
        </table></div>
    </section>
<?php } ?>
<section class="mk-panel">
    <div class="mk-listhead"><h3>Kostnadsjournal</h3><p>Senaste 40 anrop. Osäker kostnad ligger kvar som reserverad. Verifiera den hos OpenAI före nästa försök.</p></div>
    <p class="mk-zero">Codex och Windows-hjälpen delar månadsgränsen för textjobb. Varje försök att skapa en bild med Codex räknas separat mot bildgränserna, även vid fel. OpenAI beräknar kontots förbrukning separat. <a target="_blank" rel="noopener noreferrer" href="https://chatgpt.com/settings/usage">Visa kvoten hos ChatGPT ↗</a></p>
    <?php if (!$billing) { ?><p class="mk-zero">Inga AI-anrop har registrerats.</p><?php } else { ?>
    <div class="mk-scroll"><table class="mk-table">
        <thead><tr><th>Tid</th><th>Produkt</th><th>Modell</th><th>Utfall</th><th>Tjänst eller reservation</th><th>Räknat mot taket</th></tr></thead>
        <tbody><?php foreach ($billing as $line) { ?>
            <tr><td><?= esc_html(self::when((int) $line['created'])) ?></td><td><a href="<?= self::link(['item' => $line['item_id']]) ?>">#<?= (int) $line['item_id'] ?></a></td><td><?= esc_html($line['model']) ?></td><td><?= esc_html($billState[$line['state']] ?? '') ?></td>
                <?php if ($line['task'] === 'codex_image') { ?><td>Codex</td><td>1 bildförsök</td><?php }
                elseif (in_array($line['task'], AI::PLAN_ROUTES, true)) { ?><td><?= $line['task'] === 'codex' ? 'Codex' : 'ChatGPT' ?></td><td>1 textjobb</td><?php }
                else { ?><td><?= esc_html(self::usd((int) $line['reserved'], 6)) ?></td><td><?= esc_html(self::usd((int) $line['charged'], 6)) ?></td><?php } ?></tr>
        <?php } ?></tbody>
    </table></div>
    <?php } ?>
</section>
<section class="mk-panel mk-pad">
    <h3>Senaste händelser</h3>
    <?php require __DIR__ . '/events.php'; ?>
</section>
