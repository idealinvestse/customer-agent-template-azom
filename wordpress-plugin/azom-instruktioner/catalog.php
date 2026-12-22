<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

require_once __DIR__ . '/catalog-rules.php';
require_once __DIR__ . '/accessories.php';

const MODE_KEY = '_azom_dk_guide_kind';
const CAR_KEY  = '_azom_dk_guide_vehicle';
const TIP_KEY  = '_azom_dk_guide_note';
const PDF_KEY  = '_azom_dk_guide_manual';

function clean_words( string $text ): string {
    $text = html_entity_decode( wp_strip_all_tags( $text ), ENT_QUOTES, 'UTF-8' );
    return trim( (string) preg_replace( '/[\s\x{00a0}]+/u', ' ', $text ) );
}

/** Only an explicitly public PDF on this shop. Never index protected downloads or order files. */
function manual_path( string $href ): string {
    $href = trim( html_entity_decode( $href, ENT_QUOTES, 'UTF-8' ) );
    if ( '' === $href || strpbrk( $href, "?#\\\r\n" ) !== false ) {
        return '';
    }
    if ( str_starts_with( $href, '/' ) ) {
        $path = $href;
    } elseif ( 'https' === wp_parse_url( $href, PHP_URL_SCHEME )
        && wp_parse_url( $href, PHP_URL_HOST ) === wp_parse_url( home_url(), PHP_URL_HOST )
        && ! wp_parse_url( $href, PHP_URL_USER ) && ! wp_parse_url( $href, PHP_URL_PORT ) ) {
        $path = (string) wp_parse_url( $href, PHP_URL_PATH );
    } else {
        return '';
    }
    if ( preg_match( '~%(?:2f|5c|00|25)~i', $path ) ) {
        return '';
    }
    $path = rawurldecode( $path );
    if ( ! preg_match( '~^/wp-content/uploads/(?:[12]\d{3}/(?:0[1-9]|1[0-2])/)?[\p{L}\d _().+-]{1,235}\.pdf$~iuD', $path )
        || preg_match( '~\.\.|invoice|faktura|receipt|ordre|kvittering|betaling|kunde|credit[-_ ]?note|fragtbrev|order[-_ ]?\d~iu', $path ) ) {
        return '';
    }
    return dirname( $path ) . '/' . rawurlencode( basename( $path ) );
}

/** Validate against this site's media library and file system without outbound HTTP requests. */
function verified_manual( string $href, bool $public = true ): string {
    $path = manual_path( $href );
    if ( ! $path || ! function_exists( 'wp_get_upload_dir' ) ) {
        return '';
    }
    $uploads = wp_get_upload_dir();
    $root = realpath( $uploads['basedir'] );
    $name = rawurldecode( $path );
    $file = $root ? realpath( $root . '/' . substr( $name, strlen( '/wp-content/uploads/' ) ) ) : false;
    if ( ! $file || ! str_starts_with( $file, $root . DIRECTORY_SEPARATOR ) || ! is_file( $file )
        || ! is_readable( $file ) || '%PDF-' !== file_get_contents( $file, false, null, 0, 5 ) ) {
        return '';
    }
    $id = attachment_url_to_postid( home_url( $name ) );
    $attachment = $id ? get_post( $id ) : null;
    if ( ! $attachment || 'attachment' !== $attachment->post_type || 'application/pdf' !== $attachment->post_mime_type
        || '' !== $attachment->post_password || ! in_array( $attachment->post_status, [ 'inherit', 'publish' ], true ) ) {
        return '';
    }
    if ( $public && $attachment->post_parent ) {
        $parent = get_post( $attachment->post_parent );
        if ( ! $parent || 'publish' !== $parent->post_status || '' !== $parent->post_password
            || ! in_array( $parent->post_type, [ 'post', 'page', 'product' ], true ) ) {
            return '';
        }
        if ( 'product' === $parent->post_type ) {
            $visibility = get_the_terms( $parent->ID, 'product_visibility' );
            if ( is_wp_error( $visibility ) || array_intersect( [ 'exclude-from-search', 'exclude-from-catalog' ], wp_list_pluck( (array) ( $visibility ?: [] ), 'slug' ) ) ) {
                return '';
            }
        }
    }
    return $path;
}

function published_manual( string $html, string $selected ): string {
    if ( '' !== $selected ) {
        return verified_manual( $selected );
    }
    if ( false === stripos( $html, '.pdf' ) || ! class_exists( '\WP_HTML_Tag_Processor' ) ) {
        return '';
    }
    $tags = new \WP_HTML_Tag_Processor( $html );
    while ( $tags->next_tag( 'a' ) ) {
        $href = $tags->get_attribute( 'href' );
        $path = is_string( $href ) ? manual_path( $href ) : '';
        if ( $path && preg_match( '~manual|install(?:ation)?|monterings|instruk|vejledning|brugsanvisning|user[-_ ]?guide~iu', basename( $path ) ) ) {
            $verified = verified_manual( $path );
            if ( $verified ) {
                return $verified;
            }
        }
    }
    return '';
}

function guide_options(): array {
    $options = [
        ''         => 'Automatisk',
        'off'      => 'Vis ikke i Instruktioner',
        'hold'     => 'Kontakt AZOM før montering',
        'radio'    => 'Indbygget bilradio',
        'skaerm'   => 'Skærm med original radio',
        'dax3'     => 'DAX3 med fod',
        'xp90'     => 'XP90 bakspejl',
    ];
    foreach ( accessory_paths() as $key => $entry ) {
        $options[ $key ] = $entry[0];
    }
    return $options;
}

function needs_mmi_check( int $id, string $title, string $sku ): bool {
    return 3334 === $id || '103017' === $sku
        || (bool) preg_match( '~\brfx(?=\b|8).{0,150}(?<!\d)8[.,]8\b|\b8[.,]8\b.{0,150}\brfx\b~iu', $title );
}

/** A broad word such as “multimedieafspiller” must not trump a verified original-radio display. */
function screen_product( int $id, string $title, string $sku, string $kind ): bool {
    if ( 'skaerm' === $kind || needs_mmi_check( $id, $title, $sku ) ) {
        return true;
    }
    $library = guide_library();
    if ( isset( $library['produkter'][ $id ] ) ) {
        foreach ( $library['biler'] as $profile ) {
            if ( 'skaerm' === $profile['type'] && in_array( $id, $profile['products'], true ) ) {
                return true;
            }
        }
    }
    return 'radio' === $kind && 'skaerm' === ( $library['biler'][ matched_car( $title ) ]['type'] ?? '' );
}

/** Limit catalogue work to the instructions page and the one product being viewed. */
function public_product( $post ): ?array {
    if ( ! ( $post instanceof \WP_Post ) || 'product' !== $post->post_type || 'publish' !== $post->post_status
        || '' !== $post->post_password || ! function_exists( 'wc_get_product' ) ) {
        return null;
    }
    $id   = (int) $post->ID;
    $mode = (string) get_post_meta( $id, MODE_KEY, true );
    if ( 'off' === $mode ) {
        return null;
    }
    $title = clean_words( $post->post_title );
    $html  = $post->post_excerpt . ' ' . $post->post_content;
    $copy  = clean_words( $html );
    $sku   = trim( (string) get_post_meta( $id, '_sku', true ) );
    if ( ! ordinary_item( $title, $post->post_name, $sku, $copy ) ) {
        return null;
    }
    $terms = get_the_terms( $id, 'product_cat' );
    $visibility = get_the_terms( $id, 'product_visibility' );
    if ( is_wp_error( $terms ) || is_wp_error( $visibility ) ) {
        return null;
    }
    $cats = wp_list_pluck( (array) ( $terms ?: [] ), 'slug' );
    $hidden = wp_list_pluck( (array) ( $visibility ?: [] ), 'slug' );
    if ( array_intersect( [ 'exclude-from-search', 'exclude-from-catalog' ], $hidden )
        || preg_match( '~betaling|specialbestilling|kundeordre|shipping|fragt|payment|gift-card~i', implode( ' ', $cats ) ) ) {
        return null;
    }
    $mode = isset( guide_options()[ $mode ] ) ? $mode : '';
    $auto_kind = product_kind( $title, $cats );
    $screen = screen_product( $id, $title, $sku, $auto_kind );
    if ( $screen && $title === ( guide_library()['produkter'][ $id ]['originalTitle'] ?? '' ) ) {
        $auto_kind = 'skaerm';
    }
    $conflict = $screen && 'radio' === $mode;
    if ( $conflict ) {
        $mode = '';
    }
    $kind = $mode ?: $auto_kind;
    // Unknown shop departments require an explicit choice before they can become guides.
    if ( ! $mode && ! array_intersect( [ 'tilbehor', 'spillere' ], $cats ) && 'identify' === $kind ) {
        return null;
    }
    $url = get_permalink( $post );
    if ( ! $url || wp_parse_url( $url, PHP_URL_HOST ) !== wp_parse_url( home_url(), PHP_URL_HOST ) ) {
        return null;
    }
    $path = (string) wp_parse_url( $url, PHP_URL_PATH );
    if ( ! preg_match( '~^/[^/\\\\?#\s]+/[^/\\\\?#\s]+(?:/[^/\\\\?#\s]+)*/?$~uD', $path ) ) {
        return null;
    }
    return [
        'id'      => $id,
        'title'   => $title,
        'sku'     => $sku,
        'path'    => $path,
        'kind'    => $kind,
        'mode'    => $mode,
        'auto_kind' => $auto_kind,
        'screen'  => $screen,
        'conflict' => $conflict,
        'stop'    => stop_reason( $id, $title, $sku, $copy ),
        'car'     => $conflict ? '' : (string) get_post_meta( $id, CAR_KEY, true ),
        'tip'     => clean_words( (string) get_post_meta( $id, TIP_KEY, true ) ),
        'manual'  => published_manual( $html, (string) get_post_meta( $id, PDF_KEY, true ) ),
        'warning' => (bool) preg_match( '~\b(?:kontakt os før (?:køb|montering)|kontakt os inden (?:køb|montering)|kontakt os på mail før køb)\b~iu', $copy ),
    ];
}

/** Item-specific data is assembled from a curated family or a bounded template. */
function assemble_item( array $row, array $library ): array {
    $id      = $row['id'];
    $title   = $row['title'];
    $entry   = $library['produkter'][ $id ] ?? [];
    $old     = $entry && $title === $entry['originalTitle'];
    $group   = $row['kind'];
    $vehicle = $row['car'];
    $parts   = array_map( 'trim', explode( '|', preg_replace( '~^(?:Q\s+)?AZOM(?:\s*[-–]\s*|\s+)~iu', '', $title ) ) );
    $item = [
        'name'    => $old ? $entry['name'] : ( $parts[0] ?: $title ),
        'variant' => $old ? $entry['variant'] : ( $parts[1] ?? '' ),
        'sku'     => $row['sku'],
        'path'    => $row['path'],
    ];
    $profiles = [];
    if ( $old && '' === $row['mode'] && '' === $vehicle ) {
        foreach ( $library['biler'] as $key => $car ) {
            if ( in_array( $id, $car['products'], true ) ) {
                $profiles[] = $key;
            }
        }
    }
    $item['mmi'] = needs_mmi_check( $id, $title, $row['sku'] );
    $item['help'] = $row['warning'];
    $item['tip']  = $row['tip'];
    $item['manual'] = $row['manual'];
    $blocked = $row['stop'] || 'hold' === $group;
    $electric = preg_match( '~\b(?:el?[- ]?golf|golf[- ]?elbil)\b~iu', $title )
        && ( in_array( $group, [ 'radio', 'skaerm', 'identify' ], true ) || preg_match( '~bilradio|multimedieafspiller|bilstereo~iu', $title ) );
    if ( $blocked || ( $electric && ! in_array( 'e-golf', $profiles, true ) ) ) {
        unset( $item['tip'], $item['manual'] );
        $item['mmi'] = false;
        if ( 'volvo-xc60' === $row['stop'] && 6717 === $id ) {
            return [ $item, [ 'volvo-xc60' ] ];
        }
        if ( $electric && ! $blocked ) {
            return [ $item, [ 'e-golf' ] ];
        }
        $item['guide'] = [
            'title' => $item['name'], 'type' => 'hold', 'refs' => [],
            'checks' => [
                'Vent med at afmontere eller tilslutte udstyret. Få din variant bekræftet af AZOM først.',
                'Hav varenummer, model, eventuel årgang og et foto af den eksisterende installation klar.',
            ],
        ];
        return [ $item, [] ];
    }
    if ( $profiles ) {
        return [ $item, $profiles ];
    }
    if ( ! $vehicle && '' === $row['mode'] ) {
        $vehicle = matched_car( $title );
    }
    $car = $library['biler'][ $vehicle ] ?? null;
    // Neither an ambiguous title nor a renamed screen should trigger radio removal.
    if ( 'radio' === $group && ( ! empty( $row['screen'] ) || $item['mmi'] || ( $car && 'skaerm' === $car['type'] ) ) ) {
        $group = 'identify';
    }
    $accessories = accessory_paths();
    if ( isset( $accessories[ $group ] ) ) {
        $path = $accessories[ $group ];
        $item['variant'] = $item['variant'] ?: $path[0];
        $item['guide'] = [
            'type' => 'accessory', 'title' => $item['name'], 'template' => $group, 'refs' => [],
            'checks' => [ $path[1] ],
        ];
        return [ $item, [] ];
    }
    if ( $car && $group === $car['type'] && in_array( $group, [ 'radio', 'skaerm' ], true ) ) {
        return [ $item, [ $vehicle ] ];
    }
    $paths = installation_paths();
    $item['variant'] = $item['variant'] ?: $paths[ $group ]['name'];
    $item['guide'] = [
        'type' => $group, 'title' => $item['name'], 'refs' => [],
        'checks' => [
            'Tjek enhedstypen før montering. ' . $paths[ $group ]['name'] . ' · ' . $paths[ $group ]['note'] . '.',
            'Sammenlign mærkningen med din ordre og det medfølgende sæt. Denne vejledning er generel for enhedstypen.',
        ],
    ];
    return [ $item, [] ];
}

/** Use WordPress's primed post, term and meta caches. No scheduled jobs or stale saved index. */
function live_guides( array $library ): array {
    $out = [
        'biler'      => $library['biler'],
        'produkter'  => [],
        'kilder'     => $library['kilder'],
        'tilbehor'   => accessory_paths(),
        'recent'     => [],
    ];
    foreach ( $out['biler'] as &$car ) {
        $car['products'] = [];
    }
    unset( $car );
    if ( function_exists( 'wc_get_product' ) && post_type_exists( 'product' ) ) {
        $posts = get_posts( [
            'post_type' => 'product', 'post_status' => 'publish', 'has_password' => false,
            'posts_per_page' => -1, 'orderby' => [ 'date' => 'DESC', 'ID' => 'DESC' ],
            'suppress_filters' => false, 'no_found_rows' => true,
            'update_post_meta_cache' => true, 'update_post_term_cache' => true,
        ] );
        foreach ( $posts as $post ) {
            $row = public_product( $post );
            if ( ! $row ) {
                continue;
            }
            [ $item, $cars ] = assemble_item( $row, $library );
            $id = $row['id'];
            $out['produkter'][ $id ] = $item;
            foreach ( $cars as $key ) {
                $out['biler'][ $key ]['products'][] = $id;
            }
            if ( ! stopped_item( $item, $cars, $library ) ) {
                $out['recent'][] = $id;
            }
        }
    }
    $out['biler'] = array_filter( $out['biler'], static fn( $v ) => ! empty( $v['products'] ) );
    return $out;
}

function stopped_item( array $item, array $cars, array $library ): bool {
    if ( ! $cars ) {
        return 'hold' === ( $item['guide']['type'] ?? '' );
    }
    foreach ( $cars as $key ) {
        if ( 'hold' !== $library['biler'][ $key ]['type'] ) {
            return false;
        }
    }
    return true;
}
