<?php
/** Offline contract for the dashboard. No remote requests, user records or live WordPress options. */
use function AzomDK\Instruktioner\{apply_edits,change_controls,confirm_link,console_data,console_links,console_tabs,guide_settings,guide_topics,handbook,link_review_key,metric_increment,metrics_config,metrics_permission,original_handbook,probe_link,read_article_form,receive_metrics,selected_period,totals};
use const AzomDK\Instruktioner\{CONSOLE_CAP,CONTROL_KEY,HISTORY_KEY,PROBE_KEY,VERSION};

if ( 'cli' !== PHP_SAPI ) { exit; }
define( 'ABSPATH', __DIR__ );
define( 'DAY_IN_SECONDS', 86400 );
function verify( $pass, $message ) {
    if ( ! $pass ) { throw new RuntimeException( $message ); }
}
function rejects( $error, $callback ) {
    try { $callback(); }
    catch ( InvalidArgumentException $exception ) {
        verify( $error === $exception->getMessage(), $exception->getMessage() );
        return;
    }
    throw new RuntimeException( 'Accepted invalid input: ' . $error );
}
function add_action( $hook, $handler, ...$rest ) { $GLOBALS['hooks'][ $hook ] = $handler; }
function add_filter( ...$args ) {}
function plugin_basename( $file ) { return basename( $file ); }
function plugins_url( $name, $file ) { return home_url( '/plugin/' . $name ); }
function wp_get_upload_dir() { return [ 'basedir' => __DIR__ . '/mock-uploads' ]; }
function home_url( $path = '' ) { return 'https://guide.test' . $path; }
function rest_url( $path ) { return home_url( '/wp-json/' . $path ); }
function wp_parse_url( $url, $part = -1 ) { return parse_url( $url, $part ); }
function wp_salt( $key ) { return 'synthetic-only-' . $key; }
function wp_has_consent( $service ) { return 'statistics' === $service && $GLOBALS['allowed']; }
function get_option( $key, $default = false ) { return $GLOBALS['options'][ $key ] ?? $default; }
function update_option( $key, $value, $autoload ) {
    verify( false === $autoload, 'Dashboard data should not be autoloaded' );
    $GLOBALS['options'][ $key ] = $value;
    return true;
}
function wp_generate_uuid4() { static $count = 0; return 'demo-' . ++$count; }
function get_current_user_id() { return 7; }
function current_user_can( $cap ) { return CONSOLE_CAP === $cap && ! empty( $GLOBALS['can_edit'] ); }
function wp_die( $text, $title, $args ) { throw new InvalidArgumentException( 'blocked-' . $args['response'] ); }
function sanitize_text_field( $text ) { return trim( strip_tags( $text ) ); }
function sanitize_key( $text ) { return preg_replace( '/[^a-z0-9_-]/', '', $text ); }
function wp_unslash( $text ) { return $text; }
function wp_html_excerpt( $text, $max ) { return preg_match( '/^.{0,' . $max . '}/us', $text, $match ) ? $match[0] : ''; }
function is_email( $text ) { return filter_var( $text, FILTER_VALIDATE_EMAIL ); }
function sanitize_email( $text ) { return filter_var( $text, FILTER_SANITIZE_EMAIL ); }
class WP_REST_Request {
    public $headers = [ 'origin' => 'https://guide.test', 'sec-fetch-site' => 'same-origin', 'x-azom-guide' => '1' ];
    public $json = [];
    function get_header( $name ) { return $this->headers[ $name ] ?? ''; }
    function get_method() { return 'POST'; }
    function is_json_content_type() { return true; }
    function get_body() { return json_encode( $this->json ); }
    function get_json_params() { return $this->json; }
}
class WP_REST_Response {
    public function __construct( public $result, public $status ) {}
}

$base = dirname( __DIR__, 2 ) . '/wordpress-plugin/azom-instruktioner';
require $base . '/azom-instruktioner.php';
require $base . '/admin.php';

verify( count( console_tabs() ) === 8 && CONSOLE_CAP === 'manage_options', 'Admin tabs and permissions' );
$_SERVER['REQUEST_METHOD'] = 'POST';
rejects( 'blocked-403', $hooks['admin_post_azig_console'] );
verify( ! isset( $hooks['wp_ajax_nopriv_azig_probe'] ) && null === probe_link( 'https://example.invalid' ), 'Probe accepted custom URL' );
$resource = console_links()['help-sygic'];
$options[ PROBE_KEY ]['help-sygic'] = [
    'hash' => $resource['hash'], 'status' => 'inspect', 'result' => 'HTTP 403', 'time' => time(),
];
$fingerprint = link_review_key( console_links()['help-sygic'] );
verify( $fingerprint && ! confirm_link( 'help-sygic', $fingerprint ), 'Unauthorised confirmation' );
$can_edit = true;
verify( ! confirm_link( 'help-sygic', 'stale' ), 'Stale review accepted' );
$confirmed = confirm_link( 'help-sygic', $fingerprint );
verify( ! empty( $confirmed['confirmed'] ) && str_contains( $confirmed['result'], 'HTTP 403' ), 'Verification concealed original response' );
$options[ PROBE_KEY ]['help-sygic']['confirmed_at'] -= 31 * DAY_IN_SECONDS;
verify( 'inspect' === console_links()['help-sygic']['status'], 'Expired link confirmation retained' );
$options[ PROBE_KEY ]['help-sygic']['status'] = 'error';
verify( ! confirm_link( 'help-sygic', $fingerprint ), 'Review bypassed broken link' );
$options[ PROBE_KEY ]['help-sygic']['hash'] = 'previous-link';
verify( 'unknown' === console_links()['help-sygic']['status'], 'Changed URL wrongly confirmed' );

$defaults = guide_settings();
$form = array_map( 'strval', [ 'quick' => 'Golf, CAN, Golf' ] + $defaults );
$_POST = [ 'revision' => '0', 'release' => VERSION, 'notice' => '<b>Hej!</b>' ] + $form;
verify( change_controls( 'settings', '' ) === 'saved' && guide_settings()['notice'] === 'Hej!', 'Invalid settings save' );
verify( guide_settings()['quick'] === [ 'Golf', 'CAN' ], 'Quick suggestions were duplicated' );
rejects( 'stale', static fn() => change_controls( 'settings', '' ) );
$_POST['revision'] = '1';
$_POST['retention'] = '30';
rejects( 'shorter', static fn() => change_controls( 'settings', '' ) );
$edit = array_key_first( get_option( HISTORY_KEY ) );
$_POST['confirmed'] = '1';
change_controls( 'restore', $edit );
verify( guide_settings() === $defaults, 'Unable to restore settings' );

$source = guide_topics( original_handbook() )['bakkamera'];
$_POST = [
    'revision' => '2', 'release' => VERSION, 'title' => 'Kameraguide', 'intro' => $source['intro'],
    'steps' => implode( "\n", $source['steps'] ), 'keywords' => 'kameratest', 'note' => 'Ekstra tip.',
    'warning' => '', 'links' => 'https://example.invalid',
];
change_controls( 'topic', 'bakkamera' );
$live = guide_topics( handbook() )['bakkamera'];
verify( $live['title'] === 'Kameraguide' && str_contains( $live['terms'], 'kameratest' ), 'Article not applied' );
foreach ( [ 'warning', 'photos', 'links', 'see' ] as $key ) {
    verify( $source[ $key ] === $live[ $key ], 'Unsafe editorial field: ' . $key );
}
$changed = original_handbook();
$changed['groups']['kameraer']['entries']['bakkamera']['steps'][0] = 'Updated original';
verify( guide_topics( apply_edits( $changed, console_data()['topics'] ) )['bakkamera']['title'] === $source['title'], 'Override hid a newer source' );
$_POST['steps'] = 'One';
rejects( 'steps', static fn() => read_article_form( $source ) );
$_POST['revision'] = '3';
change_controls( 'review', 'bakkamera' );
verify( isset( console_data()['reviews']['bakkamera'] ), 'Review missing' );
$_POST['revision'] = '4';
$_POST['steps'] = implode( "\n", $source['steps'] );
verify( 'unchanged' === change_controls( 'topic', 'bakkamera' ) && isset( console_data()['reviews']['bakkamera'] ), 'Unchanged save invalidated review' );
$_GET['days'] = '90';
$options[ CONTROL_KEY ]['settings']['retention'] = 60;
verify( 30 === selected_period(), 'Invalid period for retention' );

$allowed = true;
$request = new WP_REST_Request();
verify( ! metrics_permission( $request ), 'Missing consent accepted' );
$_COOKIE['wp_consent_statistics'] = 'allow';
verify( metrics_permission( $request ), 'Valid consent rejected' );
$_COOKIE['cookieyes-consent'] = 'necessary:yes,analytics:no';
verify( ! metrics_permission( $request ), 'Explicit denial ignored' );
$_COOKIE['cookieyes-consent'] = 'necessary:yes,analytics:yes';
$_SERVER['HTTP_SEC_GPC'] = '1';
verify( ! metrics_permission( $request ), 'Global Privacy Control ignored' );
unset( $_SERVER['HTTP_SEC_GPC'] );
$allowed = false;
verify( ! metrics_permission( $request ), 'Consent revocation ignored' );
$allowed = true;
$request->headers['origin'] = 'https://other.invalid';
verify( ! metrics_permission( $request ), 'Cross-site count accepted' );
$request->headers['origin'] = home_url();
$cfg = metrics_config( [ 'produkter' => [ 71 => [] ] ] );
$day = $cfg['period'];
$event = [ 'product', '71', $cfg['products'][71] ];
verify( metric_increment( $event, $day, false ) === 'product:71', 'Signed public product failed' );
verify( ! metric_increment( [ 'yes', 'can' ], $day, false ), 'Disabled feedback accepted' );
foreach ( [
    [ 'product', '72', $event[2] ], [ 'view', 'raw text' ], [ 'topic', 'unknown' ],
    [ 'search', 'full query' ], [ 'product', [ '71' ] ], [ 'no', 'can', 'extra' ],
] as $bad ) {
    $request->json = [ 'period' => $day, 'ticket' => $cfg['ticket'], 'events' => [ $event, $bad ] ];
    verify( receive_metrics( $request )->status === 400, 'Invalid dimension accepted' );
}
$request->json = [ 'period' => $day, 'ticket' => $cfg['ticket'], 'events' => [ [ 'view', '' ] ], 'extra' => 'text' ];
verify( receive_metrics( $request )->status === 400, 'Unexpected field accepted' );
$report = totals( [ [ 'view' => 3, 'yes:can' => 2 ], [ 'view' => 4, 'yes:can' => 1, 'miss' => 2 ] ] );
verify( 7 === $report['sum']['view'] && 3 === $report['details']['yes']['can'] && 2 === $report['sum']['miss'], 'Bad totals' );
echo "Dashboard checks passed\n";
