<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;
$usage = Budget::usage();
$terms = [0 => 'Matcha butikens kategori automatiskt'] + Settings::categories();
$rules = [];
foreach ($settings['rules'] as $pattern => $series) {
    $rules[] = $pattern . ' = ' . $series;
}
$quote = Budget::quote($settings);
$remaining = max(0, $settings['limit'] - $usage['spent']);
?>
<div class="mk-split mk-intro"><div><h2>Inställningar</h2><p>Bestäm takten och vad som får lämna butiken. Du godkänner alltid varje publicering.</p></div></div>
<?php require __DIR__ . '/connection.php'; ?>
<?php self::start('settings', [], Settings::snapshot($settings), 'mk-settings mk-track'); ?>
<div class="mk-columns">
    <div class="mk-stack">
        <section class="mk-panel mk-pad">
            <h3 id="mk-text">Text och bildtolkning</h3>
            <p>Textmodellen läser produktfakta och upp till fyra bilder. Inga kund- eller orderuppgifter behövs.</p>
            <?php
            $methods = $hasCodex ? ['codex' => 'ChatGPT via Codex'] : [];
            if (!$hasCodex && $service === 'codex') {
                $methods['codex'] = 'Personligt konto utan åtkomst';
            }
            $methods += ['api' => 'OpenAI med API-nyckel', 'chatgpt' => $hasCodex ? 'ChatGPT via Windows-hjälpen' : 'ChatGPT med OAuth'];
            self::select('text_auth', 'Texttjänst', $methods, $service); ?>
            <div class="mk-auth-panel" data-auth-panel="chatgpt">
                <?php if ($available) {
                    self::select('chat_profile', 'ChatGPT-konto', array_map(static fn($v) => $v['label'], $available), $choice, 'Välj konto');
                    foreach ($available as $accountKey => $account) { ?>
                        <div data-chat-model="<?= esc_attr($accountKey) ?>">
                            <?php self::select('chat_models[' . $accountKey . ']', 'Kontots modell',
                                $account['models'], $accountKey === $settings['chat_profile'] ? $settings['chat_model'] : '', 'Välj modell'); ?>
                        </div>
                    <?php }
                } else { ?><p><a href="<?= $hasCodex ? '#mk-helper' : '#mk-chatgpt' ?>">Anslut först med inloggningshjälpen</a> för att välja modell.</p><?php } ?>
                <p class="mk-hint">Välj en modell med stöd för bilder och strukturerade svar. Samtal via ChatGPT använder kontots kvot. Om den tar slut stannar automatiken.</p>
            </div>
            <?php
            $apiPanel = static function (string $setting, string $task, string $label) use ($settings): void {
                $constant = defined($setting === 'text' ? 'AZOM_MEKEDE_TEXT_KEY' : 'AZOM_MEKEDE_IMAGE_KEY');
                $ready = Settings::configured($setting);
                ?>
                <div class="mk-group" <?= $setting === 'text' ? 'data-auth-panel="api"' : 'data-when="image-api"' ?>>
                    <div class="mk-split"><h4><?= esc_html($label) ?></h4>
                        <span class="mk-chip"><?= $ready ? ($constant ? 'Styrs av servern' : 'Nyckel sparad') : 'Ingen egen nyckel' ?></span>
                    </div>
                    <div class="mk-pair">
                        <?php self::select($setting . '_model', 'Modell', AI::models()[$task], $settings[$setting . '_model']); ?>
                        <?php if (!$constant) { ?>
                        <label class="mk-field"><span><?= $setting === 'text' ? 'API-nyckel' : 'API-nyckel för bild' ?></span>
                            <input type="password" name="<?= esc_attr($setting) ?>_key" autocomplete="new-password" spellcheck="false" maxlength="512" placeholder="<?= $ready ? 'Lämna tomt för att behålla…' : 'sk-…' ?>">
                        </label>
                        <?php } ?>
                    </div>
                    <?php if (!$constant && !empty(get_option('azmk_sealed', [])[$setting])) { self::check('forget_' . $setting, 'Radera den sparade nyckeln för ' . ($setting === 'text' ? 'text' : 'bild')); } ?>
                    <?php if ($setting === 'image') { ?>
                        <p data-auth-panel="api" class="mk-hint">Du kan använda texttjänstens API-nyckel även för bilder. En separat bildnyckel har företräde.</p>
                        <p data-when="plan-text" class="mk-hint">Den här bildtjänsten kräver en separat bildnyckel och en månadsbudget i USD.</p>
                    <?php } ?>
                    <p class="mk-hint">Använd en separat projektnyckel. Sparade nycklar krypteras på servern. En sparad nyckel har inte automatiskt verifierats.</p>
                </div>
            <?php };
            $apiPanel('text', 'copy', 'OpenAI API för text');
            if ($hasCodex) { ?>
                <div class="mk-auth-panel" data-when="codex" id="mk-codex-model">
                    <input type="hidden" name="codex_profile" value="<?= $signedIn ? esc_attr($codex['profile']) : '' ?>">
                    <p data-device-missing <?= $signedIn ? 'hidden' : '' ?>><a href="#mk-codex">Anslut med Codex</a> för att välja modell.</p>
                    <div data-device-models <?= $signedIn ? '' : 'hidden' ?>>
                        <?php self::select('codex_model', 'Modell för Codex', $signedIn ? $codex['models'] : [],
                            $sameProfile ? $settings['codex_model'] : '', 'Välj modell'); ?>
                    </div>
                    <p class="mk-hint">Modellen används för de uppgifter du ger Codex. Om kvoten tar slut stoppas automatiken. Ingen reservnyckel används.</p>
                </div>
            <?php } ?>
        </section>
        <section class="mk-panel mk-pad" id="mk-images">
            <h3>Huvudbilder</h3>
            <p>Välj ett originalfoto som underlag. Du jämför förslaget med originalet och väljer själv vilken bild som får publiceras.</p>
            <?php
            if ($hasCodex || $imageService === 'codex') {
                self::select('image_auth', 'Bildtjänst', [
                    'codex' => $hasCodex ? 'Codex via ChatGPT' : 'Personligt konto utan åtkomst',
                    'api' => 'OpenAI med API-nyckel',
                ], $imageService);
            } else {
                self::hidden(['image_auth' => 'api']);
            }
            self::check('generate', 'Skapa en ny huvudbild från ett originalfoto', !$unavailable && $settings['generate']);
            if ($hasCodex) { ?>
                <div data-when="image-codex" class="mk-cover-plan">
                    <h4>Codex via ChatGPT</h4>
                    <p>Codex använder sitt inbyggda bildverktyg och din ChatGPT-kvot. Ett nytt försök räknas även om bilden inte blir klar.</p>
                    <p class="mk-hint" data-when="only-image"><a href="#mk-codex-model">Välj modell för Codex</a> ovan för att kunna skapa bilder.</p>
                    <div class="mk-pair">
                        <label class="mk-field"><span>Bildförsök per dag</span><input name="codex_image_day" type="number" inputmode="numeric" min="0" max="250" value="<?= (int) $settings['codex_image_day'] ?>" required></label>
                        <label class="mk-field"><span>Bildförsök per månad</span><input name="codex_image_limit" type="number" inputmode="numeric" min="0" max="50000" value="<?= (int) $settings['codex_image_limit'] ?>" required></label>
                    </div>
                    <p class="mk-hint">Ange båda gränserna. Noll stoppar bildjobben. I dag har <?= (int) $usage['codex_images_today'] ?> försök registrerats och denna månad <?= (int) $usage['codex_images'] ?>.</p>
                </div>
            <?php }
            $apiPanel('image', 'image', 'OpenAI API för bilder'); ?>
            <p data-when="originals" class="mk-hint">Nya bildförslag är avstängda. Utkasten använder bara originalfoton.</p>
        </section>
        <section class="mk-panel mk-pad">
            <h3>Hämtning och utkast</h3>
            <p class="mk-note mk-info" role="status" data-permission-change hidden>AI och automatik har avmarkerats i formuläret. Kontrollera gränserna och slå på de funktioner du vill använda innan du sparar.</p>
            <?php
            self::check('daily', 'Leta efter nya modeller varje dag', $settings['daily']);
            self::check('ai', 'Tillåt AI-anrop inom mina gränser', !$unavailable && $settings['ai']);
            self::check('auto', 'Förbered spelare med status Ny automatiskt inom mina gränser', !$unavailable && $settings['auto']); ?>
            <p class="mk-hint">Urvalet omfattar även äldre rader med status Ny om du inte väljer en starttid. Tillbehör och osorterade källor kräver ett eget val. Kön skriver aldrig över en befintlig produkt.</p>
            <fieldset class="mk-scope">
                <legend>Vilka spelare får förberedas?</legend>
                <?php self::hidden(['scope_present' => '1']);
                self::check('auto_future', 'Bara modeller som upptäcks efter ' . ($settings['auto_after']
                    ? self::when((int) $settings['auto_after']) : 'att du sparat inställningarna'), (bool) $settings['auto_after']);
                self::check('auto_mapped', 'Kräv en kopplad AZOM-serie', $settings['auto_mapped']);
                self::check('auto_fit', 'Kräv avläst märke, modell och år', $settings['auto_fit']);
                self::select('auto_scope', 'Bilmärken', ['all' => 'Alla märken', 'selected' => 'Endast markerade märken'],
                    $settings['auto_brands'] ? 'selected' : 'all');
                $availableBrands = array_unique(array_merge(Store::brands(), $settings['auto_brands']));
                sort($availableBrands, SORT_NATURAL | SORT_FLAG_CASE); ?>
                <div data-brands>
                    <div class="mk-brand-set">
                    <?php foreach ($availableBrands as $brand) { ?>
                        <label class="mk-check"><input type="checkbox" name="auto_brands[]" value="<?= esc_attr($brand) ?>" <?= checked(in_array($brand, $settings['auto_brands'], true), true, false) ?>><span><?= esc_html($brand) ?></span></label>
                    <?php } ?>
                    <?php if (!$availableBrands) { ?><p>Hämta katalogen för att välja märken.</p><?php } ?>
                    </div>
                </div>
            </fieldset>
            <label class="mk-field"><span>Antal originalfoton per utkast</span><input name="gallery" type="number" inputmode="numeric" min="1" max="12" value="<?= (int) $settings['gallery'] ?>" required></label>
        </section>
        <section class="mk-panel mk-pad">
            <h3>Modellkopplingar & kategorier</h3>
            <p>En koppling per rad, i formatet <code>källmodell = AZOM-serie</code>. Bara hela ord i leverantörens titel eller kategori matchas. Om flera regler säger olika lämnas serien tom. Ett manuellt val på en enskild produkt har företräde.</p>
            <label class="mk-field"><span>Dina kopplingar</span><textarea rows="5" spellcheck="false" name="rules" placeholder="Källmodell = Egen serie"><?= esc_textarea(implode("\n", $rules)) ?></textarea></label>
            <div class="mk-impact">
                <button type="button" class="mk-button mk-secondary" data-preview-rules="<?= esc_attr(wp_create_nonce('azmk_preview')) ?>" hidden>Prova regler och urval</button>
                <p class="mk-hint">Testa mot hela katalogen utan att spara, starta jobb eller göra AI-anrop.</p>
                <div data-rule-output role="status" aria-live="polite"></div>
            </div>
            <div class="mk-pair">
                <?php self::select('player_cat', 'Kategori för spelare', $terms, $settings['player_cat']);
                self::select('accessory_cat', 'Kategori för tillbehör', $terms, $settings['accessory_cat']); ?>
            </div>
            <p class="mk-hint">Automatisk matchning söker efter Afspillere eller Tilbehør och lägger till en befintlig märkeskategori om den hittas.</p>
            <p><a href="<?= self::link(['kind' => 'player', 'focus' => 'refine']) ?>">Granska ny tolkning av äldre titlar →</a></p>
        </section>
    </div>
    <aside class="mk-stack">
        <section class="mk-panel mk-pad mk-budget">
            <h3>Gränser för AI</h3>
            <p>Välj hur många nya produkter som får bearbetas varje dag. Noll stoppar tjänsten.</p>
            <label class="mk-field"><span>Produkter per dag</span><input name="per_day" type="number" inputmode="numeric" min="0" max="250" value="<?= (int) $settings['per_day'] ?>" required></label>
            <label class="mk-field" data-when="api"><span>API per månad, USD</span><input name="limit" type="text" inputmode="decimal" autocomplete="off" maxlength="8" value="<?= esc_attr(number_format($settings['limit'] / 1000000, 2, ',', '')) ?>" required></label>
            <div data-when="plan-text" class="mk-auth-panel">
                <label class="mk-field"><span><?= $hasCodex ? 'Textjobb med ChatGPT per månad' : 'ChatGPT-anrop per månad' ?></span><input name="chat_limit" type="number" inputmode="numeric" min="0" max="50000" value="<?= (int) $settings['chat_limit'] ?>" required></label>
                <p class="mk-hint">Text och bildtolkning för en produkt räknas som ett jobb.<?= $hasCodex ? ' Codex och Windows-hjälpen delar den här gränsen.' : '' ?></p>
            </div>
            <?php if ($hasCodex) { ?>
                <p data-when="image-codex" class="mk-hint"><a href="#mk-images">Ange bildgränser under Huvudbilder</a>. OpenAI räknar förbrukningen separat utifrån modell och arbetsmängd.</p>
            <?php } ?>
            <div class="mk-group">
                <h4>Användning och sparade gränser</h4>
                <dl class="mk-data">
                    <dt>Produkter i dag</dt><dd><?= $usage['today'] ?> av <?= (int) $settings['per_day'] ?></dd>
                    <dt>Textjobb med ChatGPT i månaden</dt><dd><?= $usage['chat_calls'] ?> av <?= (int) $settings['chat_limit'] ?></dd>
                    <?php if ($hasCodex || $usage['codex_images']) { ?>
                        <dt>Bildförsök i dag</dt><dd><?= (int) $usage['codex_images_today'] ?> av <?= (int) $settings['codex_image_day'] ?></dd>
                        <dt>Bildförsök i månaden</dt><dd><?= (int) $usage['codex_images'] ?> av <?= (int) $settings['codex_image_limit'] ?></dd>
                    <?php } ?>
                </dl>
            </div>
            <div class="mk-group" <?= !$usage['spent'] ? 'data-when="api"' : '' ?>>
                <h4>API-kostnad den här månaden</h4>
                <p class="mk-total"><?= esc_html(self::usd($usage['spent'], 4)) ?></p>
                <progress aria-label="Använd månadsbudget" value="<?= min($usage['spent'], $settings['limit']) ?>" max="<?= max(1, $settings['limit']) ?>"></progress>
                <dl class="mk-data">
                    <dt>Kvar</dt><dd><?= esc_html(self::usd($remaining, 4)) ?></dd>
                    <dt>Varav reserverat i förbrukningen</dt><dd><?= esc_html(self::usd($usage['held'], 4)) ?></dd>
                    <dt>Reservation per produkt</dt><dd><?= esc_html(self::usd($quote, 4)) ?></dd>
                </dl>
                <p class="mk-hint">Gäller sparade modellval. Beloppen är uppskattningar inklusive osäkra anrop. Sätt även en gräns hos leverantören.</p>
            </div>
        </section>
        <section class="mk-panel mk-pad">
            <h3>Publicering</h3>
            <?php if ($settings['draft_only']) { ?>
                <p>Endast utkast. Du kan granska och förbereda produkter utan att någon publiceringsknapp blir aktiv.</p>
            <?php } else {
                self::check('lock_publication', 'Lås åter till endast utkast');
            } ?>
            <p class="mk-hint">Inställningarna påverkar enbart produkter från den här importen.</p>
        </section>
        <div class="mk-save"><?php self::submit('Spara inställningar'); ?></div>
    </aside>
</div>
</form>
<?php if ($settings['draft_only'] && !(defined('AZOM_MEKEDE_DRAFT_ONLY') && AZOM_MEKEDE_DRAFT_ONLY)) { ?>
<details class="mk-panel mk-details"><summary>Tillåt manuell publicering senare</summary>
    <p>Byt läge först när butiken är redo för försäljning. Den här åtgärden publicerar inga varor.</p>
    <?php self::start('unlock', [], Settings::snapshot($settings)); self::check('consent', 'Jag vill kunna godkänna och publicera en produkt i taget.', false, true);
    self::submit('Tillåt enskild publicering', 'secondary'); ?></form>
</details>
<?php } ?>
