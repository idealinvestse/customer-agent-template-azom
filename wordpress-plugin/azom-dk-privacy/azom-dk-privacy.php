<?php
/**
 * Plugin Name: Azom – Integritetssida Danmark
 * Description: Visar integritetssidan och bolagets kontorsadress i det danska temat. Redigera sidtexten under Sidor → Privatlivspolitik.
 * Version: 1.0.2
 * Requires PHP: 8.1
 */
namespace AzomDK\Privacy;
defined('ABSPATH') || exit;

function dk_site(): bool {
    return in_array(wp_parse_url(home_url('/'), PHP_URL_HOST), ['azom.dk', 'www.azom.dk', 'staging.azom.dk'], true)
        || wp_get_environment_type() === 'local';
}

function policy(): ?\WP_Post {
    $id = (int) get_option('wp_page_for_privacy_policy');
    $page = $id ? get_post($id) : null;
    if (!$page || $page->post_type !== 'page' || $page->post_status !== 'publish' || $page->post_password !== '') {
        return null;
    }
    $text = html_entity_decode(wp_strip_all_tags($page->post_content), ENT_QUOTES | ENT_HTML5, 'UTF-8');
    return preg_match('/[\p{L}\p{N}]/u', $text) ? $page : null;
}

// WooCommerce builds its own link from the ID, independently of WordPress's URL.
add_filter('privacy_policy_url', static function ($url) {
    return $url && dk_site() && !policy() ? '' : $url;
});
add_filter('woocommerce_privacy_policy_page_id', static function ($id) {
    if (!$id || !dk_site() || (int)$id !== (int)get_option('wp_page_for_privacy_policy')) return $id;
    return policy() ? $id : 0;
});

function office_address(string $translation, string $source): string {
    // Both footer variants use separate translation keys for each line.
    return match ($source) {
        '0605, Oslo' => 'LEDSTARS AB',
        'Tångringsgatan 6,', 'Tångringsgatan 6C,' => 'Fristadstorget 7 C',
        '784 30 Borlänge', "784 30\u{00a0}Borlänge", "132 46\u{00a0}Borlänge" => '632 20 Eskilstuna, Sverige',
        default => $translation,
    };
}

add_action('wp', static function () {
    if (is_admin() || is_feed() || is_embed()) return;
    if (!dk_site()) return;
    add_filter('gettext_azom-no-woocommerce', __NAMESPACE__.'\office_address', 100, 2);
    if (!is_privacy_policy() && !is_page('terms-of-use')) return;
    $page = policy();

    if ($page && is_privacy_policy() && is_page($page->ID)) {
        // This Udesly export falls back to the blog index, which never renders the page body.
        add_filter('privacypolicy_template', static function ($path) use ($page) {
            if ($path || get_page_template_slug($page) || locate_template(['page-'.$page->post_name.'.php', 'page-'.$page->ID.'.php', 'page.php', 'singular.php'])) {
                return $path;
            }
            return __DIR__.'/policy.php';
        });
        return;
    }

    if (!is_page('terms-of-use')) return;
    // Only the imported FAQ paragraph quotes PUL and promises no third-party transfers.
    // Leave other terms and any replacement wording alone.
    add_filter('gettext_azom-no-woocommerce', static function ($translated, $original) use ($page) {
        if (!str_starts_with($original, 'I forbindelse med din bestilling godtar du')
            || !str_contains($original, 'PUL (Personopplysningsloven)') || !str_contains($translated, 'PUL')) {
            return $translated;
        }
        $more = $page ? 'Læs om dine rettigheder og om, hvem der modtager dine oplysninger, i vores <a href="'
            . esc_url(get_permalink($page)).'">privatlivspolitik</a>.'
            : 'Kontakt <a href="mailto:info@azom.dk">info@azom.dk</a> med spørgsmål om dine personoplysninger.';
        return 'LEDSTARS AB (svensk organisationsnummer 559130-0719) er sælger og dataansvarlig på azom.dk. '
            . 'Vi bruger dine oplysninger til at behandle din ordre, levere varerne og hjælpe dig med dit køb. '
            . $more;
    }, 100, 2);
});
