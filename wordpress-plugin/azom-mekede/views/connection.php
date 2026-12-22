<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

$profiles = Connection::profiles();
$available = array_filter($profiles, static fn($profile) => $profile['connected']);
$choice = isset($available[$settings['chat_profile']]) ? $settings['chat_profile'] : '';
$service = $settings['text_auth'];
$imageService = $settings['image_auth'];
$codexImages = $settings['generate'] && $imageService === 'codex';
$codex = Codex::panel();
$hasCodex = $codex['state'] !== 'hidden';
$signedIn = $codex['state'] === 'connected';
$sameProfile = $signedIn && $settings['codex_profile'] === $codex['profile'];
$unavailable = ($service === 'chatgpt' && !isset($available[$choice]['models'][$settings['chat_model']]))
    || (($service === 'codex' || $codexImages) && (!$sameProfile || !isset($codex['models'][$settings['codex_model']])));
$connected = isset($_GET['connected']) && is_string($_GET['connected']) ? sanitize_key($_GET['connected']) : '';
?>
<section class="mk-panel mk-pad mk-connect" id="mk-chatgpt" data-connect="<?= esc_attr(wp_create_nonce('azmk_connect')) ?>">
    <?php if ($unavailable && $settings['ai']) {
        self::alert('Det sparade kontot eller modellvalet är inte tillgängligt för dig. Om du sparar nu stängs AI av. Välj ett eget konto och en modell för att aktivera igen.', 'warning');
    } ?>
    <?php if ($hasCodex) { ?>
    <div id="mk-codex" data-codex="<?= esc_attr(wp_create_nonce('azmk_codex')) ?>" data-state="<?= esc_attr($codex['state']) ?>">
        <div class="mk-split">
            <h3>ChatGPT via Codex</h3>
            <span class="mk-chip" data-device-status><?= match ($codex['state']) {
                'connected' => 'Ansluten', 'pending' => 'Väntar på inloggning', 'reauth' => 'Logga in igen',
                'offline' => 'Servern svarar inte', default => 'Inte ansluten',
            } ?></span>
        </div>
        <p>Med din ChatGPT-inloggning kan Codex skriva dansk produkttext och SEO, tolka bilder och skapa förslag till huvudbilder. Du behöver ingen API-nyckel när du väljer Codex för båda tjänsterna.</p>
        <p data-device-image-blocked class="mk-note mk-warning" <?= empty($codex['imageBlocked']) ? 'hidden' : '' ?>>Det här kontot saknar stöd för bildgenerering i Codex. Du kan använda text och bildtolkning och behålla originalfotona.</p>
        <?php if ($codex['state'] === 'offline') { ?>
            <p class="mk-note mk-warning">Produktstudion kan inte nå Codex just nu. Ladda om sidan för att försöka igen.</p>
        <?php } else { ?>
            <div class="mk-actions" data-device-login <?= $signedIn ? 'hidden' : '' ?>>
                <button class="mk-button mk-primary" type="button" data-device="start" aria-controls="mk-device-box"><?= $codex['state'] === 'pending' ? 'Skapa en ny kod' : 'Anslut med Codex' ?></button>
                <span class="mk-hint">Du får en engångskod som du anger hos OpenAI.</span>
            </div>
            <div class="mk-handoff" id="mk-device-box" hidden>
                <div class="mk-pair-code">
                    <strong>1. Kopiera din engångskod</strong>
                    <div class="mk-actions">
                        <code data-device-code></code>
                        <button class="mk-button mk-small" type="button" data-device-copy>Kopiera kod</button>
                    </div>
                    <small>Gäller i <span data-device-time></span>. Dela aldrig koden med någon.</small>
                </div>
                <div>
                    <strong>2. Godkänn hos OpenAI</strong>
                    <p>Ange koden på <strong>auth.openai.com</strong>. Kom sedan tillbaka till den här fliken.</p>
                    <div class="mk-actions">
                        <a class="mk-button mk-primary" data-device-link target="_blank" rel="noopener noreferrer" href="https://auth.openai.com/codex/device">Öppna OpenAI i ny flik ↗</a>
                        <button class="mk-button mk-secondary" type="button" data-device="cancel">Avbryt</button>
                    </div>
                </div>
            </div>
            <div class="mk-account" data-device-account <?= $signedIn ? '' : 'hidden' ?>>
                <strong data-device-label><?= $signedIn ? esc_html($codex['label']) : '' ?></strong>
                <p data-device-advice><?= $signedIn && !$codex['models'] ? 'Inga modeller är tillgängliga. Prova att uppdatera modellistan.' : 'Välj modell och ange dina gränser. Du aktiverar nya huvudbilder separat.' ?></p>
                <div class="mk-actions">
                    <button class="mk-button mk-primary" type="button" data-device-choose <?= !$signedIn || !$codex['models'] ? 'hidden' : '' ?>>Välj Codex för text och bild</button>
                    <button class="mk-button mk-small" type="button" data-device="refresh">Uppdatera modeller</button>
                    <button class="mk-button mk-small" type="button" data-device="disconnect">Koppla från Codex</button>
                </div>
            </div>
            <div role="status" aria-live="polite" aria-atomic="true" data-device-message class="<?= $codex['state'] === 'pending' ? 'mk-note mk-info' : '' ?>"><?= $codex['state'] === 'pending' ? 'En inloggning pågår. Skapar du en ny kod slutar den tidigare att gälla.' : '' ?></div>
            <noscript><p>Aktivera JavaScript för att ansluta med Codex.</p></noscript>
            <p class="mk-hint">Inloggningen startar inga AI-jobb. Om OpenAI ber om det, aktivera enhetsinloggning under Säkerhet i ChatGPT.</p>
        <?php } ?>
    </div>
    <details class="mk-group" id="mk-helper" <?= $service === 'chatgpt' || isset($available[$connected]) ? 'open' : '' ?>>
        <summary>Alternativ för Windows · AZOM ChatGPT</summary>
    <?php } ?>
    <div class="mk-split">
        <h3><?= $hasCodex ? 'ChatGPT med inloggningshjälpen' : 'ChatGPT' ?></h3>
        <span class="mk-chip"><?= match (count($available)) {
            0 => 'Inget anslutet konto', 1 => '1 anslutet konto', default => count($available) . ' anslutna konton',
        } ?></span>
    </div>
    <?php if (isset($available[$connected])) { ?>
        <div class="mk-note mk-info" role="status">Kontot <?= esc_html($available[$connected]['label']) ?> är anslutet.
            Välj <a href="#mk-text"><?= $hasCodex ? 'ChatGPT via Windows-hjälpen' : 'ChatGPT med OAuth' ?></a>, konto, modell och gränser. Aktivera AI först när du vill börja använda kontot.</div>
    <?php } ?>
    <p>Logga in med ditt ChatGPT-konto för att skriva dansk produkttext, tolka bilder och skapa SEO. Du loggar fortfarande in i WordPress som vanligt.</p>
    <div class="mk-account-list">
        <?php foreach ($profiles as $key => $account) { ?>
            <div class="mk-account">
                <div class="mk-split">
                    <strong><?= esc_html($account['label']) ?></strong>
                    <span class="mk-chip"><?= !$account['connected'] ? ($account['expired'] ? 'Anslut igen' : 'Frånkopplad')
                        : ($key === $settings['chat_profile'] && $service === 'chatgpt' ? 'Valt konto' : 'Ansluten') ?></span>
                </div>
                <div class="mk-actions">
                    <?php if ($account['connected']) { ?>
                        <button class="mk-button mk-small" type="button" data-pair="reload" data-account="<?= esc_attr($key) ?>">Uppdatera modeller</button>
                    <?php } ?>
                    <button class="mk-button mk-small" type="button" data-pair="begin" data-oai-siwc-button data-account="<?= esc_attr($key) ?>">Återanslut</button>
                    <?php if ($account['connected'] || $account['expired']) { ?>
                        <button class="mk-button mk-small" type="button" data-pair="disconnect" data-account="<?= esc_attr($key) ?>">Koppla från</button>
                    <?php } ?>
                </div>
            </div>
        <?php } ?>
    </div>
    <?php if (Pairing::supported()) { ?>
        <ol class="mk-instructions">
            <li>Öppna inloggningshjälpen <strong>AZOM ChatGPT</strong> på din egen dator.</li>
            <li>Skapa en engångskod här och klistra in den i hjälpen. Logga in hos OpenAI.</li>
            <li>Bekräfta det maskerade kontot här. Välj sedan modell och gränser och spara.</li>
        </ol>
        <button type="button" data-oai-siwc-button data-pair="begin" class="mk-button mk-primary"><?= $profiles ? 'Anslut ett annat ChatGPT-konto' : 'Fortsätt med ChatGPT' ?></button>
        <div class="mk-handoff" data-pair-box hidden>
            <div class="mk-pair-code" data-code-box hidden>
                <span>Engångskod för AZOM ChatGPT</span>
                <div class="mk-split"><code data-pair-code></code>
                    <button class="mk-button mk-small" type="button" data-copy-ticket>Kopiera kod</button>
                </div>
                <small>Gäller i tio minuter. Dela aldrig koden med någon annan.</small>
            </div>
            <div class="mk-actions">
                <button class="mk-button mk-primary" type="button" data-pair="confirm" hidden>Bekräfta kontot</button>
                <button class="mk-button mk-secondary" type="button" data-pair="cancel">Avbryt</button>
            </div>
        </div>
        <div role="status" aria-live="polite" data-pair-message></div>
        <noscript><p>Aktivera JavaScript för att koppla ett ChatGPT-konto.</p></noscript>
    <?php } else { self::alert('Inloggningshjälpen kräver azom.dk med HTTPS, OpenSSL och Sodium.', 'warning'); } ?>
    <p class="mk-hint">Hjälpen skickar en krypterad anslutning till din egen server. Inloggningen startar inga AI-jobb. ChatGPT-planens gränser och eventuella krediter gäller. <a target="_blank" rel="noopener noreferrer" href="https://chatgpt.com/settings/usage">Se användning och styr åtkomst i ChatGPT ↗</a></p>
    <?php if ($hasCodex) { ?></details><?php } ?>
</section>
