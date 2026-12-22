<?php
/**
 * Plugin Name: Azom DK – Instruktioner
 * Description: Dansk monteringsguide og links i Udesly-temaets Brugersupport. Kræver siden instruktioner med [azom_instruktioner].
 * Version: 3.0.1
 * Requires PHP: 8.1
 * Requires at least: 6.9
 */

namespace AzomDK\Instruktioner;

defined( 'ABSPATH' ) || exit;

const VERSION   = '3.0.1';
const SLUG      = 'instruktioner';
const SHORTCODE = 'azom_instruktioner';

require_once __DIR__ . '/settings.php';
require_once __DIR__ . '/theme.php';
require_once __DIR__ . '/view.php';
require_once __DIR__ . '/metrics.php';

function asset( string $name ): string {
    return plugins_url( 'assets/' . $name, __FILE__ );
}

/** Only an explicitly provisioned, top-level guide may replace the Udesly page body. */
function is_guide( $page ): bool {
    return $page instanceof \WP_Post && 'page' === $page->post_type && ! $page->post_parent
        && SLUG === $page->post_name && '' === $page->post_password
        && has_shortcode( $page->post_content, SHORTCODE );
}

add_action( 'init', static function () {
    $host = strtolower( (string) wp_parse_url( home_url(), PHP_URL_HOST ) );
    if ( ! in_array( $host, [ 'azom.dk', 'www.azom.dk', 'staging.azom.dk', 'azomdk.staging.intelliserve.se' ], true ) ) {
        return;
    }
    add_shortcode( SHORTCODE, static function (): string {
        return is_page() && is_guide( get_queried_object() ) ? render_guide() : '';
    } );
    add_action( 'wp', __NAMESPACE__ . '\prepare_guide' );
    add_action( 'rest_api_init', __NAMESPACE__ . '\register_metrics' );
    if ( is_admin() ) {
        require_once __DIR__ . '/product-editor.php';
        require_once __DIR__ . '/admin.php';
    }
} );

function prepare_guide(): void {
    if ( is_admin() || wp_doing_ajax() || is_feed() || is_embed() || is_trackback() || is_robots() || wp_is_json_request() ) {
        return;
    }

    $current = get_queried_object();
    $show    = is_page() && is_guide( $current );
    $page    = $show ? $current : get_page_by_path( SLUG, OBJECT, [ 'page' ] );
    // No global footer changes until the page is public. Draft preview affects this request only.
    if ( ! is_guide( $page ) || ( ! is_post_publicly_viewable( $page ) && ! ( $show && current_user_can( 'edit_post', $page->ID ) ) ) ) {
        return;
    }
    $link = get_permalink( $page );
    if ( $link && str_starts_with( get_template(), 'azom-no-woocommerce' ) ) {
        // Udesly and custom page templates can emit content outside Core's template buffer.
        $product = ( $current instanceof \WP_Post && 'product' === $current->post_type && is_singular( 'product' ) ) ? public_product( $current ) : null;
        if ( $product ) {
            $library = guide_library();
            if ( ! $library ) {
                $product = null;
            } else {
                [ $item, $cars ] = assemble_item( $product, $library );
                $product['blocked'] = stopped_item( $item, $cars, $library );
            }
        }
        add_action( 'template_redirect', static function () use ( $link, $product ) {
            ob_start( static function ( $html, $phase ) use ( $link, $product ) {
                if ( $phase & PHP_OUTPUT_HANDLER_CLEAN || ! str_contains( $html, '<footer class="f01"' ) ) {
                    return $html;
                }
                $html = support_links( $html, $link );
                return $product ? product_guide_link( $html, $link, $product ) : $html;
            } );
        }, -100 );
    }
    if ( ! $show ) {
        return;
    }

    add_action( 'wp_enqueue_scripts', static function () {
        wp_enqueue_style( 'azom-instruktioner', asset( 'guide.css' ), [], VERSION );
        wp_enqueue_script( 'azom-instruktioner', asset( 'guide.js' ), [], VERSION, [ 'strategy' => 'defer', 'in_footer' => true ] );
        if ( collect_usage() ) {
            wp_enqueue_script( 'azig-metrics', asset( 'metrics.js' ), [ 'azom-instruktioner' ], VERSION, [ 'strategy' => 'defer', 'in_footer' => true ] );
        }
    }, 99 );

    // This Webflow export renders the blog loop even for ordinary WP pages.
    if ( str_starts_with( get_template(), 'azom-no-woocommerce' ) ) {
        add_filter( 'template_include', static function ( $template ) {
            original_template( $template );
            return __DIR__ . '/shell.php';
        }, 999 );
    }
}
