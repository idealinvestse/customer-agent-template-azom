<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

function console_url( string $tab = 'overview', array $more = [] ): string {
    return add_query_arg( [ 'page' => CONSOLE, 'tab' => $tab ] + $more, admin_url( 'admin.php' ) );
}

function guide_url( string $fragment = '', int $product = 0 ): string {
    $base = home_url( '/instruktioner/' );
    return ( $product ? add_query_arg( 'vare', $product, $base ) : $base ) . ( $fragment ? '#' . $fragment : '' );
}

function console_time( int $time, bool $clock = true ): string {
    return $time > 0 ? wp_date( $clock ? 'Y-m-d H:i' : 'Y-m-d', $time ) : 'Ej kontrollerad';
}

function console_param( string $field ): string {
    return is_string( $_GET[ $field ] ?? null ) ? sanitize_key( wp_unslash( $_GET[ $field ] ) ) : '';
}

function selected_period(): int {
    $selected = console_param( 'days' );
    return in_array( $selected, [ '7', '30', '90' ], true ) && (int) $selected <= guide_settings()['retention']
        ? (int) $selected : 30;
}

function totals( array $rows ): array {
    $sum = $dimensions = [];
    foreach ( $rows as $day ) {
        foreach ( $day as $key => $count ) {
            [ $metric, $value ] = array_pad( explode( ':', $key, 2 ), 2, '' );
            if ( ! isset( METRIC_NAMES[ $metric ] ) ) {
                continue;
            }
            $sum[ $metric ] = ( $sum[ $metric ] ?? 0 ) + (int) $count;
            if ( '' !== $value ) {
                $dimensions[ $metric ][ $value ] = ( $dimensions[ $metric ][ $value ] ?? 0 ) + (int) $count;
            }
        }
    }
    foreach ( $dimensions as &$dimension ) {
        arsort( $dimension );
    }
    unset( $dimension );
    return [ 'sum' => $sum + array_fill_keys( array_keys( METRIC_NAMES ), 0 ), 'details' => $dimensions ];
}

function console_report( int $days ): array {
    $limit = guide_settings()['retention'];
    $days = min( $limit, $days );
    $rows = metric_days( min( 2 * $days, $limit ) );
    $series = array_slice( $rows, -$days, null, true );
    $past = count( $rows ) === 2 * $days ? totals( array_slice( $rows, 0, $days ) )['sum'] : [];
    return totals( $series ) + compact( 'series', 'days', 'past' );
}

function console_products( array $catalog ): array {
    $cars = [];
    foreach ( $catalog['biler'] ?? [] as $key => $car ) {
        foreach ( $car['products'] as $id ) {
            $cars[ $id ][ $key ] = $car['title'];
        }
    }
    $rows = [];
    foreach ( $catalog['produkter'] ?? [] as $id => $item ) {
        $matches = $cars[ $id ] ?? [];
        $mode = (string) get_post_meta( $id, MODE_KEY, true );
        $vehicle = (string) get_post_meta( $id, CAR_KEY, true );
        $manual = (string) get_post_meta( $id, PDF_KEY, true );
        $tip = (string) get_post_meta( $id, TIP_KEY, true );
        $type = $item['guide']['template'] ?? $item['guide']['type'] ?? '';
        $label = $matches ? implode( ' · ', $matches ) : ( guide_options()[ $type ] ?? $type );
        $flags = [];
        if ( stopped_item( $item, array_keys( $matches ), $catalog ) ) {
            $flags['hold'] = 'Monteringsstopp';
        } elseif ( $item['mmi'] ?? false ) {
            $flags['gate'] = 'Kontroll av MMI';
        } elseif ( count( $matches ) > 1 ) {
            $flags['choice'] = 'Kräver bilval';
        }
        if ( 'radio' === $mode && ! empty( public_product( get_post( $id ) )['conflict'] ) ) {
            $flags['conflict'] = 'Guidetypen kan inte användas med originalradio';
        } elseif ( $vehicle && ! isset( $matches[ $vehicle ] ) ) {
            $flags['conflict'] = 'Profilen används inte';
        }
        if ( $manual && ! verified_manual( $manual ) ) {
            $flags['badpdf'] = 'PDF saknas eller är privat';
        }
        if ( '' === $item['sku'] ) {
            $flags['nosku'] = 'Utan artikelnummer';
        }
        if ( isset( $item['guide'] ) && ( 'identify' === $type || ( ! $matches && in_array( $type, [ 'radio', 'skaerm' ], true ) ) ) ) {
            $flags['generic'] = 'Generell guide';
        }
        if ( $mode || $vehicle || $manual || $tip ) {
            $flags['manual'] = 'Eget val';
        }
        if ( ! empty( $item['manual'] ) ) {
            $flags['pdf'] = 'Produkt-PDF';
        }
        $rows[ $id ] = compact( 'item', 'label', 'flags', 'matches', 'type' );
    }
    return $rows;
}

function product_subset( array $rows, string $flag ): array {
    return array_filter( $rows, static fn( $row ) => isset( $row['flags'][ $flag ] ) );
}

function console_topics( array $data, array $report ): array {
    $source = guide_topics( original_handbook() );
    $topics = [];
    foreach ( handbook()['groups'] ?? [] as $group => $row ) {
        foreach ( $row['entries'] as $id => $topic ) {
            $edit = $data['topics'][ $id ] ?? [];
            $review = $data['reviews'][ $id ] ?? [];
            $stamp = $review['time'] ?? 0;
            $outdated = $stamp && ( ( $review['digest'] ?? '' ) !== topic_digest( $topic )
                || $stamp < time() - $data['settings']['review'] * DAY_IN_SECONDS );
            $flags = [];
            if ( $edit && ( $edit['base'] ?? '' ) !== topic_digest( $source[ $id ] ) ) {
                $flags['conflict'] = 'Ny grundversion';
            } elseif ( $outdated ) {
                $flags['due'] = 'Granska igen';
            } elseif ( ! $stamp ) {
                $flags['new'] = 'Ej kvitterad';
            } else {
                $flags['reviewed'] = 'Granskad';
            }
            if ( $edit ) {
                $flags['edited'] = 'Anpassad';
            }
            $yes = $report['details']['yes'][ $id ] ?? 0;
            $no = $report['details']['no'][ $id ] ?? 0;
            $views = $report['details']['topic'][ $id ] ?? 0;
            if ( $no && $no >= $yes ) {
                $flags['negative'] = 'Se omdömen';
            }
            $topics[ $id ] = compact( 'topic', 'group', 'stamp', 'flags', 'edit', 'yes', 'no', 'views' ) + [ 'category' => $row['title'] ];
        }
    }
    return $topics;
}

/** All probes are keyed by this bundled registry. Never take a URL from a request. */
function console_links(): array {
    $book = original_handbook();
    $links = [];
    $add = static function ( $key, $label, $href, $section, $file = '' ) use ( &$links ) {
        $links[ $key ] = [
            'label' => $label, 'url' => $href, 'group' => $section, 'file' => $file,
            'hash' => sha1( $href ), 'host' => wp_parse_url( $href, PHP_URL_HOST ),
        ];
    };
    foreach ( $book['resources'] ?? [] as $key => [ $label, $href ] ) {
        $add( 'help-' . $key, $label, $href, 'Hjälplänk' );
    }
    foreach ( $book['manuals'] ?? [] as $id => [ $title, , $href ] ) {
        $add( 'original-' . $id, $title . ' · Original', $href, 'Original' );
        $file = 'azom-' . $id . '.pdf';
        $add( 'pdf-' . $id, $title, asset( $file ), 'PDF', __DIR__ . '/assets/' . $file );
    }
    $add( 'pdf-checklist', 'Checklista', asset( 'azom-tjekliste.pdf' ), 'PDF', __DIR__ . '/assets/azom-tjekliste.pdf' );
    foreach ( guide_library()['kilder'] ?? [] as $key => [ $title, , $href ] ) {
        $local = str_starts_with( $href, '/wp-content/uploads/' );
        $uploads = wp_get_upload_dir();
        $file = $local ? $uploads['basedir'] . '/' . rawurldecode( substr( $href, strlen( '/wp-content/uploads/' ) ) ) : '';
        $add( 'car-' . $key, $title, $local ? home_url( $href ) : $href, $local ? 'Bilbild' : 'Bilguide', $file );
    }
    $add( 'apple-help', 'Felsök CarPlay', 'https://support.apple.com/da-dk/105109', 'Hjälplänk' );
    $add( 'android-help', 'Felsök Android Auto', 'https://support.google.com/androidauto/answer/6348190?hl=da', 'Hjälplänk' );
    $add( 'contact', 'Kontakta AZOM', home_url( '/contact/' ), 'Support' );
    $add( 'facebook', 'AZOM på Facebook', 'https://www.facebook.com/AzomDanmark/', 'Support' );
    $saved = get_option( PROBE_KEY, [] );
    foreach ( $links as $key => &$link ) {
        $last = $saved[ $key ] ?? [];
        if ( $link['file'] ) {
            $valid = is_file( $link['file'] ) && is_readable( $link['file'] ) && filesize( $link['file'] ) > 0
                && ( 'PDF' !== $link['group'] || '%PDF-' === file_get_contents( $link['file'], false, null, 0, 5 ) );
            $link['status'] = $valid ? 'ok' : 'error';
            $link['result'] = $valid ? 'Fil finns' : 'Fil saknas';
            $link['time'] = time();
        } elseif ( ( $last['hash'] ?? '' ) === $link['hash'] ) {
            $link += $last;
            if ( 'inspect' === $link['status'] && ( $last['confirmed_at'] ?? 0 ) > time() - 30 * DAY_IN_SECONDS ) {
                $link['status'] = 'ok';
                $link['time'] = $last['confirmed_at'];
                $link['result'] = 'Verifierad separat · ' . $last['result'];
                $link['confirmed'] = true;
            }
        } else {
            $link += [ 'status' => 'unknown', 'result' => 'Ej testad', 'time' => 0 ];
        }
    }
    unset( $link );
    return $links;
}

/** Bind the confirmation to the URL and the precise result the administrator saw. */
function link_review_key( array $link ): string {
    return 'inspect' === $link['status']
        ? hash( 'sha256', serialize( [ $link['hash'], $link['time'], $link['result'] ] ) )
        : '';
}

function confirm_link( string $key, string $review ): ?array {
    $current = console_links()[ $key ] ?? [];
    if ( ! current_user_can( CONSOLE_CAP ) || ! $current || ! $review || ! hash_equals( link_review_key( $current ), $review ) ) {
        return null;
    }
    $saved = get_option( PROBE_KEY, [] );
    if ( empty( $saved[ $key ] ) || ! hash_equals( link_review_key( $saved[ $key ] ), $review ) ) {
        return null;
    }
    $saved[ $key ]['confirmed_at'] = time();
    return update_option( PROBE_KEY, $saved, false ) ? console_links()[ $key ] : null;
}

function probe_link( string $key ): ?array {
    $link = console_links()[ $key ] ?? null;
    if ( ! $link || ! empty( $link['file'] ) || ! str_starts_with( $link['url'], 'https://' ) ) {
        return null;
    }
    if ( $link['time'] > time() - 60 ) {
        return $link;
    }
    $response = wp_safe_remote_get( $link['url'], [
        'timeout' => 6, 'redirection' => 2, 'limit_response_size' => 4096,
        'user-agent' => 'AZOM Guide link check', 'cookies' => [], 'reject_unsafe_urls' => true,
    ] );
    $code = is_wp_error( $response ) ? 0 : (int) wp_remote_retrieve_response_code( $response );
    $result = [
        'hash' => $link['hash'], 'time' => time(),
        'status' => $code >= 200 && $code < 300 ? 'ok' : ( in_array( $code, [ 404, 410 ], true ) ? 'error' : 'inspect' ),
        'result' => $code ? 'HTTP ' . $code : 'Kontrollera manuellt',
    ];
    $saved = get_option( PROBE_KEY, [] );
    $saved[ $key ] = $result;
    update_option( PROBE_KEY, $saved, false );
    return $result;
}

function audit_guide( array $products, array $topics, array $links ): array {
    $catalog = guide_data();
    $book = handbook();
    $page = get_page_by_path( SLUG, OBJECT, [ 'page' ] );
    $checks = [];
    $check = static function ( $label, $ok, $success, $error, $href, $blocking = true ) use ( &$checks ) {
        $checks[] = [
            'label' => $label, 'state' => $ok ? 'ok' : ( $blocking ? 'error' : 'inspect' ),
            'detail' => $ok ? $success : $error, 'href' => $href,
        ];
    };
    $check( 'WordPress-sida', is_guide( $page ) && is_post_publicly_viewable( $page ),
        'Publicerad med rätt kortkod', 'Kontrollera slug, synlighet och kortkod', $page ? get_edit_post_link( $page->ID, 'raw' ) : admin_url( 'edit.php?post_type=page' ) );
    $check( 'Produktregister', ! empty( $products ) && ! empty( $catalog['biler'] ),
        count( $products ) . ' produkter och ' . count( $catalog['biler'] ?? [] ) . ' profiler', 'Kontrollera WooCommerce och produktreglerna', console_url( 'products' ) );
    $group_errors = $bad_refs = [];
    foreach ( $topics as $id => $row ) {
        $article = $row['topic'];
        if ( empty( $article['steps'] ) || ! $article['title'] || array_diff( $article['see'], array_keys( $topics ) )
            || array_diff( $article['links'], array_keys( $book['resources'] ) ) || array_diff( $article['photos'], array_keys( $book['pictures'] ) ) ) {
            $group_errors[] = $id;
        }
    }
    foreach ( $catalog['biler'] ?? [] as $id => $profile ) {
        if ( array_diff( $profile['refs'], array_keys( $catalog['kilder'] ) ) || array_diff( $profile['products'], array_keys( $products ) ) ) {
            $bad_refs[] = $id;
        }
    }
    $check( 'Avsnitt och hänvisningar', $topics && ! $group_errors && ! $bad_refs,
        count( $topics ) . ' ämnen med giltiga hänvisningar', 'Fel i ' . implode( ', ', array_merge( $group_errors, $bad_refs ) ), console_url( 'guides' ) );
    $images = array_keys( $book['pictures'] ?? [] );
    $images = array_merge( $images, array_keys( rear_layouts() ) );
    $missing = [];
    foreach ( $images as $key ) {
        foreach ( [ '', '-small' ] as $suffix ) {
            $path = __DIR__ . '/assets/' . $key . $suffix . '.webp';
            if ( ! is_readable( $path ) || 'WEBP' !== file_get_contents( $path, false, null, 8, 4 ) ) {
                $missing[] = basename( $path );
            }
        }
    }
    $check( 'Bilder och förhandsvisningar', $images && ! $missing, count( $images ) . ' bildpar finns',
        'Kontrollera ' . implode( ', ', array_slice( $missing, 0, 6 ) ), guide_url( 'stik' ) );
    $stops = product_subset( $products, 'hold' );
    $check( 'Spärrar i produktlistan', ! array_intersect( array_keys( $stops ), $catalog['recent'] ?? [] ),
        count( $stops ) . ' stoppade produkter hålls utanför vanliga guider', 'Stoppad produkt finns bland vanliga guider', console_url( 'products', [ 'filter' => 'hold' ] ) );
    foreach ( [ 'badpdf' => 'Manuella PDF-val', 'conflict' => 'Valda bilprofiler' ] as $flag => $label ) {
        $count = count( product_subset( $products, $flag ) );
        $check( $label, ! $count, 'Inga fel bland publicerade guider', $count . ' produktval behöver ses över', console_url( 'products', [ 'filter' => $flag ] ) );
    }
    $failed = array_filter( $links, static fn( $row ) => 'error' === $row['status'] );
    $unchecked = array_filter( $links, static fn( $row ) => 'ok' !== $row['status'] || $row['time'] < time() - 30 * DAY_IN_SECONDS );
    $check( 'Filer och källänkar', ! $failed, 'Inga kända avbrott', count( $failed ) . ' filer eller länkar har inte hittats', console_url( 'links', [ 'filter' => 'error' ] ) );
    $check( 'Aktuella länkkontroller', ! $unchecked, 'Samtliga länkar är kontrollerade de senaste 30 dagarna', count( $unchecked ) . ' länkar behöver kontrolleras', console_url( 'links', [ 'filter' => 'check' ] ), false );
    $outdated = array_filter( $topics, static fn( $t ) => isset( $t['flags']['conflict'] ) || isset( $t['flags']['due'] ) );
    $check( 'Innehåll efter uppdateringar', ! $outdated, 'Inga inaktuella anpassningar eller förfallna granskningar',
        count( $outdated ) . ' guider bör granskas på nytt', console_url( 'guides', [ 'filter' => 'attention' ] ), false );
    $check( 'Samtycke för statistik', ! guide_settings()['statistics'] || function_exists( 'wp_has_consent' ),
        guide_settings()['statistics'] ? 'WP Consent API finns. Bara uttryckligt tillstånd räknas.' : 'Statistiken är avstängd.',
        'WP Consent API saknas. Inga händelser räknas.', console_url( 'settings' ), false );
    return $checks;
}
