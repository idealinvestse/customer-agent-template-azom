<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

function link_to(string $url, string $label, string $class = ''): string {
    return '<a' . ($class === '' ? '' : ' class="' . esc_attr($class) . '"') . ' href="' . esc_url($url) . '">' . esc_html($label) . '</a>';
}

function local_link(string $path, string $label, string $class = ''): string {
    return link_to(home_url($path), $label, $class);
}

function term_link(int $id, string $label): string {
    $url = get_term_link($id, 'product_cat');
    return $url && !is_wp_error($url) ? link_to($url, $label) : esc_html($label);
}

function item_link(int $id, string $label): string {
    $post = get_post($id);
    if (!$post || $post->post_type !== 'product' || $post->post_status !== 'publish' || $post->post_password !== ''
        || in_array($id, restricted(), true) || in_array($id, retired(), true) || empty(product_copy($post)[2])) {
        return esc_html($label);
    }
    return link_to(get_permalink($post), $label);
}

function guide_image(string $file, string $alt, int $width, int $height, bool $hero = false): string {
    $asset = 'azom-instruktioner/assets/' . $file . '.webp';
    if (!is_file(WP_PLUGIN_DIR . '/' . $asset)) {
        return '';
    }
    return '<img src="' . esc_url(plugins_url($asset)) . '" alt="' . esc_attr($alt) . '" width="' . $width . '" height="' . $height
        . '" decoding="async" ' . ($hero ? 'class="azdk-cover" fetchpriority="high"' : 'loading="lazy"') . '>';
}

function model_examples(): array {
    return [
        [
            'VW Golf 7 og e-Golf', 23, 'VW, Škoda og SEAT',
            'Åbn handskerummet. Sidder der en separat medieenhed? Tag et billede af den og af radioen. Har du e-Golf, skal du også få bekræftet, hvordan du kommer til e-Manager efter skiftet.',
            item_link(4629, 'MX4 til Golf 7') . ' · ' . local_link('/instruktioner/?bil=golf-7#montering', 'Tjek monteringen'),
        ],
        [
            'Audi A4, A5 og Q5', 21, 'Audi',
            'Se efter en separat betjening ved gearstangen, og fotografér hovedmenuen. RFX på 8,8″ er beregnet til biler uden MMI. Har bilen MMI eller BOSE, skal du få den konkrete kombination af skærm og lydanlæg bekræftet.',
            item_link(3334, 'RFX 8,8″ uden MMI') . ' · ' . item_link(5037, 'Se kravene til RFX 10,33″'),
        ],
        [
            'BMW med iDrive', 22, 'BMW',
            'Find karrosserikoden, f.eks. E90 eller F30. Tjek derefter iDrive. En E90 kan have CCC eller CIC. På F-modeller er bl.a. NBT og NBT Evo relevante. Brug et foto af hovedmenuen og drejeknappen, hvis du er i tvivl.',
            item_link(3396, 'MX5 til E90–E93') . ' · ' . item_link(5885, 'MX5 til bl.a. F20 og F30'),
        ],
        [
            'Volvo V70, XC70 og S60', 26, 'Volvo',
            'Modelåret 2004 går igen på to forskellige fronter. Sammenlign radioens nederste kant og knapperne ved klimaanlægget med billederne på begge produktsider. Se også efter et separat originalt lydanlæg.',
            item_link(3435, 'Tidlig VLX på 7″') . ' · ' . item_link(6334, 'Senere VLX på 9,5″'),
        ],
        [
            'Toyota Corolla og Auris', 29, 'Toyota',
            'I årgangene 2007–2011 finder du både 8″ og 9″. Følg rammens kant rundt om radioen, og sammenlign placeringen af knapper og ventilationsdyser. Tjek, om bilen har en original JBL-forstærker.',
            item_link(3379, 'DNX 8″') . ' · ' . item_link(5846, 'DNX 9″'),
        ],
        [
            'Autocamper med Ducato, Jumper eller Boxer', 28, 'Fiat, Citroën og Peugeot',
            'Brug årgangen på basiskøretøjet. Bodelen kan være registreret senere. Sammenlign dyserne og radioåbningen med ramme A og B i guiden. På Ducato fra 2021 skal du også tjekke rammens dybde.',
            item_link(5005, 'XBO 9″ IPS') . ' · ' . item_link(6746, 'XBO Plus 9″ QLED') . ' · ' . local_link('/instruktioner/#guide-xbo-ramme', 'Se rammerne'),
        ],
    ];
}

function buyer(): string {
    $html = '<main id="azdk-buy" lang="da"><header class="azdk-top">'
        . guide_image('bilradio', '', 2098, 749, true)
        . '<div class="azdk-wrap"><p class="azdk-eyebrow">AZOM &nbsp; / &nbsp; Købsguide</p>'
        . '<h1>Hvilken bilradio <br>passer til min bil?</h1>'
        . '<p>Start med mærke, model og årgang. Sammenlign derefter rammen, knapperne og bilens lydanlæg med produktbillederne. To biler fra samme år kan have forskellige radioer.</p>'
        . '<div class="azdk-actions"><a class="azdk-cta" href="#bilmodeller">Se eksempler på biler</a>'
        . link_to(wc_get_page_permalink('shop'), 'Find din bil i shoppen', 'azdk-light') . '</div></div></header>'
        . '<nav aria-label="Købsguidens afsnit"><div class="azdk-wrap">'
        . '<a href="#radio-eller-skaerm">Radio eller skærm</a><a href="#bilmodeller">Bilmærker</a>'
        . '<a href="#ekstraudstyr">Ekstraudstyr</a><a href="#tjekliste">Tjekliste før køb</a></div></nav>'
        . '<section id="radio-eller-skaerm" class="azdk-wrap azdk-section"><p class="azdk-eyebrow">01 &nbsp; / &nbsp; Hvad vil du beholde?</p>'
        . '<h2>Tre måder at få en ny skærm på</h2><div class="azdk-three">';
    $types = [
        ['radio', 'Bilradio i en modeltilpasset ramme', 'Skift hele radioen',
            'Vælg en modeltilpasset radio, hvis du vil skifte selve lydkilden og få en ny skærm i midterkonsollen. Sammenlign formen på fronten, og tjek stik, ratbetjening og eventuel original forstærker.',
            term_link(15, 'Se bilradioer')],
        ['skaerm', 'Bred erstatningsskærm til instrumentbordet', 'Behold det originale system',
            'En erstatningsskærm arbejder sammen med bilens egen radio. Det er især relevant ved f.eks. BMW iDrive. Tjek systemversionen, og undersøg, hvordan lyden sendes til bilens højttalere.',
            term_link(22, 'Se eksempler fra BMW')],
        ['dax3', 'Fritstående DAX3 på sin fod', 'Sæt en skærm på instrumentbordet',
            'En fritstående skærm giver dig CarPlay og Android Auto, mens originalradioen bliver siddende. Tjek strøm, plads og lydforbindelse. Vælg en placering med frit udsyn og fri plads til airbags.',
            item_link(7206, 'Se den fritstående DAX3')],
    ];
    foreach ($types as [$image, $alt, $title, $body, $link]) {
        $html .= '<article>' . guide_image($image, $alt, 360, 214)
            . '<h3>' . esc_html($title) . '</h3><p>' . esc_html($body) . '</p><div>' . $link . '</div></article>';
    }
    $html .= '</div><aside><h3>Passer en 1-DIN eller 2-DIN radio?</h3>'
        . '<p>En 2-DIN åbning er omtrent dobbelt så høj som en 1-DIN åbning. Mål bredde, højde og dybde i selve radioåbningen. Sammenlign målene med radioens kabinet, og husk plads til stik og kabler. Skærmens diagonalmål fortæller kun, hvor stor skærmen er.</p>'
        . term_link(31, 'Se universelle løsninger') . '</aside></section>'
        . '<div class="azdk-tone"><section id="bilmodeller" class="azdk-wrap azdk-section"><p class="azdk-eyebrow">02 &nbsp; / &nbsp; Model og årgang</p>'
        . '<h2>Se, hvad du skal tjekke på din bil</h2>'
        . '<p>Brug eksemplerne til at indsnævre valget. Se hele listen over årgange og varianter på den enkelte produktside.</p><div class="azdk-two">';
    foreach (model_examples() as [$title, $id, $label, $body, $links]) {
        $html .= '<article><h3>' . esc_html($title) . '</h3><p>' . esc_html($body) . '</p><div>' . $links
            . '</div><div class="azdk-all">' . term_link($id, 'Alle løsninger til ' . $label) . '</div></article>';
    }
    $html .= '</div><p class="azdk-other">Har du en anden bil? ' . link_to(wc_get_page_permalink('shop'), 'Find alle bilmærker i shoppen') . '</p></section></div>';
    $html .= '<section id="ekstraudstyr" class="azdk-wrap azdk-section"><p class="azdk-eyebrow">03 &nbsp; / &nbsp; Funktioner og ekstraudstyr</p>'
        . '<h2>Hvad følger med, og hvad skal du vælge til?</h2>';
    $questions = [
        ['Er Apple CarPlay og Android Auto inkluderet?',
            'Apple CarPlay viser understøttede apps fra din iPhone. Android Auto gør det samme for en kompatibel Android-telefon. Tjek den valgte variant og dine tilvalg. En radio med Android kan godt kræve et særskilt modul til telefonen.',
            item_link(4584, 'Tilvalg ved køb af ny radio') . ' · ' . item_link(11407, 'Eftermontering på AZOM') . ' · ' . local_link('/instruktioner/#guide-mobil', 'Forbind telefonen')],
        ['Kan jeg beholde knapperne på rattet?',
            'Det afhænger af bilens styring og det medfølgende kabelsæt. En CAN-boks oversætter signaler fra bilen til radioen. På visse biler med analog styring indlæres knapperne i radioens menu. Tjek, hvilket sæt din bil bruger.',
            local_link('/instruktioner/#guide-can', 'Se CAN-boksen') . ' · ' . local_link('/instruktioner/#guide-rat', 'Læs om ratbetjening')],
        ['Kan jeg bruge mit originale bakkamera?',
            'Et originalt kamera kan kræve en adapter til billedsignal og strømforsyning. Tjek bilens udstyr og kameraets forbindelse, inden du bestiller. Et gult stik alene fortæller ikke, om systemerne passer sammen.',
            local_link('/instruktioner/#guide-originalkamera', 'Tjek det originale kamera') . ' · ' . local_link('/instruktioner/#guide-bakkamera', 'Se tilslutning af nyt kamera')],
        ['Hvad kræver DAB+?',
            'Se, om din radio leveres med en DAB+-modtager og antenne. AZOMs USB-sæt kræver en ledig USB-port og plads på forruden til antennen. Tjek antenneplaceringen, før du sætter den fast.',
            local_link('/instruktioner/#guide-dab', 'Se DAB+-antennen og appen')],
        ['Hvad gør jeg, hvis bilen har en original forstærker?',
            'Se efter et navn som BOSE, JBL eller Dynaudio på højttalergitrene. Tag et foto, og få bekræftet, hvilket kabel eller interface du skal bruge for at bevare lyden. Det er især vigtigt, hvis anlægget bruger optisk fiber.',
            term_link(341, 'Se tilbehør og adaptere') . ' · ' . local_link('/instruktioner/#guide-lyd', 'Få hjælp til lyd')],
    ];
    foreach ($questions as $i => [$q, $answer, $links]) {
        $html .= '<details' . ($i ? '' : ' open') . '><summary>' . esc_html($q) . '</summary><p>' . esc_html($answer)
            . '</p><div>' . $links . '</div></details>';
    }
    return $html . '</section><div class="azdk-bottom"><section class="azdk-wrap azdk-section" id="tjekliste">'
        . '<div><p class="azdk-eyebrow">04 &nbsp; / &nbsp; Tjekliste før køb</p><h2>Få hjælp til at vælge</h2>'
        . '<p>Send os disse oplysninger, mens den originale radio stadig sidder i bilen. Undlad personlige oplysninger på billederne.</p>'
        . '<div class="azdk-actions">' . local_link('/contact/', 'Kontakt AZOM', 'azdk-cta')
        . local_link('/instruktioner/', 'Se monteringsguiden', 'azdk-light') . '</div></div>'
        . '<ol><li>Mærke, model, modelår og eventuel modelkode.</li><li>Et foto af hele midterkonsollen med luftdyser og knapper.</li>'
        . '<li>Et nærbillede af radioens hovedmenu og betjening.</li>'
        . '<li>Det, du vil beholde, f.eks. bakkamera, ratknapper eller forstærker.</li></ol></section></div></main>';
}
