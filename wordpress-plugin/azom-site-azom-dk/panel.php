<?php
namespace AzomDK\StorefrontControls;

defined('ABSPATH') || exit;

$hints = [
    'motion' => 'Stäng av rörelserna här och behåll alla värden. Bildladdningen styrs separat.',
    'home' => 'Välj var tilläggets rörelser ska visas. Kassa och konto är alltid undantagna.',
    'page' => 'Sidbyten kräver stöd i webbläsaren. Båda sidorna måste tillåta rörelse.',
    'entry' => 'Korten är synliga från början. Hovring gäller muspekare.',
    'photo' => 'Bildbytet startar när den nya bilden är laddad.',
    'drawer' => 'Minivarukorgen följer inställningen för sidan där den öppnas.',
    'near' => 'Gäller tilläggets bildval. WordPress och andra tillägg kan också styra laddningen.',
];
$notes = [
    'mobile' => 'Upp till 991 px. 80 % ger kortare tid. Av pausar rörelser på små skärmar.',
    'desktop' => 'Från 992 px. 100 % använder de valda tiderna. Av pausar rörelser på dator.',
    'curve' => 'Styr hur mjukt effekterna startar och stannar. Temats meny och bildspel har egna kurvor.',
    'threshold' => '35 % ger entré när kortet når den nedersta tredjedelen. Av tar bort gränsen.',
    'near' => 'Av laddar direkt. Vid 0 px laddas bakgrunden när den når skärmen.',
    'eager' => 'Antal kort i början av produktlistan som tillägget lämnar utan extra fördröjning.',
    'cap' => 'Välj 768 eller 1 024 px. En saknad storlek ersätts inte med en mindre bild.',
    'dark' => 'Styr bakgrundens mörkhet även när rörelserna är pausade.',
    'delay' => 'Fördröjningen påverkas inte av vald speltid.',
];
?>
<div class="wrap" id="azdk-panel">
<h1>Bilder och rörelse</h1>
<p class="intro">Prova inställningarna här. Besökarna ser dem när du sparar.</p>
<?php if (isset($_GET['saved'])): ?><div class="notice notice-success is-dismissible"><p>Inställningarna är sparade.</p></div><?php endif ?>
<form method="post" action="<?= esc_url(admin_url('admin-post.php')) ?>" autocomplete="off">
<input type="hidden" name="action" value="<?= esc_attr(HANDLE) ?>">
<input type="hidden" name="revision" value="<?= esc_attr(hash('sha256', serialize($state))) ?>">
<?php wp_nonce_field(HANDLE); ?>
<div class="az-toolbar interactive">
    <label class="az-search"><span class="dashicons dashicons-search" aria-hidden="true"></span>
        <input type="search" aria-label="Sök bland inställningar" placeholder="Sök efter t.ex. zoom eller meny" id="az-search">
    </label>
    <label><input id="az-changes" type="checkbox"> Visa bara osparade</label>
    <button class="button" type="button" id="az-export">Exportera JSON</button>
    <button class="button" type="button" id="az-import">Importera JSON</button>
    <input id="az-file" hidden type="file" accept=".json,application/json">
</div>
<p role="alert" id="az-error" hidden></p>
<div class="az-compact interactive">
    <button class="button" type="button" aria-controls="az-preview-box" aria-expanded="false">Förhandsvisning</button>
    <button class="button" type="button" aria-controls="az-preset-box" aria-expanded="false">Snabbval</button>
</div>
<div class="az-layout">
<div class="az-controls">
<nav aria-label="Inställningar">
<?php foreach (GROUPS as $title => $group): ?>
    <a href="#group-<?= esc_attr(array_key_first($group)) ?>"><?= esc_html($title) ?></a>
<?php endforeach ?>
</nav>
<p id="az-empty" hidden>Inga inställningar matchar. <button class="button-link" type="button">Visa alla</button></p>
<?php foreach (GROUPS as $title => $group):
    $key = array_key_first($group); ?>
<section id="group-<?= esc_attr($key) ?>" data-key="<?= esc_attr($key) ?>">
    <div class="az-heading">
        <h2><?= esc_html($title) ?></h2>
        <div class="interactive">
        <?php if ($key !== 'motion'): ?>
            <button type="button" class="button-link" data-group="on">Alla på</button>
            <button type="button" class="button-link" data-group="off">Alla av</button>
        <?php endif ?>
            <button type="button" class="button-link" data-group="default">Återställ grupp</button>
        </div>
    </div>
    <p class="az-hint"><?= esc_html($hints[$key]) ?></p>
    <?php foreach ($group as $id => $spec):
        $name = 'controls['.$id.']';
        $row = $state[$id];
        $unit = $id === 'zoom' ? '%' : ($spec[4] ?? '');
        $scale = $id === 'zoom' ? 10 : 1;
        $step = $id === 'cap' ? 256 : 1;
    ?>
    <div class="az-row" data-id="<?= esc_attr($id) ?>">
        <label class="az-switch">
            <input type="hidden" name="<?= esc_attr($name) ?>[on]" value="0">
            <input type="checkbox" name="<?= esc_attr($name) ?>[on]" value="1" id="az-<?= esc_attr($id) ?>" <?php checked($row['on']) ?>>
            <span class="az-label"><?= esc_html($spec[0]) ?></span>
        </label>
        <?php if ($id === 'curve'): ?>
        <select id="range-curve" name="controls[curve][value]" aria-label="Välj rörelsekurva" data-start="1">
            <?php foreach (CURVES as $index => [$label,$ease]): ?>
                <option value="<?= (int)$index ?>" data-ease="<?= esc_attr($ease) ?>" <?php selected($index,$row['value']) ?>><?= esc_html($label) ?></option>
            <?php endforeach ?>
        </select>
        <?php elseif (isset($spec[1])): ?>
        <div class="az-amount">
            <input type="range" aria-label="<?= esc_attr($spec[0]) ?>" id="range-<?= esc_attr($id) ?>" name="<?= esc_attr($name) ?>[value]" min="<?= (int)$spec[2] ?>" max="<?= (int)$spec[3] ?>" step="<?= $step ?>" value="<?= (int)$row['value'] ?>" data-unit="<?= esc_attr($unit) ?>" data-scale="<?= $scale ?>" data-start="<?= (int)$spec[1] ?>">
            <label class="az-precise interactive">
                <input type="number" aria-label="<?= esc_attr($spec[0].' i '.$unit) ?>" min="<?= $spec[2] / $scale ?>" max="<?= $spec[3] / $scale ?>" step="<?= $step / $scale ?>" value="<?= $row['value'] / $scale ?>" required>
                <?= esc_html($unit) ?>
            </label>
            <noscript><?= esc_html(($row['value'] / $scale).' '.$unit) ?></noscript>
        </div>
        <?php else: ?><span class="az-status"></span><?php endif ?>
        <button type="button" class="az-reset interactive" title="<?= esc_attr('Standard'.(isset($spec[1]) && $id !== 'curve' ? ' · '.($spec[1]/$scale).' '.$unit : '')) ?>" aria-label="<?= esc_attr('Återställ '.$spec[0]) ?>"><span class="dashicons dashicons-undo" aria-hidden="true"></span></button>
        <?php if (isset($notes[$id])): ?><small><?= esc_html($notes[$id]) ?></small><?php endif ?>
        <small class="az-dependency" hidden></small>
    </div>
    <?php endforeach ?>
</section>
<?php endforeach ?>
</div>
<aside class="interactive">
    <div class="az-box" id="az-preview-box">
        <div class="az-heading">
            <h2>Förhandsvisning</h2>
            <button type="button" class="button-link" id="az-replay"><span class="dashicons dashicons-controls-play" aria-hidden="true"></span> Spela</button>
        </div>
        <div class="az-choices">
            <select id="az-sample" aria-label="Exempel på rörelse">
            <?php foreach (['entry'=>'Kortentré','zoom'=>'Hovring','lift'=>'Kortlyft','page'=>'Sidbyte','menu'=>'Mobilmeny','slider'=>'Bildspel','photo'=>'Bildbyte','diagram'=>'Kopplingsschema','marker'=>'Markering','wait'=>'Laddning','open'=>'Dialog','icons'=>'Ikontryck','drawer'=>'Minivarukorg','button'=>'Knapplyft','confirm'=>'Bekräftelse'] as $value => $label): ?>
                <option value="<?= esc_attr($value) ?>"><?= esc_html($label) ?></option>
            <?php endforeach ?>
            </select>
            <select id="az-device" aria-label="Skärm för förhandsvisning"><option value="desktop">Dator</option><option value="mobile">Mobil</option></select>
        </div>
        <div class="az-scene" aria-hidden="true">
            <div class="az-tile">
                <div class="az-screen">
                    <svg viewBox="0 0 196 98" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <rect x="7" y="5" width="182" height="88" rx="8" fill="#10212a"/>
                        <rect x="19" y="10" width="164" height="78" rx="4" fill="#d9e8dd"/>
                        <path d="M22 18L71 10H97L120 55L62 88H22Z" fill="#bad5bb"/>
                        <path d="M22 52L74 43L98 20L138 10M45 11L67 45L53 88M180 64L140 50L120 70L131 87M179 22L144 36L104 29L81 88" stroke="white" stroke-width="4"/>
                        <path d="M97 87L118 56L148 45L162 10" stroke="#92c8e1" stroke-width="9"/>
                        <path d="M57 71L72 44L101 26L141 36L152 31" stroke="#127268" stroke-width="5" stroke-linejoin="round"/>
                        <circle cx="153" cy="31" r="6" fill="#fff" stroke="#127268" stroke-width="3"/>
                        <path d="M64 59L66 79L57 73L45 74Z" fill="#1e5ab4" stroke="#fff" stroke-width="2"/>
                        <circle cx="13" cy="20" r="2" fill="#91d3c3"/>
                        <path d="M12 37H15M12 49H15M12 61H15" stroke="#bbb"/>
                    </svg>
                    <i class="az-pin"></i>
                </div>
                <div class="az-detail"><b>Bilradio</b><span></span><i>+</i></div>
                <div class="az-progress"></div>
            </div>
            <div class="az-scrim"></div>
            <div class="az-flyout"><b></b><i></i><i></i><i></i></div>
        </div>
        <p id="az-timing"></p>
        <p class="az-caption">Exemplet visar valda effekter oavsett sidtyp. Minskad rörelse i systemet har företräde.</p>
    </div>
    <div class="az-box" id="az-preset-box">
        <h2>Snabbval</h2>
        <p class="az-caption">Ändrar rörelsernas styrka, tid och kurva. Avstängda effekter, sidtyper och bildval bevaras.</p>
        <div class="az-presets">
            <button type="button" data-preset="soft">Diskret</button>
            <button type="button" data-preset="fast">Snabb</button>
            <button type="button" data-preset="fluid">Mjuk</button>
            <button type="button" data-preset="default">Standard</button>
        </div>
    </div>
</aside>
</div>
<footer>
    <button class="button button-primary" name="mode" value="save">Spara ändringar</button>
    <span role="status" id="az-status"></span>
    <button class="button-link interactive" type="button" id="az-discard" hidden>Släng utkast</button>
    <?php if (is_array(get_option(OPTION.'_previous'))): ?><button class="button" name="mode" value="undo" data-confirm="Ångra senaste sparningen och ersätta eventuella osparade ändringar?">Ångra senaste sparningen</button><?php endif ?>
    <button class="button-link" name="mode" value="reset" data-confirm="Återställ alla inställningar och spara standardvärdena direkt?">Återställ alla</button>
</footer>
</form>
</div>
