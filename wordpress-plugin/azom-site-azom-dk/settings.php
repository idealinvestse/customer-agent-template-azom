<?php
namespace AzomDK\StorefrontControls;
defined('ABSPATH') || exit;

const OPTION = 'azom_dk_storefront_controls';
// Label, initial value, minimum, maximum, unit. Binary switches have no slider.
const CURVES = [
    1 => ['Original', ''],
    2 => ['Mjuk', 'cubic-bezier(.22,.61,.36,1)'],
    3 => ['Jämn', 'linear'],
    4 => ['Mjuk start och stopp', 'ease-in-out'],
];
const GROUPS = [
    'Översikt' => [
        'motion' => ['Alla rörelser i tillägget'],
        'desktop' => ['Dator · speltid',100,50,180,'%'],
        'mobile' => ['Mobil och surfplatta · speltid',100,50,180,'%'],
        'curve' => ['Rörelsekurva',1,1,4,''],
    ],
    'Sidtyper' => [
        'home' => ['Startsida'],
        'catalog' => ['Butik, kategorier och sökresultat'],
        'product' => ['Produktsidor'],
        'guide' => ['Instruktioner'],
        'cart' => ['Varukorg'],
        'other' => ['Övriga kundsidor'],
    ],
    'Navigering' => [
        'page' => ['Toning vid sidbyte',150,50,600,'ms'],
        'menu' => ['Mobilmeny',190,50,700,'ms'],
        'slider' => ['Bildspel',260,60,1200,'ms'],
        'brand' => ['Logotyp · andel av sidan att rulla',3,1,25,'%'],
        'links' => ['Sidhuvud och sidfot',170,50,600,'ms'],
        'color' => ['Färgbyte i bilsök och kontaktformulär',140,50,600,'ms'],
    ],
    'Kort och rullning' => [
        'entry' => ['Entré vid rullning',190,50,700,'ms'],
        'rise' => ['Entré · avstånd',6,1,32,'px'],
        'fade' => ['Entré · toning',16,0,65,'%'],
        'threshold' => ['Entré · start i skärmens nedersta del',35,5,100,'%'],
        'zoom' => ['Produktbild · förstoring vid hovring',25,1,150,'‰'],
        'line' => ['Produktkort · längre linje vid hovring',45,1,100,'%'],
        'hover' => ['Produktkort · övergångstid',220,50,800,'ms'],
        'lift_time' => ['Informationskort · övergångstid',170,50,800,'ms'],
        'lift' => ['Informationskort · lyft vid hovring',2,1,14,'px'],
    ],
    'Galleri och guider' => [
        'photo' => ['Produktbild · toning',155,50,750,'ms'],
        'blend' => ['Produktbild · toningsstyrka',22,0,80,'%'],
        'shift' => ['Produktbild · avstånd',3,1,18,'px'],
        'diagram' => ['Kopplingsschema · toning',155,50,750,'ms'],
        'marker' => ['Markering i schemat',140,50,700,'ms'],
        'pulse' => ['Markering · storleksändring',16,0,45,'%'],
        'thumbs' => ['Mjuk rullning av miniatyrer'],
        'wait' => ['Laddningsindikator',1200,100,3000,'ms'],
        'delay' => ['Väntetid före indikator',160,10,800,'ms'],
        'open' => ['Dialoger och fasta knappar',165,50,700,'ms'],
        'offset' => ['Dialoger · avstånd',6,1,32,'px'],
        'openfade' => ['Dialoger · toningsstyrka',30,0,85,'%'],
        'icons' => ['Ikoner och utfällbara fält',165,50,600,'ms'],
        'press' => ['Ikoner · förminskning vid tryck',5,1,20,'%'],
    ],
    'Varukorg' => [
        'drawer' => ['Minivarukorg · öppna och stäng',185,50,700,'ms'],
        'shade' => ['Minivarukorg · bakgrund',170,50,700,'ms'],
        'dark' => ['Minivarukorg · mörk bakgrund',66,0,90,'%'],
        'busy' => ['Minivarukorg · uppdatering',130,50,600,'ms'],
        'button' => ['Varukorg · knapp',155,50,600,'ms'],
        'buttonrise' => ['Varukorg · knapplyft',1,1,8,'px'],
        'confirm' => ['Bekräftelse efter ändring',220,50,900,'ms'],
    ],
    'Bildladdning' => [
        'near' => ['Ladda bakgrunder i förväg',700,0,2500,'px'],
        'eager' => ['Butik · undanta första korten från fördröjning',1,1,8,'st'],
        'lazy' => ['Skjut upp bilder längre ned'],
        'webp' => ['Använd befintliga WebP-bilder på kort'],
        'responsive' => ['Anpassa bildstorlek efter skärmen'],
        'cap' => ['Breddgräns för kort när storleken finns',1024,768,1024,'px'],
        'hero' => ['Förladda startbild om SEO-tillägget inte gör det'],
    ],
];

function clean_controls(array $raw): array {
    $out = [];
    foreach (GROUPS as $group) foreach ($group as $id => $spec) {
        $row = $raw[$id] ?? [];
        $out[$id] = ['on' => !is_array($row) || !in_array($row['on'] ?? 1, [0,'0',false], true)];
        if (!isset($spec[1])) continue;
        // Before 1.2 the information cards shared the header timing.
        if ($id === 'lift_time' && !isset($raw[$id]) && isset($raw['links'])) {
            $out[$id] = $out['links'];
            continue;
        }
        $v = $row['value'] ?? null;
        $v = is_scalar($v) && preg_match('/^[0-9]+$/D', (string)$v) ? (int)$v : $spec[1];
        $out[$id]['value'] = $id === 'cap' && $v !== 768 ? 1024 : max($spec[2], min($spec[3], $v));
    }
    return $out;
}

function controls(): array {
    static $current;
    return $current ??= clean_controls((array)get_option(OPTION, []));
}

// Resolve once per frontend request. A cached page must work on both screen sizes.
function page_group(): string {
    static $group;
    return $group ??= match (true) {
        is_front_page() => 'home',
        is_singular('product') => 'product',
        is_page('instruktioner') => 'guide',
        function_exists('is_cart') && is_cart() => 'cart',
        is_post_type_archive('product'), is_tax(['product_cat','product_tag']), is_search() => 'catalog',
        default => 'other',
    };
}

function amount(string $id): int {
    $state = controls();
    if (!$state[$id]['on']) return 0;
    if (!isset(GROUPS['Bildladdning'][$id]) && (!$state['motion']['on'] || !$state[page_group()]['on'])) return 0;
    return $state[$id]['value'] ?? 1;
}

// Duration multipliers do not change loading delays, distances or image choices.
function duration(string $id, string $device): int {
    $ms = amount($id);
    return (int)round($ms * amount($device) / 100);
}

function device_css(string $device): string {
    $enabled = amount($device) > 0;
    $css = '';
    foreach (GROUPS as $group) foreach ($group as $id => $spec) {
        if (!isset($spec[1]) || isset(GROUPS['Bildladdning'][$id]) || isset(GROUPS['Översikt'][$id])) continue;
        $n = $enabled ? amount($id) : 0;
        if ($spec[4] === 'ms' && $id !== 'delay') $n = duration($id, $device);
        $val = match ($id) {
            'zoom' => 1 + $n / 1000,
            'line' => 1 + $n / 100,
            'press','fade','blend','pulse','openfade' => 1 - $n / 100,
            'lift','buttonrise' => -$n . 'px',
            // Dimming is a presentation choice independent of animation.
            'dark' => controls()['dark']['on'] ? controls()['dark']['value'] / 100 : 0,
            default => $n . $spec[4],
        };
        $css .= "--azdk-$id:$val;";
    }
    $css .= '--azdk-link-opacity:' . round(duration('links',$device) * 15 / 17) . 'ms;';
    $css .= '--azdk-thumbs:' . ($enabled && amount('thumbs') ? 'smooth' : 'auto') . ';';
    $curve = CURVES[amount('curve') ?: 1][1];
    if ($curve !== '') $css .= '--azdk-ease:'.$curve.';';
    $extra = '';
    if (!$enabled || !amount('brand')) $extra .= '.nav02 .logo-link :is(.logo_image_2,.logo-image){animation:none!important}';
    if (!$enabled || !amount('page')) $extra .= '@view-transition{navigation:none}';
    if (!$enabled || !amount('wait')) $extra .= ':is(.azp-photo,.azp-dialog,.ag-diagram-sheet):has(img[data-azdk-pending])::after{display:none}';
    if (!$enabled || !amount('button')) $extra .= '#azc .azc-primary:hover:not(:active){transform:none}';
    return ":root{{$css}}".$extra;
}

function control_css(): string {
    if (controls() === clean_controls([])) return '';
    $desktop = device_css('desktop');
    if (amount('desktop') === amount('mobile')) return $desktop;
    // Use complementary queries. Some engines also match max-width:991.99px at 992px.
    return '@media (min-width:992px){'.$desktop.'}@media not all and (min-width:992px){'.device_css('mobile').'}';
}

add_action('admin_menu', static function () {
    $screen = add_options_page('Bilder och rörelse', 'Bilder och rörelse', 'manage_options', HANDLE, __NAMESPACE__ . '\panel');
    add_action('admin_enqueue_scripts', static function ($hook) use ($screen) {
        if (!$screen || $hook !== $screen) return;
        wp_enqueue_style(HANDLE . '-admin', plugins_url('assets/panel.css', __FILE__), [], VERSION);
        wp_enqueue_script(HANDLE . '-admin', plugins_url('assets/panel.js', __FILE__), [], VERSION, true);
    });
});
add_filter('plugin_action_links_' . basename(__DIR__) . '/azom-site-azom-dk.php', static function ($links) {
    if (current_user_can('manage_options')) array_unshift($links, '<a href="' . esc_url(admin_url('options-general.php?page='.HANDLE)) . '">Inställningar</a>');
    return $links;
});
add_action('admin_post_' . HANDLE, static function () {
    if (!current_user_can('manage_options') || $_SERVER['REQUEST_METHOD'] !== 'POST') wp_die('Åtkomst nekad.');
    check_admin_referer(HANDLE);
    $mode = $_POST['mode'] ?? 'save';
    $old = controls();
    if (($_POST['revision'] ?? '') !== hash('sha256', serialize($old))) wp_die('Inställningarna har ändrats. Ladda om sidan.');
    if ($mode === 'undo') {
        $data = get_option(OPTION.'_previous');
    } elseif ($mode === 'reset') {
        $data = [];
    } elseif ($mode === 'save') {
        $data = wp_unslash($_POST['controls'] ?? []);
        if (!is_array($data)) wp_die('Ofullständiga inställningar.');
        foreach ($old as $id => $row) {
            $field = $data[$id] ?? null;
            if (!is_array($field) || !in_array($field['on'] ?? null, [0,1,'0','1'], true)
                || (isset($row['value']) && !is_scalar($field['value'] ?? null))) {
                wp_die('Ofullständiga inställningar.');
            }
        }
        if (isset($data['curve']) && !isset(CURVES[(int)$data['curve']['value']])) wp_die('Okänd rörelsekurva.');
    } else {
        wp_die('Okänt val.');
    }
    if (!is_array($data)) wp_die('Inga inställningar att återställa.');
    $new = clean_controls($data);
    if ($new !== $old) {
        if (!update_option(OPTION, $new, false)) wp_die('Kunde inte spara inställningarna.');
        if (!update_option(OPTION.'_previous', $old, false) && get_option(OPTION.'_previous') !== $old) {
            wp_die('Inställningarna sparades men föregående version kunde inte sparas för återgång.');
        }
    }
    wp_safe_redirect(admin_url('options-general.php?page='.HANDLE.'&saved=1'));
    exit;
});

function panel(): void {
    if (!current_user_can('manage_options')) return;
    $state = controls();
    require __DIR__.'/panel.php';
}
