<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

const OPTION = 'azom_tak_settings';
const LANGUAGES = ['da' => 'Danska', 'nb' => 'Norska (bokmål)'];
const LOCALES = ['da' => 'da_DK', 'nb' => 'nb_NO'];
const STATES = [
    'paid' => 'Betald', 'complete' => 'Slutförd och betald', 'pending' => 'Väntar på betalning',
    'hold' => 'Pausad', 'failed' => 'Misslyckad betalning', 'cancelled' => 'Avbruten',
    'refunded' => 'Återbetald', 'other' => 'Övriga statusar',
];
const CARDS = ['steps'=>'Nästa steg', 'help'=>'Hjälp', 'print'=>'Utskrift', 'shop'=>'Tillbaka till butiken'];
const EXTRAS = ['extra1'=>'Egen sektion 1', 'extra2'=>'Egen sektion 2', 'extra3'=>'Egen sektion 3'];
const RULES = [
    'place'=>['Placering', ['off'=>'Avstängd','above'=>'Ovanför orderdetaljer','side'=>'I kortkolumnen','below'=>'Under orderdetaljer']],
    'when'=>['Orderläge', ['all'=>'Alla orderlägen','settled'=>'Betalda och slutförda','unpaid'=>'Väntande och pausade'] + STATES],
    'kind'=>['Typ av order', ['all'=>'Alla varor','physical'=>'Med frakt','digital'=>'Utan frakt']],
    'style'=>['Utseende', ['normal'=>'Vit ruta','highlight'=>'Ljusgrön ruta','banner'=>'Rubrikfärg']],
];
const GROUPS = [
    'header'=>'Sidhuvud', 'hero'=>'Bekräftelse', 'meta'=>'Ordersammanfattning',
    'details'=>'Orderdetaljer', 'steps'=>'Nästa steg', 'help'=>'Hjälp och länkar',
    'footer'=>'Utskrift och sidfot',
];
const VISIBILITY = [
    'header'=>['logo'=>'Logotyp', 'support'=>'Kundservice'],
    'hero'=>['map'=>'Illustration', 'badge'=>'Statusmärke', 'icon'=>'Statusikon', 'intro'=>'Ingress'],
    'meta'=>['number'=>'Ordernummer', 'date'=>'Datum', 'payment'=>'Betalsätt', 'total'=>'Totalbelopp'],
    'details'=>['table'=>'Ordertabell', 'thumb'=>'Produktbilder', 'billing'=>'Faktureringsadress', 'shipping'=>'Leveransadress', 'again'=>'Beställ igen'],
    'steps'=>['steps'=>'Hela steglistan', 'timeline'=>'Rubrik', 'received'=>'Mottagen', 'transaction'=>'Betalning', 'delivery'=>'Leverans eller åtkomst'],
    'help'=>['help'=>'Hela hjälprutan', 'help_title'=>'Rubrik', 'help_body'=>'Brödtext', 'guide'=>'Guideknapp', 'contact'=>'Kontaktlänk'],
    'footer'=>['print'=>'Utskriftsknapp', 'shop'=>'Butikslänk', 'terms'=>'Köpvillkor', 'privacy'=>'Integritetspolicy'],
];
const URLS = [
    'header'=>['logo'=>'Bild för logotyp', 'home'=>'Länk från logotyp', 'support'=>'Kundservice'],
    'hero'=>['illustration'=>'Egen illustration i stället för kartan'],
    'help'=>['guide'=>'Guider', 'contact'=>'Kontakt'],
    'footer'=>['shop'=>'Butik', 'terms'=>'Köpvillkor', 'privacy'=>'Integritetspolicy'],
];

// Swedish field label, Danish default, Norwegian Bokmål default.
function fields(): array {
    $groups = [
        'header'=>[
            'logo'=>['Alternativtext för logotyp','Azom','Azom'],
            'support'=>['Kundservice','Kundeservice','Kundeservice'],
        ],
        'hero'=>[],
        'meta'=>[
            'number'=>['Ordernummer','Ordrenummer','Ordrenummer'],
            'date'=>['Orderdatum','Ordredato','Ordredato'],
            'payment'=>['Betalsätt','Betaling','Betaling'],
            'fallback'=>['När betalsätt saknas','Se ordredetaljer','Se ordredetaljer'],
            'total'=>['Totalbelopp','Beløb i alt','Totalbeløp'],
            'pay'=>['Knapp för obetald order','Gå til betaling','Gå til betaling'],
        ],
        'details'=>[
            'details'=>['Rubrik','Ordredetaljer','Ordredetaljer'],
            'product'=>['Produktkolumn','Produkt','Produkt'],
            'sum'=>['Beloppskolumn','I alt','Totalt'],
            'subtotal'=>['Delsumma','Subtotal','Delsum'],
            'freight'=>['Frakt','Forsendelse','Frakt'],
            'discount'=>['Rabatt','Rabat','Rabatt'],
            'tax'=>['Moms','Moms','Mva.'],
            'billing'=>['Faktureringsadress','Faktureringsadresse','Fakturaadresse'],
            'shipping'=>['Leveransadress','Leveringsadresse','Leveringsadresse'],
            'again'=>['Beställ igen','Bestil igen','Bestill igjen'],
            'note'=>['Kundens anteckning','Bemærkning','Merknad'],
            'actions'=>['Orderåtgärder','Handlinger','Handlinger'],
            'cancel'=>['Avbryt order','Annuller','Avbryt'],
            'downloads'=>['Nedladdningar','Downloads','Nedlastinger'],
            'download'=>['Ladda ned','Download','Last ned'],
            'remaining'=>['Kvarvarande nedladdningar','Resterende downloads','Gjenstående nedlastinger'],
            'expires'=>['Giltighetstid','Udløber','Utløper'],
            'never'=>['Obegränsad giltighet','Aldrig','Aldri'],
        ],
        'steps'=>[
            'timeline'=>['Rubrik','Din ordre','Din bestilling'],
            'received'=>['Mottagen','Ordre modtaget','Bestilling mottatt'],
            'received_body'=>['Text vid mottagen order','Gem dit ordrenummer, hvis du får brug for at kontakte os. Tjek også din e-mail for nyt om ordren.','Ta vare på ordrenummeret hvis du trenger å kontakte oss. Sjekk også e-posten din for nytt om bestillingen.'],
            'registered'=>['Betald','Betaling registreret','Betaling registrert'],
            'registered_body'=>['Text vid betalning','Vi har modtaget din betaling.','Vi har mottatt betalingen din.'],
            'awaiting'=>['Obetald','Afventer betaling','Venter på betaling'],
            'awaiting_body'=>['Text när betalning väntar','Følg betalingsoplysningerne for din ordre.','Følg betalingsinstruksjonene for bestillingen din.'],
            'finished'=>['Slutförd','Ordre gennemført','Bestilling fullført'],
            'physical'=>['Fysisk vara','Levering','Levering'],
            'physical_body'=>['När fraktsätt saknas','Se leveringsoplysningerne i din ordrebekræftelse.','Se leveringsinformasjonen i ordrebekreftelsen din.'],
            'digital'=>['Digital vara','Adgang til dit køb','Tilgang til kjøpet ditt'],
            'digital_body'=>['Text för digital vara','Se dine ordredetaljer for mere information.','Se ordredetaljene for mer informasjon.'],
        ],
        'help'=>[
            'help_title'=>['Rubrik','Brug for hjælp?','Trenger du hjelp?'],
            'help_body'=>['Brödtext','Find vejledninger til dit udstyr, eller skriv til os. Husk dit ordrenummer.','Finn veiledninger til utstyret ditt, eller skriv til oss. Husk ordrenummeret ditt.'],
            'guide'=>['Guideknapp','Se vejledninger','Se veiledninger'],
            'contact'=>['Kontaktlänk','Kontakt kundeservice','Kontakt kundeservice'],
        ],
        'footer'=>[
            'print'=>['Utskriftsknapp','Udskriv eller gem som PDF','Skriv ut eller lagre som PDF'],
            'shop'=>['Butikslänk','Tilbage til shoppen','Tilbake til butikken'],
            'terms'=>['Köpvillkor','Handelsbetingelser','Kjøpsvilkår'],
            'privacy'=>['Integritetspolicy','Privatlivspolitik','Personvernerklæring'],
        ],
    ];
    $messages = [
        'paid'=>['Betaling modtaget','Betaling mottatt','Tak for din ordre!','Takk for bestillingen!','Din betaling er registreret. Se din ordre og de næste trin herunder.','Betalingen din er registrert. Her finner du bestillingen din og de neste trinnene.'],
        'complete'=>['Ordre gennemført','Bestilling fullført','Tak for din ordre!','Takk for bestillingen!','Din ordre er gennemført. Her kan du se dine ordredetaljer.','Bestillingen er fullført. Her kan du se ordredetaljene dine.'],
        'pending'=>['Afventer betaling','Venter på betaling','Vi har modtaget din ordre','Vi har mottatt bestillingen din','Betalingen er endnu ikke bekræftet.','Betalingen er ennå ikke bekreftet.'],
        'hold'=>['På hold','På vent','Vi har modtaget din ordre','Vi har mottatt bestillingen din','Din ordre afventer bekræftelse.','Bestillingen din venter på bekreftelse.'],
        'failed'=>['Betalingsfejl','Betalingsfeil','Betalingen mislykkedes','Betalingen mislyktes','Kontakt os, hvis du har brug for hjælp med betalingen.','Kontakt oss hvis du trenger hjelp med betalingen.'],
        'cancelled'=>['Annulleret','Kansellert','Ordren er annulleret','Bestillingen er kansellert','Kontakt os, hvis du har spørgsmål om din ordre.','Kontakt oss hvis du har spørsmål om bestillingen.'],
        'refunded'=>['Refunderet','Refundert','Ordren er refunderet','Bestillingen er refundert','Se detaljerne om din refundering nedenfor.','Se detaljene om refusjonen nedenfor.'],
        'other'=>['Ordrestatus','Ordrestatus','Din ordre','Din bestilling','Kontakt os, hvis du har spørgsmål om din ordre.','Kontakt oss hvis du har spørsmål om bestillingen.'],
    ];
    foreach ($messages as $state => $items) {
        foreach (['badge'=>'Statusmärke', 'title'=>'Rubrik', 'intro'=>'Ingress'] as $key=>$label) {
            $groups['hero'][$state.'_'.$key] = [$label, array_shift($items), array_shift($items)];
        }
    }
    foreach (EXTRAS as $id=>$_) {
        $groups[$id] = [
            $id.'_title'=>['Rubrik','',''],
            $id.'_body'=>['Text','',''],
            $id.'_button'=>['Knapptext','',''],
        ];
    }
    return $groups;
}

function default_settings(): array {
    return [
        'language'=>'da', 'accent'=>'#48782e', 'hero'=>'#18212e', 'background'=>'#f4f6f7',
        'layout'=>'right', 'cards'=>array_keys(CARDS), 'hidden'=>[],
        'summary'=>array_keys(VISIBILITY['meta']),
        'extras'=>array_fill_keys(array_keys(EXTRAS), ['place'=>'off','when'=>'all','kind'=>'all','style'=>'normal']),
        'text'=>['da'=>[], 'nb'=>[]], 'urls'=>['da'=>[], 'nb'=>[]],
    ];
}

function settings(): array {
    $defaults = default_settings();
    $raw = get_option(OPTION, []);
    if (!is_array($raw)) {
        return $defaults;
    }
    $out = array_replace($defaults, $raw);
    foreach (['extras', 'text', 'urls'] as $group) {
        $out[$group] = is_array($raw[$group] ?? null)
            ? array_replace($defaults[$group], $raw[$group])
            : $defaults[$group];
    }
    foreach (array_keys(EXTRAS) as $id) {
        $out['extras'][$id] = is_array($raw['extras'][$id] ?? null)
            ? array_replace($defaults['extras'][$id], $raw['extras'][$id])
            : $defaults['extras'][$id];
    }
    foreach (array_keys(LANGUAGES) as $lang) {
        $out['text'][$lang] = is_array($out['text'][$lang] ?? null) ? $out['text'][$lang] : [];
        $out['urls'][$lang] = is_array($out['urls'][$lang] ?? null) ? $out['urls'][$lang] : [];
    }
    return $out;
}

function copy_for(array $options, string $language): array {
    $copy = [];
    foreach (fields() as $group) {
        foreach ($group as $key=>$field) {
            $copy[$key] = $options['text'][$language][$key] ?? $field[$language === 'da' ? 1 : 2];
        }
    }
    return $copy;
}

function destinations(array $options, string $language): array {
    $urls = [
        'illustration'=>'',
        'home'=>home_url('/'), 'logo'=>get_stylesheet_directory_uri().'/images/Azom_Logo_Green.svg',
        'support'=>home_url('/contact/'), 'contact'=>home_url('/contact/'), 'guide'=>home_url('/opsaetningsvejledning/'),
        'shop'=>wc_get_page_permalink('shop'), 'terms'=>(function_exists('wc_get_page_permalink') ? wc_get_page_permalink('terms', '') : '') ?: home_url('/terms-of-use/'),
        'privacy'=>get_privacy_policy_url() ?: home_url('/privatlivspolitik/'),
    ];
    foreach ($options['urls'][$language] as $key=>$path) {
        $urls[$key] = home_url($path);
    }
    return $urls;
}

function text_limit(string $key): int {
    return preg_match('/_(intro|body)$/', $key) ? 450 : 120;
}

// Invalid submissions leave the previous version intact. Only store overrides.
function parse_settings(array $input): array {
    $out = default_settings();
    foreach (['language'=>LANGUAGES, 'layout'=>['left'=>1,'right'=>1,'single'=>1]] as $key=>$allowed) {
        $value = $input[$key] ?? null;
        if (!is_string($value) || !isset($allowed[$value])) {
            throw new \InvalidArgumentException('Välj ett giltigt språk och en giltig layout.');
        }
        $out[$key] = $value;
    }
    foreach (['accent','hero','background'] as $key) {
        $hex = $input[$key] ?? '';
        if (!is_string($hex) || !preg_match('/^#[a-f0-9]{6}$/iD', $hex)) {
            throw new \InvalidArgumentException('Välj en giltig färg.');
        }
        $out[$key] = $hex;
    }
    foreach (['cards'=>CARDS, 'summary'=>VISIBILITY['meta']] as $group=>$allowed) {
        $keys = $input[$group] ?? [];
        if (!is_array($keys) || count($keys) !== count($allowed) || array_filter($keys,'is_string') !== $keys
            || array_diff(array_keys($allowed), $keys)) {
            throw new \InvalidArgumentException('Kontrollera ordningen på kort och orderuppgifter.');
        }
        $out[$group] = array_values($keys);
    }
    foreach (EXTRAS as $id=>$section) {
        foreach (RULES as $field=>[$label,$choices]) {
            $value = $input['extras'][$id][$field] ?? null;
            if (!is_string($value) || !isset($choices[$value])) {
                throw new \InvalidArgumentException("Ogiltigt val för $label i $section.");
            }
            $out['extras'][$id][$field] = $value;
        }
    }
    foreach (VISIBILITY as $items) {
        foreach ($items as $key=>$_) {
            if (($input['show'][$key] ?? '') !== '1') $out['hidden'][] = $key;
        }
    }
    foreach (LANGUAGES as $lang=>$name) {
        $defaults = copy_for(default_settings(), $lang);
        foreach (fields() as $group) {
            foreach ($group as $key=>[$label]) {
                $value = $input['text'][$lang][$key] ?? null;
                if (!is_string($value) || !preg_match('/^.{0,'.text_limit($key).'}$/usD', $value)) {
                    throw new \InvalidArgumentException("Kontrollera fältet $label ($name).");
                }
                $value = sanitize_text_field($value);
                if ($value !== '' && $value !== $defaults[$key]) $out['text'][$lang][$key] = $value;
            }
        }
        foreach (URLS + ['extras'=>EXTRAS] as $items) {
            foreach ($items as $key=>$label) {
                $path = $input['urls'][$lang][$key] ?? null;
                if (!is_string($path) || strlen($path)>1024 || ($path !== '' && !preg_match('~^/(?!/)[^\s\\\\<>"\']*$~uD', $path))) {
                    throw new \InvalidArgumentException("Ange en lokal sökväg som /kontakt/ för $label ($name).");
                }
                if ($path !== '') $out['urls'][$lang][$key] = $path;
                if (isset(EXTRAS[$key]) && ($path !== '') !== isset($out['text'][$lang][$key.'_button'])) {
                    throw new \InvalidArgumentException("Ange både knapptext och sökväg eller lämna båda tomma i $label ($name).");
                }
            }
        }
    }
    return $out;
}
