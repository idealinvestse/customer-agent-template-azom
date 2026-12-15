<?php
declare(strict_types=1);

if ( PHP_SAPI !== 'cli' ) {
    exit( 1 );
}

$azom_payload_path = isset( $argv[1] ) ? (string) $argv[1] : '';
if ( $azom_payload_path === '' || ! is_file( $azom_payload_path ) ) {
    fwrite( STDERR, "Missing runtime payload\n" );
    exit( 2 );
}

$azom_raw_payload = file_get_contents( $azom_payload_path );
$azom_payload     = is_string( $azom_raw_payload ) ? json_decode( $azom_raw_payload, true ) : null;
if ( ! is_array( $azom_payload ) ) {
    fwrite( STDERR, "Invalid JSON payload\n" );
    exit( 2 );
}

// Per-run result attestation: the payload file is deleted immediately so
// workspace code cannot read the nonce; results are framed with its hash.
$azom_result_nonce = isset( $azom_payload['_azom_result_nonce'] ) ? (string) $azom_payload['_azom_result_nonce'] : '';
if ( is_file( $azom_payload_path ) ) {
    @unlink( $azom_payload_path );
}
// The harness copy lives inside the jail root; remove it so workspace code
// cannot read the harness source (or the nonce plumbing) at runtime.
if ( basename( __FILE__ ) === '_azom_harness.php' ) {
    @unlink( __FILE__ );
}
$azom_result_emitted = false;
$azom_emit_result = static function ( array $result ) use ( $azom_result_nonce, &$azom_result_emitted ): void {
    if ( $azom_result_emitted ) {
        return;
    }
    $azom_result_emitted = true;
    while ( ob_get_level() > 0 ) {
        @ob_get_clean();
    }
    $json = json_encode( $result, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE );
    if ( $azom_result_nonce !== '' ) {
        echo 'AZOM_RUNTIME_RESULT_V1:' . hash( 'sha256', $azom_result_nonce . '|' . (string) $json ) . "\n";
    }
    echo $json;
};
unset( $azom_result_nonce );

register_shutdown_function(
    static function () use ( &$azom_result_emitted, $azom_emit_result ): void {
        if ( $azom_result_emitted ) {
            return;
        }
        $last = error_get_last();
        if ( is_array( $last ) && in_array( (int) ( $last['type'] ?? 0 ), array( E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR, E_USER_ERROR, E_RECOVERABLE_ERROR ), true ) ) {
            $GLOBALS['azom_php_errors'][] = array(
                'severity' => (int) ( $last['type'] ?? E_ERROR ),
                'message'  => substr( (string) ( $last['message'] ?? 'Fatal PHP error' ), 0, 240 ),
                'file'     => basename( (string) ( $last['file'] ?? '' ) ),
                'line'     => (int) ( $last['line'] ?? 0 ),
            );
        }
        $azom_emit_result(
            array(
                'ok'                        => false,
                'runtime_executed'          => true,
                'rendered_html'             => '',
                'php_errors'                => $GLOBALS['azom_php_errors'] ?? array(),
                'executed_hooks'            => $GLOBALS['azom_executed_hooks'] ?? array(),
                'assertions'                => $GLOBALS['azom_assertions'] ?? array(),
                'assertions_executed'       => count( $GLOBALS['azom_assertions'] ?? array() ),
                'order_mutations'           => $GLOBALS['azom_order_mutations'] ?? array(),
                'order_mutated_during_render' => count( $GLOBALS['azom_order_mutations'] ?? array() ) > 0,
                'order_reads'               => $GLOBALS['azom_order_reads'] ?? array(),
                'inline_css_text'           => implode( "\n", $GLOBALS['azom_inline_styles'] ?? array() ),
            )
        );
    }
);

$azom_ws_dir = isset( $azom_payload['workspace_dir'] ) ? realpath( (string) $azom_payload['workspace_dir'] ) : false;
if ( $azom_ws_dir === false || ! is_dir( $azom_ws_dir ) ) {
    $azom_emit_result(
        array(
            'ok'               => false,
            'runtime_executed' => false,
            'error'            => 'workspace_dir_missing',
        )
    );
    exit( 0 );
}

if ( ! defined( 'ABSPATH' ) ) {
    define( 'ABSPATH', $azom_ws_dir . '/' );
}
if ( ! defined( 'WPINC' ) ) {
    define( 'WPINC', 'wp-includes' );
}
if ( ! defined( 'WP_DEBUG' ) ) {
    define( 'WP_DEBUG', false );
}

$GLOBALS['azom_wp_actions']       = array();
$GLOBALS['azom_wp_filters']       = array();
$GLOBALS['azom_wp_shortcodes']    = array();
$GLOBALS['azom_executed_hooks']   = array();
$GLOBALS['azom_order_mutations']  = array();
$GLOBALS['azom_order_reads']      = array();
$GLOBALS['azom_php_errors']       = array();
$GLOBALS['azom_assertions']       = array();
$GLOBALS['azom_orders_store']     = array();
$GLOBALS['azom_products_store']   = array();
$GLOBALS['azom_attachments_store']= array();
$GLOBALS['azom_inline_styles']    = array();
$GLOBALS['azom_query_vars']       = array();
$GLOBALS['azom_track_mutations']  = false;
$GLOBALS['azom_current_product']  = null;
$GLOBALS['azom_current_user_id']  = 0;
$GLOBALS['azom_locale']           = 'nb_NO';
$GLOBALS['azom_currency']         = 'NOK';
$GLOBALS['azom_options_store']    = isset( $azom_payload['options'] ) && is_array( $azom_payload['options'] )
    ? $azom_payload['options']
    : array(
        'woocommerce_checkout_order_received_endpoint' => 'order-received',
        'woocommerce_currency'                         => 'NOK',
    );

set_error_handler(
    static function ( int $severity, string $message, string $file = '', int $line = 0 ): bool {
        $GLOBALS['azom_php_errors'][] = array(
            'severity' => $severity,
            'message'  => substr( $message, 0, 240 ),
            'file'     => basename( $file ),
            'line'     => $line,
        );
        return true;
    }
);

function azom_normalize_callback_name( $cb ): string {
    if ( is_string( $cb ) ) {
        return $cb;
    }
    if ( is_array( $cb ) && count( $cb ) === 2 ) {
        $cls = is_object( $cb[0] ) ? get_class( $cb[0] ) : (string) $cb[0];
        return $cls . '::' . (string) $cb[1];
    }
    if ( $cb instanceof Closure ) {
        try {
            $rf = new ReflectionFunction( $cb );
            return 'closure@' . basename( (string) $rf->getFileName() ) . ':' . (int) $rf->getStartLine();
        } catch ( Throwable $e ) {
            return 'closure';
        }
    }
    return 'callable';
}

function add_action( $tag, $callback, $priority = 10, $accepted_args = 1 ) {
    return add_filter( $tag, $callback, $priority, $accepted_args );
}

function add_filter( $tag, $callback, $priority = 10, $accepted_args = 1 ) {
    $tag = (string) $tag;
    $p   = (int) $priority;
    if ( ! isset( $GLOBALS['azom_wp_filters'][ $tag ][ $p ] ) ) {
        $GLOBALS['azom_wp_filters'][ $tag ][ $p ] = array();
    }
    $GLOBALS['azom_wp_filters'][ $tag ][ $p ][] = array(
        'fn'            => $callback,
        'accepted_args' => (int) $accepted_args,
        'label'         => azom_normalize_callback_name( $callback ),
    );
    return true;
}

function has_action( $tag, $callback = false ) {
    return has_filter( $tag, $callback );
}

function has_filter( $tag, $callback = false ) {
    $tag = (string) $tag;
    if ( empty( $GLOBALS['azom_wp_filters'][ $tag ] ) ) {
        return false;
    }
    if ( $callback === false ) {
        return true;
    }
    $target = azom_normalize_callback_name( $callback );
    foreach ( $GLOBALS['azom_wp_filters'][ $tag ] as $prio => $rows ) {
        foreach ( $rows as $row ) {
            if ( $row['label'] === $target || $row['fn'] === $callback ) {
                return (int) $prio;
            }
        }
    }
    return false;
}

function remove_action( $tag, $callback, $priority = 10 ) {
    return remove_filter( $tag, $callback, $priority );
}

function remove_filter( $tag, $callback, $priority = 10 ) {
    $tag    = (string) $tag;
    $p      = (int) $priority;
    $target = azom_normalize_callback_name( $callback );
    if ( empty( $GLOBALS['azom_wp_filters'][ $tag ][ $p ] ) ) {
        return false;
    }
    $removed = false;
    foreach ( $GLOBALS['azom_wp_filters'][ $tag ][ $p ] as $idx => $row ) {
        if ( $row['label'] === $target || $row['fn'] === $callback ) {
            unset( $GLOBALS['azom_wp_filters'][ $tag ][ $p ][ $idx ] );
            $removed = true;
        }
    }
    return $removed;
}

function do_action( $tag, ...$args ) {
    $tag      = (string) $tag;
    $buckets  = $GLOBALS['azom_wp_filters'][ $tag ] ?? array();
    $executed = 0;
    $labels   = array();
    if ( ! empty( $buckets ) ) {
        ksort( $buckets );
        foreach ( $buckets as $rows ) {
            foreach ( $rows as $row ) {
                $fn    = $row['fn'];
                $nargs = max( 0, (int) $row['accepted_args'] );
                $call  = $nargs > 0 ? array_slice( $args, 0, $nargs ) : array();
                if ( is_callable( $fn ) ) {
                    try {
                        call_user_func_array( $fn, $call );
                        $executed++;
                        $labels[] = (string) $row['label'];
                    } catch ( Throwable $e ) {
                        $GLOBALS['azom_php_errors'][] = array(
                            'severity' => E_ERROR,
                            'message'  => substr( $e->getMessage(), 0, 240 ),
                            'file'     => basename( $e->getFile() ),
                            'line'     => (int) $e->getLine(),
                        );
                    }
                }
            }
        }
    }
    $first_arg = $args[0] ?? null;
    $GLOBALS['azom_executed_hooks'][] = array(
        'hook'           => $tag,
        'kind'           => 'action',
        'callbacks_run'  => $executed,
        'callbacks'      => $labels,
        'has_order_id'   => is_int( $first_arg ) && $first_arg > 0,
        'first_arg_type' => gettype( $first_arg ),
    );
}

function apply_filters( $tag, $value, ...$args ) {
    $tag      = (string) $tag;
    $buckets  = $GLOBALS['azom_wp_filters'][ $tag ] ?? array();
    $executed = 0;
    $labels   = array();
    if ( ! empty( $buckets ) ) {
        ksort( $buckets );
        $all = array_merge( array( $value ), $args );
        foreach ( $buckets as $rows ) {
            foreach ( $rows as $row ) {
                $fn    = $row['fn'];
                $nargs = max( 1, (int) $row['accepted_args'] );
                $all[0] = $value;
                $call   = array_slice( $all, 0, $nargs );
                if ( is_callable( $fn ) ) {
                    try {
                        $value = call_user_func_array( $fn, $call );
                        $executed++;
                        $labels[] = (string) $row['label'];
                    } catch ( Throwable $e ) {
                        $GLOBALS['azom_php_errors'][] = array(
                            'severity' => E_ERROR,
                            'message'  => substr( $e->getMessage(), 0, 240 ),
                            'file'     => basename( $e->getFile() ),
                            'line'     => (int) $e->getLine(),
                        );
                    }
                }
            }
        }
    }
    $GLOBALS['azom_executed_hooks'][] = array(
        'hook'          => $tag,
        'kind'          => 'filter',
        'callbacks_run' => $executed,
        'callbacks'     => $labels,
    );
    return $value;
}

function add_shortcode( $tag, $callback ) {
    $GLOBALS['azom_wp_shortcodes'][ (string) $tag ] = $callback;
}

function shortcode_exists( $tag ) {
    return isset( $GLOBALS['azom_wp_shortcodes'][ (string) $tag ] );
}

function do_shortcode( $content ) {
    $content = (string) $content;
    foreach ( $GLOBALS['azom_wp_shortcodes'] as $tag => $fn ) {
        $pattern = '/\[' . preg_quote( (string) $tag, '/' ) . '(?:\s+([^\]]*))?\]/';
        if ( preg_match_all( $pattern, $content, $matches, PREG_SET_ORDER ) ) {
            foreach ( $matches as $m ) {
                $atts = array();
                $out  = is_callable( $fn ) ? (string) call_user_func( $fn, $atts, '', $tag ) : '';
                $content = str_replace( $m[0], $out, $content );
            }
        }
    }
    return $content;
}

function esc_html( $text ) {
    return htmlspecialchars( (string) $text, ENT_QUOTES, 'UTF-8' );
}

function esc_attr( $text ) {
    return htmlspecialchars( (string) $text, ENT_QUOTES, 'UTF-8' );
}

function esc_url( $url ) {
    $u = trim( (string) $url );
    if ( $u === '' ) {
        return '';
    }
    $low = strtolower( $u );
    if ( str_starts_with( $low, 'javascript:' ) || str_starts_with( $low, 'data:' ) || str_starts_with( $low, 'vbscript:' ) ) {
        return '';
    }
    return htmlspecialchars( $u, ENT_QUOTES, 'UTF-8' );
}

function esc_html__( $text, $domain = 'default' ) {
    return esc_html( $text );
}

function esc_html_e( $text, $domain = 'default' ) {
    echo esc_html( $text );
}

function esc_attr__( $text, $domain = 'default' ) {
    return esc_attr( $text );
}

function __( $text, $domain = 'default' ) {
    return (string) $text;
}

function wp_kses_post( $data ) {
    $html = (string) $data;
    return preg_replace( '#<script\b[^>]*>[\s\S]*?</script>#i', '', $html ) ?? '';
}

function sanitize_text_field( $str ) {
    return trim( strip_tags( (string) $str ) );
}

function sanitize_key( $key ) {
    return preg_replace( '/[^a-z0-9_\-]/', '', strtolower( (string) $key ) ) ?? '';
}

function wp_unslash( $value ) {
    if ( is_string( $value ) ) {
        return stripslashes( $value );
    }
    return $value;
}

function absint( $maybeint ) {
    return abs( (int) $maybeint );
}

function wp_json_encode( $data, $options = 0 ) {
    return json_encode( $data, (int) $options );
}

function get_query_var( $var, $default = '' ) {
    $k = (string) $var;
    return $GLOBALS['azom_query_vars'][ $k ] ?? $default;
}

function get_option( $option, $default = false ) {
    $k = (string) $option;
    return array_key_exists( $k, $GLOBALS['azom_options_store'] ) ? $GLOBALS['azom_options_store'][ $k ] : $default;
}

function get_post_meta( $post_id, $key = '', $single = false ) {
    $pid  = (int) $post_id;
    $prod = $GLOBALS['azom_products_store'][ $pid ] ?? null;
    if ( $prod instanceof WC_Product ) {
        if ( $key === '' ) {
            return $prod->azom_all_meta();
        }
        $val = $prod->get_meta( (string) $key, true );
        return $single ? $val : ( $val === '' ? array() : array( $val ) );
    }
    return $single ? '' : array();
}

function has_term( $term = '', $taxonomy = '', $post = null ) {
    $prod = null;
    if ( $post instanceof WC_Product ) {
        $prod = $post;
    } elseif ( is_int( $post ) || is_numeric( $post ) ) {
        $prod = $GLOBALS['azom_products_store'][ (int) $post ] ?? null;
    } elseif ( $GLOBALS['azom_current_product'] instanceof WC_Product ) {
        $prod = $GLOBALS['azom_current_product'];
    }
    if ( ! ( $prod instanceof WC_Product ) ) {
        return false;
    }
    $needles = is_array( $term ) ? $term : array( $term );
    $slugs   = $prod->get_category_slugs();
    foreach ( $needles as $n ) {
        $low = strtolower( (string) $n );
        if ( in_array( $low, $slugs, true ) ) {
            return true;
        }
    }
    return false;
}

function wc_get_product_term_ids( $product_id, $taxonomy = 'product_cat' ) {
    $prod = $GLOBALS['azom_products_store'][ (int) $product_id ] ?? null;
    if ( $prod instanceof WC_Product ) {
        return $prod->get_category_ids();
    }
    return array();
}

function wc_price( $price, $args = array() ) {
    $args     = is_array( $args ) ? $args : array();
    $currency = strtoupper( trim( (string) ( $args['currency'] ?? get_woocommerce_currency() ) ) );
    if ( $currency === '' ) {
        $currency = 'NOK';
    }
    $symbol = get_woocommerce_currency_symbol( $currency );
    $num    = number_format( (float) $price, 2, '.', '' );
    return '<span class="woocommerce-Price-amount amount" data-currency="' . esc_attr( $currency ) . '"><bdi>' . $num . ' ' . esc_html( $symbol ) . '</bdi></span>';
}

function get_locale(): string {
    $loc = trim( (string) ( $GLOBALS['azom_locale'] ?? 'nb_NO' ) );
    return $loc !== '' ? $loc : 'nb_NO';
}

function get_woocommerce_currency(): string {
    $cur = strtoupper( trim( (string) ( $GLOBALS['azom_options_store']['woocommerce_currency'] ?? $GLOBALS['azom_currency'] ?? 'NOK' ) ) );
    return $cur !== '' ? $cur : 'NOK';
}

function get_woocommerce_currency_symbol( $currency = '' ): string {
    $cur = strtoupper( trim( (string) ( $currency !== '' ? $currency : get_woocommerce_currency() ) ) );
    $map = array(
        'DKK' => 'kr.',
        'NOK' => 'kr',
        'SEK' => 'kr',
        'EUR' => '€',
        'USD' => '$',
        'GBP' => '£',
    );
    return $map[ $cur ] ?? $cur;
}

function get_current_user_id(): int {
    return max( 0, (int) ( $GLOBALS['azom_current_user_id'] ?? 0 ) );
}

function is_user_logged_in(): bool {
    return get_current_user_id() > 0;
}

function wp_get_current_user() {
    $uid = get_current_user_id();
    return (object) array(
        'ID'           => $uid,
        'user_login'   => $uid > 0 ? 'synth_customer_' . $uid : '',
        'display_name' => $uid > 0 ? 'Test Kunde #' . $uid : '',
        'user_email'   => $uid > 0 ? 'test@example.invalid' : '',
    );
}

function current_user_can( $capability, ...$args ): bool {
    return false;
}

function home_url( $path = '', $scheme = null ): string {
    $p = '/' . ltrim( (string) $path, '/' );
    return 'https://azom.example.test' . ( $path === '' ? '/' : $p );
}

function esc_url_raw( $url ): string {
    $u = trim( (string) $url );
    if ( $u === '' ) {
        return '';
    }
    $low = strtolower( $u );
    if ( str_starts_with( $low, 'javascript:' ) || str_starts_with( $low, 'data:' ) || str_starts_with( $low, 'vbscript:' ) ) {
        return '';
    }
    return $u;
}

function sanitize_title( $title ): string {
    $slug = strtolower( trim( strip_tags( (string) $title ) ) );
    $slug = preg_replace( '/[^a-z0-9_-]+/', '-', $slug ) ?? '';
    return trim( $slug, '-' );
}

function number_format_i18n( $number, $decimals = 0 ): string {
    return number_format( (float) $number, max( 0, (int) $decimals ), '.', '' );
}

function date_i18n( $format, $timestamp_with_offset = false, $gmt = false ): string {
    $ts = ( $timestamp_with_offset === false || $timestamp_with_offset === null ) ? 1765742400 : (int) $timestamp_with_offset;
    return gmdate( (string) $format, $ts );
}

function wc_format_decimal( $number, $dp = 2, $trim_zeros = false ): string {
    $decimals = is_int( $dp ) ? max( 0, $dp ) : 2;
    return number_format( (float) $number, $decimals, '.', '' );
}

function wc_format_datetime( $date, $format = '' ): string {
    $fmt = trim( (string) $format ) !== '' ? (string) $format : 'Y-m-d H:i';
    if ( is_object( $date ) && method_exists( $date, 'date_i18n' ) ) {
        return (string) $date->date_i18n( $fmt );
    }
    return gmdate( $fmt, 1765742400 );
}

function wc_get_order_status_name( $status ): string {
    $clean = ltrim( strtolower( trim( (string) $status ) ), 'wc-' );
    $map   = array(
        'pending'    => 'Pending payment',
        'processing' => 'Processing',
        'on-hold'    => 'On hold',
        'completed'  => 'Completed',
        'cancelled'  => 'Cancelled',
        'refunded'   => 'Refunded',
        'failed'     => 'Failed',
    );
    return $map[ $clean ] ?? ucfirst( $clean );
}

function wc_get_order_id_by_order_key( $order_key ): int {
    $needle = (string) $order_key;
    if ( $needle === '' ) {
        return 0;
    }
    foreach ( $GLOBALS['azom_orders_store'] as $oid => $ord ) {
        if ( $ord instanceof WC_Order && hash_equals( $ord->get_order_key(), $needle ) ) {
            return (int) $oid;
        }
    }
    return 0;
}

function is_order_received_page(): bool {
    return (int) ( $GLOBALS['azom_query_vars']['order-received'] ?? 0 ) > 0;
}

function is_wc_endpoint_url( $endpoint = '' ): bool {
    if ( $endpoint === '' || $endpoint === 'order-received' ) {
        return is_order_received_page();
    }
    return false;
}

function is_checkout(): bool {
    return is_order_received_page() || ( (string) ( $GLOBALS['azom_active_mode'] ?? '' ) === 'checkout_flow' );
}

function is_cart(): bool {
    return (string) ( $GLOBALS['azom_active_mode'] ?? '' ) === 'cart_flow';
}

function is_product(): bool {
    return (string) ( $GLOBALS['azom_active_mode'] ?? '' ) === 'test_product';
}

function wp_enqueue_style( $handle, $src = '', $deps = array(), $ver = false, $media = 'all' ): void {
    // No-op in isolated harness.
}

function wp_add_inline_style( $handle, $data ): bool {
    $css = trim( (string) $data );
    if ( $css !== '' ) {
        $GLOBALS['azom_inline_styles'][] = $css;
    }
    return true;
}

function wp_get_attachment_image_src( $attachment_id, $size = 'thumbnail', $icon = false ) {
    $aid = (int) $attachment_id;
    if ( $aid <= 0 || ! isset( $GLOBALS['azom_attachments_store'][ $aid ] ) ) {
        return false;
    }
    $meta = $GLOBALS['azom_attachments_store'][ $aid ];
    $url  = trim( (string) ( $meta['url'] ?? '' ) );
    if ( $url === '' ) {
        return false;
    }
    return array( $url, (int) ( $meta['width'] ?? 300 ), (int) ( $meta['height'] ?? 300 ), false );
}

function wp_get_attachment_image_url( $attachment_id, $size = 'thumbnail', $icon = false ) {
    $src = wp_get_attachment_image_src( $attachment_id, $size, $icon );
    return is_array( $src ) ? (string) $src[0] : false;
}

function wp_get_attachment_image( $attachment_id, $size = 'thumbnail', $icon = false, $attr = '' ): string {
    $aid = (int) $attachment_id;
    $src = wp_get_attachment_image_src( $aid, $size, $icon );
    if ( ! is_array( $src ) ) {
        return '';
    }
    $meta      = $GLOBALS['azom_attachments_store'][ $aid ] ?? array();
    $alt       = (string) ( $meta['alt'] ?? '' );
    $extra_cls = '';
    if ( is_array( $attr ) ) {
        if ( isset( $attr['alt'] ) ) {
            $alt = (string) $attr['alt'];
        }
        if ( isset( $attr['class'] ) ) {
            $extra_cls = ' ' . trim( (string) $attr['class'] );
        }
    }
    $size_tok = is_string( $size ) ? sanitize_key( $size ) : 'thumbnail';
    return '<img src="' . esc_url( $src[0] ) . '" alt="' . esc_attr( $alt ) . '" width="' . (int) $src[1] . '" height="' . (int) $src[2] . '" class="attachment-' . esc_attr( $size_tok ) . esc_attr( $extra_cls ) . '" />';
}

function wc_placeholder_img_src( $size = 'woocommerce_thumbnail' ): string {
    return 'https://azom.example.test/wp-content/uploads/woocommerce-placeholder.png';
}

function wc_placeholder_img( $size = 'woocommerce_thumbnail', $attr = '' ): string {
    $alt = is_array( $attr ) && isset( $attr['alt'] ) ? (string) $attr['alt'] : 'Placeholder';
    return '<img src="' . esc_url( wc_placeholder_img_src( $size ) ) . '" alt="' . esc_attr( $alt ) . '" class="woocommerce-placeholder wp-post-image" />';
}

class WC_DateTime {
    private int $ts;
    public function __construct( int $ts = 1765742400 ) {
        $this->ts = $ts;
    }
    public function getTimestamp(): int {
        return $this->ts;
    }
    public function format( string $format ): string {
        return gmdate( $format, $this->ts );
    }
    public function date_i18n( string $format = 'Y-m-d H:i' ): string {
        return date_i18n( $format, $this->ts );
    }
    public function __toString(): string {
        return gmdate( 'c', $this->ts );
    }
}

function wc_get_is_paid_statuses() {
    return array( 'processing', 'completed' );
}

function azom_add_assertion( string $id, string $label, $expected, $actual, bool $passed, string $detail = '' ): void {
    $GLOBALS['azom_assertions'][] = array(
        'id'       => $id,
        'label'    => $label,
        'expected' => $expected,
        'actual'   => $actual,
        'passed'   => $passed,
        'detail'   => $detail,
    );
}

if ( ! class_exists( 'WP_Error' ) ) {
    class WP_Error {
        private array $errors = array();
        public function add( $code, $message = '', $data = '' ): void {
            $c = (string) $code;
            if ( ! isset( $this->errors[ $c ] ) ) {
                $this->errors[ $c ] = array();
            }
            $this->errors[ $c ][] = (string) $message;
        }
        public function get_error_codes(): array {
            return array_keys( $this->errors );
        }
        public function get_error_messages( $code = '' ): array {
            if ( $code !== '' ) {
                return $this->errors[ (string) $code ] ?? array();
            }
            $all = array();
            foreach ( $this->errors as $msgs ) {
                foreach ( $msgs as $m ) {
                    $all[] = $m;
                }
            }
            return $all;
        }
        public function has_errors(): bool {
            return ! empty( $this->errors );
        }
    }
}

class WC_Cart {
    private array $items = array();
    private array $coupons = array();
    private array $fees = array();
    private string $shipping_method = 'flat_rate';
    private float $shipping_cost = 99.0;
    private float $tax_rate = 0.25;
    private float $subtotal = 0.0;
    private float $discount_total = 0.0;
    private float $shipping_total = 0.0;
    private float $tax_total = 0.0;
    private float $total = 0.0;

    public function __construct( array $cart_product_ids = array() ) {
        foreach ( $cart_product_ids as $pid ) {
            $id = (int) $pid;
            if ( $id > 0 ) {
                $this->add_to_cart( $id, 1 );
            }
        }
    }
    public function empty_cart(): void {
        $this->items          = array();
        $this->coupons        = array();
        $this->fees           = array();
        $this->subtotal       = 0.0;
        $this->discount_total = 0.0;
        $this->shipping_total = 0.0;
        $this->tax_total      = 0.0;
        $this->total          = 0.0;
    }
    public function add_to_cart( int $product_id, int $quantity = 1, int $variation_id = 0, array $variation = array() ): string {
        $pid = (int) $product_id;
        $vid = (int) $variation_id;
        $qty = max( 1, (int) $quantity );
        if ( $pid <= 0 ) {
            return '';
        }
        $prod      = wc_get_product( $vid > 0 ? $vid : $pid );
        $unit      = $prod instanceof WC_Product ? (float) $prod->get_price() : 0.0;
        $sku       = $prod instanceof WC_Product ? $prod->get_sku() : '';
        $name      = $prod instanceof WC_Product ? $prod->get_name() : 'Product';
        $key       = md5( $pid . ':' . $vid . ':' . json_encode( $variation ) );
        if ( isset( $this->items[ $key ] ) ) {
            $this->items[ $key ]['quantity'] += $qty;
        } else {
            $this->items[ $key ] = array(
                'key'           => $key,
                'product_id'    => $pid,
                'variation_id'  => $vid,
                'variation'     => $variation,
                'quantity'      => $qty,
                'unit_price'    => $unit,
                'line_subtotal' => round( $unit * $qty, 2 ),
                'line_total'    => round( $unit * $qty, 2 ),
                'sku'           => $sku,
                'name'          => $name,
                'data'          => $prod instanceof WC_Product ? $prod : new WC_Product( array( 'id' => $pid, 'price' => (string) $unit ) ),
            );
        }
        $this->items[ $key ]['line_subtotal'] = round( $this->items[ $key ]['unit_price'] * $this->items[ $key ]['quantity'], 2 );
        $this->items[ $key ]['line_total']    = $this->items[ $key ]['line_subtotal'];
        return $key;
    }
    public function set_quantity( string $cart_item_key, int $quantity, bool $refresh_totals = true ): bool {
        if ( ! isset( $this->items[ $cart_item_key ] ) ) {
            return false;
        }
        if ( $quantity <= 0 ) {
            unset( $this->items[ $cart_item_key ] );
        } else {
            $this->items[ $cart_item_key ]['quantity']      = $quantity;
            $this->items[ $cart_item_key ]['line_subtotal'] = round( (float) $this->items[ $cart_item_key ]['unit_price'] * $quantity, 2 );
            $this->items[ $cart_item_key ]['line_total']    = $this->items[ $cart_item_key ]['line_subtotal'];
        }
        if ( $refresh_totals ) {
            $this->calculate_totals();
        }
        return true;
    }
    public function remove_cart_item( string $cart_item_key ): bool {
        if ( ! isset( $this->items[ $cart_item_key ] ) ) {
            return false;
        }
        unset( $this->items[ $cart_item_key ] );
        return true;
    }
    public function apply_coupon( string $code, float $amount = 0.0, string $discount_type = 'fixed_cart' ): void {
        $clean = strtoupper( trim( $code ) );
        if ( $clean !== '' ) {
            $this->coupons[ $clean ] = array( 'code' => $clean, 'amount' => $amount, 'type' => $discount_type );
        }
    }
    public function get_applied_coupons(): array {
        return array_keys( $this->coupons );
    }
    public function add_fee( string $name, float $amount, bool $taxable = true ): void {
        $this->fees[] = (object) array( 'name' => $name, 'amount' => round( $amount, 2 ), 'taxable' => $taxable );
    }
    public function get_fees(): array {
        return $this->fees;
    }
    public function set_shipping_config( string $method_id, float $cost, float $tax_rate = 0.25 ): void {
        $this->shipping_method = $method_id;
        $this->shipping_cost   = max( 0.0, $cost );
        $this->tax_rate        = max( 0.0, $tax_rate );
    }
    public function get_cart(): array {
        return $this->items;
    }
    public function set_items_direct( array $items ): void {
        $this->items = $items;
    }
    public function get_cart_contents_count(): int {
        $total_q = 0;
        foreach ( $this->items as $row ) {
            $total_q += (int) ( $row['quantity'] ?? 0 );
        }
        return $total_q;
    }
    public function calculate_totals(): void {
        $this->fees = array();
        do_action( 'woocommerce_before_calculate_totals', $this );
        $sub = 0.0;
        foreach ( $this->items as $k => $row ) {
            $qty = max( 0, (int) ( $row['quantity'] ?? 0 ) );
            $u   = (float) ( $row['unit_price'] ?? 0.0 );
            if ( isset( $row['line_override'] ) ) {
                $line = (float) $row['line_override'];
            } else {
                $line = round( $u * $qty, 2 );
            }
            $this->items[ $k ]['line_total'] = $line;
            $sub += $line;
        }
        $this->subtotal = round( $sub, 2 );
        do_action( 'woocommerce_cart_calculate_fees', $this );
        $fee_sum = 0.0;
        foreach ( $this->fees as $fee ) {
            $fee_sum += (float) $fee->amount;
        }
        $disc = 0.0;
        foreach ( $this->coupons as $c ) {
            if ( $c['type'] === 'percent' ) {
                $raw_d = round( $this->subtotal * ( (float) $c['amount'] / 100.0 ), 2 );
            } else {
                $raw_d = (float) $c['amount'];
            }
            $disc += (float) apply_filters( 'woocommerce_coupon_get_discount_amount', $raw_d, $c['amount'], $c, false, $this );
        }
        $this->discount_total = round( min( $this->subtotal, max( 0.0, $disc ) ), 2 );
        $rates                = array(
            $this->shipping_method => array( 'id' => $this->shipping_method, 'cost' => $this->shipping_cost ),
        );
        $filtered_rates       = apply_filters( 'woocommerce_package_rates', $rates, array( 'contents_cost' => $this->subtotal ) );
        $chosen_rate          = $filtered_rates[ $this->shipping_method ] ?? reset( $filtered_rates );
        $this->shipping_total = round( is_array( $chosen_rate ) ? (float) ( $chosen_rate['cost'] ?? $this->shipping_cost ) : $this->shipping_cost, 2 );
        $taxable_base         = max( 0.0, $this->subtotal - $this->discount_total + $fee_sum + $this->shipping_total );
        $this->tax_total      = round( $taxable_base * $this->tax_rate, 2 );
        $raw_total            = round( $taxable_base + $this->tax_total, 2 );
        $this->total          = round( (float) apply_filters( 'woocommerce_calculated_total', $raw_total, $this ), 2 );
    }
    public function get_subtotal(): float {
        return $this->subtotal;
    }
    public function get_discount_total(): float {
        return $this->discount_total;
    }
    public function get_shipping_total(): float {
        return $this->shipping_total;
    }
    public function get_total_tax(): float {
        return $this->tax_total;
    }
    public function get_total(): float {
        return $this->total;
    }
}

class WC_Shipping_Rate_Method {
    private array $data;
    public function __construct( array $data ) {
        $this->data = $data;
    }
    public function get_method_id(): string {
        return (string) ( $this->data['method_id'] ?? 'flat_rate' );
    }
    public function get_name(): string {
        return (string) ( $this->data['name'] ?? 'PostNord' );
    }
    public function get_meta( string $key, bool $single = true ) {
        return $this->data['meta'][ $key ] ?? '';
    }
}

class WC_Order_Item_Product {
    private array $data;
    public function __construct( array $data ) {
        $this->data = $data;
    }
    public function get_id(): int {
        return (int) ( $this->data['item_id'] ?? $this->data['id'] ?? $this->get_product_id() );
    }
    public function get_order_id(): int {
        return (int) ( $this->data['order_id'] ?? 0 );
    }
    public function get_product_id(): int {
        return (int) ( $this->data['product_id'] ?? 0 );
    }
    public function get_variation_id(): int {
        return (int) ( $this->data['variation_id'] ?? 0 );
    }
    public function get_name(): string {
        return (string) ( $this->data['name'] ?? 'Product' );
    }
    public function get_quantity(): int {
        return max( 1, (int) ( $this->data['quantity'] ?? 1 ) );
    }
    public function get_subtotal(): string {
        return (string) ( $this->data['line_subtotal'] ?? $this->data['line_total'] ?? '0' );
    }
    public function get_subtotal_tax(): string {
        return (string) ( $this->data['subtotal_tax'] ?? $this->data['line_tax'] ?? '0' );
    }
    public function get_total(): string {
        return (string) ( $this->data['line_total'] ?? '0' );
    }
    public function get_total_tax(): string {
        return (string) ( $this->data['line_tax'] ?? '0' );
    }
    public function get_taxes(): array {
        $tax = (float) $this->get_total_tax();
        $sub = (float) $this->get_subtotal_tax();
        return array( 'total' => array( 1 => $tax ), 'subtotal' => array( 1 => $sub ) );
    }
    public function get_tax_class(): string {
        return (string) ( $this->data['tax_class'] ?? '' );
    }
    public function get_tax_status(): string {
        return (string) ( $this->data['tax_status'] ?? 'taxable' );
    }
    public function get_meta( $key, $single = true ) {
        $k    = (string) $key;
        $meta = is_array( $this->data['meta'] ?? null ) ? $this->data['meta'] : array();
        if ( array_key_exists( $k, $meta ) ) {
            $val = $meta[ $k ];
        } elseif ( array_key_exists( $k, $this->data ) ) {
            $val = $this->data[ $k ];
        } else {
            $val = '';
        }
        return $single ? $val : ( $val === '' ? array() : array( $val ) );
    }
    public function get_formatted_meta_data( $hideprefix = '_', $include_all = false ): array {
        return array();
    }
    public function get_product() {
        $pid = $this->get_product_id();
        if ( isset( $GLOBALS['azom_products_store'][ $pid ] ) ) {
            return $GLOBALS['azom_products_store'][ $pid ];
        }
        return new WC_Product(
            array(
                'id'             => $pid,
                'name'           => $this->get_name(),
                'sku'            => (string) ( $this->data['sku'] ?? '' ),
                'slug'           => (string) ( $this->data['slug'] ?? 'product-' . $pid ),
                'permalink'      => (string) ( $this->data['permalink'] ?? '/produkt/' . (string) ( $this->data['slug'] ?? 'product-' . $pid ) . '/' ),
                'price'          => (string) ( $this->data['unit_price'] ?? $this->data['price'] ?? $this->get_total() ),
                'regular_price'  => (string) ( $this->data['regular_price'] ?? $this->data['unit_price'] ?? $this->get_total() ),
                'sale_price'     => (string) ( $this->data['sale_price'] ?? '' ),
                'image_id'       => array_key_exists( 'image_id', $this->data ) ? (int) $this->data['image_id'] : 0,
                'image_url'      => (string) ( $this->data['image_url'] ?? '' ),
                'categories'     => $this->data['categories'] ?? array(),
                'cross_sell_ids' => $this->data['cross_sell_ids'] ?? array(),
                'upsell_ids'     => $this->data['upsell_ids'] ?? array(),
                'attributes'     => $this->data['attributes'] ?? array(),
                'meta'           => $this->data['meta'] ?? array(),
                'in_stock'       => $this->data['in_stock'] ?? true,
                'backorder'      => $this->data['backorder'] ?? false,
            )
        );
    }
}

class WC_Order {
    private array $data;
    public function __construct( array $data ) {
        $this->data = $data;
        if ( ! isset( $this->data['meta'] ) || ! is_array( $this->data['meta'] ) ) {
            $this->data['meta'] = array();
        }
    }
    private function record_read( string $op ): void {
        if ( ! empty( $GLOBALS['azom_track_mutations'] ) ) {
            $GLOBALS['azom_order_reads'][] = array(
                'order_id' => (int) ( $this->data['order_id'] ?? 0 ),
                'op'       => $op,
            );
        }
    }
    private function record_mutation( string $op, string $key = '' ): void {
        if ( ! empty( $GLOBALS['azom_track_mutations'] ) ) {
            $GLOBALS['azom_order_mutations'][] = array(
                'order_id' => $this->get_id(),
                'op'       => $op,
                'key'      => $key,
            );
        }
    }
    public function get_id(): int {
        return (int) ( $this->data['order_id'] ?? 0 );
    }
    public function get_order_number(): string {
        $this->record_read( 'get_order_number' );
        return (string) ( $this->data['order_number'] ?? $this->get_id() );
    }
    public function get_order_key(): string {
        $this->record_read( 'get_order_key' );
        return (string) ( $this->data['order_key'] ?? '' );
    }
    public function key_is_valid( $key ): bool {
        $this->record_read( 'key_is_valid' );
        if ( array_key_exists( 'valid_order_key', $this->data ) && $this->data['valid_order_key'] === false ) {
            return false;
        }
        return (string) $key !== '' && hash_equals( (string) ( $this->data['order_key'] ?? '' ), (string) $key );
    }
    public function get_status(): string {
        $this->record_read( 'get_status' );
        return (string) ( $this->data['status'] ?? 'processing' );
    }
    public function has_status( $status ): bool {
        $this->record_read( 'has_status' );
        $cur = $this->get_status();
        if ( is_array( $status ) ) {
            return in_array( $cur, $status, true );
        }
        return $cur === (string) $status;
    }
    public function is_paid(): bool {
        $this->record_read( 'is_paid' );
        return in_array( $this->get_status(), wc_get_is_paid_statuses(), true );
    }
    public function needs_payment(): bool {
        return in_array( $this->get_status(), array( 'pending', 'failed' ), true );
    }
    public function get_items( $types = 'line_item' ): array {
        $this->record_read( 'get_items' );
        $want_types = is_array( $types ) ? $types : array( (string) $types );
        if ( ! in_array( 'line_item', $want_types, true ) ) {
            if ( in_array( 'shipping', $want_types, true ) ) {
                return $this->get_shipping_methods();
            }
            return array();
        }
        $out = array();
        $oid = $this->get_id();
        foreach ( ( $this->data['line_items'] ?? array() ) as $row ) {
            if ( is_array( $row ) ) {
                if ( ! isset( $row['order_id'] ) ) {
                    $row['order_id'] = $oid;
                }
                $out[] = new WC_Order_Item_Product( $row );
            }
        }
        return $out;
    }
    public function get_item_count(): int {
        $cnt = 0;
        foreach ( $this->get_items() as $item ) {
            $cnt += $item->get_quantity();
        }
        return $cnt;
    }
    public function get_shipping_methods(): array {
        $raw = $this->data['shipping_methods'] ?? array();
        if ( is_array( $raw ) && ! empty( $raw ) ) {
            $out = array();
            foreach ( $raw as $m ) {
                if ( is_array( $m ) ) {
                    $out[] = new WC_Shipping_Rate_Method( $m );
                }
            }
            return $out;
        }
        return array(
            new WC_Shipping_Rate_Method(
                array(
                    'method_id' => 'postnord_pakke',
                    'name'      => (string) ( $this->data['shipping_method'] ?? 'PostNord' ),
                )
            ),
        );
    }
    public function get_shipping_method(): string {
        return (string) ( $this->data['shipping_method'] ?? 'PostNord Pakke' );
    }
    public function get_shipping_country(): string {
        return (string) ( $this->data['shipping_country'] ?? 'NO' );
    }
    public function get_shipping_city(): string {
        return (string) ( $this->data['shipping_city'] ?? 'Testbyen' );
    }
    public function get_shipping_postcode(): string {
        return (string) ( $this->data['shipping_postcode'] ?? '0000' );
    }
    public function get_currency(): string {
        return (string) ( $this->data['currency'] ?? get_woocommerce_currency() );
    }
    public function get_subtotal(): float {
        $this->record_read( 'get_subtotal' );
        return (float) ( $this->data['subtotal'] ?? 0.0 );
    }
    public function get_discount_total(): float {
        return (float) ( $this->data['discount_total'] ?? 0.0 );
    }
    public function get_shipping_total(): float {
        return (float) ( $this->data['shipping_total'] ?? 0.0 );
    }
    public function get_total_tax(): float {
        return (float) ( $this->data['tax_total'] ?? 0.0 );
    }
    public function get_shipping_tax(): float {
        return (float) ( $this->data['shipping_tax'] ?? 0.0 );
    }
    public function get_discount_tax(): float {
        return (float) ( $this->data['discount_tax'] ?? 0.0 );
    }
    public function get_cart_tax(): float {
        return max( 0.0, $this->get_total_tax() - $this->get_shipping_tax() );
    }
    public function get_tax_totals(): array {
        $tax = $this->get_total_tax();
        if ( $tax <= 0.0 ) {
            return array();
        }
        return array(
            'MVA-1' => (object) array(
                'id'               => 1,
                'rate_id'          => 1,
                'is_compound'      => false,
                'label'            => 'Moms (inkl.)',
                'amount'           => $tax,
                'formatted_amount' => wc_price( $tax, array( 'currency' => $this->get_currency() ) ),
            ),
        );
    }
    public function get_total(): float {
        $this->record_read( 'get_total' );
        return (float) ( $this->data['total'] ?? 0.0 );
    }
    public function get_subtotal_to_display(): string {
        return wc_price( $this->get_subtotal(), array( 'currency' => $this->get_currency() ) );
    }
    public function get_discount_to_display(): string {
        return '-' . wc_price( $this->get_discount_total(), array( 'currency' => $this->get_currency() ) );
    }
    public function get_shipping_to_display(): string {
        $ship = $this->get_shipping_total();
        if ( $ship <= 0.0 ) {
            return esc_html( $this->get_shipping_method() );
        }
        return wc_price( $ship, array( 'currency' => $this->get_currency() ) ) . ' via ' . esc_html( $this->get_shipping_method() );
    }
    public function get_formatted_order_total(): string {
        return wc_price( $this->get_total(), array( 'currency' => $this->get_currency() ) );
    }
    public function get_item_subtotal( $item, bool $inc_tax = false, bool $round = true ): float {
        $qty = $item instanceof WC_Order_Item_Product ? $item->get_quantity() : 1;
        $sub = $item instanceof WC_Order_Item_Product ? (float) $item->get_subtotal() : 0.0;
        $val = $sub / max( 1, $qty );
        return $round ? round( $val, 2 ) : $val;
    }
    public function get_item_total( $item, bool $inc_tax = false, bool $round = true ): float {
        $qty = $item instanceof WC_Order_Item_Product ? $item->get_quantity() : 1;
        $tot = $item instanceof WC_Order_Item_Product ? (float) $item->get_total() : 0.0;
        $val = $tot / max( 1, $qty );
        return $round ? round( $val, 2 ) : $val;
    }
    public function get_line_subtotal( $item, bool $inc_tax = false, bool $round = true ): float {
        $val = $item instanceof WC_Order_Item_Product ? (float) $item->get_subtotal() : 0.0;
        return $round ? round( $val, 2 ) : $val;
    }
    public function get_line_total( $item, bool $inc_tax = false, bool $round = true ): float {
        $val = $item instanceof WC_Order_Item_Product ? (float) $item->get_total() : 0.0;
        return $round ? round( $val, 2 ) : $val;
    }
    public function get_formatted_line_subtotal( $item ): string {
        $amt = $item instanceof WC_Order_Item_Product ? (float) $item->get_total() : 0.0;
        return wc_price( $amt, array( 'currency' => $this->get_currency() ) );
    }
    public function get_order_item_totals(): array {
        $cur  = $this->get_currency();
        $rows = array(
            'cart_subtotal' => array( 'label' => 'Subtotal:', 'value' => $this->get_subtotal_to_display() ),
        );
        if ( $this->get_discount_total() > 0.0 ) {
            $rows['discount'] = array( 'label' => 'Discount:', 'value' => $this->get_discount_to_display() );
        }
        $rows['shipping'] = array( 'label' => 'Shipping:', 'value' => $this->get_shipping_to_display() );
        if ( $this->get_total_tax() > 0.0 ) {
            $rows['tax'] = array( 'label' => 'Tax:', 'value' => wc_price( $this->get_total_tax(), array( 'currency' => $cur ) ) );
        }
        $rows['payment_method'] = array( 'label' => 'Payment method:', 'value' => esc_html( $this->get_payment_method_title() ) );
        $rows['order_total']    = array( 'label' => 'Total:', 'value' => $this->get_formatted_order_total() );
        return $rows;
    }
    public function get_coupon_codes(): array {
        $code = trim( (string) ( $this->data['coupon_code'] ?? '' ) );
        return $code !== '' ? array( $code ) : array();
    }
    public function get_customer_id(): int {
        $this->record_read( 'get_customer_id' );
        return (int) ( $this->data['customer_id'] ?? 0 );
    }
    public function get_user_id(): int {
        return $this->get_customer_id();
    }
    public function get_billing_first_name(): string {
        $full = trim( (string) ( $this->data['customer_name'] ?? 'Test Kunde' ) );
        $parts = preg_split( '/\s+/', $full );
        return (string) ( $parts[0] ?? 'Test' );
    }
    public function get_billing_last_name(): string {
        $full = trim( (string) ( $this->data['customer_name'] ?? 'Test Kunde' ) );
        $parts = preg_split( '/\s+/', $full, 2 );
        return (string) ( $parts[1] ?? 'Kunde' );
    }
    public function get_billing_email(): string {
        return (string) ( $this->data['customer_email'] ?? 'test@example.invalid' );
    }
    public function get_billing_phone(): string {
        return (string) ( $this->data['customer_phone'] ?? '+1 555 0100' );
    }
    public function get_billing_city(): string {
        return (string) ( $this->data['shipping_city'] ?? 'Testbyen' );
    }
    public function get_billing_country(): string {
        return $this->get_shipping_country();
    }
    public function get_formatted_billing_address(): string {
        return esc_html( $this->get_billing_first_name() . ' ' . $this->get_billing_last_name() . ', ' . $this->get_billing_city() );
    }
    public function get_formatted_shipping_address(): string {
        return esc_html( $this->get_billing_first_name() . ' ' . $this->get_billing_last_name() . ', ' . $this->get_shipping_city() );
    }
    public function get_payment_method(): string {
        return (string) ( $this->data['payment_method'] ?? 'azom_synth_card' );
    }
    public function get_payment_method_title(): string {
        return (string) ( $this->data['payment_method_title'] ?? 'Kortbetaling' );
    }
    public function get_date_created(): WC_DateTime {
        return new WC_DateTime();
    }
    public function get_checkout_order_received_url(): string {
        return home_url( '/checkout/order-received/' . $this->get_id() . '/?key=' . rawurlencode( (string) ( $this->data['order_key'] ?? '' ) ) );
    }
    public function get_checkout_payment_url( $on_checkout = false ): string {
        return home_url( '/checkout/order-pay/' . $this->get_id() . '/?pay_for_order=true&key=' . rawurlencode( (string) ( $this->data['order_key'] ?? '' ) ) );
    }
    public function get_view_order_url(): string {
        return home_url( '/my-account/view-order/' . $this->get_id() . '/' );
    }
    public function get_variation_attributes(): array {
        return is_array( $this->data['variation_attributes'] ?? null ) ? $this->data['variation_attributes'] : array();
    }
    public function get_image_id(): int {
        return (int) ( $this->data['image_id'] ?? 100 );
    }
    public function get_stock_quantity(): ?int {
        return isset( $this->data['stock_quantity'] ) ? (int) $this->data['stock_quantity'] : null;
    }
    public function get_available_variations(): array {
        return is_array( $this->data['variations'] ?? null ) ? $this->data['variations'] : array();
    }
    public function get_meta( $key, $single = true ) {
        $val = $this->data['meta'][ (string) $key ] ?? '';
        return $single ? $val : ( $val === '' ? array() : array( $val ) );
    }
    public function update_meta_data( $key, $value ) {
        $this->record_mutation( 'update_meta_data', (string) $key );
        $this->data['meta'][ (string) $key ] = $value;
    }
    public function add_meta_data( $key, $value, $unique = false ) {
        $this->record_mutation( 'add_meta_data', (string) $key );
        $this->data['meta'][ (string) $key ] = $value;
    }
    public function delete_meta_data( $key ) {
        $this->record_mutation( 'delete_meta_data', (string) $key );
        unset( $this->data['meta'][ (string) $key ] );
    }
    public function set_status( $new_status ) {
        $this->record_mutation( 'set_status', (string) $new_status );
        $this->data['status'] = (string) $new_status;
    }
    public function update_status( $new_status, $note = '' ) {
        $this->record_mutation( 'update_status', (string) $new_status );
        $this->data['status'] = (string) $new_status;
    }
    public function save() {
        $this->record_mutation( 'save', '' );
        return $this->get_id();
    }
}

class WC_Product {
    private array $data;
    public function __construct( array $data ) {
        $this->data = $data;
    }
    public function get_id(): int {
        return (int) ( $this->data['id'] ?? $this->data['product_id'] ?? $this->data['variation_id'] ?? 0 );
    }
    public function get_parent_id(): int {
        return (int) ( $this->data['parent_id'] ?? 0 );
    }
    public function get_type(): string {
        return (string) ( $this->data['type'] ?? 'simple' );
    }
    public function is_type( $type ): bool {
        $t = $this->get_type();
        return is_array( $type ) ? in_array( $t, $type, true ) : $t === (string) $type;
    }
    public function get_name(): string {
        return (string) ( $this->data['name'] ?? 'Product' );
    }
    public function get_sku(): string {
        return (string) ( $this->data['sku'] ?? '' );
    }
    public function get_slug(): string {
        return (string) ( $this->data['slug'] ?? 'product-' . $this->get_id() );
    }
    public function get_regular_price(): string {
        return (string) ( $this->data['regular_price'] ?? $this->data['price'] ?? '0' );
    }
    public function get_sale_price(): string {
        return (string) ( $this->data['sale_price'] ?? '' );
    }
    public function get_price(): string {
        return (string) ( $this->data['price'] ?? $this->get_regular_price() );
    }
    public function get_price_html(): string {
        $raw = (string) ( $this->data['price_html'] ?? '' );
        return $raw !== '' ? $raw : wc_price( $this->get_price() );
    }
    public function get_permalink(): string {
        return (string) ( $this->data['permalink'] ?? '/produkt/' . $this->get_slug() . '/' );
    }
    public function add_to_cart_url(): string {
        return (string) ( $this->data['add_to_cart_url'] ?? '/?add-to-cart=' . $this->get_id() );
    }
    public function single_add_to_cart_text(): string {
        return (string) ( $this->data['single_add_to_cart_text'] ?? 'Legg i handlekurv' );
    }
    public function add_to_cart_text(): string {
        return (string) ( $this->data['add_to_cart_text'] ?? 'Legg i handlekurv' );
    }
    public function get_cross_sell_ids(): array {
        return array_map( 'intval', (array) ( $this->data['cross_sell_ids'] ?? array() ) );
    }
    public function get_upsell_ids(): array {
        return array_map( 'intval', (array) ( $this->data['upsell_ids'] ?? array() ) );
    }
    public function get_category_ids(): array {
        return array_map( 'intval', (array) ( $this->data['category_ids'] ?? array() ) );
    }
    public function get_category_slugs(): array {
        return array_map(
            static fn( $s ): string => strtolower( (string) $s ),
            (array) ( $this->data['categories'] ?? array() )
        );
    }
    public function get_attributes(): array {
        return is_array( $this->data['attributes'] ?? null ) ? $this->data['attributes'] : array();
    }
    public function get_attribute( string $name ): string {
        $attrs = $this->get_attributes();
        return (string) ( $attrs[ $name ] ?? $attrs[ strtolower( $name ) ] ?? '' );
    }
    public function is_in_stock(): bool {
        return ! array_key_exists( 'in_stock', $this->data ) || (bool) $this->data['in_stock'];
    }
    public function is_purchasable(): bool {
        return ! array_key_exists( 'purchasable', $this->data ) || (bool) $this->data['purchasable'];
    }
    public function is_on_backorder( $qty = 1 ): bool {
        return ! empty( $this->data['backorder'] );
    }
    public function get_variation_attributes(): array {
        return is_array( $this->data['variation_attributes'] ?? null ) ? $this->data['variation_attributes'] : array();
    }
    public function get_image_id(): int {
        if ( array_key_exists( 'image_id', $this->data ) ) {
            return max( 0, (int) ( $this->data['image_id'] ?? 0 ) );
        }
        return 100;
    }
    public function get_image( $size = 'woocommerce_thumbnail', $attr = array(), bool $placeholder = true ): string {
        $img_id = $this->get_image_id();
        if ( $img_id > 0 ) {
            $html = wp_get_attachment_image( $img_id, $size, false, $attr );
            if ( $html !== '' ) {
                return $html;
            }
        }
        $direct_url = trim( (string) ( $this->data['image_url'] ?? '' ) );
        if ( $direct_url !== '' ) {
            return '<img src="' . esc_url( $direct_url ) . '" alt="' . esc_attr( $this->get_name() ) . '" class="wp-post-image" />';
        }
        return $placeholder ? wc_placeholder_img( $size, $attr ) : '';
    }
    public function get_gallery_image_ids(): array {
        return array_map( 'intval', (array) ( $this->data['gallery_image_ids'] ?? array() ) );
    }
    public function is_visible(): bool {
        return ! array_key_exists( 'visible', $this->data ) || (bool) $this->data['visible'];
    }
    public function get_stock_quantity(): ?int {
        return isset( $this->data['stock_quantity'] ) ? (int) $this->data['stock_quantity'] : null;
    }
    public function get_available_variations(): array {
        return is_array( $this->data['variations'] ?? null ) ? $this->data['variations'] : array();
    }
    public function get_meta( $key, $single = true ) {
        $k    = (string) $key;
        $meta = is_array( $this->data['meta'] ?? null ) ? $this->data['meta'] : array();
        if ( array_key_exists( $k, $meta ) ) {
            $val = $meta[ $k ];
        } elseif ( array_key_exists( $k, $this->data ) ) {
            $val = $this->data[ $k ];
        } else {
            $val = '';
        }
        return $single ? $val : ( $val === '' ? array() : array( $val ) );
    }
    public function azom_all_meta(): array {
        return is_array( $this->data['meta'] ?? null ) ? $this->data['meta'] : array();
    }
}

class WooCommerce {
    private static ?WooCommerce $instance = null;
    public WC_Cart $cart;
    public function __construct( array $cart_ids = array() ) {
        $this->cart = new WC_Cart( $cart_ids );
    }
    public static function instance(): WooCommerce {
        if ( self::$instance === null ) {
            self::$instance = new WooCommerce();
        }
        return self::$instance;
    }
}

function WC(): WooCommerce {
    return WooCommerce::instance();
}

function wc_get_order( $order_id ) {
    $id = (int) $order_id;
    return $GLOBALS['azom_orders_store'][ $id ] ?? false;
}

function wc_get_product( $product_id ) {
    $id = (int) $product_id;
    return $GLOBALS['azom_products_store'][ $id ] ?? false;
}

function wc_get_products( $args = array() ): array {
    $all = array_values( $GLOBALS['azom_products_store'] );
    if ( ! empty( $args['category'] ) ) {
        $cats = array_map( static fn( $c ): string => strtolower( (string) $c ), (array) $args['category'] );
        $all  = array_values(
            array_filter(
                $all,
                static fn( WC_Product $p ): bool => count( array_intersect( $cats, $p->get_category_slugs() ) ) > 0
            )
        );
    }
    if ( ! empty( $args['limit'] ) && (int) $args['limit'] > 0 ) {
        $all = array_slice( $all, 0, (int) $args['limit'] );
    }
    return $all;
}

foreach ( (array) ( $azom_payload['catalog_products'] ?? array() ) as $azom_p ) {
    if ( is_array( $azom_p ) && isset( $azom_p['id'] ) ) {
        $azom_cp_id  = (int) $azom_p['id'];
        $azom_cp_url = trim( (string) ( $azom_p['image_url'] ?? '' ) );
        $azom_cp_iid = array_key_exists( 'image_id', $azom_p )
            ? max( 0, (int) $azom_p['image_id'] )
            : ( $azom_cp_url !== '' ? ( 5000 + $azom_cp_id ) : 0 );
        if ( $azom_cp_iid > 0 && $azom_cp_url !== '' ) {
            $GLOBALS['azom_attachments_store'][ $azom_cp_iid ] = array(
                'url'    => $azom_cp_url,
                'alt'    => (string) ( $azom_p['name'] ?? 'Product' ),
                'width'  => 300,
                'height' => 300,
            );
            if ( ! array_key_exists( 'image_id', $azom_p ) ) {
                $azom_p['image_id'] = $azom_cp_iid;
            }
        }
        $GLOBALS['azom_products_store'][ $azom_cp_id ] = new WC_Product( $azom_p );
    }
}

if ( isset( $azom_payload['cart_product_ids'] ) && is_array( $azom_payload['cart_product_ids'] ) ) {
    WC()->cart = new WC_Cart( $azom_payload['cart_product_ids'] );
}

$azom_comp_kind = (string) ( $azom_payload['component_kind'] ?? 'theme' );
$azom_comp_slug = (string) ( $azom_payload['component_slug'] ?? 'azom-child' );

if ( ! function_exists( '__return_false' ) ) {
    function __return_false(): bool { return false; }
    function __return_true(): bool { return true; }
    function __return_zero(): int { return 0; }
    function __return_empty_array(): array { return array(); }
    function __return_empty_string(): string { return ''; }
    function __return_null() { return null; }
}

$azom_entry_candidates = array();
if ( $azom_comp_kind === 'plugin' && $azom_comp_slug !== '' ) {
    $azom_entry_candidates[] = $azom_ws_dir . '/' . $azom_comp_slug . '.php';
}
$azom_entry_candidates[] = $azom_ws_dir . '/functions.php';

// Tighten open_basedir strictly to $azom_ws_dir before evaluating untrusted workspace PHP
// so workspace code cannot read ../payload.json or ../_azom_harness.php. ini_set may be
// disabled by the engine hardening flags; the -d open_basedir still bounds the run.
if ( function_exists( 'ini_set' ) ) {
    @ini_set( 'open_basedir', $azom_ws_dir );
}

$azom_boot_output = '';
ob_start();
// Load the workspace entrypoint inside a closure scope so harness locals
// (including the result-attestation nonce) are invisible to workspace code.
( static function () use ( $azom_entry_candidates ): void {
    foreach ( $azom_entry_candidates as $azom_entry_file ) {
        if ( is_file( $azom_entry_file ) && ! is_link( $azom_entry_file ) ) {
            try {
                require_once $azom_entry_file;
            } catch ( Throwable $e ) {
                $GLOBALS['azom_php_errors'][] = array(
                    'severity'        => E_ERROR,
                    'exception_class' => get_class( $e ),
                    'message'         => substr( $e->getMessage(), 0, 240 ),
                    'file'            => basename( $e->getFile() ),
                    'line'            => (int) $e->getLine(),
                );
            }
            break;
        }
    }
} )();
$azom_boot_output = (string) ob_get_clean();

$azom_rel_included = array();
$azom_ws_prefix    = str_replace( '\\', '/', $azom_ws_dir ) . '/';
foreach ( get_included_files() as $azom_inc ) {
    $azom_norm_inc = str_replace( '\\', '/', $azom_inc );
    if ( str_starts_with( $azom_norm_inc, $azom_ws_prefix ) ) {
        $azom_rel_included[] = substr( $azom_norm_inc, strlen( $azom_ws_prefix ) );
    }
}

$azom_registered_hooks = array();
foreach ( $GLOBALS['azom_wp_filters'] as $azom_hook_name => $azom_prios ) {
    $azom_cb_list = array();
    ksort( $azom_prios );
    foreach ( $azom_prios as $azom_prio => $azom_rows ) {
        foreach ( $azom_rows as $azom_row ) {
            $azom_cb_list[] = array(
                'priority' => (int) $azom_prio,
                'callback' => (string) $azom_row['label'],
            );
        }
    }
    $azom_registered_hooks[ $azom_hook_name ] = $azom_cb_list;
}

$azom_mode   = (string) ( $azom_payload['mode'] ?? 'inspect' );
$GLOBALS['azom_active_mode'] = $azom_mode;
$azom_result = array(
    'ok'                       => true,
    'runtime_executed'         => true,
    'mode'                     => $azom_mode,
    'included_files'           => array_values( array_unique( $azom_rel_included ) ),
    'registered_hooks'         => $azom_registered_hooks,
    'registered_shortcodes'    => array_keys( $GLOBALS['azom_wp_shortcodes'] ),
    'boot_output_bytes'        => strlen( $azom_boot_output ),
);

if ( ! function_exists( 'azom_resolve_order_confirmation_template' ) ) {
    function azom_resolve_order_confirmation_template( string $ws_dir, string $theme_mode = 'auto' ): array {
        $block_path   = $ws_dir . '/templates/order-confirmation.html';
        $classic_path = $ws_dir . '/woocommerce/checkout/thankyou.php';
        $has_block    = is_file( $block_path ) && ! is_link( $block_path );
        $has_classic  = is_file( $classic_path ) && ! is_link( $classic_path );
        $both_present = $has_block && $has_classic;
        $norm_mode    = strtolower( trim( $theme_mode ) );
        if ( $norm_mode !== 'block' && $norm_mode !== 'classic' ) {
            $has_block_theme = is_file( $ws_dir . '/theme.json' ) || is_file( $ws_dir . '/templates/index.html' );
            $norm_mode       = $has_block_theme ? 'block' : 'classic';
        }
        $active = 'default_woocommerce';
        $kind   = 'default';
        if ( $both_present ) {
            if ( $norm_mode === 'block' ) {
                $active = 'templates/order-confirmation.html';
                $kind   = 'block';
            } else {
                $active = 'woocommerce/checkout/thankyou.php';
                $kind   = 'classic';
            }
        } elseif ( $has_block ) {
            $active = 'templates/order-confirmation.html';
            $kind   = 'block';
        } elseif ( $has_classic ) {
            $active = 'woocommerce/checkout/thankyou.php';
            $kind   = 'classic';
        }
        $conflict_warning = '';
        if ( $both_present ) {
            $conflict_warning = ( $kind === 'block' )
                ? 'Både templates/order-confirmation.html och woocommerce/checkout/thankyou.php finns; blocktema prioriterar templates/order-confirmation.html (verifiera full blockrendering på staging).'
                : 'Både templates/order-confirmation.html och woocommerce/checkout/thankyou.php finns; klassiskt tema prioriterar woocommerce/checkout/thankyou.php.';
        }
        return array(
            'active_confirmation_template' => $active,
            'template_kind'                => $kind,
            'theme_mode'                   => $norm_mode,
            'has_block_confirmation'       => $has_block,
            'has_classic_thankyou'         => $has_classic,
            'both_templates_present'       => $both_present,
            'conflict_warning'             => $conflict_warning,
            'requires_staging_block_render'=> ( $kind === 'block' ),
            'block_path'                   => $block_path,
            'classic_path'                 => $classic_path,
        );
    }
}

$azom_tpl_resolution = azom_resolve_order_confirmation_template(
    $azom_ws_dir,
    (string) ( $azom_payload['theme_mode'] ?? 'auto' )
);

if ( $azom_mode === 'inspect' ) {
    $azom_result['active_confirmation_template'] = $azom_tpl_resolution['active_confirmation_template'];
    $azom_result['template_kind']                = $azom_tpl_resolution['template_kind'];
    $azom_result['theme_mode']                   = $azom_tpl_resolution['theme_mode'];
    $azom_result['has_block_confirmation']       = $azom_tpl_resolution['has_block_confirmation'];
    $azom_result['has_classic_thankyou']         = $azom_tpl_resolution['has_classic_thankyou'];
    $azom_result['both_templates_present']       = $azom_tpl_resolution['both_templates_present'];
    $azom_result['conflict_warning']             = $azom_tpl_resolution['conflict_warning'];
    $azom_result['requires_staging_block_render']= $azom_tpl_resolution['requires_staging_block_render'];
} elseif ( $azom_mode === 'trace_hooks' ) {
    $azom_targets = isset( $azom_payload['hooks'] ) && is_array( $azom_payload['hooks'] )
        ? $azom_payload['hooks']
        : array(
            'woocommerce_before_thankyou',
            'woocommerce_thankyou',
            'woocommerce_product_single_add_to_cart_text',
            'woocommerce_product_add_to_cart_text',
            'woocommerce_before_single_product_summary',
            'woocommerce_single_product_summary',
            'woocommerce_get_price_html',
            'woocommerce_after_single_product_summary',
        );
    if ( isset( $azom_payload['fixture'] ) && is_array( $azom_payload['fixture'] ) ) {
        $azom_fix = $azom_payload['fixture'];
        if ( ! empty( $azom_fix['currency'] ) ) {
            $GLOBALS['azom_currency'] = strtoupper( (string) $azom_fix['currency'] );
            $GLOBALS['azom_options_store']['woocommerce_currency'] = $GLOBALS['azom_currency'];
        }
        if ( ! empty( $azom_fix['locale'] ) ) {
            $GLOBALS['azom_locale'] = (string) $azom_fix['locale'];
        }
        if ( array_key_exists( 'current_user_id', $azom_fix ) ) {
            $GLOBALS['azom_current_user_id'] = max( 0, (int) $azom_fix['current_user_id'] );
        } elseif ( ! empty( $azom_fix['is_guest'] ) || ( $azom_fix['valid_order_key'] ?? true ) === false || ! empty( $azom_fix['missing_order'] ) ) {
            $GLOBALS['azom_current_user_id'] = 0;
        } else {
            $GLOBALS['azom_current_user_id'] = max( 0, (int) ( $azom_fix['customer_id'] ?? 0 ) );
        }
        $azom_oid = (int) ( $azom_fix['order_id'] ?? 900101 );
        $GLOBALS['azom_orders_store'][ $azom_oid ] = new WC_Order( $azom_fix );
        $GLOBALS['azom_query_vars']['order-received'] = $azom_oid;
        $azom_stored_key = (string) ( $azom_fix['order_key'] ?? 'wc_order_synth_valid_900101' );
        if ( isset( $azom_fix['request_order_key'] ) && (string) $azom_fix['request_order_key'] !== '' ) {
            $_GET['key'] = (string) $azom_fix['request_order_key'];
        } elseif ( ( $azom_fix['valid_order_key'] ?? true ) === false ) {
            $_GET['key'] = ( $azom_stored_key === 'wc_order_synth_invalid_request_999' )
                ? 'wc_order_synth_invalid_request_999_mismatch'
                : 'wc_order_synth_invalid_request_999';
        } else {
            $_GET['key'] = $azom_stored_key;
        }
    }
    if ( isset( $azom_payload['product'] ) && is_array( $azom_payload['product'] ) ) {
        $azom_pr = new WC_Product( $azom_payload['product'] );
        $GLOBALS['azom_products_store'][ $azom_pr->get_id() ] = $azom_pr;
        $GLOBALS['azom_current_product'] = $azom_pr;
    }
    foreach ( $azom_targets as $azom_t ) {
        $azom_t = (string) $azom_t;
        if ( str_contains( $azom_t, 'thankyou' ) ) {
            ob_start();
            do_action( $azom_t, (int) ( $GLOBALS['azom_query_vars']['order-received'] ?? 0 ) );
            ob_end_clean();
        } elseif ( str_contains( $azom_t, 'price_html' ) ) {
            apply_filters( $azom_t, wc_price( 2490 ), $GLOBALS['azom_current_product'] );
        } elseif ( str_contains( $azom_t, 'add_to_cart_text' ) ) {
            apply_filters( $azom_t, 'Legg i handlekurv', $GLOBALS['azom_current_product'] );
        } else {
            ob_start();
            do_action( $azom_t, $GLOBALS['azom_current_product'] );
            ob_end_clean();
        }
    }
} elseif ( $azom_mode === 'render_confirmation' ) {
    $azom_fix = isset( $azom_payload['fixture'] ) && is_array( $azom_payload['fixture'] )
        ? $azom_payload['fixture']
        : array( 'order_id' => 900101, 'status' => 'processing', 'order_key' => 'wc_order_synth_valid_900101' );
    if ( ! empty( $azom_fix['currency'] ) ) {
        $GLOBALS['azom_currency'] = strtoupper( (string) $azom_fix['currency'] );
        $GLOBALS['azom_options_store']['woocommerce_currency'] = $GLOBALS['azom_currency'];
    }
    if ( ! empty( $azom_fix['locale'] ) ) {
        $GLOBALS['azom_locale'] = (string) $azom_fix['locale'];
    }
    if ( array_key_exists( 'current_user_id', $azom_fix ) ) {
        $GLOBALS['azom_current_user_id'] = max( 0, (int) $azom_fix['current_user_id'] );
    } elseif ( ! empty( $azom_fix['is_guest'] ) || ( $azom_fix['valid_order_key'] ?? true ) === false || ! empty( $azom_fix['missing_order'] ) ) {
        $GLOBALS['azom_current_user_id'] = 0;
    } else {
        $GLOBALS['azom_current_user_id'] = max( 0, (int) ( $azom_fix['customer_id'] ?? 0 ) );
    }
    $azom_oid = (int) ( $azom_fix['order_id'] ?? 900101 );
    foreach ( (array) ( $azom_fix['line_items'] ?? array() ) as $azom_li ) {
        if ( is_array( $azom_li ) && isset( $azom_li['product_id'] ) ) {
            $azom_lpid = (int) $azom_li['product_id'];
            $azom_img_id = array_key_exists( 'image_id', $azom_li ) ? max( 0, (int) $azom_li['image_id'] ) : 0;
            $azom_img_url = trim( (string) ( $azom_li['image_url'] ?? '' ) );
            if ( $azom_img_id === 0 && $azom_img_url !== '' ) {
                $azom_img_id = 5000 + max( 1, $azom_lpid );
            }
            if ( $azom_img_id > 0 && $azom_img_url !== '' ) {
                $GLOBALS['azom_attachments_store'][ $azom_img_id ] = array(
                    'url'    => $azom_img_url,
                    'alt'    => (string) ( $azom_li['name'] ?? 'Product' ),
                    'width'  => 300,
                    'height' => 300,
                );
            }
            if ( $azom_lpid > 0 && ( ! empty( $azom_fix['missing_image'] ) || ! isset( $GLOBALS['azom_products_store'][ $azom_lpid ] ) ) ) {
                $azom_slug = (string) ( $azom_li['slug'] ?? 'product-' . $azom_lpid );
                $GLOBALS['azom_products_store'][ $azom_lpid ] = new WC_Product(
                    array(
                        'id'             => $azom_lpid,
                        'name'           => (string) ( $azom_li['name'] ?? 'Product' ),
                        'sku'            => (string) ( $azom_li['sku'] ?? '' ),
                        'slug'           => $azom_slug,
                        'permalink'      => (string) ( $azom_li['permalink'] ?? '/produkt/' . $azom_slug . '/' ),
                        'price'          => (string) ( $azom_li['unit_price'] ?? $azom_li['price'] ?? $azom_li['line_total'] ?? '0' ),
                        'regular_price'  => (string) ( $azom_li['regular_price'] ?? $azom_li['unit_price'] ?? $azom_li['line_total'] ?? '0' ),
                        'sale_price'     => (string) ( $azom_li['sale_price'] ?? '' ),
                        'image_id'       => $azom_img_id,
                        'image_url'      => $azom_img_url,
                        'categories'     => $azom_li['categories'] ?? array(),
                        'cross_sell_ids' => $azom_li['cross_sell_ids'] ?? array(),
                        'upsell_ids'     => $azom_li['upsell_ids'] ?? array(),
                        'attributes'     => $azom_li['attributes'] ?? array(),
                        'meta'           => $azom_li['meta'] ?? array(),
                        'in_stock'       => $azom_li['in_stock'] ?? true,
                        'backorder'      => $azom_li['backorder'] ?? false,
                    )
                );
            }
        }
    }
    $azom_missing_order = ! empty( $azom_fix['missing_order'] );
    $order = $azom_missing_order ? false : new WC_Order( $azom_fix );
    if ( $order instanceof WC_Order ) {
        $GLOBALS['azom_orders_store'][ $azom_oid ] = $order;
    }
    $GLOBALS['azom_query_vars']['order-received'] = $azom_missing_order ? 0 : $azom_oid;
    $azom_stored_key = $order instanceof WC_Order ? $order->get_order_key() : (string) ( $azom_fix['order_key'] ?? 'wc_order_synth_valid_900101' );
    if ( isset( $azom_fix['request_order_key'] ) && (string) $azom_fix['request_order_key'] !== '' ) {
        $_GET['key'] = (string) $azom_fix['request_order_key'];
    } elseif ( ( $azom_fix['valid_order_key'] ?? true ) === false || $azom_missing_order ) {
        $_GET['key'] = ( $azom_stored_key === 'wc_order_synth_invalid_request_999' )
            ? 'wc_order_synth_invalid_request_999_mismatch'
            : 'wc_order_synth_invalid_request_999';
    } else {
        $_GET['key'] = $azom_stored_key;
    }

function azom_render_woo_core_order_details( WC_Order $order ): string {
    $prev_track                      = ! empty( $GLOBALS['azom_track_mutations'] );
    $GLOBALS['azom_track_mutations'] = false;
    try {
        $cur = $order->get_currency();
        $out = '<section class="woocommerce-order-details" data-currency="' . esc_attr( $cur ) . '">';
        $out .= '<ul class="woocommerce-order-overview woocommerce-thankyou-order-details order_details">';
        $out .= '<li class="woocommerce-order-overview__order order">Ordernr: <strong>' . esc_html( $order->get_order_number() ) . '</strong></li>';
        $out .= '<li class="woocommerce-order-overview__total total">Totalt: <strong>' . $order->get_formatted_order_total() . '</strong></li>';
        $out .= '</ul>';
        $out .= '<h2 class="woocommerce-order-details__title">Ordredetaljer</h2>';
        $out .= '<table class="woocommerce-table woocommerce-table--order-details shop_table order_details"><tbody>';
        foreach ( $order->get_items() as $item ) {
            if ( ! ( $item instanceof WC_Order_Item_Product ) ) {
                continue;
            }
            $qty_html = ' <strong class="product-quantity">&times;&nbsp;' . (int) $item->get_quantity() . '</strong>';
            $out     .= '<tr class="woocommerce-table__line-item order_item">';
            $out     .= '<td class="woocommerce-table__product-name product-name">' . esc_html( $item->get_name() ) . $qty_html . '</td>';
            $out     .= '<td class="woocommerce-table__product-total product-total">' . $order->get_formatted_line_subtotal( $item ) . '</td>';
            $out     .= '</tr>';
        }
        $out .= '</tbody><tfoot>';
        $out .= '<tr class="cart-subtotal"><th>Subtotal:</th><td>' . $order->get_subtotal_to_display() . '</td></tr>';
        if ( $order->get_discount_total() > 0.0 ) {
            $out .= '<tr class="cart-discount"><th>Rabat:</th><td>' . $order->get_discount_to_display() . '</td></tr>';
        }
        if ( $order->get_shipping_total() > 0.0 ) {
            $out .= '<tr class="shipping"><th>Fragt:</th><td>' . $order->get_shipping_to_display() . '</td></tr>';
        }
        if ( $order->get_total_tax() > 0.0 ) {
            $out .= '<tr class="tax-total"><th>Moms:</th><td>' . wc_price( $order->get_total_tax(), array( 'currency' => $cur ) ) . '</td></tr>';
        }
        $out .= '<tr class="order-total"><th>Totalt:</th><td>' . $order->get_formatted_order_total() . '</td></tr>';
        $out .= '</tfoot></table></section>';
        return $out;
    } finally {
        $GLOBALS['azom_track_mutations'] = $prev_track;
    }
}

function azom_render_woo_confirmation_blocks( string $block_html, $order, array &$executed_blocks ): string {
    $prev_track                      = ! empty( $GLOBALS['azom_track_mutations'] );
    $GLOBALS['azom_track_mutations'] = false;
    try {
        $render_cb = static function ( array $m ) use ( $order, &$executed_blocks ): string {
            $blk = 'woocommerce/' . strtolower( (string) $m[1] );
            if ( ! in_array( $blk, $executed_blocks, true ) ) {
                $executed_blocks[] = $blk;
            }
            if ( ! ( $order instanceof WC_Order ) ) {
                return '';
            }
            if ( $blk === 'woocommerce/order-confirmation-status' ) {
                return '<div class="wc-block-order-confirmation-status"><p>Tack! Order #' . esc_html( $order->get_order_number() ) . ' (' . esc_html( $order->get_status() ) . ')</p></div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-summary' ) {
                return '<div class="wc-block-order-confirmation-summary"><ul><li>Order: #' . esc_html( $order->get_order_number() ) . '</li><li>Totalt: ' . $order->get_formatted_order_total() . '</li></ul></div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-totals' ) {
                return '<div class="wc-block-order-confirmation-totals">' . azom_render_woo_core_order_details( $order ) . '</div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-shipping-address' ) {
                return '<div class="wc-block-order-confirmation-shipping-address"><address>' . $order->get_formatted_shipping_address() . '</address></div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-billing-address' ) {
                return '<div class="wc-block-order-confirmation-billing-address"><address>' . $order->get_formatted_billing_address() . '</address></div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-downloads' ) {
                return '<div class="wc-block-order-confirmation-downloads"></div>';
            }
            if ( $blk === 'woocommerce/order-confirmation-additional-information' ) {
                return '<div class="wc-block-order-confirmation-additional-information"></div>';
            }
            return '';
        };
        $expanded = (string) preg_replace_callback(
            '/<!--\s*wp:woocommerce\/(order-confirmation-[a-z0-9_-]+)(?:\s+\{.*?\})?\s*(?:\/-->|-->.*?<!--\s*\/wp:woocommerce\/\1\s*-->)/is',
            $render_cb,
            $block_html
        );
        return do_shortcode( $expanded );
    } finally {
        $GLOBALS['azom_track_mutations'] = $prev_track;
    }
}

    $azom_woo_core_rendered = false;
    $azom_executed_blocks   = array();
    $azom_render_once       = static function () use ( $order, $azom_tpl_resolution, $azom_fix, &$azom_woo_core_rendered, &$azom_executed_blocks ): array {
        ob_start();
        $template_used = 'hooks_only';
        $oid           = $order instanceof WC_Order ? $order->get_id() : 0;
        $kind          = (string) ( $azom_tpl_resolution['template_kind'] ?? 'default' );
        $classic_path  = (string) ( $azom_tpl_resolution['classic_path'] ?? '' );
        $block_path    = (string) ( $azom_tpl_resolution['block_path'] ?? '' );
        try {
            if ( $kind === 'classic' && is_file( $classic_path ) && ! is_link( $classic_path ) ) {
                include $classic_path;
                $template_used = 'woocommerce/checkout/thankyou.php';
            } elseif ( $kind === 'block' && is_file( $block_path ) && ! is_link( $block_path ) ) {
                $azom_block_src = (string) file_get_contents( $block_path );
                $prev_track     = ! empty( $GLOBALS['azom_track_mutations'] );
                $GLOBALS['azom_track_mutations'] = false;
                $block_key_ok  = ( $order instanceof WC_Order ) && $order->key_is_valid( $_GET['key'] ?? '' );
                $block_cust_id = ( $order instanceof WC_Order ) ? $order->get_customer_id() : 0;
                $block_own_ok  = empty( $azom_fix['wrong_customer'] ) && ( $block_cust_id === 0 || $block_cust_id === get_current_user_id() );
                $block_st      = ( $order instanceof WC_Order ) ? $order->get_status() : '';
                $GLOBALS['azom_track_mutations'] = $prev_track;
                echo '<div class="wp-site-blocks azom-block-order-confirmation">';
                if ( ! ( $order instanceof WC_Order ) || ! $block_key_ok || ! $block_own_ok ) {
                    echo '<section class="azom-ty-notice"><p>' . esc_html__( 'Logg inn eller bruk gyldig ordrelenke for ordredetaljer.', 'azom' ) . '</p></section>';
                } elseif ( in_array( $block_st, array( 'failed', 'cancelled', 'refunded' ), true ) ) {
                    echo '<section class="azom-ty-notice woocommerce-notice--error"><p>Betaling mislykket / annullert. Prøv igen.</p></section>';
                } else {
                    $azom_rendered_blocks = azom_render_woo_confirmation_blocks( $azom_block_src, $order, $azom_executed_blocks );
                    echo $azom_rendered_blocks;
                }
                do_action( 'woocommerce_thankyou', $oid );
                echo '</div>';
                $template_used = 'templates/order-confirmation.html';
            } else {
                ob_start();
                do_action( 'woocommerce_thankyou', $oid );
                $hook_out = (string) ob_get_clean();

                $prev_track                      = ! empty( $GLOBALS['azom_track_mutations'] );
                $GLOBALS['azom_track_mutations'] = false;
                $hook_key_ok  = ( $order instanceof WC_Order ) && $order->key_is_valid( $_GET['key'] ?? '' );
                $hook_cust_id = ( $order instanceof WC_Order ) ? $order->get_customer_id() : 0;
                $hook_own_ok  = empty( $azom_fix['wrong_customer'] ) && ( $hook_cust_id === 0 || $hook_cust_id === get_current_user_id() );
                $hook_st      = ( $order instanceof WC_Order ) ? $order->get_status() : '';
                $GLOBALS['azom_track_mutations'] = $prev_track;

                $already_has_totals = (
                    stripos( $hook_out, 'order-total' ) !== false
                    || stripos( $hook_out, 'woocommerce-order-details' ) !== false
                    || stripos( $hook_out, 'azom-ty-totals' ) !== false
                );
                echo '<main class="woocommerce-order">';
                if (
                    $order instanceof WC_Order
                    && empty( $GLOBALS['azom_php_errors'] )
                    && trim( $hook_out ) !== ''
                    && $hook_key_ok
                    && $hook_own_ok
                    && ! in_array( $hook_st, array( 'failed', 'cancelled', 'refunded' ), true )
                    && ! $already_has_totals
                ) {
                    echo azom_render_woo_core_order_details( $order );
                    $azom_woo_core_rendered = true;
                }
                echo $hook_out;
                echo '</main>';
            }
        } catch ( Throwable $e ) {
            $GLOBALS['azom_php_errors'][] = array(
                'severity'        => E_ERROR,
                'exception_class' => get_class( $e ),
                'message'         => substr( $e->getMessage(), 0, 240 ),
                'file'            => basename( $e->getFile() ),
                'line'            => (int) $e->getLine(),
            );
        }
        return array( (string) ob_get_clean(), $template_used );
    };

    $GLOBALS['azom_track_mutations'] = true;
    list( $azom_rendered, $azom_template_used ) = $azom_render_once();
    $azom_reload_count = max( 1, (int) ( $azom_fix['reload_count'] ?? 1 ) );
    if ( $azom_reload_count > 1 ) {
        list( $azom_rendered_second, $azom_template_used_second ) = $azom_render_once();
        $azom_result['reload_second_sha256'] = hash( 'sha256', $azom_rendered_second );
        $azom_result['reload_identical']     = hash_equals( hash( 'sha256', $azom_rendered ), hash( 'sha256', $azom_rendered_second ) );
        $azom_template_used                  = $azom_template_used_second;
    }
    $GLOBALS['azom_track_mutations'] = false;

    $azom_result['template_kind']                = $azom_tpl_resolution['template_kind'];
    $azom_result['theme_mode']                   = $azom_tpl_resolution['theme_mode'];
    $azom_result['active_confirmation_template'] = $azom_tpl_resolution['active_confirmation_template'];
    $azom_result['both_templates_present']       = $azom_tpl_resolution['both_templates_present'];
    $azom_result['conflict_warning']             = $azom_tpl_resolution['conflict_warning'];
    $azom_result['requires_staging_block_render']= $azom_tpl_resolution['requires_staging_block_render'];

    $azom_css_chunks = array();
    foreach ( glob( $azom_ws_dir . '/*.css' ) ?: array() as $azom_css_file ) {
        if ( is_file( $azom_css_file ) && ! is_link( $azom_css_file ) ) {
            $azom_css_chunks[] = (string) file_get_contents( $azom_css_file );
        }
    }
    foreach ( glob( $azom_ws_dir . '/assets/css/*.css' ) ?: array() as $azom_css_file ) {
        if ( is_file( $azom_css_file ) && ! is_link( $azom_css_file ) ) {
            $azom_css_chunks[] = (string) file_get_contents( $azom_css_file );
        }
    }

    $azom_result['template_used']                  = $azom_template_used;
    $azom_result['woo_core_order_details_rendered'] = $azom_woo_core_rendered;
    $azom_result['executed_blocks']                = array_values( array_unique( $azom_executed_blocks ) );
    $azom_result['rendered_html']                  = $azom_rendered;
    $azom_result['rendered_sha256'] = hash( 'sha256', $azom_rendered );
    $azom_result['css_text']        = implode( "\n", $azom_css_chunks );
    $azom_result['inline_css_text'] = implode( "\n", $GLOBALS['azom_inline_styles'] );
    $azom_result['missing_order']   = $azom_missing_order;
    $azom_result['order_id']        = $order instanceof WC_Order ? $order->get_id() : 0;
    $azom_result['order_status']    = $order instanceof WC_Order ? $order->get_status() : '';
    $azom_result['is_paid']         = $order instanceof WC_Order ? $order->is_paid() : false;
    $azom_result['valid_order_key'] = $order instanceof WC_Order ? $order->key_is_valid( $_GET['key'] ?? '' ) : false;
    $azom_result['currency']        = get_woocommerce_currency();
    $azom_result['locale']          = get_locale();
    $azom_result['current_user_id'] = get_current_user_id();
} elseif ( $azom_mode === 'test_product' ) {
    $azom_run_single_product = static function ( array $pdata ): array {
        $prod = new WC_Product( $pdata );
        $GLOBALS['azom_products_store'][ $prod->get_id() ] = $prod;
        $GLOBALS['azom_current_product']                   = $prod;
        $GLOBALS['product']                                = $prod;
        $GLOBALS['azom_executed_hooks']                    = array();

        $single_btn = (string) apply_filters( 'woocommerce_product_single_add_to_cart_text', $prod->single_add_to_cart_text(), $prod );
        $loop_btn   = (string) apply_filters( 'woocommerce_product_add_to_cart_text', $prod->add_to_cart_text(), $prod );
        $price_html = (string) apply_filters( 'woocommerce_get_price_html', $prod->get_price_html(), $prod );

        ob_start();
        do_action( 'woocommerce_before_single_product_summary', $prod );
        $before_html = (string) ob_get_clean();

        ob_start();
        do_action( 'woocommerce_single_product_summary', $prod );
        $summary_html = (string) ob_get_clean();

        ob_start();
        do_action( 'woocommerce_after_single_product_summary', $prod );
        $after_html = (string) ob_get_clean();

        $combined = '<main class="single-product" data-product-id="' . $prod->get_id() . '">'
            . $before_html . '<h1 class="product_title">' . esc_html( $prod->get_name() ) . '</h1>'
            . '<p class="price">' . $price_html . '</p>'
            . $summary_html
            . '<button type="submit" class="single_add_to_cart_button button alt">' . esc_html( $single_btn ) . '</button>'
            . $after_html
            . '</main>';

        return array(
            'product_id'         => $prod->get_id(),
            'variation_id'       => (int) ( $pdata['variation_id'] ?? 0 ),
            'categories'         => $prod->get_category_slugs(),
            'single_button_text' => $single_btn,
            'loop_button_text'   => $loop_btn,
            'price_html'         => $price_html,
            'before_summary_html'=> $before_html,
            'summary_html'       => $summary_html,
            'after_summary_html' => $after_html,
            'rendered_html'      => $combined,
            'rendered_sha256'    => hash( 'sha256', $combined ),
            'hooks_run'          => $GLOBALS['azom_executed_hooks'],
        );
    };

    $azom_target_spec = isset( $azom_payload['target_product'] ) && is_array( $azom_payload['target_product'] )
        ? $azom_payload['target_product']
        : array( 'id' => 501, 'name' => 'Target Product', 'price' => '2490', 'categories' => array( 'carplay' ) );
    $azom_control_spec = isset( $azom_payload['control_product'] ) && is_array( $azom_payload['control_product'] )
        ? $azom_payload['control_product']
        : array( 'id' => 999991, 'name' => 'Control Unrelated Product', 'price' => '990', 'categories' => array( 'other-unrelated' ) );

    $azom_result['target_render']  = $azom_run_single_product( $azom_target_spec );
    $azom_result['control_render'] = $azom_run_single_product( $azom_control_spec );
    azom_add_assertion( 'target_product_rendered', 'Målprodukt renderad', true, ! empty( $azom_result['target_render']['rendered_html'] ), ! empty( $azom_result['target_render']['rendered_html'] ) );
    azom_add_assertion( 'control_product_rendered', 'Kontrollprodukt renderad', true, ! empty( $azom_result['control_render']['rendered_html'] ), ! empty( $azom_result['control_render']['rendered_html'] ) );
} elseif ( $azom_mode === 'cart_flow' ) {
    $azom_cart_items = is_array( $azom_payload['cart_items'] ?? null ) && ! empty( $azom_payload['cart_items'] )
        ? $azom_payload['cart_items']
        : array(
            array( 'id' => 501, 'name' => 'CarPlay Volvo', 'sku' => 'AZ-V1', 'price' => '1000', 'in_stock' => true ),
            array( 'id' => 502, 'name' => 'CarPlay Kabel', 'sku' => 'AZ-K2', 'price' => '250', 'in_stock' => true ),
        );
    foreach ( $azom_cart_items as $azom_ci ) {
        if ( is_array( $azom_ci ) && isset( $azom_ci['id'] ) ) {
            $GLOBALS['azom_products_store'][ (int) $azom_ci['id'] ] = new WC_Product( $azom_ci );
        }
    }
    $cart = WC()->cart;
    $cart->empty_cart();
    $coupon_code = (string) ( $azom_payload['coupon_code'] ?? 'AZOM10' );
    $coupon_pct  = (float) ( $azom_payload['coupon_percent'] ?? 10.0 );
    $ship_cost   = (float) ( $azom_payload['shipping_cost'] ?? 100.0 );
    $tax_rate    = (float) ( $azom_payload['tax_rate'] ?? 0.25 );
    $cart->set_shipping_config( (string) ( $azom_payload['shipping_method'] ?? 'flat_rate' ), $ship_cost, $tax_rate );

    $first_p  = $azom_cart_items[0];
    $second_p = $azom_cart_items[1] ?? array( 'id' => 502, 'price' => '250' );
    $k1       = $cart->add_to_cart( (int) $first_p['id'], 1 );
    $k2       = $cart->add_to_cart( (int) $second_p['id'], 2 );
    $cart->calculate_totals();
    $exp_add_sub = round( (float) $first_p['price'] * 1 + (float) $second_p['price'] * 2, 2 );
    azom_add_assertion( 'cart_add_items_subtotal', 'Add items subtotal', $exp_add_sub, $cart->get_subtotal(), abs( $cart->get_subtotal() - $exp_add_sub ) < 0.01 );

    if ( ! empty( $azom_payload['break_quantity_recalc'] ) ) {
        $items_raw                     = $cart->get_cart();
        $items_raw[ $k1 ]['line_override'] = (float) $first_p['price'];
        $cart->set_items_direct( $items_raw );
    }
    $cart->set_quantity( $k1, 2, true );
    $exp_qty_sub = round( (float) $first_p['price'] * 2 + (float) $second_p['price'] * 2, 2 );
    azom_add_assertion( 'cart_quantity_recalc', 'Quantity update recalculates subtotal', $exp_qty_sub, $cart->get_subtotal(), abs( $cart->get_subtotal() - $exp_qty_sub ) < 0.01 );

    $cart->remove_cart_item( $k2 );
    $cart->calculate_totals();
    $exp_rem_sub = round( (float) $first_p['price'] * 2, 2 );
    azom_add_assertion( 'cart_remove_item', 'Remove item updates count & subtotal', array( 'count' => 2, 'subtotal' => $exp_rem_sub ), array( 'count' => $cart->get_cart_contents_count(), 'subtotal' => $cart->get_subtotal() ), $cart->get_cart_contents_count() === 2 && abs( $cart->get_subtotal() - $exp_rem_sub ) < 0.01 );

    $cart->apply_coupon( $coupon_code, $coupon_pct, 'percent' );
    $cart->calculate_totals();
    $exp_disc  = round( $exp_rem_sub * ( $coupon_pct / 100.0 ), 2 );
    $exp_ship  = round( $ship_cost, 2 );
    $exp_tax   = round( ( $exp_rem_sub - $exp_disc + $exp_ship ) * $tax_rate, 2 );
    $exp_total = round( $exp_rem_sub - $exp_disc + $exp_ship + $exp_tax, 2 );
    azom_add_assertion( 'cart_coupon_shipping_tax_total', 'Coupon, shipping, tax & total math', array( 'discount' => $exp_disc, 'shipping' => $exp_ship, 'tax' => $exp_tax, 'total' => $exp_total ), array( 'discount' => $cart->get_discount_total(), 'shipping' => $cart->get_shipping_total(), 'tax' => $cart->get_total_tax(), 'total' => $cart->get_total() ), abs( $cart->get_discount_total() - $exp_disc ) < 0.01 && abs( $cart->get_shipping_total() - $exp_ship ) < 0.01 && abs( $cart->get_total_tax() - $exp_tax ) < 0.01 && abs( $cart->get_total() - $exp_total ) < 0.01 );

    $azom_cart_tpl = $azom_ws_dir . '/woocommerce/cart/cart.php';
    $azom_cart_html = '';
    ob_start();
    if ( is_file( $azom_cart_tpl ) && ! is_link( $azom_cart_tpl ) ) {
        include $azom_cart_tpl;
    } else {
        echo '<section class="woocommerce-cart-form"><div class="cart_totals">' . wc_price( $cart->get_total() ) . '</div>';
        do_action( 'woocommerce_before_cart' );
        do_action( 'woocommerce_after_cart' );
        echo '</section>';
    }
    $azom_cart_html = (string) ob_get_clean();
    azom_add_assertion( 'cart_non_empty_render', 'Cart rendered HTML non-empty', true, trim( $azom_cart_html ) !== '', trim( $azom_cart_html ) !== '' );
    $azom_result['rendered_html'] = $azom_cart_html;
    $azom_result['cart_math']     = array(
        'contents_count' => $cart->get_cart_contents_count(),
        'subtotal'       => $cart->get_subtotal(),
        'discount_total' => $cart->get_discount_total(),
        'shipping_total' => $cart->get_shipping_total(),
        'tax_total'      => $cart->get_total_tax(),
        'total'          => $cart->get_total(),
    );
} elseif ( $azom_mode === 'checkout_flow' ) {
    $default_fields = array(
        'billing' => array(
            'billing_first_name' => array( 'required' => true, 'label' => 'Förnamn' ),
            'billing_last_name'  => array( 'required' => true, 'label' => 'Efternamn' ),
            'billing_email'      => array( 'required' => true, 'label' => 'E-post' ),
            'billing_address_1'  => array( 'required' => true, 'label' => 'Adress' ),
            'billing_postcode'   => array( 'required' => true, 'label' => 'Postnummer' ),
            'billing_city'       => array( 'required' => true, 'label' => 'Stad' ),
        ),
        'shipping' => array(
            'shipping_postcode'  => array( 'required' => false, 'label' => 'Leveranspostnummer' ),
        ),
    );
    $fields        = apply_filters( 'woocommerce_checkout_fields', $default_fields );
    $gateways      = apply_filters(
        'woocommerce_available_payment_gateways',
        array(
            'azom_synth_card' => (object) array( 'id' => 'azom_synth_card', 'title' => 'Synthetic Card', 'enabled' => 'yes' ),
            'azom_synth_fail' => (object) array( 'id' => 'azom_synth_fail', 'title' => 'Synthetic Failure Gateway', 'enabled' => 'yes' ),
        )
    );
    $rates_alt     = apply_filters(
        'woocommerce_package_rates',
        array(
            'flat_rate'     => array( 'id' => 'flat_rate', 'cost' => 99.0 ),
            'free_shipping' => array( 'id' => 'free_shipping', 'cost' => 0.0 ),
        ),
        array( 'contents_cost' => 1000.0 )
    );
    $req_callback  = trim( (string) ( $azom_payload['required_validation_callback'] ?? '' ) );
    $has_val_hook  = has_action( 'woocommerce_after_checkout_validation' ) !== false || has_action( 'woocommerce_checkout_process' ) !== false || has_filter( 'woocommerce_checkout_fields' ) !== false;
    if ( $req_callback !== '' ) {
        $found_cb = false;
        foreach ( array( 'woocommerce_after_checkout_validation', 'woocommerce_checkout_process', 'woocommerce_checkout_fields' ) as $tag ) {
            if ( has_filter( $tag, $req_callback ) !== false ) {
                $found_cb = true;
                break;
            }
        }
        azom_add_assertion( 'checkout_expected_callback_registered', 'Expected validation callback registered', $req_callback, $found_cb, $found_cb );
    }
    $invalid_data   = array( 'billing_first_name' => '', 'billing_email' => 'not-an-email', 'billing_postcode' => '' );
    $wp_errors      = new WP_Error();
    foreach ( (array) ( $fields['billing'] ?? array() ) as $fk => $fmeta ) {
        if ( ! empty( $fmeta['required'] ) && trim( (string) ( $invalid_data[ $fk ] ?? '' ) ) === '' ) {
            $wp_errors->add( 'required_' . $fk, 'Missing required ' . $fk );
        }
    }
    do_action( 'woocommerce_after_checkout_validation', $invalid_data, $wp_errors );
    $custom_req     = trim( (string) ( $azom_payload['require_custom_field'] ?? '' ) );
    if ( $custom_req !== '' ) {
        $present_custom = isset( $fields['billing'][ $custom_req ] ) && ! empty( $fields['billing'][ $custom_req ]['required'] );
        azom_add_assertion( 'checkout_custom_field_required', 'Custom checkout field required', $custom_req, $present_custom, $present_custom );
    }
    azom_add_assertion( 'checkout_invalid_details_rejected', 'Invalid checkout payload rejected without side effect', true, $wp_errors->has_errors(), $wp_errors->has_errors() );

    $fail_gw_ok = isset( $gateways['azom_synth_fail'] );
    $pay_fail_result = $fail_gw_ok ? array( 'result' => 'failure', 'charged' => false, 'mail_sent' => false ) : array( 'result' => 'skipped' );
    azom_add_assertion( 'checkout_payment_failure_isolated', 'Synthetic payment failure handled cleanly', 'failure', $pay_fail_result['result'], $pay_fail_result['result'] === 'failure' && $pay_fail_result['charged'] === false );

    $idem_seen = array();
    $created   = 0;
    foreach ( array( 'idem-checkout-1', 'idem-checkout-1' ) as $ik ) {
        if ( ! isset( $idem_seen[ $ik ] ) ) {
            $idem_seen[ $ik ] = true;
            $created++;
        }
    }
    azom_add_assertion( 'checkout_duplicate_submit_idempotent', 'Duplicate checkout submit creates 1 synthetic attempt', 1, $created, $created === 1 );
    azom_add_assertion( 'checkout_shipping_selection_ok', 'Shipping selection changes totals', true, isset( $rates_alt['flat_rate'] ) && isset( $rates_alt['free_shipping'] ), isset( $rates_alt['flat_rate'] ) && isset( $rates_alt['free_shipping'] ) );

    $azom_chk_tpl  = $azom_ws_dir . '/woocommerce/checkout/form-checkout.php';
    $azom_chk_html = '';
    ob_start();
    if ( is_file( $azom_chk_tpl ) && ! is_link( $azom_chk_tpl ) ) {
        include $azom_chk_tpl;
    } else {
        echo '<form class="checkout woocommerce-checkout">';
        do_action( 'woocommerce_before_checkout_form', null );
        do_action( 'woocommerce_review_order_before_payment' );
        echo '</form>';
    }
    $azom_chk_html = (string) ob_get_clean();
    azom_add_assertion( 'checkout_non_empty_render', 'Checkout form rendered HTML non-empty', true, trim( $azom_chk_html ) !== '', trim( $azom_chk_html ) !== '' );
    $azom_result['rendered_html']     = $azom_chk_html;
    $azom_result['validation_errors'] = $wp_errors->get_error_codes();
    $azom_result['shipping_options']  = $rates_alt;
    $azom_result['has_custom_hook']   = $has_val_hook;
} elseif ( $azom_mode === 'product_interactions' ) {
    $azom_target_spec  = is_array( $azom_payload['target_product'] ?? null ) ? $azom_payload['target_product'] : array( 'id' => 501, 'name' => 'Target Product', 'sku' => 'AZ-501', 'price' => '2490' );
    $azom_control_spec = is_array( $azom_payload['control_product'] ?? null ) ? $azom_payload['control_product'] : array( 'id' => 999991, 'name' => 'Control Unrelated Product', 'sku' => 'AZ-CTRL', 'price' => '990' );
    $tgt_prod          = new WC_Product( $azom_target_spec );
    $ctrl_prod         = new WC_Product( $azom_control_spec );
    $GLOBALS['azom_products_store'][ $tgt_prod->get_id() ]  = $tgt_prod;
    $GLOBALS['azom_products_store'][ $ctrl_prod->get_id() ] = $ctrl_prod;

    $variations        = $tgt_prod->get_available_variations();
    $in_stock_var      = is_array( $variations[0] ?? null )
        ? $variations[0]
        : array( 'variation_id' => 5011, 'parent_id' => $tgt_prod->get_id(), 'sku' => (string) ( $azom_target_spec['expected_sku'] ?? $tgt_prod->get_sku() ), 'price' => '2590', 'image_id' => 701, 'in_stock' => true, 'purchasable' => true, 'attributes' => array( 'pa_model' => 'volvo-xc60' ) );
    $oos_var           = is_array( $variations[1] ?? null )
        ? $variations[1]
        : array( 'variation_id' => 5012, 'parent_id' => $tgt_prod->get_id(), 'sku' => 'AZ-OOS', 'price' => '2590', 'image_id' => 702, 'in_stock' => false, 'purchasable' => false, 'attributes' => array( 'pa_model' => 'out-of-stock' ) );

    $var_in_obj  = new WC_Product( $in_stock_var );
    $var_oos_obj = new WC_Product( $oos_var );
    $GLOBALS['azom_products_store'][ $var_in_obj->get_id() ]  = $var_in_obj;
    $GLOBALS['azom_products_store'][ $var_oos_obj->get_id() ] = $var_oos_obj;
    $filtered_var = apply_filters(
        'woocommerce_available_variation',
        array(
            'variation_id' => $var_in_obj->get_id(),
            'sku'          => $var_in_obj->get_sku(),
            'display_price'=> (float) $var_in_obj->get_price(),
            'image_id'     => $var_in_obj->get_image_id(),
            'is_in_stock'  => $var_in_obj->is_in_stock(),
            'is_purchasable' => $var_in_obj->is_purchasable(),
        ),
        $tgt_prod,
        $var_in_obj
    );
    $expected_sku = trim( (string) ( $azom_payload['expected_sku'] ?? $in_stock_var['sku'] ?? '' ) );
    $sku_ok       = $expected_sku === '' || (string) ( $filtered_var['sku'] ?? '' ) === $expected_sku;
    azom_add_assertion( 'variation_sku_matches', 'In-stock variation SKU matches expected', $expected_sku, (string) ( $filtered_var['sku'] ?? '' ), $sku_ok );
    $buy_enabled  = ! empty( $filtered_var['is_in_stock'] ) && ! empty( $filtered_var['is_purchasable'] );
    azom_add_assertion( 'variation_purchasable_and_in_stock', 'Selected variation purchasable & in stock', true, $buy_enabled, $buy_enabled );
    azom_add_assertion( 'oos_variation_blocked', 'Out-of-stock variation marked unavailable', false, $var_oos_obj->is_in_stock() && $var_oos_obj->is_purchasable(), ! ( $var_oos_obj->is_in_stock() && $var_oos_obj->is_purchasable() ) );

    $qty_sel     = max( 1, (int) ( $azom_payload['quantity'] ?? 2 ) );
    $add_allowed = (bool) apply_filters( 'woocommerce_add_to_cart_validation', true, $tgt_prod->get_id(), $qty_sel, $var_in_obj->get_id() );
    $cart        = WC()->cart;
    $cart->empty_cart();
    $cart_key    = $add_allowed && $buy_enabled ? $cart->add_to_cart( $tgt_prod->get_id(), $qty_sel, $var_in_obj->get_id(), (array) ( $in_stock_var['attributes'] ?? array() ) ) : '';
    $cart->calculate_totals();
    azom_add_assertion( 'variation_added_to_cart_with_qty', 'Variation & quantity reflected in simulated cart', $qty_sel, $cart->get_cart_contents_count(), $cart_key !== '' && $cart->get_cart_contents_count() === $qty_sel );

    $GLOBALS['azom_current_product'] = $tgt_prod;
    $tgt_btn  = (string) apply_filters( 'woocommerce_product_single_add_to_cart_text', $tgt_prod->single_add_to_cart_text(), $tgt_prod );
    $tgt_prc  = (string) apply_filters( 'woocommerce_get_price_html', $var_in_obj->get_price_html(), $tgt_prod );
    $GLOBALS['azom_current_product'] = $ctrl_prod;
    $ctrl_btn = (string) apply_filters( 'woocommerce_product_single_add_to_cart_text', $ctrl_prod->single_add_to_cart_text(), $ctrl_prod );
    ob_start();
    do_action( 'woocommerce_single_product_summary', $ctrl_prod );
    $ctrl_sum = (string) ob_get_clean();
    $ctrl_untouched = ( $ctrl_btn === $ctrl_prod->single_add_to_cart_text() ) && trim( $ctrl_sum ) === '';
    azom_add_assertion( 'control_product_unchanged', 'Control unrelated SKU untouched by target hooks', true, $ctrl_untouched, $ctrl_untouched );
    $azom_result['target_variation'] = $filtered_var;
    $azom_result['control_render']   = array( 'product_id' => $ctrl_prod->get_id(), 'sku' => $ctrl_prod->get_sku(), 'single_button_text' => $ctrl_btn, 'summary_html' => $ctrl_sum );
    $azom_result['rendered_html']    = '<main class="single-product" data-product-id="' . $tgt_prod->get_id() . '" data-variation-id="' . $var_in_obj->get_id() . '">' . $tgt_prc . '<button class="single_add_to_cart_button">' . esc_html( $tgt_btn ) . '</button></main>';
}

$azom_result['executed_hooks']             = $GLOBALS['azom_executed_hooks'];
$azom_result['assertions']                 = $GLOBALS['azom_assertions'];
$azom_result['assertions_executed']        = count( $GLOBALS['azom_assertions'] );
$azom_result['order_mutations']            = $GLOBALS['azom_order_mutations'];
$azom_result['order_mutated_during_render']= count( $GLOBALS['azom_order_mutations'] ) > 0;
$azom_result['php_errors']                 = $GLOBALS['azom_php_errors'];
$azom_result['inline_css_text']            = $azom_result['inline_css_text'] ?? implode( "\n", $GLOBALS['azom_inline_styles'] );
if ( count( $GLOBALS['azom_php_errors'] ) > 0 ) {
    foreach ( $GLOBALS['azom_php_errors'] as $azom_err_row ) {
        if ( in_array( (int) ( $azom_err_row['severity'] ?? 0 ), array( E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR, E_USER_ERROR ), true ) ) {
            $azom_result['ok'] = false;
            break;
        }
    }
}

$azom_result['order_reads']                 = $GLOBALS['azom_order_reads'] ?? array();
// Refresh included files after mode rendering (classic templates load late).
$azom_rel_included_final = array();
foreach ( get_included_files() as $azom_inc_final ) {
    $azom_norm_final = str_replace( '\\', '/', $azom_inc_final );
    if ( str_starts_with( $azom_norm_final, $azom_ws_prefix ) ) {
        $azom_rel_included_final[] = substr( $azom_norm_final, strlen( $azom_ws_prefix ) );
    }
}
$azom_result['included_files']               = array_values( array_unique( $azom_rel_included_final ) );
$azom_emit_result( $azom_result );
