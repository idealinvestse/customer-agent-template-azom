<?php
// Self-contained WordPress fixtures. No database or network access.
use function AzomDK\Instruktioner\{is_guide,render_guide,support_links,with_guide_body,product_guide_link};

if ( PHP_SAPI !== 'cli' ) {
    exit;
}
define( 'ABSPATH', __DIR__ );
define( 'OBJECT', 'OBJECT' );
$hooks = [];
$host = 'azom.dk';
class WP_Post {
    public $ID = 5;
    public $post_type = 'page';
    public $post_parent = 0;
    public $post_password = '';
    public $post_name = 'instruktioner';
    public $post_status = 'publish';
    public $post_content = '[azom_instruktioner]';
}
function check_guide( $ok, $description ) {
    if ( ! $ok ) {
        throw new RuntimeException( $description );
    }
}
function home_url( $path = '' ) { return 'https://' . $GLOBALS['host'] . $path; }
function wp_parse_url( $url, $part ) { return parse_url( $url, $part ); }
function plugins_url( $name, $file ) { return '/plugin/' . $name; }
function add_shortcode( $tag, $function ) { $GLOBALS['shortcodes'][ $tag ] = $function; }
function has_shortcode( $content, $tag ) { return str_contains( $content, '[' . $tag . ']' ); }
function add_action( $hook, $callback, ...$rest ) { $GLOBALS['hooks'][ $hook ] = $callback; }
function add_filter( $hook, $callback, ...$rest ) { add_action( $hook, $callback ); }
function wp_json_encode( $value, $flags ) { return json_encode( $value, $flags | JSON_THROW_ON_ERROR ); }
function esc_html( $value ) { return htmlspecialchars( $value, ENT_QUOTES, 'UTF-8' ); }
function esc_attr( $value ) { return esc_html( $value ); }
function esc_url( $value ) { return esc_html( $value ); }
function add_query_arg( $key, $id, $url ) { return $url . '?' . $key . '=' . $id; }
function is_admin() { return false; }
function is_page() { return true; }
function is_embed() { return false; }
function is_feed() { return false; }
function is_robots() { return false; }
function is_trackback() { return false; }
function wp_doing_ajax() { return false; }
function wp_is_json_request() { return false; }
function current_user_can( ...$args ) { return false; }
function get_queried_object() { return $GLOBALS['current']; }
function get_page_by_path( $slug, $output, $types ) { return $GLOBALS['guide']; }
function get_template() { return 'azom-no-woocommerce-fixture'; }
function is_post_publicly_viewable( $page ) { return $page->post_status === 'publish'; }
function get_permalink( $page ) { return home_url( '/instruktioner/' ); }

require dirname( __DIR__, 2 ) . '/wordpress-plugin/azom-instruktioner/azom-instruktioner.php';

$guide = new WP_Post();
$current = clone $guide;
$current->post_name = 'contact';
$host = 'azom.no';
$hooks['init']();
check_guide( ! isset( $hooks['wp'] ), 'Foreign host must be inert' );
$host = 'azom.dk';
$hooks['init']();
foreach ( [ 'post_type' => 'product', 'post_parent' => 42, 'post_name' => 'downloads', 'post_password' => 'locked', 'post_content' => '' ] as $field => $value ) {
    $wrong = clone $guide;
    $wrong->$field = $value;
    check_guide( ! is_guide( $wrong ), 'Unexpected match on ' . $field );
}
$guide->post_status = 'draft';
$hooks['wp']();
check_guide( ! isset( $hooks['template_redirect'] ), 'Draft changed the footer' );
$guide->post_status = 'publish';
$hooks['wp']();
check_guide( isset( $hooks['template_redirect'] ) && ! isset( $hooks['wp_enqueue_scripts'] ), 'Other pages must only change the footer' );
check_guide( '' === $shortcodes['azom_instruktioner'](), 'Shortcode rendered on another page' );

$url = get_permalink( $guide );
$header = '<nav>header</nav><div class="main">';
$before = $header . '<article>blog</article><div class="tag">notice</div><div class="newsletterbottom_fader_02">newsletter</div>';
$column = '<div class="f01_column w-col"><div class="f01_title"><span><strong>BRUGERSUPPORT</strong></span></div>';
$footer = '<footer class="f01">' . $column
    . '<a class="f01_link" href="/setup-guide/">Instruktioner</a>'
    . '<a class="f01_link" href="https://azom.dk/setup-guide/">Downloads</a>'
    . '<a class="f01_link hide" href="/blog/">Nyheder</a>'
    . '<a class="f01_link" href="https://azom.dk/contact/">Kontakt</a></div>';
$end = '<div class="f01_column w-col"><div class="f01_title">OM AZOM</div><a class="f01_link" href="/contact/">Kontakt</a></div></footer></div>';
$html = $before . $footer . $end;
$changed = support_links( $html, $url );
check_guide( substr_count( $changed, '>Kontakt</a>' ) === 1, 'Expected one remaining contact link' );
check_guide( str_starts_with( $changed, $before ) && str_ends_with( $changed, $end ), 'Unrelated HTML changed' );
check_guide( str_contains( $changed, '/instruktioner/">Instruktioner' ) && str_contains( $changed, '/instruktioner/#downloads">Downloads' ), 'Footer targets wrong' );
check_guide( str_contains( $changed, 'href="/blog/">Nyheder' ), 'Unrelated link removed' );
check_guide( support_links( $changed, $url ) === $changed, 'Repeat call changed HTML' );
foreach ( [ str_replace( 'BRUGERSUPPORT', 'OM AZOM', $html ), $footer, '', '<article>Kontakt</article>' ] as $other ) {
    check_guide( $other === support_links( $other, $url ), 'Unrecognised markup must be preserved' );
}
$custom = str_replace( [ 'https://azom.dk/setup-guide/', 'https://azom.dk/contact/' ], [ '/other-files/', 'https://example.org/contact/' ], $html );
$custom = support_links( $custom, $url );
check_guide( str_contains( $custom, '/other-files/' ) && str_contains( $custom, 'https://example.org/contact/' ), 'Custom links must be kept' );
ob_start();
$hooks['template_redirect']();
echo $html;
ob_end_flush();
check_guide( $changed === ob_get_clean(), 'Template redirect buffer did not change the footer' );
$current = $guide;
$hooks['wp']();
check_guide( isset( $hooks['wp_enqueue_scripts'], $hooks['template_include'] ), 'Guide must load assets and shell' );
$fragment = render_guide();
check_guide( 5 === substr_count( $fragment, 'data-plan=' ) && 20 === substr_count( $fragment, 'class="ag-step"' ), 'Expected four built-in plans plus the accessory container' );
foreach ( [ 'radio', 'skaerm', 'dax3', 'xp90', 'accessory' ] as $type ) {
    check_guide( 1 === substr_count( $fragment, 'data-plan="' . $type . '"' ), 'Missing or duplicate plan ' . $type );
}
check_guide( str_contains( $fragment, 'id="azig-accessory" hidden' ), 'Empty accessory container must be hidden' );
$form = '<div class="wrap-2 sku">sku</div><form><input name="quantity"></form></div>';
$product = '<div class="product-content-block"><div class="wrap-2 description-link"><a href="#product-page-tabs">Læs mere</a></div>' . $form;
$row = [ 'id' => 999, 'kind' => 'camera', 'stop' => '' ];
$with_link = product_guide_link( $product, $url, $row );
check_guide( str_contains( $with_link, '/instruktioner/?vare=999#montering' ) && str_ends_with( $with_link, $form ), 'Product link or purchase form incorrect' );
check_guide( product_guide_link( $with_link, $url, $row ) === $with_link && product_guide_link( $html, $url, $row ) === $html, 'Duplicate product link or changed unrelated page' );
$row['stop'] = 'hold';
check_guide( str_contains( product_guide_link( $product, $url, $row ), 'Vigtigt før montering' ), 'Sales stop must change product link copy' );
$alternate = '<div class="azp-links"><a href="/contact/">Kontakt</a><a href="/opsaetningsvejledning/"><svg></svg>Vejledninger</a></div>';
$alternate_link = product_guide_link( $alternate . $form, $url, $row );
check_guide( str_contains( $alternate_link, '?vare=999#montering' ) && str_contains( $alternate_link, '>Vigtigt før montering</a>' ), 'Product layout lost link or hold' );
check_guide( str_ends_with( $alternate_link, $form ) && str_contains( $alternate_link, '<a href="/contact/">Kontakt</a>' ), 'Product layout changed unrelated HTML' );
$custom_guide = str_replace( '/opsaetningsvejledning/', '/my-guide/', $alternate );
check_guide( product_guide_link( $custom_guide, $url, $row ) === $custom_guide, 'Custom product link lost' );
check_guide( 32 === substr_count( $fragment, 'class="ag-topic"' ) && 5 === substr_count( $fragment, 'data-layout=' ), 'Handbook content missing' );
check_guide( null === with_guide_body( $header, $fragment ), 'Missing footer must not truncate page' );
$page = with_guide_body( $html, $fragment );
check_guide( str_starts_with( $page, $header ) && str_ends_with( $page, $end ) && str_contains( $page, 'newsletter' ) && str_contains( $page, 'notice' ), 'Shell damaged' );
check_guide( ! str_contains( $page, '<article>blog' ) && substr_count( $page, 'id="azig"' ) === 1, 'Unexpected page content' );
if ( '--render' === ( $argv[1] ?? '' ) ) {
    // Let the offline browser test use the real HTML without a WordPress database.
    echo $fragment;
} else {
    echo "Guide and footer checks passed\n";
}
