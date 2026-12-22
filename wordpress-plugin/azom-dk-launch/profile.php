<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

/** A draft never supplies customer-facing defaults. */
function fields(): array {
    return [
        'name'     => ['Juridiskt företagsnamn', 120],
        'country'  => ['Registreringsland', 2],
        'number'   => ['Organisationsnummer eller CVR', 32],
        'vat'      => ['Momsnummer med landskod', 24],
        'email'    => ['E-post för integritetsfrågor', 150],
        'street'   => ['Gatuadress', 110],
        'street2'  => ['Adressrad 2', 100],
        'postcode' => ['Postnummer', 16],
        'city'     => ['Ort', 80],
        'mode'     => ['Butiksadress i WooCommerce', 12],
        'dk_street'   => ['Dansk gatuadress', 110],
        'dk_street2'  => ['Adressrad 2 i Danmark', 100],
        'dk_postcode' => ['Danskt postnummer', 4],
        'dk_city'     => ['Dansk ort', 80],
        'invoice'  => ['Uppdatera PDF-underlag', 1],
    ];
}

function defaults(): array {
    return array_replace(array_fill_keys(array_keys(fields()), ''), [
        'email'=>'info@azom.dk', 'mode'=>'keep', 'invoice'=>'0',
    ]);
}

function countries(): array {
    return ['DK'=>'Danmark', 'SE'=>'Sverige', 'NO'=>'Norge'] + WC()->countries->get_countries();
}

function option_profile(string $key): array {
    $data = get_option($key, []);
    if (!is_array($data)) {
        return [];
    }
    return array_intersect_key(array_filter($data, 'is_string'), fields());
}

function read_form(array $input): array {
    $data = defaults();
    $errors = [];
    foreach (fields() as $key => [$title, $length]) {
        $raw = $input[$key] ?? '';
        if (!is_string($raw) || strlen($raw) > $length * 4 || preg_match('/[\x00-\x1f<>]/', $raw)) {
            $errors[$key] = 'Kontrollera fältet ' . $title . '.';
            continue;
        }
        $value = trim(sanitize_text_field($raw));
        if (mb_strlen($value) > $length || $value !== trim($raw)) {
            $errors[$key] = 'Kontrollera innehåll och längd i fältet ' . $title . '.';
            continue;
        }
        $data[$key] = $value;
    }
    $data['invoice'] = $data['invoice'] === '1' ? '1' : '0';
    $data['vat'] = strtoupper(str_replace(' ', '', $data['vat']));
    if (in_array($data['country'], ['DK', 'NO'], true)) {
        $data['postcode'] = str_replace(' ', '', $data['postcode']);
    }
    if (!in_array($data['mode'], ['keep','company','separate'], true)) {
        $errors['mode'] = 'Välj hur adressen ska användas i WooCommerce.';
    }
    if ($data['country'] !== '' && !array_key_exists($data['country'], countries())) {
        $errors['country'] = 'Välj ett land i listan.';
    }
    return [$data, $errors];
}

function identity_errors(array $p): array {
    $errors = [];
    foreach (['name','country','number','street','postcode','city','email'] as $key) {
        if (trim($p[$key]) === '') {
            $errors[$key] = 'Fyll i ' . mb_strtolower(fields()[$key][0]) . '.';
        }
    }
    if (!isset(countries()[$p['country']])) {
        $errors['country'] = 'Välj bolagets registreringsland.';
    }
    if (!is_email($p['email'])) {
        $errors['email'] = 'Ange en giltig e-postadress.';
    }
    $digits = ['DK'=>8, 'SE'=>10, 'NO'=>9][$p['country']] ?? 0;
    $num = str_replace([' ', '-'], '', $p['number']);
    if ($digits && !preg_match('/^[0-9]{' . $digits . '}$/D', $num)) {
        $errors['number'] = 'Ange ' . $digits . ' siffror för det valda landet. Momsnummer har ett eget fält.';
    } elseif (!$digits && !preg_match('/^[\p{L}\d][\p{L}\d .\/-]{1,31}$/uD', $p['number'])) {
        $errors['number'] = 'Kontrollera bolagets registreringsnummer.';
    }
    if ($p['vat'] !== '' && !preg_match('/^[A-Z]{2}[0-9A-Z]{2,20}$/D', $p['vat'])) {
        $errors['vat'] = 'Ange momsnummer inklusive landskod, eller lämna fältet tomt.';
    }
    $size = ['DK'=>4, 'SE'=>5, 'NO'=>4][$p['country']] ?? 0;
    if ($size && !preg_match('/^[0-9]{' . $size . '}$/D', str_replace(' ', '', $p['postcode']))) {
        $errors['postcode'] = 'Postnumret ska ha ' . $size . ' siffror.';
    }
    return $errors;
}

function publication_errors(array $p): array {
    $errors = identity_errors($p);
    if ($p['mode'] !== 'keep' && get_option('woocommerce_default_country') !== 'DK') {
        $errors['mode'] = 'Kontrollera WooCommerce basland. Det måste vara Danmark för att adressen ska uppdateras här.';
    } elseif ($p['mode'] === 'company' && $p['country'] !== 'DK') {
        $errors['mode'] = 'Bolaget har en utländsk adress. Ange en separat dansk butiksadress eller behåll nuvarande inställning.';
    } elseif ($p['mode'] === 'separate') {
        foreach (['dk_street', 'dk_city'] as $key) {
            if ($p[$key] === '') {
                $errors[$key] = 'Fyll i ' . mb_strtolower(fields()[$key][0]) . '.';
            }
        }
        if (!preg_match('/^[0-9]{4}$/D', $p['dk_postcode'])) {
            $errors['dk_postcode'] = 'Ange ett danskt postnummer med fyra siffror.';
        }
    }
    return $errors;
}

function published(): array {
    $p = option_profile(PROFILE);
    return $p && !identity_errors($p + defaults()) ? $p + defaults() : [];
}

function company_lines(array $p): array {
    if (!$p) {
        return [];
    }
    return array_values(array_filter([
        $p['name'], ($p['country'] === 'DK' ? 'CVR ' : 'Reg.nr. ') . $p['number'],
        $p['street'], $p['street2'], trim($p['postcode'] . ' ' . $p['city']),
        countries()[$p['country']] ?? '', $p['vat'] ? 'Momsnr. ' . $p['vat'] : '',
    ], static fn($s) => $s !== ''));
}

function woo_address(array $p): array {
    if ($p['mode'] === 'keep') {
        return [];
    }
    $prefix = $p['mode'] === 'company' ? '' : 'dk_';
    return [
        'woocommerce_store_address'   => $p[$prefix . 'street'],
        'woocommerce_store_address_2' => $p[$prefix . 'street2'],
        'woocommerce_store_postcode'  => str_replace(' ', '', $p[$prefix . 'postcode']),
        'woocommerce_store_city'      => $p[$prefix . 'city'],
    ];
}

/** Map the default language only. Do not edit historical order data or other PDF options. */
function invoice_settings(array $current, array $p): array {
    $values = [
        'shop_name'=>$p['name'], 'shop_address_line_1'=>$p['street'], 'shop_address_line_2'=>$p['street2'],
        'shop_address_city'=>$p['city'], 'shop_address_postcode'=>$p['postcode'], 'shop_address_country'=>$p['country'],
        'shop_email_address'=>$p['email'],
    ];
    // Replace a copied NO footer only. Preserve any subsequent custom footer.
    if (preg_match('~\bazom\.no\b~i', (string) ($current['footer']['default'] ?? ''))) {
        $values['footer'] = 'azom.dk · ' . $p['email'];
    }
    foreach ($values as $key => $value) {
        $current[$key]['default'] = $value;
    }
    $current['coc_number'] = $p['number'];
    $current['vat_number'] = $p['vat'];
    return $current;
}
