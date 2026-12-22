<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

/** Only the existing public seller section is a suggested starting point, never a saved profile. */
function existing_identity(string $html): array {
    $pattern = '~<h2>Sælger og dataansvarlig</h2>\s*'
        . '<p>([^<>]+) er sælger på azom\.dk og dataansvarlig for behandlingen af dine personoplysninger i webshoppen\.</p>\s*'
        . '<p><strong>\1</strong><br\s*/?>\s*Svensk organisationsnummer ([0-9]{6}-[0-9]{4})<br\s*/?>\s*'
        . 'Kontor på ([^<>]+)<br\s*/?>\s*([0-9]{3} [0-9]{2}) ([^<>,]+), Sverige</p>~u';
    if (preg_match_all($pattern, $html, $matches, PREG_SET_ORDER) !== 1) {
        return [];
    }
    [$block, $name, $id, $street, $postcode, $city] = $matches[0];
    $profile = [
        'name'=>$name, 'country'=>'SE', 'number'=>$id, 'street'=>$street, 'postcode'=>$postcode, 'city'=>$city
    ];
    return ['block'=>$block, 'data'=>array_map(static fn($v) =>
        sanitize_text_field(html_entity_decode($v, ENT_QUOTES | ENT_HTML5, 'UTF-8')), $profile)];
}

function policy_page(): ?\WP_Post {
    $id = (int) get_option('wp_page_for_privacy_policy');
    $post = $id ? get_post($id) : null;
    return $post && $post->post_type === 'page' && $post->post_name === 'privatlivspolitik'
        && $post->post_status === 'publish' && $post->post_password === '' ? $post : null;
}

function identity_block(array $p): string {
    $lines = company_lines($p);
    $name = array_shift($lines);
    return '<h2 id="azom-dataansvarlig">Sælger og dataansvarlig</h2>' . "\n"
        . '<p><strong>' . esc_html($name) . '</strong> er sælger på azom.dk og dataansvarlig for behandlingen af dine personoplysninger i webshoppen.</p>' . "\n"
        . '<p>' . implode("<br>\n", array_map('esc_html', $lines)) . "<br>\n"
        . '<a href="' . esc_url('mailto:' . $p['email']) . '">' . esc_html($p['email']) . '</a></p>';
}

/** Match a known original section or our exact last output. Never overwrite subsequently edited legal copy. */
function next_policy(string $html, array $live, array $p): ?string {
    $source = str_replace(["\r\n", "\r"], "\n", $html);
    $old = $live ? identity_block($live) : (existing_identity($source)['block'] ?? '');
    if ($old === '' || substr_count($source, $old) !== 1 || substr_count($source, 'Sælger og dataansvarlig</h2>') !== 1) {
        return null;
    }
    $new = str_replace($old, identity_block($p), $source);
    return str_contains($html, "\r\n") ? str_replace("\n", "\r\n", $new) : $new;
}

/** The theme uses three independent translation keys. Run after the privacy plugin's static fallback. */
function identity_translation(string $translated, string $source): string {
    $first = '0605, Oslo';
    $street = ['Tångringsgatan 6,', 'Tångringsgatan 6C,'];
    $locality = ['784 30 Borlänge', "784 30\u{00a0}Borlänge", "132 46\u{00a0}Borlänge"];
    $terms = str_starts_with($source, 'I forbindelse med din bestilling godtar du')
        && str_contains($source, 'PUL (Personopplysningsloven)');
    if ($source !== $first && !in_array($source, $street, true) && !in_array($source, $locality, true) && !$terms) {
        return $translated;
    }
    $p = published();
    if (!$p) {
        return $translated;
    }
    if ($terms) {
        $tail = 'Vi bruger dine oplysninger til at behandle din ordre';
        $offset = strpos($translated, $tail);
        if ($offset === false || !str_contains($translated, 'er sælger og dataansvarlig på azom.dk.')) {
            return $translated;
        }
        return esc_html($p['name'] . ' (' . company_lines($p)[1] . ') er sælger og dataansvarlig på azom.dk. ')
            . substr($translated, $offset);
    }
    if ($source === $first) {
        return esc_html($p['name'] . ' · ' . company_lines($p)[1]);
    }
    if (in_array($source, $street, true)) {
        return esc_html($p['street'] . ($p['street2'] !== '' ? ', ' . $p['street2'] : ''));
    }
    return esc_html($p['postcode'] . ' ' . $p['city'] . ', ' . (countries()[$p['country']] ?? ''));
}
