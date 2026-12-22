<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

const CONSOLE = 'azom-instruktioner';
const CONSOLE_CAP = 'manage_options';
const CONTROL_KEY = 'azig_controls_v1';
const HISTORY_KEY = 'azig_changes_v1';
const PROBE_KEY = 'azig_link_checks_v1';

function default_controls(): array {
    return [
        'headline'   => 'Montér din bilradio',
        'intro'      => 'Find din radio, genkend stikkene, og følg trinene i bilen.',
        'search'     => 'Bil, varenr. eller emne',
        'quick'      => [ 'VW Golf', 'Volvo V70', 'Fiat Ducato', 'BMW 3-serie' ],
        'notice'     => '',
        'email'      => 'info@azom.dk',
        'catalog'    => true,
        'related'    => true,
        'memory'     => true,
        'statistics' => true,
        'feedback'   => true,
        'retention'  => 90,
        'review'     => 180,
    ];
}

function console_data(): array {
    $data = function_exists( 'get_option' ) ? get_option( CONTROL_KEY, [] ) : [];
    $data = is_array( $data ) ? $data : [];
    return [
        'settings' => array_replace( default_controls(), (array) ( $data['settings'] ?? [] ) ),
        'topics'   => (array) ( $data['topics'] ?? [] ),
        'reviews'  => (array) ( $data['reviews'] ?? [] ),
        'version'  => (int) ( $data['version'] ?? 0 ),
    ];
}

function guide_settings(): array {
    return console_data()['settings'];
}

function topic_digest( array $topic ): string {
    return hash( 'sha256', serialize( $topic ) );
}

function guide_topics( array $book ): array {
    $topics = [];
    foreach ( $book['groups'] ?? [] as $group ) {
        $topics += $group['entries'];
    }
    return $topics;
}

/** Never silently put an older admin edit on top of a changed installation procedure. */
function apply_edits( array $book, array $edits ): array {
    if ( ! $edits || empty( $book['groups'] ) ) {
        return $book;
    }
    foreach ( $book['groups'] as &$group ) {
        foreach ( $group['entries'] as $slug => &$topic ) {
            $edit = $edits[ $slug ] ?? null;
            if ( ! $edit || ( $edit['base'] ?? '' ) !== topic_digest( $topic ) ) {
                continue;
            }
            foreach ( [ 'title', 'intro', 'steps' ] as $key ) {
                if ( ! empty( $edit[ $key ] ) ) {
                    $topic[ $key ] = $edit[ $key ];
                }
            }
            if ( ! empty( $edit['keywords'] ) ) {
                $topic['terms'] .= ' ' . $edit['keywords'];
            }
            if ( ! empty( $edit['note'] ) ) {
                $topic['note'] = $edit['note'];
            }
        }
        unset( $topic );
    }
    unset( $group );
    return $book;
}

/** A vehicle selection must match the plan that will actually be rendered. */
function vehicle_matches_mode( string $vehicle, string $mode, ?array $product = null ): bool {
    if ( ! empty( $product['screen'] ) && ( 'radio' === $mode || 'radio' === ( guide_library()['biler'][ $vehicle ]['type'] ?? '' ) ) ) {
        return false;
    }
    if ( '' === $vehicle ) {
        return true;
    }
    $kind = guide_library()['biler'][ $vehicle ]['type'] ?? '';
    if ( '' === $mode && $product ) {
        $mode = $product['auto_kind'] ?? $product['kind'];
    }
    return in_array( $kind, [ 'radio', 'skaerm' ], true ) && $mode === $kind;
}
