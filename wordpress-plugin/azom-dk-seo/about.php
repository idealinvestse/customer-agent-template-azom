<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

/**
 * The exported template has a hidden demo company and its only H1 in a dummy blog.
 * Restrict changes to the exact reviewed section. A later theme edit takes precedence.
 */
function about_markup(string $html): string {
    $from = strpos($html, '<div class="section_about_01">');
    $to = $from !== false ? strpos($html, '<div class="section_03">', $from) : false;
    if ($to === false) {
        return $html;
    }
    $section = substr($html, $from, $to - $from);
    $canonical = trim(preg_replace(['~\s+~u', '~\?v=[0-9]+~'], [' ', ''], $section) ?? '');
    if (hash('sha256', $canonical) !== '6366357a1a0d63719983dfde640621356f2c076d3943e0d70b0ba11bd0630aad') {
        return $html;
    }
    $demo = strpos($section, '<div class="container_about01">');
    if ($demo === false) {
        return $html;
    }
    // Preserve the template's visible layout, photos and four customer statements.
    $section = substr($section, 0, $demo) . '</div>';
    $section = strtr($section, [
        '<div class="section_about_01">' => '<div class="section_about_01 azdk-about">',
        '<div class="heading-jumbo-2 white">OM OS<br></div>' => '<h1 class="heading-jumbo-2 white">Om AZOM Danmark</h1>',
        'VISION OG LIDT OM OS HOS AZOM' => 'Bilradioer, skærme og hjælp til montering',
        'AZOM.DK ENDELIG ONLINE' => 'AZOM.DK',
        '<h3 class="c07_h3">AZOM ÅBNER I DANMARK.<br></h3>' => '<h2 class="c07_h3">Fra Sverige til Danmark</h2>',
        '<h3 class="c07_h3">AZOM – BEDRE KVALITET TIL BEDRE PRIS.<br></h3>' => '<h2 class="c07_h3">Hvad passer i din bil?</h2>',
        'LEVERER HURTIGERE OG BEDRE TIL DEN RETTE PRIS' => 'Model, årgang og originalradio',
        '<h4 class="c07_h4">Tryg handel</h4>' => '<h3 class="c07_h4">Før du bestiller</h3>',
        '<h4 class="c07_h4_under">TRYG HANDEL PÅ VORES HJEMMESIDE</h4>' => '<div class="c07_h4_under">Tjek instrumentbordet</div>',
        '<h4 class="c07_h4">NEM SHOPPING</h4>' => '<h3 class="c07_h4">Ved montering</h3>',
        '<h4 class="c07_h4_under">Moderne og nem shopping</h4>' => '<div class="c07_h4_under">Find din vejledning</div>',
        '<h4 class="c07_h4">Fri fragt</h4>' => '<h3 class="c07_h4">Efter købet</h3>',
        '<h4 class="c07_h4_under">Fri fragt med hjemmelevering</h4>' => '<div class="c07_h4_under">Levering og retur</div>',
        'KVALITET TIL DEN RETTE PRIS' => 'BILENS UDSTYR',
        '<h3 class="con_01_h3">KUN CERTIFICEREDE <span class="con01-green_font">KVALITETSVARER.</span></h3>' =>
            '<h2 class="con_01_h3">Vil du beholde <span class="con01-green_font">ratbetjeningen?</span></h2>',
        'AZOM MEDIEAFSPILLER' => 'HJÆLP HOS AZOM',
        '<h3 class="c01_h3">Kvalitetsprodukter til <span class="c01_focus_colour">halv </span>markedsprisen</h3>' =>
            '<h2 class="c01_h3">Send et <span class="c01_focus_colour">foto</span> af din radio</h2>',
    ]);
    $choice = guide_active() ? local_link('/afspillere/', 'Brug købsguiden') : link_to(wc_get_page_permalink('shop'), 'Se udvalget');
    $paragraphs = [
        'AZOM er et svensk mærke med speciale i bilradioer, skærme og tilbehør. På azom.dk kan du sammenligne modeller på dansk og få hjælp til at vælge udstyr til din bil.',
        'To biler fra samme år kan have forskellige stik, rammer og lydanlæg. Derfor viser vi, hvad du skal kigge efter på din nuværende radio, før du vælger en ny. ' . $choice . ' til at sammenligne en ny radio, en erstatningsskærm og en fritstående skærm.',
        'Sammenlign formen på radioen og placeringen af knapperne med produktbillederne. Start med ' . link_to(wc_get_page_permalink('shop'), 'bilens mærke og model') . '.',
        'Søg på bilmodel eller varenummer i vores ' . local_link('/instruktioner/', 'monteringsvejledninger') . '. Her finder du billeder af stik og hjælp til kamera, DAB+ og CarPlay.',
        'Se ' . local_link('/terms-of-use/', 'fragt og retur') . ' for levering, betaling og fortrydelse. Har du spørgsmål til en ordre, kan du skrive til os med dit ordrenummer.',
        'Ratknapper, bakkamera og en original forstærker kan kræve en særlig adapter. Fortæl os, hvilke funktioner du gerne vil beholde, når du skifter radio.',
        'Tag et billede af hele midterkonsollen, så vi kan se rammen, ventilationsdyserne og knapperne. Giv også besked, hvis din bil har en separat skærm eller en medieenhed i handskerummet.',
        'Skriv bilens mærke, model og årgang, og vedhæft gerne et foto i en e-mail til ' . link_to('mailto:info@azom.dk', 'info@azom.dk') . '. Undgå billeder med personlige oplysninger.',
        'Har du allerede en AZOM-radio, så oplys også modelnavn eller varenummer. Du kan også ' . local_link('/contact/', 'bruge kontaktformularen') . '.',
    ];
    $i = 0;
    $section = preg_replace_callback('~(<p [^>]*class="(?:c08_paragraph_01|c07_paragraph|con01_para_2 white|con_para_1 _2|c01_paragraph(?:_02)?)">).*?</p>~s',
        static function ($match) use ($paragraphs, &$i) {
            return $match[1] . ($paragraphs[$i++] ?? '') . '</p>';
        }, $section);
    if (!$section || $i !== count($paragraphs) || !str_contains($section, '<h1 ')) {
        return $html;
    }
    return substr_replace($html, $section, $from, $to - $from);
}

/** Keep a single service link in the contact column, using the existing message icon. */
function support_footer(string $html): string {
    // The exported address mixed a Danish country label with a Swedish address.
    // Show only the brand until the owner publishes a confirmed profile.
    $legacy = '<span class="text-span-contact-footer">Danmark<br>Tångringsgatan 6,<br>784 30 Borlänge</span>';
    if (str_contains($html, $legacy)) {
        $lines = (array) apply_filters('azom_dk_store_contact_lines', ['AZOM Danmark']);
        $lines = array_filter($lines, 'is_string');
        $html = str_replace($legacy, '<span class="text-span-contact-footer">' .
            implode('<br>', array_map('esc_html', $lines ?: ['AZOM Danmark'])) . '</span>', $html);
    }
    $hours = '<span class="text-span-contact-footer">Man. - fre. / 9.00-18.00</span>';
    if (!str_contains($html, $hours)) {
        return $html;
    }
    $link = local_link('/contact/#azc-form-heading', 'Kundeservice', 'footer_contact');
    $form = '~<a href="' . preg_quote(home_url('/contact/'), '~') . '" (?:aria-current="page" )?class="footer_contact(?: w--current)?">'
        . '<span class="text-span-kontakt-form">Kontaktformular</span></a>~';
    $clock = '~<div class="footer_contact_wrap">\s*<img [^>]*class="footer-icon-contact worktimes"[^>]*>\s*'
        . '<div class="text_normal footer">' . preg_quote($hours, '~') . '</div>\s*</div>~';
    if (preg_match($form, $html) && preg_match($clock, $html)) {
        $without_clock = preg_replace($clock, '', $html);
        if (is_string($without_clock)) {
            return preg_replace_callback($form, static fn() => $link, $without_clock) ?? $html;
        }
    }
    // Older layouts may have just the hours row. Never remove the only way to reach support.
    return str_replace($hours, '<span class="text-span-contact-footer">' . $link . '</span>', $html);
}

/** Leave revised editorial copy alone. Only target the Danish export's original support rows. */
function support_details(string $html): string {
    if (is_page(3922)) {
        $html = strtr($html, [
            '<div class="paragraph-tiny-2 lighter">Man. - søn., 9.00-18.00<br></div>' => '',
            '<a href="' . home_url('/contact/') . '" target="_blank" class="contact_link online_form">Hurtig formular</a>'
                => local_link('/contact/#azc-form-heading', 'Kundeservice', 'contact_link online_form'),
        ]);
    }
    if (is_page(3923) && str_contains($html, '<div class="azc-info-val">Man.–søn. 09.00–17.00</div>')) {
        $html = preg_replace(
            '~<span class="azc-info-icon" aria-hidden="true">\s*<svg [^>]*><circle cx="12" cy="12" r="9"\s*/>'
            . '<polyline points="12 7 12 12 15.5 14"\s*/></svg>\s*</span>(?=\s*<div class="azc-info-body">\s*<div class="azc-info-label">Åbningstid</div>)~',
            '<span class="azc-info-icon" aria-hidden="true"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M21 15a3 3 0 0 1-3 3H9l-6 4V6a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3Z"/></svg></span>',
            $html, 1
        ) ?? $html;
        $html = strtr($html, [
            '<div class="azc-info-label">Åbningstid</div>' => '',
            '<div class="azc-info-val">Man.–søn. 09.00–17.00</div>' => '<div class="azc-info-val">' . link_to('#azc-form-heading', 'Kundeservice') . '</div>',
            '<div class="azc-info-hint">E-mail besvares løbende alle ugens dage</div>' => '',
        ]);
    }
    return support_footer($html);
}
