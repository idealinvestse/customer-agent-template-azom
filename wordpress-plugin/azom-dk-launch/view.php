<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;
if (!can_edit()) {
    return;
}

$input = static function (string $key, bool $wide = false, bool $optional = false) use ($data, $errors): void {
    [$label, $max] = fields()[$key];
    $invalid = isset($errors[$key]);
    $id = 'azl-' . $key;
    ?>
    <div class="azl-field<?= $wide ? ' azl-wide' : '' ?>">
        <label for="<?= esc_attr($id) ?>"><?= esc_html($label) ?><?php if ($optional): ?> <span>Valfritt</span><?php endif; ?></label>
        <?php $extra = $invalid ? ' aria-invalid="true" aria-describedby="' . esc_attr($id) . '-error"' : ''; ?>
        <?php if ($key === 'country'): ?>
            <select id="azl-country" name="profile[country]" <?= $extra ?>>
                <option value="">Välj land</option>
                <?php foreach (countries() as $code => $name): ?>
                    <option value="<?= esc_attr($code) ?>" <?php selected($data[$key], $code); ?>><?= esc_html($name) ?></option>
                <?php endforeach; ?>
            </select>
        <?php else: ?>
            <input id="<?= esc_attr($id) ?>" name="profile[<?= esc_attr($key) ?>]"
                type="<?= $key === 'email' ? 'email' : 'text' ?>" maxlength="<?= (int) $max ?>"
                value="<?= esc_attr($data[$key]) ?>" autocomplete="off" <?= $extra ?>>
        <?php endif; ?>
        <?php if ($invalid): ?>
            <span class="azl-error" id="<?= esc_attr($id) ?>-error"><?= esc_html($errors[$key]) ?></span>
        <?php endif; ?>
    </div>
    <?php
};
$labels = ['ok'=>'Kontrollerat', 'paused'=>'Pausat', 'review'=>'Granska'];
$checks = checks($live);
$profile_status = $draft ? 'Sparat utkast' : ($live ? 'Publicerat' : 'Inväntar uppgifter');
$links = [
    'Kundservice'=>home_url('/contact/'), 'Villkor för frakt'=>home_url('/terms-of-use/#leveringsvilkaar'),
    'Integritetssida'=>get_privacy_policy_url(), 'Kassakontroll'=>admin_url('admin.php?page=azom-checkout#azck-test'),
];
?>
<div class="wrap azl" lang="sv">
    <div class="azl-top">
        <div>
            <div class="azl-kicker"><span class="azl-flag" aria-hidden="true"></span> AZOM Danmark</div>
            <h1>Butiksuppgifter</h1>
            <p>Hantera företagets uppgifter på azom.dk och kontrollera butiken inför lansering.</p>
        </div>
        <a class="azl-outline" href="<?= esc_url(home_url('/')) ?>">Visa butiken <span class="dashicons dashicons-arrow-right-alt2" aria-hidden="true"></span></a>
    </div>
    <div class="azl-nav">
        <a href="#azl-company">Bolag</a><a href="#azl-woo">WooCommerce</a><a href="#azl-preview">Förhandsvisning</a><a href="#azl-checks">Kontroller</a>
        <span id="azl-dirty" role="status" hidden>Osparade ändringar</span>
    </div>
    <?php if ($errors): ?>
        <div class="azl-banner azl-bad" role="alert" tabindex="-1" id="azl-alert">
            <strong>Inget har sparats</strong>
            <ul><?php foreach ($errors as $key => $error): ?>
                <li><?php if ($key !== 'form' && ($key !== 'invoice' || invoice_supported())): ?><a href="#azl-<?= esc_attr($key) ?>"><?= esc_html($error) ?></a>
                <?php else: ?><?= esc_html($error) ?><?php endif; ?></li>
            <?php endforeach; ?></ul>
        </div>
    <?php elseif ($success): ?>
        <div class="azl-banner" role="status"><?= esc_html($success) ?></div>
    <?php endif; ?>
    <div class="azl-layout">
        <form id="azl-form" method="post" action="<?= esc_url(admin_link()) ?>" novalidate>
            <?php wp_nonce_field(FORM); ?>
            <input type="hidden" name="version" value="<?= esc_attr($version) ?>">
            <section id="azl-company" class="azl-panel">
                <div class="azl-heading"><h2>Juridiskt bolag</h2><span class="azl-badge <?= $live && !$draft ? 'ok' : 'review' ?>"><?= esc_html($profile_status) ?></span></div>
                <p>Ange det registrerade bolag som ansvarar för butiken och kundernas personuppgifter. Du kan spara ett ofullständigt utkast.</p>
                <?php if ($reference && !$draft && !$attempt): ?>
                    <p class="azl-current">Uppgifterna kommer från den publicerade integritetssidan. Kontrollera särskilt om kontorsadressen också är bolagets registrerade adress. Inget har överförts till WooCommerce.</p>
                <?php endif; ?>
                <div class="azl-grid">
                    <?php $input('name', true); $input('country'); $input('number'); $input('vat', false, true); $input('email'); ?>
                </div>
                <h3>Registrerad adress</h3>
                <div class="azl-grid">
                    <?php $input('street', true); $input('street2', true, true); $input('postcode'); $input('city'); ?>
                </div>
                <div class="azl-actions">
                    <button class="azl-outline" value="draft" name="operation" type="submit">Spara utkast</button>
                    <?php if ($draft): ?>
                        <button class="azl-link" value="discard" name="operation" type="submit">Ta bort utkast</button>
                    <?php endif; ?>
                </div>
            </section>
            <section class="azl-panel" id="azl-woo">
                <h2>WooCommerce</h2>
                <p>Butiksadressen används bland annat för moms och frakt. Baslandet ändras aldrig här.</p>
                <div class="azl-current"><strong>Aktuell butiksadress</strong>
                    <span><?= esc_html(store_label()) ?></span>
                    <?php if (!same_store($live)): ?><span class="azl-warning">Kontrollera adressen före lansering.</span><?php endif; ?>
                </div>
                <fieldset id="azl-mode">
                    <legend>Välj vad som ska hända när du publicerar</legend>
                    <?php foreach ([
                        'keep'=>'Behåll den nuvarande butiksadressen',
                        'company'=>'Använd bolagets adress i Danmark',
                        'separate'=>'Ange en separat dansk butiksadress',
                    ] as $value => $label): ?>
                        <label class="azl-choice"><input type="radio" name="profile[mode]" value="<?= esc_attr($value) ?>"
                            <?php checked($data['mode'], $value); ?>><span><?= esc_html($label) ?></span></label>
                    <?php endforeach; ?>
                    <?php if (isset($errors['mode'])): ?><span class="azl-error"><?= esc_html($errors['mode']) ?></span><?php endif; ?>
                </fieldset>
                <div id="azl-address" class="azl-grid">
                    <?php $input('dk_street', true); $input('dk_street2', true, true); $input('dk_postcode'); $input('dk_city'); ?>
                </div>
                <?php if (invoice_supported()): ?>
                    <div class="azl-pdf">
                        <label class="azl-choice"><input type="checkbox" name="profile[invoice]" value="1" id="azl-invoice" <?php checked($data['invoice'], '1'); ?>>
                            <span>Använd bolaget även på PDF-fakturor</span></label>
                        <p>Uppdaterar namn, adress, e-post, registreringsnummer och momsnummer i PDF-tillägget. En kopierad norsk sidfot ersätts. Befintliga order ändras inte.</p>
                    </div>
                <?php endif; ?>
            </section>
            <section class="azl-panel" id="azl-publish">
                <h2>Publicera uppgifter</h2>
                <p>Du ersätter bolagsavsnittet på integritetssidan samt uppgifterna i sidfoten och villkoren. Butiksadressen och PDF-underlagen uppdateras enligt dina val ovan.</p>
                <p id="azl-impact" hidden></p>
                <label class="azl-choice"><input type="checkbox" name="confirmed" id="azl-confirmed" value="1">
                    <span>Jag har kontrollerat uppgifterna och vill publicera dem på azom.dk.</span></label>
                <div class="azl-actions">
                    <button class="azl-primary" type="submit" name="operation" value="publish">Publicera och använd</button>
                    <button class="azl-outline" type="submit" name="operation" value="draft">Spara utkast</button>
                </div>
                <p class="azl-note">Publicering aktiverar inga betalningar och startar ingen överföring till Google.</p>
            </section>
        </form>
        <aside>
            <section class="azl-panel" id="azl-preview">
                <h2>Förhandsvisning</h2>
                <p>Så visas bolaget för kunden på integritetssidan.</p>
                <div class="azl-card" lang="da">
                    <strong>Sælger og dataansvarlig</strong>
                    <div id="azl-lines"><?= implode('<br>', array_map('esc_html', company_lines($data))) ?></div>
                    <div id="azl-mail"><?= esc_html($data['email']) ?></div>
                </div>
                <?php if ($live): ?>
                    <details><summary>Se publicerade uppgifter</summary>
                        <p><?= implode('<br>', array_map('esc_html', company_lines($live))) ?><br><?= esc_html($live['email']) ?></p>
                    </details>
                <?php else: ?>
                    <p class="azl-note">Inga bolagsuppgifter är publicerade via formuläret.</p>
                <?php endif; ?>
            </section>
            <section class="azl-panel" id="azl-checks">
                <h2>Inför lansering</h2>
                <p>Hämtat från den här butiken när sidan öppnades.</p>
                <ul><?php foreach ($checks as [$title, $state, $description, $action, $url]): ?>
                    <li><div class="azl-heading"><h3><?= esc_html($title) ?></h3>
                        <span class="azl-badge <?= esc_attr($state) ?>"><?= esc_html($labels[$state]) ?></span></div>
                        <p><?= esc_html($description) ?></p><a href="<?= esc_url($url) ?>"><?= esc_html($action) ?></a>
                    </li>
                <?php endforeach; ?></ul>
            </section>
            <section class="azl-panel" id="azl-shortcuts">
                <h2>Genvägar</h2>
                <?php foreach (array_filter($links) as $label => $url): ?>
                    <a href="<?= esc_url($url) ?>"><?= esc_html($label) ?><span class="dashicons dashicons-arrow-right-alt2" aria-hidden="true"></span></a>
                <?php endforeach; ?>
            </section>
        </aside>
    </div>
</div>
