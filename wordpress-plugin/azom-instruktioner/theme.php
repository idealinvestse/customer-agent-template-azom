<?php
namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

function original_template( ?string $path = null ): string {
    static $original = '';
    if ( null !== $path ) {
        $original = $path;
    }
    return $original;
}

/**
 * The exported theme hardcodes the links, bypassing wp_nav_menu. Parse just the
 * one small column, leaving all other response bytes (including forms) alone.
 */
function support_links( string $html, string $url ): string {
    $footer = strrpos( $html, '<footer class="f01"' );
    if ( false === $footer || ! class_exists( '\DOMDocument' ) ) {
        return $html;
    }
    $end   = strpos( $html, '</footer>', $footer );
    $start = strpos( $html, '<div class="f01_column ', $footer );
    if ( false === $end || false === $start || $start >= $end ) {
        return $html;
    }
    $next = strpos( $html, '<div class="f01_column ', $start + 1 );
    if ( false === $next || $next > $end || $next - $start > 8192 ) {
        return $html;
    }
    $fragment = substr( $html, $start, $next - $start );
    $doc      = new \DOMDocument();
    if ( ! $doc->loadHTML( '<meta charset="utf-8">' . $fragment, LIBXML_NONET | LIBXML_NOERROR | LIBXML_NOWARNING ) ) {
        return $html;
    }
    $xpath  = new \DOMXPath( $doc );
    $column = $xpath->query( '/html/body/div' );
    $title  = $xpath->query( '/html/body/div/div[@class="f01_title"]' );
    if ( 1 !== $column->length || 1 !== $title->length || 'BRUGERSUPPORT' !== strtoupper( trim( $title->item( 0 )->textContent ) ) ) {
        return $html;
    }

    $changed = false;
    foreach ( $xpath->query( '/html/body/div/a[contains(concat(" ", normalize-space(@class), " "), " f01_link ")]' ) as $a ) {
        $label = trim( $a->textContent );
        $href  = $a->getAttribute( 'href' );
        $path  = wp_parse_url( $href, PHP_URL_PATH );
        $host  = wp_parse_url( $href, PHP_URL_HOST );
        if ( ( $host && ! in_array( $host, [ 'azom.dk', 'www.azom.dk', wp_parse_url( home_url(), PHP_URL_HOST ) ], true ) )
            || ! is_string( $path ) || strpbrk( $href, '?#' ) !== false ) {
            continue;
        }
        $slug = trim( $path, '/' );
        if ( 'Kontakt' === $label && 'contact' === $slug ) {
            $a->parentNode->removeChild( $a );
            $changed = true;
        } elseif ( 'Instruktioner' === $label && in_array( $slug, [ 'setup-guide', 'opsaetningsvejledning', SLUG ], true ) ) {
            $a->setAttribute( 'href', $url );
            $changed = true;
        } elseif ( 'Downloads' === $label && 'setup-guide' === $slug ) {
            // The old setup-guide URL returns 404. Preserve any future custom downloads URL.
            $a->setAttribute( 'href', $url . '#downloads' );
            $changed = true;
        }
    }
    $replacement = $doc->saveHTML( $column->item( 0 ) );
    return $changed && $replacement ? substr_replace( $html, $replacement, $start, strlen( rtrim( $fragment ) ) ) : $html;
}

/** Preserve the theme header, newsletter, cookie notice, footer and wp_footer scripts. */
function with_guide_body( string $html, string $guide ): ?string {
    $main   = '<div class="main">';
    $start  = strpos( $html, $main );
    $footer = strrpos( $html, '<footer class="f01"' );
    if ( false === $start || false === $footer || $start >= $footer ) {
        return null;
    }
    $start += strlen( $main );
    $stop   = $footer;
    foreach ( [ 'class="tag"', 'class="newsletterbottom_fader_02"', 'class="bottom_newsletter_signup ' ] as $marker ) {
        $pos = strpos( $html, $marker, $start );
        if ( false !== $pos && $pos < $stop ) {
            $open = strrpos( substr( $html, 0, $pos ), '<div ' );
            if ( false !== $open && $open >= $start ) {
                $stop = $open;
            }
        }
    }
    return substr_replace( $html, $guide, $start, $stop - $start );
}

/** The Udesly product template bypasses the standard WooCommerce summary hook. */
function product_guide_link( string $html, string $url, array $row ): string {
    if ( str_contains( $html, 'data-azom-instruktioner' ) ) {
        return $html;
    }
    $blocked = $row['blocked'] ?? ( $row['stop'] || 'hold' === $row['kind'] );
    $label = $blocked ? 'Vigtigt før montering' : 'Se vejledning';
    $link  = esc_url( add_query_arg( 'vare', $row['id'], $url ) . '#montering' );
    // The alternate product layout already has a book link. Preserve its icon and other controls.
    $links = strpos( $html, '<div class="azp-links">' );
    if ( false !== $links ) {
        $end = strpos( $html, '</div>', $links );
        if ( false === $end || $end - $links > 8192 ) {
            return $html;
        }
        $fragment = substr( $html, $links, $end - $links );
        foreach ( [ SLUG, 'opsaetningsvejledning', 'setup-guide' ] as $slug ) {
            foreach ( [ home_url( '/' . $slug . '/' ), '/' . $slug . '/' ] as $source ) {
                $old = '<a href="' . esc_url( $source ) . '">';
                if ( 1 !== substr_count( $fragment, $old ) ) {
                    continue;
                }
                $changed = str_replace( $old, '<a data-azom-instruktioner href="' . $link . '">', $fragment );
                if ( $blocked ) {
                    $changed = str_replace( [ '>Vejledninger</a>', '>Instruktioner</a>' ], '>' . esc_html( $label ) . '</a>', $changed );
                }
                return substr_replace( $html, $changed, $links, strlen( $fragment ) );
            }
        }
        return $html;
    }
    $start = strpos( $html, '<div class="product-content-block">' );
    if ( false === $start ) {
        return $html;
    }
    $marker = '<div class="wrap-2 description-link">';
    $at     = strpos( $html, $marker, $start );
    $end    = strpos( $html, '<div class="wrap-2 sku">', $start );
    if ( false === $at || false === $end || $at >= $end ) {
        return $html;
    }
    $close = strpos( $html, '</div>', $at );
    if ( false === $close || $close >= $end || $close - $at > 1500 ) {
        return $html;
    }
    $extra = '<a data-azom-instruktioner href="' . $link . '" class="link-1" style="display:inline-flex;align-items:center;gap:6px;margin-left:16px;min-height:36px;font-weight:600;text-decoration:underline;text-underline-offset:3px">'
        . icon( 'file', 16 ) . esc_html( $label ) . '</a>';
    return substr_replace( $html, $extra, $close, 0 );
}
