<?php
namespace AzomDK\Search;
defined('ABSPATH') || exit;

/** The themes use a fixed-height, mouse-only disclosure. Keep each original answer intact. */
function terms_disclosures(string $html): string {
    $panel = '~<div data-w-id="[a-f0-9-]+" class="faq01_click_wrap">\s*'
        . '<div class="faq01_block(?: faq02_middle_block)?">\s*<h3 class="faq01_h6">([^<]+)</h3>\s*'
        . '<img [^>]+class="faq01_icon">\s*</div>\s*'
        . '<div (?:style="height:0px" )?class="faq01-comment(?: faq02_bottom_block)?">\s*'
        . '(<p class="faq01_paragraph(?:-2)?">.*?</p>)\s*</div>\s*</div>~s';
    return preg_replace_callback($panel, static function ($m) {
        $question = match ($m[1]) {
            'Hvilke vekselkurser bruger du?' => 'Hvilke betalingsmetoder kan jeg bruge?',
            'Reservationer og tidligere majuer' => 'Forbehold og force majeure',
            default => $m[1],
        };
        $marker = match ($question) {
            'Hvordan behandles mine personoplysninger?' => ' data-azdk-privacy',
            'Hvilke forsendelsesmetoder tilbyder du?' => ' id="leveringsvilkaar"',
            default => '',
        };
        return '<details class="azdk-terms"' . $marker . '><summary><h3 class="faq01_h6">' . $question
            . '</h3></summary><div class="azdk-answer">' . $m[2] . '</div></details>';
    }, $html) ?? $html;
}

/** Only this export inserts the CAPTCHA after the submit button, in an invalid paragraph. */
function recovery_form(string $html): string {
    $pattern = '~(<input [^>]*class="button-azom create-new-pw w-button"[^>]*>)'
        . '((?:\s*<input [^>]*type="hidden"[^>]*>)*\s*)<p class="lost-form-captcha">\s*'
        . '<label><b>Captcha </b><span class="required">\*</span></label>\s*'
        . '(?:<div style="clear:both;"></div>){2}(<img [^>]+>)'
        . '<label>Type the text displayed above:</label>\s*'
        . '(<input id="captcha_code" name="captcha_code" [^>]+>)\s*</p>~';
    return preg_replace_callback($pattern, static function ($m) {
        $image = str_contains($m[3], ' alt=') ? $m[3] : str_replace('<img ', '<img alt="Sikkerhedsbillede" ', $m[3]);
        return $m[2] . '<div class="azdk-captcha"><label for="captcha_code">Skriv tegnene fra billedet</label>'
            . $image . $m[4] . '</div>' . $m[1];
    }, $html, 1) ?? $html;
}

/** The Udesly sign-up form does not run WooCommerce's registration hooks. */
function registration_privacy(string $html, string $url, string $notice): string {
    if ($url === '' || !str_contains($html, 'udesly-wp-ajax="register"')) return $html;
    return preg_replace_callback('~<form\b[^>]*\budesly-wp-ajax="register"[^>]*>.*?</form>~is', static function ($match) use ($url, $notice) {
        $form = $match[0];
        if (str_contains($form, 'woocommerce-privacy-policy-link') || str_contains($form, esc_url($url))) return $form;
        $submit = strpos($form, '<input type="submit"');
        if ($submit === false) return $form;
        if (!str_contains($notice, esc_url($url))) {
            $notice = '<p>Læs vores <a href="'.esc_url($url).'" target="_blank" rel="noopener">privatlivspolitik</a>.</p>';
        }
        return substr_replace($form, '<div class="woocommerce-privacy-policy-text">'.$notice.'</div>', $submit, 0);
    }, $html, 1) ?? $html;
}

function storefront_copy(string $html): string {
    if (is_front_page()) {
        $html = strtr($html, [
            'Gratis fragt med hjemmelevering i hele Europa.' => 'Gratis hjemmelevering i hele Danmark.',
            '<h3 class="features_azom_1_card_title">SUPPORT DØGNET RUNDT</h3>' =>
                '<h3 class="features_azom_1_card_title">' . local_link('/contact/#azc-form-heading', 'Kundeservice', 'azdk-service') . '</h3>',
            'Hjælpesektioner (downloads og info) og online support.' =>
                'Få hjælp til valg af bilradio, montering og din ordre.',
        ]);
    } elseif (is_page(3922)) {
        $html = str_replace('class="contact_link">Azom.se - FB</a>', 'class="contact_link">AZOM Danmark på Facebook</a>', $html);
    } elseif (is_page(3923)) {
        $html = strtr($html, [
            '<span>Svar inden for 24 timer</span>' => '<span>Typisk svar inden for 24 timer</span>',
            'Vælg emne nedenfor — vi svarer typisk inden for 24 timer.</p>' => 'Vælg et emne, og skriv til os nedenfor.</p>',
            '<div class="azc-faq-answer">Vi tilbyder gratis fragt på alle bestillinger.' =>
                '<div class="azc-faq-answer">Vi tilbyder gratis hjemmelevering i hele Danmark uden minimumskøb eller fragttillæg. Læs vores '
                . local_link('/terms-of-use/#leveringsvilkaar', 'leveringsvilkår') . '.',
        ]);
    } elseif (is_page(3926)) {
        // Match only the imported copy. An editor's updated conditions must win.
        $html = terms_disclosures(strtr($html, [
            'Vi tilbyder altid alle vores kunder gratis hjemmelevering til en værdi af ca. 299 kr.' =>
                'Vi tilbyder gratis hjemmelevering i hele Danmark uden minimumskøb eller fragttillæg.',
            'Hvis du bor i et såkaldt "Remote Area"-område, kan der i sjældne tilfælde blive lagt et tillæg på 99 kr. til leveringsprisen ved betaling.' => '',
            'Du kan betale med Klarna eller med VISA, Mastercard, American Express eller Discover via betalingsløsningen Stripe, som Azom.dk primært bruger til kortbetalinger.' =>
                'Du kan se de tilgængelige betalingsmetoder i kassen, før du bekræfter dit køb.',
        ]));
    }
    if (str_contains($html, 'udesly-wp-ajax="register"') && function_exists('wc_get_privacy_policy_text')) {
        // This runs in an output handler. Use the string helpers, never another output buffer.
        $notice = wc_replace_policy_page_link_placeholders(wc_get_privacy_policy_text('registration'));
        $html = registration_privacy($html, get_privacy_policy_url(), wp_kses_post(wpautop($notice)));
    }
    if (str_contains($html, 'class="sign-in-hero"')) {
        $html = strtr(recovery_form($html), [
            '<label>Type the text displayed above:</label>' => '<label for="captcha_code">Indtast teksten fra billedet ovenfor</label>',
            'Indtast din e-mailadresse for at modtage instruktioner.' =>
                'Skriv din e-mailadresse eller dit brugernavn. Vi sender et link til at nulstille din adgangskode.',
            'Vi har sendt et link til nulstilling af<br>link til din adgangskode<br>e-mailadresse!' =>
                'Tjek din e-mail for et link til at nulstille din adgangskode.',
        ]);
        if (!str_contains($html, '<h1') && preg_match('~<form [^>]*udesly-wp-ajax="(register|login)"~', $html, $form)) {
            $heading = $form[1] === 'login' ? 'Log ind' : 'Opret konto';
            $html = preg_replace('~<div class="signin-form-block w-form">~', '<h1 class="azdk-signin">' . $heading . '</h1>$0', $html, 1) ?? $html;
        }
    }
    return $html;
}

/** Keep all original field names, destinations and business logic. Only correct the imported labels. */
function customer_input(\WP_HTML_Tag_Processor $p, array &$controls): void {
    $type = $p->get_attribute('type');
    $name = $p->get_attribute('name');
    if ($type === 'search' && $name === 's' && $p->get_attribute('id') === 'search') {
        $p->remove_attribute('autofocus');
        $p->set_attribute('aria-label', 'Søg efter bilmodel, produkt eller varenummer');
        $p->set_attribute('placeholder', 'Søg i butikken…');
        if (!$p->has_class('search-input-4')) {
            $p->remove_attribute('id');
        } elseif (is_search() && !$p->get_attribute('value')) {
            $p->set_attribute('value', search_text());
        }
        $controls['next_submit'] = true;
    } elseif ($type === 'hidden' && $name === 'post_type' && $p->get_attribute('id') === 'post_type') {
        $p->remove_attribute('id');
    } elseif ($type === 'submit' && (!empty($controls['next_submit']) || $p->has_class('search-button-3'))) {
        $p->set_attribute('aria-label', 'Søg');
        $controls['next_submit'] = false;
    } elseif ($p->has_class('bottom_signup_input') && $type === 'email') {
        if (!empty($controls['account_email']) && $p->get_attribute('id') === 'email-2') {
            $p->set_attribute('id', 'azdk-newsletter-email');
        }
        if ($p->get_attribute('placeholder') === 'Din e-postadresse...') {
            $p->set_attribute('placeholder', 'Din e-mailadresse…');
        }
        $p->set_attribute('aria-label', 'E-mailadresse til nyhedsbrevet');
        $p->set_attribute('autocomplete', 'email');
    } elseif ($p->has_class('submit-azom-button-main') && $p->get_attribute('value') === 'Abonner nå') {
        $p->set_attribute('value', 'Tilmeld dig');
    } elseif ($p->has_class('text-field-5') || ($name === 'user_login' && $p->has_class('text-field-6'))) {
        if ($name === 'email' && $p->get_attribute('id') === 'email-2') {
            $controls['account_email'] = true;
        }
        $fields = [
            'E-post eller användarnamn'=>['E-mail eller brugernavn','username'],
            'Namn'=>['Fornavn','given-name'], 'Efternamn'=>['Efternavn','family-name'],
            'Användarnamn'=>['Brugernavn','username'], 'E-post'=>['E-mail','email'],
            'Lösenord'=>['Adgangskode',$name === 'pwd' ? 'current-password' : 'new-password'],
            'Bekräfta lösenord'=>['Gentag adgangskoden','new-password'],
        ];
        $field = $fields[(string) $p->get_attribute('placeholder')] ?? null;
        if ($field) {
            $p->set_attribute('placeholder', $field[0]);
            $p->set_attribute('aria-label', $field[0]);
            $p->set_attribute('autocomplete', $field[1]);
        }
    } elseif ($type === 'submit' && $p->has_class('button-azom')) {
        $labels = ['Logga in'=>'Log ind', 'Skapa konto'=>'Opret konto', 'Skapa nytt lösenord'=>'Få tilsendt et link'];
        $label = $labels[(string) $p->get_attribute('value')] ?? '';
        if ($label !== '') {
            $p->set_attribute('value', $label);
            $p->set_attribute('data-wait', 'Vent venligst…');
        }
    }
}

/** Keep the checkout and all private product markup outside the HTML processor. */
function payment_support(string $html): string {
    $html = support_footer($html);
    $start = strpos($html, '<div class="bottom_newsletter_signup ');
    $end = $start === false ? false : strpos($html, '</footer>', $start);
    if ($end === false || !class_exists('\WP_HTML_Tag_Processor')) {
        return $html;
    }
    // The exported cookie notice directly precedes the newsletter on some product templates.
    $notice = banner_offset($html, max(0, $start - 5000));
    if ($notice !== false && $notice < $start) {
        $banner = substr($html, $notice, $start - $notice);
        if (str_contains($banner, 'class="banner-author"') && !str_contains($banner, '<form')) {
            $start = $notice;
        }
    }
    $length = $end + strlen('</footer>') - $start;
    $footer = substr($html, $start, $length);
    if (!str_contains($footer, '<footer class="f01"') || str_contains($footer, 'add-to-cart')) {
        return $html;
    }
    try {
        return substr_replace($html, attributes($footer, ['product'=>false]), $start, $length);
    } catch (\Throwable $e) {
        return $html;
    }
}

/** Update only controls identified by the Danish theme. No class-wide rewriting of form data. */
function storefront_controls(\WP_HTML_Tag_Processor $p, array &$controls): void {
    switch ($p->get_tag()) {
        case 'INPUT':
            customer_input($p, $controls);
            break;
        case 'DIV':
            if ($p->has_class('search-wrapper') && $p->has_class('in-white')) {
                $p->set_attribute('role', 'button');
                $p->set_attribute('tabindex', '0');
                $p->set_attribute('aria-controls', 'azdk-site-search');
                $p->set_attribute('aria-label', 'Søg i butikken');
                $p->set_attribute('aria-expanded', 'false');
            } elseif ($p->has_class('search-bar')) {
                $p->set_attribute('id', 'azdk-site-search');
            } elseif ($p->get_attribute('id') === 'w-node-_33d2f058-eb0a-6998-ec91-9b3b9afa6696-ec951d69' && $p->has_class('product')) {
                $p->remove_attribute('id');
                $p->add_class('azdk-featured-card');
            } elseif ($p->get_attribute('id') === 'ask_ai_main_div') {
                if (!empty($controls['review_slot'])) {
                    $p->remove_attribute('id');
                }
                $controls['review_slot'] = true;
            }
            break;
        case 'FORM':
            if ($p->get_attribute('id') === 'email-form') {
                if ($p->has_class('bottom_signup_form') && !empty($controls['account_form'])) {
                    $p->set_attribute('id', 'azdk-newsletter-form');
                } elseif (in_array($p->get_attribute('udesly-wp-ajax'), ['login','register'], true)) {
                    $controls['account_form'] = true;
                }
            }
            if ($p->has_class('search-nav')) {
                $p->set_attribute('role', 'search');
                $p->set_attribute('aria-label', 'Produktsøgning');
            }
            $controls['next_submit'] = false;
            break;
        case 'A':
            $href = $p->get_attribute('href');
            if ($href === '#' && $p->has_class('link_policies_newsletter')) {
                $p->set_attribute('href', home_url('/terms-of-use/'));
            } elseif ($href === '#' && ($p->has_class('logo_bottom_signup') || $p->has_class('signin-logo-block'))) {
                $p->set_attribute('href', home_url('/'));
                $p->set_attribute('aria-label', 'AZOM Danmark – forside');
            } elseif ($href === '#' && $p->has_class('nav02_link') && $p->has_class('coming_soon')) {
                $p->set_attribute('href', home_url('/contact/#azc-form-heading'));
            } elseif ($p->has_class('f01_link') && $p->has_class('coming_soon') && in_array($href, ['privacy-policy',home_url('/instruktioner/')], true)) {
                $p->set_attribute('href', home_url('/contact/#azc-faq-heading'));
            }
            break;
    }
}
