<?php
/** Offline catalogue contract. All records here are synthetic. */
use function AzomDK\Instruktioner\{guide_library,live_guides,manual_path,verified_manual,product_kind,matched_car,ordinary_item,stop_reason,direct_instructions};
use const AzomDK\Instruktioner\{MODE_KEY,CAR_KEY,PDF_KEY,TIP_KEY};

if ( PHP_SAPI !== 'cli' ) {
    exit;
}
define( 'ABSPATH', __DIR__ );
class WP_Post {
    public $ID = 80000;
    public $post_type = 'product';
    public $post_status = 'draft';
    public $post_password = '';
    public $post_title = 'AZOM X99 bilradio | VW Golf 7';
    public $post_name = 'x99-golf';
    public $post_content = '';
    public $post_excerpt = '';
}
function add_action( ...$args ) {}
function wp_strip_all_tags( $text ) { return strip_tags( $text ); }
function esc_html( $text ) { return htmlspecialchars( $text, ENT_QUOTES, 'UTF-8' ); }
function esc_url( $url ) { return esc_html( $url ); }
function wp_parse_url( $url, $part ) { return parse_url( $url, $part ); }
function home_url( $path = '' ) { return 'https://azom.dk' . $path; }
function wp_get_upload_dir() { return [ 'basedir' => dirname( __DIR__, 2 ) . '/wordpress-plugin/azom-instruktioner/assets' ]; }
function attachment_url_to_postid( $url ) { return home_url( '/wp-content/uploads/azom-tjekliste.pdf' ) === $url ? 101 : 0; }
function get_post( $id ) { return $GLOBALS['media'][ $id ] ?? null; }
function post_type_exists( $type ) { return 'product' === $type; }
function wc_get_product( $id ) { throw new Exception( 'Do not load all product objects' ); }
function get_permalink( $post ) { return home_url() . '/produkt/' . $post->post_name . '/'; }
function is_wp_error( $value ) { return false; }
function wp_list_pluck( $items, $key ) { return array_column( $items, $key ); }
function get_the_terms( $id, $tax ) { return $GLOBALS['terms'][ $tax ] ?? []; }
function get_posts( $query ) {
    check_item( 'publish' === $query['post_status'] && ! $query['has_password'] && 'product' === $query['post_type'], 'Unsafe query' );
    return $GLOBALS['items'];
}
function get_post_meta( $id, $key, $only ) { return $GLOBALS['meta'][ $key ] ?? ''; }
function check_item( $ok, $test ) {
    if ( ! $ok ) {
        throw new RuntimeException( $test );
    }
}
require dirname( __DIR__, 2 ) . '/wordpress-plugin/azom-instruktioner/azom-instruktioner.php';

function snapshot() { return live_guides( guide_library() ); }
function current_item() { return snapshot()['produkter'][80000] ?? null; }

$post = new WP_Post();
$items = [ $post ];
$terms = [ 'product_cat' => [ [ 'slug' => 'spillere' ] ] ];
$meta = [ '_sku' => 'X-200' ];
check_item( ! current_item(), 'Draft indexed' );
$post->post_status = 'publish';
check_item( current_item()['sku'] === 'X-200', 'Published SKU absent' );
check_item( snapshot()['biler']['golf-7']['products'] === [80000], 'Golf variant missing or stale product retained' );
$post->post_title = 'DAB+ USB';
$post->post_name = 'dab-new';
$terms['product_cat'][0]['slug'] = 'tilbehor';
$meta['_sku'] = 'A-20';
check_item( current_item()['guide']['template'] === 'dab' && current_item()['path'] === '/produkt/dab-new/' && current_item()['sku'] === 'A-20', 'Updated guide not reflected' );
check_item( empty( snapshot()['biler'] ), 'Obsolete vehicle mapping retained' );
$_GET['vare'] = '80000';
check_item( str_contains( direct_instructions( snapshot() ), 'Søg efter stationer' ), 'Static DAB+ guide missing' );
foreach ( [ 'private', 'trash', 'pending', 'draft', 'future' ] as $status ) {
    $post->post_status = $status;
    check_item( ! current_item(), 'Non-public status visible: ' . $status );
}
$post->post_status = 'publish';
$post->post_password = 'protected';
check_item( ! current_item(), 'Password-protected post visible' );
$post->post_password = '';
foreach ( [ 'exclude-from-search', 'exclude-from-catalog' ] as $term ) {
    $terms['product_visibility'] = [ [ 'slug' => $term ] ];
    check_item( ! current_item(), 'Hidden visibility included' );
}
unset( $terms['product_visibility'] );
$post->post_content = 'Dette er betaling for den aftalte specialbestilling';
check_item( ! current_item(), 'Charge included' );
$post->post_content = '';
$meta[ MODE_KEY ] = 'off';
check_item( ! current_item(), 'Opt-out ignored' );
$meta[ MODE_KEY ] = 'radio';
$meta[ CAR_KEY ] = 'ducato';
$meta[ TIP_KEY ] = 'Tjek rammen.';
$media[101] = (object) [ 'post_type' => 'attachment', 'post_status' => 'inherit', 'post_parent' => 0, 'post_password' => '', 'post_mime_type' => 'application/pdf' ];
$meta[ PDF_KEY ] = 'https://azom.dk/wp-content/uploads/azom-tjekliste.pdf';
check_item( snapshot()['biler']['ducato']['products'] === [80000], 'Manual association lost' );
check_item( current_item()['manual'] === '/wp-content/uploads/azom-tjekliste.pdf' && current_item()['tip'] === 'Tjek rammen.', 'Manual or tip lost' );
check_item( ! verified_manual( '/wp-content/uploads/2026/12/gone.pdf' ), 'Missing file linked' );
check_item( ! verified_manual( '/wp-content/uploads/azom-xbo.pdf' ), 'Unregistered media linked' );
$media[101]->post_parent = 102;
$media[102] = (object) [ 'post_status' => 'private', 'post_type' => 'page', 'post_password' => '' ];
check_item( ! current_item()['manual'], 'PDF of private post exposed' );
$media[102]->post_status = 'publish';
$media[102]->post_password = 'protected';
check_item( ! current_item()['manual'], 'PDF of protected post exposed' );
$media[101]->post_parent = 0;
$media[101]->post_status = 'trash';
check_item( ! current_item()['manual'], 'Trashed PDF linked' );
$media[101]->post_status = 'inherit';
$post->post_excerpt = 'SALGSSTOP';
check_item( current_item()['guide']['type'] === 'hold' && empty( current_item()['manual'] ) && empty( snapshot()['recent'] ), 'Stop overridden' );
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Static link bypassed sales stop' );
$post->post_excerpt = '';
$post->post_title = 'AZOM RFX 8,8″ til Audi A4 B8';
$meta = [];
check_item( current_item()['mmi'], 'RFX safety gate lost' );
$post->post_title = 'En ny reservedel';
check_item( current_item()['guide']['template'] === 'identify', 'Unexpected type must not recommend radio removal' );
$terms['product_cat'][0]['slug'] = 'spillere';
$post->post_title = 'AZOM X99 bilradio til VW el-Golf';
check_item( empty( snapshot()['recent'] ) && isset( snapshot()['biler']['e-golf'] ), 'Electric Golf promoted like a regular radio' );
$meta[ MODE_KEY ] = 'radio';
$meta[ CAR_KEY ] = 'golf-7';
check_item( empty( snapshot()['recent'] ) && ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Electric Golf warning overridden' );
$meta = [];
$post->post_title = 'AZOM X99 bilradio | BMW F30';
check_item( 'identify' === current_item()['guide']['template'], 'Conflicting radio and screen guessed' );
$post->post_title = 'AZOM X99 multimedieskærm med iDrive | BMW F30';
check_item( isset( snapshot()['biler']['bmw-f'] ), 'Screen profile lost' );
$meta = [ MODE_KEY => 'radio', CAR_KEY => 'golf-7' ];
check_item( isset( snapshot()['biler']['bmw-f'] ) && ! isset( snapshot()['biler']['golf-7'] ), 'Wrong manual override displaced original BMW radio' );
$post->ID = 3334;
$post->post_title = guide_library()['produkter'][3334]['originalTitle'];
$audi = snapshot();
check_item( $audi['produkter'][3334]['mmi'] && isset( $audi['biler']['audi-b8'] ), 'Audi MMI override bypassed the display guide' );
check_item( ! AzomDK\Instruktioner\vehicle_matches_mode( '', 'radio', AzomDK\Instruktioner\public_product( $post ) ), 'Screen accepted a radio override' );
$post->ID = 4629;
$post->post_title = guide_library()['produkter'][4629]['originalTitle'];
check_item( empty( snapshot()['recent'] ) && isset( snapshot()['biler']['e-golf'] ), 'Manual choice bypassed e-Golf hold' );
$meta = [];
check_item( isset( snapshot()['biler']['golf-7'], snapshot()['biler']['e-golf'] ), 'Mixed Golf choices lost' );
$post->ID = 80000;
$post->post_title = 'AZOM X99 bilradio med DAB+ antenne | VW Golf 7';
check_item( isset( snapshot()['biler']['golf-7'] ), 'Radio became antenna guide' );
$second = clone $post;
$second->ID = 80001;
$second->post_title = 'AZOM X99 bilradio | VW Passat B8';
$items[] = $second;
$_GET = [ 'vare' => '80000', 'bil' => 'passat-b8' ];
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Product and wrong vehicle accepted' );
$post->post_title = 'Ukendt tilbehør';
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Accessory accepted for unrelated vehicle' );
$_GET = [ 'vare' => '80001' ];
$_SERVER['QUERY_STRING'] = 'vare=80000&%76are=80001';
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Ambiguous query accepted' );
$_SERVER['QUERY_STRING'] = 'vare%5B%5D=80000&vare=80001';
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Ambiguous array key accepted' );
unset( $_SERVER['QUERY_STRING'] );
$_GET = [ 'type' => 'xp90' ];
check_item( str_contains( direct_instructions( snapshot() ), 'Digitalt bakspejl' ), 'Static device link missing' );
$_GET = [ 'vare' => '80000' ];
$items = [];
check_item( ! current_item() && empty( snapshot()['recent'] ), 'Deleted item still visible' );
check_item( ! str_contains( direct_instructions( snapshot() ), '<ol>' ), 'Deleted product got generic instructions' );
foreach ( [ 'Betalingslink', 'Specialbestilling', 'Speciel ordre', 'Ordre nr. 9876', 'Kundeordre', 'Ekspresfragt', 'Kundebestilling', 'Payment link', 'abc@example.invalid' ] as $title ) {
    check_item( ! ordinary_item( $title, 'azom', '', '' ), 'Private product indexed: ' . $title );
}
foreach ( [ 'https://other.invalid/wp-content/uploads/manual.pdf', '//invalid/other.pdf', '/wp-content/uploads/invoice.pdf', '/wp-content/uploads/%2e%2e/manual.pdf', '/wp-content/uploads/manual.pdf?token=demo', 'javascript:void(0)', '/wp-content/uploads/woocommerce_uploads/manual.pdf' ] as $bad ) {
    check_item( '' === manual_path( $bad ), 'Unsafe manual URL accepted' );
}
check_item( 'cam-adapt' === product_kind( 'Fakra kameraadapter', [ 'tilbehor' ] ), 'Adapter confused with antenna' );
check_item( 'radio' === product_kind( 'AZOM X09 bilradio DAB+ CarPlay', [ 'spillere' ] ), 'Player confused with accessory' );
check_item( 'identify' === product_kind( 'Multimedieskærm', [ 'spillere' ] ), 'Unspecified screen became radio' );
check_item( 'harness' === product_kind( 'ISO-kabel til AZOM bilradio med DAB', [ 'tilbehor' ] ), 'Cable became a radio or DAB receiver' );
check_item( '' === matched_car( 'Volkswagen GTE Golf 7' ) && '' === matched_car( 'Volkswagen Transporter T6.1' ), 'Specific unsupported model guessed' );
check_item( 'hold' === stop_reason( 80004, 'Ny radio', '', 'Må ikke installeres' ), 'Alternative stop notice lost' );
check_item( 'e-golf' === matched_car( 'Volkswagen e-Golf' ) && '' === matched_car( 'Golf' ), 'Vehicle guessing' );
check_item( 'volvo-xc60' === stop_reason( 80001, 'AZOM VLX 9″ Volvo XC60', '', '' ), 'Duplicate of stop product missed' );
echo "Catalogue checks passed\n";
