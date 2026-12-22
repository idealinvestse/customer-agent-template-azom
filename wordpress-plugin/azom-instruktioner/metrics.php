<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

const DAY_PREFIX = 'azig_totals_';
const METRIC_NAMES = [
    'view' => 'Sidvisningar', 'search' => 'Sökningar med träff', 'miss' => 'Sökningar utan träff',
    'start' => 'Påbörjade checklistor', 'complete' => 'Slutförda checklistor', 'stop' => 'Stopp och variantval',
    'topic' => 'Öppnade ämnen', 'product' => 'Produktval', 'car' => 'Bilprofil', 'device' => 'Enhetstyp',
    'pdf' => 'PDF-klick', 'zoom' => 'Öppnade bilder', 'share' => 'Dela', 'print' => 'Utskrift',
    'contact' => 'Kontaktklick', 'yes' => 'Hjälpte', 'no' => 'Hjälpte inte',
];

function collect_usage(): bool {
    return function_exists( 'rest_url' ) && function_exists( 'wp_salt' ) && guide_settings()['statistics']
        && ! current_user_can( 'manage_woocommerce' ) && ! current_user_can( CONSOLE_CAP ) && ! is_preview();
}

function usage_token( string $key, int $period ): string {
    return substr( hash_hmac( 'sha256', home_url() . '|azig|' . $period . '|' . $key, wp_salt( 'nonce' ) ), 0, 24 );
}

function metrics_config( array $catalog ): array {
    $period = (int) floor( time() / DAY_IN_SECONDS );
    $products = [];
    foreach ( array_keys( $catalog['produkter'] ?? [] ) as $id ) {
        $products[ $id ] = usage_token( 'product-' . $id, $period );
    }
    return [
        'endpoint' => rest_url( 'azom-guides/v1/count' ), 'period' => $period,
        'ticket' => usage_token( 'visit', $period ), 'products' => $products,
        'feedback' => guide_settings()['feedback'],
    ];
}

/** No default-allow fallback. A missing consent bridge, denial or withdrawal stops collection. */
function has_statistics_consent(): bool {
    if ( '1' === ( $_SERVER['HTTP_DNT'] ?? '' ) || '1' === ( $_SERVER['HTTP_SEC_GPC'] ?? '' )
        || 'allow' !== ( $_COOKIE['wp_consent_statistics'] ?? '' ) ) {
        return false;
    }
    if ( isset( $_COOKIE['cookieyes-consent'] ) ) {
        $consent = $_COOKIE['cookieyes-consent'];
        if ( ! is_string( $consent ) || ! preg_match( '/(?:^|,)analytics:yes(?:,|$)/', $consent ) ) {
            return false;
        }
    }
    return function_exists( 'wp_has_consent' ) && wp_has_consent( 'statistics' );
}

function register_metrics(): void {
    register_rest_route( 'azom-guides/v1', '/count', [
        'methods' => 'POST', 'permission_callback' => __NAMESPACE__ . '\metrics_permission',
        'callback' => __NAMESPACE__ . '\receive_metrics',
    ] );
}

function metrics_permission( \WP_REST_Request $request ): bool {
    $origin = $request->get_header( 'origin' );
    $home = wp_parse_url( home_url() );
    $expected = $home['scheme'] . '://' . $home['host'] . ( isset( $home['port'] ) ? ':' . $home['port'] : '' );
    $site = $request->get_header( 'sec-fetch-site' );
    return 'POST' === $request->get_method() && $origin === $expected && ( ! $site || 'same-origin' === $site )
        && '1' === $request->get_header( 'x-azom-guide' ) && $request->is_json_content_type()
        && strlen( $request->get_body() ) <= 3072 && guide_settings()['statistics'] && has_statistics_consent();
}

/** Accept only known, public catalogue dimensions. No arbitrary search, URL, device or visitor strings. */
function metric_increment( $event, int $period, bool $feedback ): ?string {
    if ( ! is_array( $event ) || ! array_is_list( $event ) || ! in_array( count( $event ), [ 2, 3 ], true ) ) {
        return null;
    }
    [ $name, $value ] = $event;
    if ( ! is_string( $name ) || ! is_string( $value ) || ! isset( METRIC_NAMES[ $name ] )
        || strlen( $value ) > 45 || ( 'product' !== $name && 2 !== count( $event ) ) ) {
        return null;
    }
    $valid = match ( $name ) {
        'yes', 'no', 'topic' => ( 'topic' === $name || $feedback ) && isset( guide_topics( original_handbook() )[ $value ] ),
        'car' => isset( guide_library()['biler'][ $value ] ),
        'product' => preg_match( '/^[1-9]\d{0,14}$/D', $value ) && is_string( $event[2] ?? null )
            && hash_equals( usage_token( 'product-' . $value, $period ), $event[2] ),
        'device', 'start', 'complete' => in_array( $value, [ 'radio', 'skaerm', 'dax3', 'xp90', 'accessory' ], true ),
        'pdf' => in_array( $value, [ 'tjekliste', 'product' ], true ) || isset( original_handbook()['manuals'][ $value ] ),
        default => '' === $value,
    };
    return $valid ? ( '' === $value ? $name : $name . ':' . $value ) : null;
}

function receive_metrics( \WP_REST_Request $request ): \WP_REST_Response {
    $payload = $request->get_json_params();
    $day = (int) floor( time() / DAY_IN_SECONDS );
    $period = $payload['period'] ?? null;
    $events = $payload['events'] ?? null;
    $fail = new \WP_REST_Response( null, 400 );
    if ( ! is_array( $payload ) || count( $payload ) !== 3 || ! in_array( $period, [ $day, $day - 1 ], true )
        || ! is_string( $payload['ticket'] ?? null ) || ! hash_equals( usage_token( 'visit', $period ), $payload['ticket'] )
        || ! is_array( $events ) || ! $events || ! array_is_list( $events ) || count( $events ) > 16 ) {
        return $fail;
    }
    $settings = guide_settings();
    $increments = [];
    foreach ( $events as $event ) {
        $key = metric_increment( $event, $period, $settings['feedback'] );
        if ( null === $key ) {
            return $fail;
        }
        $increments[ $key ] = true;
    }
    prune_metrics( $settings['retention'] );
    return new \WP_REST_Response( null, increment_metrics( array_keys( $increments ) ) ? 204 : 503 );
}

/** One bounded, non-autoloaded JSON counter map per site day. Atomic retry on concurrent updates. */
function increment_metrics( array $keys ): bool {
    global $wpdb;
    $name = DAY_PREFIX . current_datetime()->format( 'Ymd' );
    for ( $i = 0; $i < 6; $i++ ) {
        $old = $wpdb->get_var( $wpdb->prepare( "SELECT option_value FROM {$wpdb->options} WHERE option_name = %s", $name ) );
        $counts = null === $old ? [] : json_decode( $old, true );
        if ( ! is_array( $counts ) ) {
            return false;
        }
        foreach ( $keys as $key ) {
            $counts[ $key ] = (int) ( $counts[ $key ] ?? 0 ) + 1;
        }
        $new = wp_json_encode( $counts );
        if ( null === $old ) {
            $changed = $wpdb->query( $wpdb->prepare(
                "INSERT IGNORE INTO {$wpdb->options} (option_name, option_value, autoload) VALUES (%s, %s, 'no')",
                $name, $new
            ) );
        } else {
            $changed = $wpdb->query( $wpdb->prepare(
                "UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s AND option_value = %s",
                $new, $name, $old
            ) );
        }
        if ( 1 === $changed ) {
            wp_cache_delete( $name, 'options' );
            return true;
        }
        if ( false === $changed ) {
            return false;
        }
    }
    return false;
}

function metric_days( int $days ): array {
    global $wpdb;
    $today = current_datetime();
    $rows = $wpdb->get_results( $wpdb->prepare(
        "SELECT option_name, option_value FROM {$wpdb->options} WHERE option_name LIKE %s AND option_name >= %s AND option_name <= %s",
        $wpdb->esc_like( DAY_PREFIX ) . '%', DAY_PREFIX . $today->modify( '-' . ( $days - 1 ) . ' days' )->format( 'Ymd' ),
        DAY_PREFIX . $today->format( 'Ymd' )
    ), OBJECT_K );
    $series = [];
    for ( $i = $days - 1; $i >= 0; $i-- ) {
        $date = $today->modify( '-' . $i . ' days' );
        $raw = $rows[ DAY_PREFIX . $date->format( 'Ymd' ) ]->option_value ?? '[]';
        $series[ $date->format( 'Y-m-d' ) ] = json_decode( $raw, true ) ?: [];
    }
    return $series;
}

function prune_metrics( int $retention, bool $force = false ): int {
    global $wpdb;
    $today = current_datetime();
    $date = $today->format( 'Ymd' );
    if ( ! $force && get_option( 'azig_pruned_day' ) === $date ) {
        return 0;
    }
    $cutoff = $today->modify( '-' . max( 0, $retention - 1 ) . ' days' )->format( 'Ymd' );
    $names = $wpdb->get_col( $wpdb->prepare(
        "SELECT option_name FROM {$wpdb->options} WHERE option_name LIKE %s", $wpdb->esc_like( DAY_PREFIX ) . '%'
    ) );
    $removed = 0;
    foreach ( $names as $name ) {
        $suffix = substr( $name, strlen( DAY_PREFIX ) );
        if ( preg_match( '/^\d{8}$/D', $suffix ) && ( 0 === $retention || $suffix < $cutoff ) ) {
            $removed += (int) delete_option( $name );
        }
    }
    update_option( 'azig_pruned_day', $date, false );
    return $removed;
}
