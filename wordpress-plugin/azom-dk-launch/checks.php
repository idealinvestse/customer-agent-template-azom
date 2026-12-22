<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

function setting_link(string $tab): string {
    return admin_url('admin.php?page=wc-settings&tab=' . $tab);
}

function store_label(): string {
    return implode(', ', array_filter([
        get_option('woocommerce_store_address'), get_option('woocommerce_store_address_2'),
        trim(get_option('woocommerce_store_postcode') . ' ' . get_option('woocommerce_store_city')),
        get_option('woocommerce_default_country'),
    ]));
}

function same_store(array $p): bool {
    if (!$p || $p['mode'] === 'keep' || get_option('woocommerce_default_country') !== 'DK') {
        return false;
    }
    foreach (woo_address($p) as $key => $value) {
        if ((string) get_option($key, '') !== $value) {
            return false;
        }
    }
    return true;
}

/** Present facts on this site only. No account IDs, merchant keys, network access or synthetic checkouts. */
function checks(array $live): array {
    $rows = [];
    $dk = get_option('woocommerce_default_country') === 'DK' && get_woocommerce_currency() === 'DKK';
    $delivery = $dk && free_delivery() && array_keys(WC()->countries->get_shipping_countries()) === ['DK'];
    $rows[] = ['Hemleverans', $delivery ? 'ok' : 'review',
        $delivery ? '0 DKK i hela Danmark. Inget minimibelopp.' : 'Kontrollera leveransländer, zoner och fraktvillkor.',
        'Fraktzoner', setting_link('shipping')];
    $rates = \WC_Tax::get_base_tax_rates('');
    $tax = $dk && wc_tax_enabled() && wc_prices_include_tax() && count($rates) === 1
        && (float) reset($rates)['rate'] === 25.0 && get_option('woocommerce_tax_display_shop') === 'incl'
        && get_option('woocommerce_tax_display_cart') === 'incl';
    $rows[] = ['Moms', $tax ? 'ok' : 'review',
        $tax ? '25 % ingår i priserna i butik och kassa.' : 'Kontrollera valuta, skattesatser och prisvisning.',
        'Momsinställningar', setting_link('tax')];
    $policy = (int) get_option('wp_page_for_privacy_policy');
    $ok = $policy && get_privacy_policy_url() && trim((string) get_post_field('post_content', $policy))
        && str_contains((string) get_option('woocommerce_checkout_privacy_policy_text'), '[privacy_policy]')
        && str_contains((string) get_option('woocommerce_registration_privacy_policy_text'), '[privacy_policy]');
    $current = policy_page();
    $consistent = $live && $current && next_policy($current->post_content, $live, $live) !== null;
    $policyNote = match (true) {
        !$ok => 'Granska policy, kassa och registrering.',
        !$live => 'Policyn är länkad. Bekräfta ansvarigt bolag före lansering.',
        !$current => 'Vald integritetssida måste vara publicerad med adressen privatlivspolitik och utan lösenordsskydd.',
        !$consistent => 'Bolagsavsnittet på integritetssidan skiljer sig från publicerad profil. Granska texten.',
        default => 'Kassa och registrering länkar till policyn. Bolagsuppgifterna stämmer.',
    };
    $rows[] = ['Integritet', $ok && $consistent ? 'ok' : 'review', $policyNote,
        $policy ? 'Redigera policy' : 'Välj sida', $policy ? admin_url('post.php?post=' . $policy . '&action=edit') : admin_url('options-privacy.php')];

    $kco = get_option('woocommerce_kco_settings', []);
    $s = is_array($kco) ? $kco : [];
    $on = ($s['enabled'] ?? '') === 'yes';
    $test = ($s['testmode'] ?? '') === 'yes';
    $credentials = !empty($s['merchant_id_eu']) && !empty($s['shared_secret_eu']);
    $testCredentials = !empty($s['test_merchant_id_eu']) && !empty($s['test_shared_secret_eu']);
    $rows[] = ['Kustom', $on ? 'review' : 'paused',
        ($on ? 'Aktiverat' : 'Avstängt') . ($test ? ' · testläge. ' : ' · skarpt läge. ')
        . ($testCredentials ? 'Testnycklar finns. ' : 'Testnycklar saknas. ')
        . ($credentials ? 'Produktionsnycklar finns. Verifiera avtalet.' : 'Produktionsnycklar saknas.'),
        'Kustom-inställningar', setting_link('checkout&section=kco')];

    $raw_target = get_option('gla_target_audience', []);
    $target = is_array($raw_target) ? $raw_target : [];
    $local = ($target['countries'] ?? []) === ['DK'] && ($target['location'] ?? '') === 'selected';
    $connected = get_option('gla_mc_setup_completed_at') && get_option('gla_google_connected');
    $currency = get_option('gla_ads_account_currency');
    $rows[] = ['Google', $local && !$connected ? 'paused' : 'review',
        ($local ? 'Danmark är valt lokalt. ' : 'Kontrollera försäljningslandet. ')
        . ($connected ? 'Kontrollera kopplingen till azom.dk.' : 'Verifiera Merchant Center innan du slutför anslutningen.')
        . (preg_match('/^[A-Z]{3}$/D', (string) $currency) ? ' Sparad Ads-valuta är ' . $currency . '.' : ''),
        'Google för WooCommerce', admin_url('admin.php?page=wc-admin&path=/google/' . ($connected ? 'settings&section=accounts' : 'start'))];

    $inSync = same_store($live);
    $rows[] = ['Butiksadress', $inSync ? 'ok' : 'review',
        $inSync ? 'Adressen stämmer med dina publicerade inställningar.' : 'Bekräfta adressen i WooCommerce separat från bolagets adress.',
        'Allmänt', setting_link('general')];
    if (invoice_supported()) {
        $invoice = get_option(INVOICE);
        $match = $live && invoice_settings($invoice, $live) === $invoice;
        $rows[] = ['PDF-fakturor', $match ? 'ok' : 'review', $match ? 'Fakturauppgifterna stämmer med bolaget.' :
            'Kontrollera avsändare och sidfot. Du kan uppdatera uppgifterna med formuläret.',
            'PDF-inställningar', admin_url('admin.php?page=wpo_wcpdf_options_page')];
    }
    return $rows;
}
