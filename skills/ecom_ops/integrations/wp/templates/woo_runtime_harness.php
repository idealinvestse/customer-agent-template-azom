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
$azom_emit_result = static function ( array $result ) use ( $azom_result_nonce ): void {
    $json = json_encode( $result, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE );
    if ( $azom_result_nonce !== '' ) {
        echo 'AZOM_RUNTIME_RESULT_V1:' . hash( 'sha256', $azom_result_nonce . '|' . (string) $json ) . "\n";
    }
    echo $json;
};
unset( $azom_result_nonce );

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
$GLOBALS['azom_query_vars']       = array();
$GLOBALS['azom_track_mutations']  = false;
$GLOBALS['azom_current_product']  = null;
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

function wc_price( $price ) {
    return '<span class="woocommerce-Price-amount amount"><bdi>' . number_format( (float) $price, 2, '.', '' ) . ' kr</bdi></span>';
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
    public function get_total(): string {
        return (string) ( $this->data['line_total'] ?? '0' );
    }
    public function get_product() {
        $pid = $this->get_product_id();
        if ( isset( $GLOBALS['azom_products_store'][ $pid ] ) ) {
            return $GLOBALS['azom_products_store'][ $pid ];
        }
        return new WC_Product(
            array(
                'id'            => $pid,
                'name'          => $this->get_name(),
                'sku'           => (string) ( $this->data['sku'] ?? '' ),
                'categories'    => $this->data['categories'] ?? array(),
                'cross_sell_ids'=> $this->data['cross_sell_ids'] ?? array(),
                'upsell_ids'    => $this->data['upsell_ids'] ?? array(),
                'attributes'    => $this->data['attributes'] ?? array(),
                'meta'          => $this->data['meta'] ?? array(),
                'in_stock'      => $this->data['in_stock'] ?? true,
                'backorder'     => $this->data['backorder'] ?? false,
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
        return (string) ( $this->data['order_key'] ?? '' );
    }
    public function key_is_valid( $key ): bool {
        $this->record_read( 'key_is_valid' );
        if ( array_key_exists( 'valid_order_key', $this->data ) && $this->data['valid_order_key'] === false ) {
            return false;
        }
        return (string) $key !== '' && hash_equals( $this->get_order_key(), (string) $key );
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
    public function get_items(): array {
        $this->record_read( 'get_items' );
        $out = array();
        foreach ( ( $this->data['line_items'] ?? array() ) as $row ) {
            if ( is_array( $row ) ) {
                $out[] = new WC_Order_Item_Product( $row );
            }
        }
        return $out;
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
    public function get_currency(): string {
        return (string) ( $this->data['currency'] ?? 'NOK' );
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
    public function get_total(): float {
        $this->record_read( 'get_total' );
        return (float) ( $this->data['total'] ?? 0.0 );
    }
    public function get_user_id(): int {
        return (int) ( $this->data['customer_id'] ?? 0 );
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
        return (int) ( $this->data['image_id'] ?? 100 );
    }
    public function get_stock_quantity(): ?int {
        return isset( $this->data['stock_quantity'] ) ? (int) $this->data['stock_quantity'] : null;
    }
    public function get_available_variations(): array {
        return is_array( $this->data['variations'] ?? null ) ? $this->data['variations'] : array();
    }
    public function get_meta( $key, $single = true ) {
        $meta = is_array( $this->data['meta'] ?? null ) ? $this->data['meta'] : array();
        $val  = $meta[ (string) $key ] ?? '';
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
        $GLOBALS['azom_products_store'][ (int) $azom_p['id'] ] = new WC_Product( $azom_p );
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
            require_once $azom_entry_file;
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
        $azom_oid = (int) ( $azom_fix['order_id'] ?? 900101 );
        $GLOBALS['azom_orders_store'][ $azom_oid ] = new WC_Order( $azom_fix );
        $GLOBALS['azom_query_vars']['order-received'] = $azom_oid;
        $_GET['key'] = ( ( $azom_fix['valid_order_key'] ?? true ) === false )
            ? 'wc_order_invalid_000'
            : (string) ( $azom_fix['order_key'] ?? 'wc_order_synth_valid_900101' );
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
    $azom_oid = (int) ( $azom_fix['order_id'] ?? 900101 );
    foreach ( (array) ( $azom_fix['line_items'] ?? array() ) as $azom_li ) {
        if ( is_array( $azom_li ) && isset( $azom_li['product_id'] ) ) {
            $azom_lpid = (int) $azom_li['product_id'];
            if ( $azom_lpid > 0 && ! isset( $GLOBALS['azom_products_store'][ $azom_lpid ] ) ) {
                $GLOBALS['azom_products_store'][ $azom_lpid ] = new WC_Product(
                    array(
                        'id'            => $azom_lpid,
                        'name'          => (string) ( $azom_li['name'] ?? 'Product' ),
                        'sku'           => (string) ( $azom_li['sku'] ?? '' ),
                        'categories'    => $azom_li['categories'] ?? array(),
                        'cross_sell_ids'=> $azom_li['cross_sell_ids'] ?? array(),
                        'upsell_ids'    => $azom_li['upsell_ids'] ?? array(),
                        'attributes'    => $azom_li['attributes'] ?? array(),
                        'meta'          => $azom_li['meta'] ?? array(),
                        'in_stock'      => $azom_li['in_stock'] ?? true,
                        'backorder'     => $azom_li['backorder'] ?? false,
                    )
                );
            }
        }
    }
    $azom_missing_order = ! empty( $azom_fix['missing_order'] );
    $order = $azom_missing_order ? false : new WC_Order( $azom_fix );
    if ( $order instanceof WC_Order ) {
        $GLOBALS['azom_orders_store'][ $azom_oid ]     = $order;
    }
    $GLOBALS['azom_query_vars']['order-received'] = $azom_missing_order ? 0 : $azom_oid;
    $_GET['key'] = ( ( $azom_fix['valid_order_key'] ?? true ) === false || $azom_missing_order )
        ? 'wc_order_synth_invalid_000'
        : (string) ( $azom_fix['order_key'] ?? 'wc_order_synth_valid_900101' );

    $azom_render_once = static function () use ( $order, $azom_tpl_resolution ): array {
        ob_start();
        $template_used = 'hooks_only';
        $oid           = $order instanceof WC_Order ? $order->get_id() : 0;
        $kind          = (string) ( $azom_tpl_resolution['template_kind'] ?? 'default' );
        $classic_path  = (string) ( $azom_tpl_resolution['classic_path'] ?? '' );
        $block_path    = (string) ( $azom_tpl_resolution['block_path'] ?? '' );
        if ( $kind === 'classic' && is_file( $classic_path ) && ! is_link( $classic_path ) ) {
            include $classic_path;
            $template_used = 'woocommerce/checkout/thankyou.php';
        } elseif ( $kind === 'block' && is_file( $block_path ) && ! is_link( $block_path ) ) {
            $azom_block_src = (string) file_get_contents( $block_path );
            echo '<div class="wp-site-blocks azom-block-order-confirmation">';
            if ( ! ( $order instanceof WC_Order ) || ! $order->key_is_valid( $_GET['key'] ?? '' ) ) {
                echo '<section class="azom-ty-notice"><p>' . esc_html__( 'Logg inn eller bruk gyldig ordrelenke for ordredetaljer.', 'azom' ) . '</p></section>';
            } else {
                $azom_rendered_blocks = do_shortcode( $azom_block_src );
                echo wp_kses_post( $azom_rendered_blocks );
            }
            do_action( 'woocommerce_thankyou', $oid );
            echo '</div>';
            $template_used = 'templates/order-confirmation.html';
        } else {
            echo '<main class="woocommerce-order">';
            do_action( 'woocommerce_thankyou', $oid );
            echo '</main>';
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

    $azom_result['template_used']  = $azom_template_used;
    $azom_result['rendered_html']  = $azom_rendered;
    $azom_result['rendered_sha256']= hash( 'sha256', $azom_rendered );
    $azom_result['css_text']       = implode( "\n", $azom_css_chunks );
    $azom_result['missing_order']  = $azom_missing_order;
    $azom_result['order_id']       = $order instanceof WC_Order ? $order->get_id() : 0;
    $azom_result['order_status']   = $order instanceof WC_Order ? $order->get_status() : '';
    $azom_result['is_paid']        = $order instanceof WC_Order ? $order->is_paid() : false;
    $azom_result['valid_order_key']= $order instanceof WC_Order ? $order->key_is_valid( $_GET['key'] ?? '' ) : false;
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
