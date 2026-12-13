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

$azom_ws_dir = isset( $azom_payload['workspace_dir'] ) ? realpath( (string) $azom_payload['workspace_dir'] ) : false;
if ( $azom_ws_dir === false || ! is_dir( $azom_ws_dir ) ) {
    echo json_encode(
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
$GLOBALS['azom_php_errors']       = array();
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

class WC_Cart {
    private array $items = array();
    public function __construct( array $cart_product_ids = array() ) {
        foreach ( $cart_product_ids as $pid ) {
            $id = (int) $pid;
            if ( $id > 0 ) {
                $this->items[] = array( 'product_id' => $id, 'quantity' => 1 );
            }
        }
    }
    public function get_cart(): array {
        return $this->items;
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
        return (string) ( $this->data['order_number'] ?? $this->get_id() );
    }
    public function get_order_key(): string {
        return (string) ( $this->data['order_key'] ?? '' );
    }
    public function key_is_valid( $key ): bool {
        if ( array_key_exists( 'valid_order_key', $this->data ) && $this->data['valid_order_key'] === false ) {
            return false;
        }
        return (string) $key !== '' && hash_equals( $this->get_order_key(), (string) $key );
    }
    public function get_status(): string {
        return (string) ( $this->data['status'] ?? 'processing' );
    }
    public function has_status( $status ): bool {
        $cur = $this->get_status();
        if ( is_array( $status ) ) {
            return in_array( $cur, $status, true );
        }
        return $cur === (string) $status;
    }
    public function is_paid(): bool {
        return in_array( $this->get_status(), wc_get_is_paid_statuses(), true );
    }
    public function get_items(): array {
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
        return (float) ( $this->data['subtotal'] ?? 0.0 );
    }
    public function get_discount_total(): float {
        return (float) ( $this->data['discount_total'] ?? 0.0 );
    }
    public function get_shipping_total(): float {
        return (float) ( $this->data['shipping_total'] ?? 0.0 );
    }
    public function get_total(): float {
        return (float) ( $this->data['total'] ?? 0.0 );
    }
    public function get_user_id(): int {
        return (int) ( $this->data['customer_id'] ?? 0 );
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
        return (int) ( $this->data['id'] ?? $this->data['product_id'] ?? 0 );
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

$azom_entry_candidates = array();
if ( $azom_comp_kind === 'plugin' && $azom_comp_slug !== '' ) {
    $azom_entry_candidates[] = $azom_ws_dir . '/' . $azom_comp_slug . '.php';
}
$azom_entry_candidates[] = $azom_ws_dir . '/functions.php';

// Tighten open_basedir strictly to $azom_ws_dir before evaluating untrusted workspace PHP
// so workspace code cannot read ../payload.json or ../_azom_harness.php.
@ini_set( 'open_basedir', $azom_ws_dir );

$azom_boot_output = '';
ob_start();
foreach ( $azom_entry_candidates as $azom_entry_file ) {
    if ( is_file( $azom_entry_file ) && ! is_link( $azom_entry_file ) ) {
        require_once $azom_entry_file;
        break;
    }
}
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

if ( $azom_mode === 'inspect' ) {
    $azom_block_path   = $azom_ws_dir . '/templates/order-confirmation.html';
    $azom_classic_path = $azom_ws_dir . '/woocommerce/checkout/thankyou.php';
    $azom_active_tpl   = 'default_woocommerce';
    if ( is_file( $azom_block_path ) ) {
        $azom_active_tpl = 'templates/order-confirmation.html';
    } elseif ( is_file( $azom_classic_path ) ) {
        $azom_active_tpl = 'woocommerce/checkout/thankyou.php';
    }
    $azom_result['active_confirmation_template'] = $azom_active_tpl;
    $azom_result['has_block_confirmation']       = is_file( $azom_block_path );
    $azom_result['has_classic_thankyou']         = is_file( $azom_classic_path );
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
    $order = new WC_Order( $azom_fix );
    $GLOBALS['azom_orders_store'][ $azom_oid ]     = $order;
    $GLOBALS['azom_query_vars']['order-received'] = $azom_oid;
    $_GET['key'] = ( ( $azom_fix['valid_order_key'] ?? true ) === false )
        ? 'wc_order_synth_invalid_000'
        : (string) ( $azom_fix['order_key'] ?? 'wc_order_synth_valid_900101' );

    $GLOBALS['azom_track_mutations'] = true;
    $azom_block_path                 = $azom_ws_dir . '/templates/order-confirmation.html';
    $azom_classic_path               = $azom_ws_dir . '/woocommerce/checkout/thankyou.php';
    $azom_rendered                   = '';

    ob_start();
    if ( is_file( $azom_classic_path ) && ! is_link( $azom_classic_path ) ) {
        include $azom_classic_path;
        $azom_template_used = 'woocommerce/checkout/thankyou.php';
    } elseif ( is_file( $azom_block_path ) && ! is_link( $azom_block_path ) ) {
        $azom_block_src = (string) file_get_contents( $azom_block_path );
        echo '<div class="wp-site-blocks azom-block-order-confirmation">';
        if ( ! $order->key_is_valid( $_GET['key'] ?? '' ) ) {
            echo '<section class="azom-ty-notice"><p>' . esc_html__( 'Logg inn eller bruk gyldig ordrelenke for ordredetaljer.', 'azom' ) . '</p></section>';
        } else {
            $azom_rendered_blocks = do_shortcode( $azom_block_src );
            echo wp_kses_post( $azom_rendered_blocks );
        }
        do_action( 'woocommerce_thankyou', $order->get_id() );
        echo '</div>';
        $azom_template_used = 'templates/order-confirmation.html';
    } else {
        echo '<main class="woocommerce-order">';
        do_action( 'woocommerce_thankyou', $order->get_id() );
        echo '</main>';
        $azom_template_used = 'hooks_only';
    }
    $azom_rendered                   = (string) ob_get_clean();
    $GLOBALS['azom_track_mutations'] = false;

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
    $azom_result['order_id']       = $order->get_id();
    $azom_result['order_status']   = $order->get_status();
    $azom_result['is_paid']        = $order->is_paid();
    $azom_result['valid_order_key']= $order->key_is_valid( $_GET['key'] ?? '' );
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
}

$azom_result['executed_hooks']             = $GLOBALS['azom_executed_hooks'];
$azom_result['order_mutations']            = $GLOBALS['azom_order_mutations'];
$azom_result['order_mutated_during_render']= count( $GLOBALS['azom_order_mutations'] ) > 0;
$azom_result['php_errors']                 = $GLOBALS['azom_php_errors'];

echo json_encode( $azom_result, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE );
