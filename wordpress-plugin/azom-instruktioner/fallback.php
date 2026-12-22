<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

/** PHP keeps the last repeated key, URLSearchParams the first. Reject ambiguous links in both. */
function invalid_guide_query(): bool {
    $seen = [];
    foreach ( explode( '&', $_SERVER['QUERY_STRING'] ?? '' ) as $pair ) {
        $key = urldecode( explode( '=', $pair, 2 )[0] );
        if ( preg_match( '/^(?:bil|vare|type)\[/', $key ) ) {
            return true;
        }
        if ( in_array( $key, [ 'bil', 'vare', 'type' ], true ) ) {
            if ( isset( $seen[ $key ] ) ) {
                return true;
            }
            $seen[ $key ] = true;
        }
    }
    return false;
}

/** A product link must never fall back to an unrelated radio removal plan. */
function direct_instructions( array $catalog ): string {
    $unavailable = '<p>Vejledningen er ikke længere tilgængelig. Kontakt AZOM, før du begynder.</p>';
    if ( invalid_guide_query() ) {
        return $unavailable;
    }
    if ( ! isset( $_GET['vare'] ) && ! isset( $_GET['bil'] ) && ! isset( $_GET['type'] ) ) {
        return '';
    }
    $id  = isset( $_GET['vare'] ) && is_string( $_GET['vare'] ) && preg_match( '/^[1-9][0-9]{0,15}$/D', $_GET['vare'] ) ? (int) $_GET['vare'] : 0;
    $key = is_string( $_GET['bil'] ?? null ) ? $_GET['bil'] : '';
    $item = $catalog['produkter'][ $id ] ?? null;
    $cars = $catalog['biler'] ?? [];
    $profile = $item['guide'] ?? null;
    if ( ( isset( $_GET['vare'] ) && ! $item ) ||
        ( isset( $_GET['bil'] ) && ( ! isset( $cars[ $key ] ) || ( $item && ! in_array( $id, $cars[ $key ]['products'], true ) ) ) ) ) {
        return $unavailable;
    }
    if ( ! $item && '' === $key ) {
        $type = is_string( $_GET['type'] ?? null ) ? $_GET['type'] : '';
        $path = installation_paths()[ $type ] ?? null;
        if ( ! $path ) {
            return $unavailable;
        }
        $profile = [ 'type' => $type, 'title' => $path['name'], 'checks' => [ $path['note'] ], 'refs' => [] ];
    }
    $html = $item ? '<h2>' . esc_html( $item['name'] ) . '</h2>' : '';
    if ( ! $profile ) {
        $matches = $item ? array_filter( $cars, static fn( $car ) => in_array( $id, $car['products'], true ) ) : $cars;
        $profile = $matches[ $key ] ?? null;
        if ( ! $profile && $item && ! isset( $_GET['bil'] ) && count( $matches ) > 1 ) {
            $html .= '<p>Vælg din bil for at få de rigtige tjekpunkter.</p><ul>';
            foreach ( $matches as $k => $car ) {
                $target = home_url( '/instruktioner/' ) . '?vare=' . $id . '&bil=' . rawurlencode( $k ) . '#montering';
                $html .= '<li><a href="' . esc_url( $target ) . '">' . esc_html( $car['title'] ) . '</a></li>';
            }
            return $html . '</ul>';
        }
        if ( ! $profile && $item && ! isset( $_GET['bil'] ) && 1 === count( $matches ) ) {
            $profile = reset( $matches );
        }
    }
    if ( ! $profile ) {
        return $unavailable;
    }
    if ( ! empty( $item['mmi'] ) ) {
        return $html . '<p>RFX 8,8″ passer ikke til MMI. Kontakt AZOM, før du monterer den.</p>';
    }
    if ( ( $item['name'] ?? '' ) !== $profile['title'] ) {
        $html .= '<h2>' . esc_html( $profile['title'] ) . '</h2>';
    }
    $checks = $profile['checks'];
    if ( ! empty( $item['help'] ) ) {
        $checks[] = 'Kontrollér produktets betingelser med AZOM, før du fortsætter.';
    }
    if ( 'hold' !== $profile['type'] && ! empty( $item['tip'] ) ) {
        $checks[] = $item['tip'];
    }
    foreach ( $checks as $check ) {
        $html .= '<p>' . esc_html( $check ) . '</p>';
    }
    if ( 'hold' === $profile['type'] ) {
        return $html;
    }
    if ( ! empty( $item['manual'] ) ) {
        $html .= '<p><a href="' . esc_url( $item['manual'] ) . '">Åbn produktets manual (PDF)</a></p>';
    }
    foreach ( $profile['refs'] as $ref ) {
        [ $title, $note, $url ] = $catalog['kilder'][ $ref ];
        $html .= '<p><a href="' . esc_url( $url ) . '">' . esc_html( $title . ' · ' . $note ) . '</a></p>';
    }
    $steps = isset( $profile['template'] )
        ? array_slice( $catalog['tilbehor'][ $profile['template'] ], 2 )
        : installation_paths()[ $profile['type'] ]['steps'];
    $html .= '<p><strong>Parkér sikkert. Følg bilens og sættets vejledning. Stop ved ukendte stik, airbags eller højspænding.</strong></p><ol>';
    foreach ( $steps as $step ) {
        $heading = array_shift( $step );
        $html .= '<li><strong>' . esc_html( $heading ) . '</strong><p>' . esc_html( implode( ' ', $step ) ) . '</p></li>';
    }
    return $html . '</ol>';
}
