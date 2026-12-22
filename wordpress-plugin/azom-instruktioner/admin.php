<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

require_once __DIR__ . '/admin-model.php';
require_once __DIR__ . '/admin-views.php';

add_action( 'admin_menu', static function () {
    $screen = add_menu_page( 'AZOM · Instruktioner', 'Instruktioner', CONSOLE_CAP, CONSOLE,
        __NAMESPACE__ . '\console_page', 'dashicons-book-alt', 59.72 );
    if ( ! $screen ) {
        return;
    }
    add_action( 'admin_enqueue_scripts', static function ( $hook ) use ( $screen ) {
        if ( $hook !== $screen || ! current_user_can( CONSOLE_CAP ) ) {
            return;
        }
        wp_enqueue_style( CONSOLE . '-admin', asset( 'console.css' ), [], VERSION );
        wp_enqueue_script( CONSOLE . '-admin', asset( 'console.js' ), [], VERSION, true );
    } );
}, 60 );

add_filter( 'plugin_action_links_' . plugin_basename( __DIR__ . '/azom-instruktioner.php' ), static function ( $links ) {
    if ( current_user_can( CONSOLE_CAP ) ) {
        array_unshift( $links, '<a href="' . esc_url( console_url() ) . '">Instruktioner</a>' );
    }
    return $links;
} );

add_filter( 'page_row_actions', static function ( $links, $page ) {
    if ( is_guide( $page ) && current_user_can( CONSOLE_CAP ) ) {
        $links['azig'] = '<a href="' . esc_url( console_url() ) . '">Hantera instruktioner</a>';
    }
    return $links;
}, 10, 2 );

function admin_value( string $name ): string {
    return is_string( $_POST[ $name ] ?? null ) ? trim( wp_unslash( $_POST[ $name ] ) ) : '';
}

function bounded_text( string $text, int $max, bool $required = false ): string {
    $plain = sanitize_text_field( $text );
    if ( ( $required && '' === $plain ) || $plain !== wp_html_excerpt( $plain, $max ) ) {
        throw new \InvalidArgumentException( 'text' );
    }
    return $plain;
}

function read_settings_form(): array {
    $settings = default_controls();
    foreach ( [ 'headline' => 46, 'intro' => 138, 'search' => 50, 'notice' => 220 ] as $key => $limit ) {
        $settings[ $key ] = bounded_text( admin_value( $key ), $limit, 'notice' !== $key );
    }
    $settings['quick'] = array_values( array_unique( array_map(
        static fn( $s ) => bounded_text( trim( $s ), 22, true ), explode( ',', admin_value( 'quick' ) )
    ) ) );
    if ( count( $settings['quick'] ) > 4 ) {
        throw new \InvalidArgumentException( 'quick' );
    }
    $email = admin_value( 'email' );
    if ( ! is_email( $email ) || sanitize_email( $email ) !== $email || strlen( $email ) > 90 ) {
        throw new \InvalidArgumentException( 'email' );
    }
    $settings['email'] = $email;
    foreach ( [ 'retention' => [ '30', '60', '90', '180' ], 'review' => [ '30', '90', '180', '365' ] ] as $key => $values ) {
        if ( ! in_array( admin_value( $key ), $values, true ) ) {
            throw new \InvalidArgumentException( 'value' );
        }
        $settings[ $key ] = (int) admin_value( $key );
    }
    foreach ( [ 'catalog', 'related', 'memory', 'statistics', 'feedback' ] as $key ) {
        $settings[ $key ] = '1' === admin_value( $key );
    }
    return $settings;
}

function read_article_form( array $source ): array {
    $edit = [ 'base' => topic_digest( $source ) ];
    foreach ( [ 'title' => 98, 'intro' => 690, 'keywords' => 165, 'note' => 440 ] as $key => $limit ) {
        $value = bounded_text( admin_value( $key ), $limit, isset( $source[ $key ] ) );
        if ( $value !== ( $source[ $key ] ?? '' ) ) {
            $edit[ $key ] = $value;
        }
    }
    $steps = array_map( static fn( $line ) => bounded_text( $line, 1100, true ), preg_split( '/\R/u', admin_value( 'steps' ) ) );
    if ( count( $steps ) < 2 || count( $steps ) > 14 ) {
        throw new \InvalidArgumentException( 'steps' );
    }
    if ( $steps !== $source['steps'] ) {
        $edit['steps'] = $steps;
    }
    return count( $edit ) === 1 ? [] : $edit;
}

function log_change( string $type, string $key, string $message, ?array $before = null ): void {
    $history = get_option( HISTORY_KEY, [] );
    $history = [ wp_generate_uuid4() => [
        'type' => $type, 'key' => $key, 'message' => $message, 'before' => $before,
        'user' => get_current_user_id(), 'time' => time(), 'version' => VERSION,
    ] ] + $history;
    update_option( HISTORY_KEY, array_slice( $history, 0, 30, true ), false );
}

function product_controls( int $id ): array {
    $data = [];
    foreach ( [ MODE_KEY, CAR_KEY, TIP_KEY, PDF_KEY ] as $key ) {
        $data[ $key ] = (string) get_post_meta( $id, $key, true );
    }
    return $data;
}

function product_edit_token( int $id ): string {
    return hash( 'sha256', serialize( [ $id, product_controls( $id ), get_post_modified_time( 'U', true, $id ) ] ) );
}

function update_product_controls( int $id ): void {
    if ( ! $id || ! current_user_can( 'edit_post', $id ) || ! ( $row = public_product( get_post( $id ) ) ) ) {
        throw new \InvalidArgumentException( 'product' );
    }
    if ( ! hash_equals( product_edit_token( $id ), admin_value( 'product_token' ) ) ) {
        throw new \InvalidArgumentException( 'stale' );
    }
    $mode = admin_value( 'kind' );
    $car = admin_value( 'vehicle' );
    $current = product_controls( $id );
    if ( ! isset( guide_options()[ $mode ] ) || 'off' === $mode || ! vehicle_matches_mode( $car, $mode, $row ) ) {
        throw new \InvalidArgumentException( 'profile' );
    }
    $file = admin_value( 'manual' );
    $manual = '' === $file ? '' : verified_manual( $file );
    if ( $file && ! $manual ) {
        throw new \InvalidArgumentException( 'manual' );
    }
    $candidate = $row;
    $candidate['mode'] = $mode;
    $candidate['kind'] = $mode ?: $row['auto_kind'];
    $candidate['car'] = $car;
    [ $next, $profiles ] = assemble_item( $candidate, guide_library() );
    if ( $car && ! in_array( $car, $profiles, true ) ) {
        throw new \InvalidArgumentException( 'profile' );
    }
    $tip = bounded_text( admin_value( 'tip' ), 400 );
    if ( $row['stop'] && ( $mode !== $current[ MODE_KEY ] || $car !== $current[ CAR_KEY ] || $tip || $manual ) ) {
        throw new \InvalidArgumentException( 'hold' );
    }
    $values = [ MODE_KEY => $mode, CAR_KEY => $car, TIP_KEY => $tip, PDF_KEY => $manual ];
    if ( $values === $current ) {
        return;
    }
    foreach ( $values as $key => $value ) {
        if ( $current[ $key ] === $value ) {
            continue;
        }
        if ( '' === $value ) {
            delete_post_meta( $id, $key );
        } else {
            update_post_meta( $id, $key, wp_slash( $value ) );
        }
    }
    if ( $values !== product_controls( $id ) ) {
        throw new \InvalidArgumentException( 'save' );
    }
    log_change( 'product', (string) $id, 'Uppdaterade guideval för produkt #' . $id );
}

function export_metrics(): void {
    $days = in_array( admin_value( 'days' ), [ '7', '30', '90' ], true ) ? (int) admin_value( 'days' ) : 30;
    $rows = console_report( $days )['series'];
    nocache_headers();
    header( 'Content-Type: text/csv; charset=UTF-8' );
    header( 'Content-Disposition: attachment; filename="azom-instruktioner-' . current_datetime()->format( 'Ymd' ) . '.csv"' );
    $stream = fopen( 'php://output', 'w' );
    fwrite( $stream, "\xEF\xBB\xBF" );
    fputcsv( $stream, [ 'Datum', 'Händelse', 'Nyckel', 'Antal' ], ';', '"', '' );
    foreach ( $rows as $day => $row ) {
        foreach ( $row as $field => $count ) {
            [ $metric, $value ] = array_pad( explode( ':', $field, 2 ), 2, '' );
            if ( isset( METRIC_NAMES[ $metric ] ) && preg_match( '/^(?:[a-z0-9][a-z0-9_-]*)?$/D', $value ) ) {
                fputcsv( $stream, [ $day, METRIC_NAMES[ $metric ], $value, (int) $count ], ';', '"', '' );
            }
        }
    }
    fclose( $stream );
    exit;
}

/** All modifications use a capability, nonce, short write lock and last-seen revision. */
function change_controls( string $op, string $key ): string {
    $data = console_data();
    if ( (string) $data['version'] !== admin_value( 'revision' ) || VERSION !== admin_value( 'release' ) ) {
        throw new \InvalidArgumentException( 'stale' );
    }
    if ( 'product' === $op ) {
        update_product_controls( absint( $key ) );
        return 'saved';
    }
    if ( 'clear' === $op ) {
        if ( 'RADERA' !== admin_value( 'verify' ) ) {
            throw new \InvalidArgumentException( 'clear' );
        }
        $removed = prune_metrics( 0, true );
        log_change( 'clear', '', 'Rensade statistik för ' . $removed . ' dagar' );
        return 'cleared';
    }
    $source = guide_topics( original_handbook() );
    $restore = null;
    if ( 'restore' === $op ) {
        $entry = get_option( HISTORY_KEY, [] )[ $key ] ?? [];
        if ( ! in_array( $entry['type'] ?? '', [ 'settings', 'topic' ], true ) || ! is_array( $entry['before'] ?? null )
            || $entry['version'] !== VERSION || '1' !== admin_value( 'confirmed' ) ) {
            throw new \InvalidArgumentException( 'stale' );
        }
        $restore = $entry['before'];
        $key = $entry['key'];
        $op = $entry['type'];
    }
    $previous = null;
    $old_retention = $data['settings']['retention'];
    if ( 'settings' === $op ) {
        $previous = $data['settings'];
        $data['settings'] = $restore ?? read_settings_form();
        if ( $data['settings']['retention'] < $old_retention && '1' !== admin_value( 'confirmed' ) ) {
            throw new \InvalidArgumentException( 'shorter' );
        }
        $action = 'Inställningar';
    } elseif ( isset( $source[ $key ] ) && in_array( $op, [ 'topic', 'original', 'review' ], true ) ) {
        $action = $source[ $key ]['title'];
        if ( 'review' === $op ) {
            $live = guide_topics( handbook() )[ $key ];
            if ( isset( $data['topics'][ $key ] ) && ( $data['topics'][ $key ]['base'] ?? '' ) !== topic_digest( $source[ $key ] ) ) {
                throw new \InvalidArgumentException( 'stale' );
            }
            $data['reviews'][ $key ] = [ 'time' => time(), 'digest' => topic_digest( $live ) ];
            $action = 'Granskade ' . $action;
        } else {
            $previous = $data['topics'][ $key ] ?? [];
            $change = $restore ?? ( 'original' === $op ? [] : read_article_form( $source[ $key ] ) );
            if ( $change === $previous ) {
                return 'unchanged';
            }
            if ( $change ) {
                if ( $change['base'] !== topic_digest( $source[ $key ] ) ) {
                    throw new \InvalidArgumentException( 'stale' );
                }
                $data['topics'][ $key ] = $change;
            } else {
                unset( $data['topics'][ $key ] );
            }
            unset( $data['reviews'][ $key ] );
            $action = ( 'original' === $op ? 'Återgick till original för ' : 'Ändrade ' ) . $action;
            $op = 'topic';
        }
    } else {
        throw new \InvalidArgumentException( 'value' );
    }
    if ( $data === console_data() ) {
        return 'unchanged';
    }
    $data['version']++;
    if ( ! update_option( CONTROL_KEY, $data, false ) ) {
        throw new \InvalidArgumentException( 'save' );
    }
    if ( $data['settings']['retention'] < $old_retention ) {
        prune_metrics( $data['settings']['retention'], true );
    }
    log_change( $op, $key, $restore !== null ? 'Återställde · ' . $action : $action, $previous );
    return 'review' === $op ? 'reviewed' : 'saved';
}

function console_lock(): bool {
    if ( (int) get_option( 'azig_console_lock', PHP_INT_MAX ) < time() - 45 ) {
        delete_option( 'azig_console_lock' );
    }
    return add_option( 'azig_console_lock', time(), '', false );
}

add_action( 'admin_post_azig_console', static function () {
    if ( ! current_user_can( CONSOLE_CAP ) || 'POST' !== ( $_SERVER['REQUEST_METHOD'] ?? '' ) ) {
        wp_die( 'Behörighet saknas.', '', [ 'response' => 403 ] );
    }
    $op = sanitize_key( admin_value( 'operation' ) );
    $key = sanitize_key( admin_value( 'key' ) );
    check_admin_referer( 'azig-' . $op . '-' . $key );
    if ( 'export' === $op ) {
        export_metrics();
    }
    $tab = match ( $op ) {
        'product' => 'products', 'topic', 'original', 'review' => 'guides', 'restore' => 'history',
        'clear' => 'settings', default => 'settings',
    };
    $message = 'busy';
    if ( console_lock() ) {
        try {
            $message = change_controls( $op, $key );
        } catch ( \InvalidArgumentException $e ) {
            $message = $e->getMessage();
        } finally {
            delete_option( 'azig_console_lock' );
        }
    }
    $query = [ 'notice' => $message ];
    if ( $key && in_array( $tab, [ 'products', 'guides' ], true ) ) {
        $query['edit'] = $key;
    }
    wp_safe_redirect( console_url( $tab, $query ), 303 );
    exit;
} );

add_action( 'wp_ajax_azig_probe', static function () {
    if ( ! current_user_can( CONSOLE_CAP ) || 'POST' !== ( $_SERVER['REQUEST_METHOD'] ?? '' ) ) {
        wp_send_json_error( null, 403 );
    }
    check_ajax_referer( 'azig-probe', 'nonce' );
    $key = sanitize_key( admin_value( 'key' ) );
    $result = isset( $_POST['review'] ) ? confirm_link( $key, admin_value( 'review' ) ) : probe_link( $key );
    if ( ! $result ) {
        wp_send_json_error( null, 400 );
    }
    wp_send_json_success( [
        'status' => $result['status'], 'result' => $result['result'], 'time' => console_time( $result['time'] ),
        'review' => link_review_key( $result ), 'confirmed' => ! empty( $result['confirmed'] ),
    ] );
} );
