<?php
// CLI only. The checkout fixture never calls WordPress, WooCommerce or a provider.
use const Azom\Checkout\OPTION;
use function Azom\Checkout\{clean, contact_url, defaults, kco_request, kp_request, labels, provider_return, terms_text, current_review, validate_review};

if (PHP_SAPI !== 'cli') exit;
define('ABSPATH', __DIR__);

function is_admin() { return false; }
function add_action(...$args) {}
function add_filter($hook, $callback, $priority=10, $args=1) {
    $GLOBALS['filters'][$hook][] = $callback;
    $GLOBALS['accepted'][$hook] = $args;
}
function WC() { return $GLOBALS['woo']; }
function wc_get_cart_url() { return 'https://store.test/cart/'; }
function did_filter($name) { return $GLOBALS['fired'][$name]??0; }
function esc_url($url) { return $url; }
function wp_hash($v) { return hash('sha256',$v); }
function get_woocommerce_currency() { return 'DKK'; }
function wc_get_price_decimals() { return 2; }
function wc_format_decimal($v,$d) { return number_format($v,$d,'.',''); }
function esc_html($s) { return htmlspecialchars($s); }
function get_option($key, $fallback = false) { return $GLOBALS['options'][$key] ?? $fallback; }
function sanitize_text_field($s) { return trim(strip_tags($s)); }
function wc_get_page_id($slug) { return ['checkout'=>10, 'cart'=>11][$slug] ?? -1; }
function get_post($id) { return $GLOBALS['pages'][$id] ?? null; }
function get_page_by_path($path) { return $path === 'contact' ? get_post(12) : null; }
function get_permalink($page) { return 'https://store.test/'.$page->ID.'/'; }
if (!function_exists('mb_substr')) {
    function mb_substr($s, $offset, $length) {
        return implode('', array_slice(preg_split('//u', $s, -1, PREG_SPLIT_NO_EMPTY), $offset, $length));
    }
}
function check($ok, $what) {
    if (!$ok) throw new RuntimeException($what);
}

require dirname(__DIR__, 2).'/wordpress-plugin/azom-checkout/azom-checkout.php';

$body = [
    'purchase_country'=>'DK', 'purchase_currency'=>'DKK', 'locale'=>'da-DK',
    'order_amount'=>12000, 'order_tax_amount'=>2400,
    'merchant_urls'=>[
        'checkout'=>'https://store.test/checkout/',
        'confirmation'=>'https://store.test/confirmation/',
        'push'=>'https://store.test/push/',
        'terms'=>'https://store.test/terms/',
    ],
    'order_lines'=>[
        ['type'=>'physical', 'reference'=>'QA-1', 'quantity'=>2, 'unit_price'=>5000,
         'total_amount'=>10000, 'tax_rate'=>2500, 'total_tax_amount'=>2000],
        ['type'=>'shipping_fee', 'reference'=>'QA-S', 'quantity'=>1, 'unit_price'=>2000,
         'total_amount'=>2000, 'tax_rate'=>2500, 'total_tax_amount'=>400],
    ],
    'options'=>[
        'color_button'=>'#abcdef', 'allow_separate_shipping_address'=>true,
        'additional_checkbox'=>['text'=>'Example', 'checked'=>false, 'required'=>false],
    ],
];
$style = [
    'color_button'=>'#173657', 'color_button_text'=>'#ffffff',
    'color_checkbox'=>'#335500', 'color_checkbox_checkmark'=>'#ffffff',
    'color_header'=>'#141922', 'color_link'=>'#18579a', 'color_background'=>'#f4f6fb',
    'radius_border'=>'12',
];
$settings = defaults();
$settings['enabled'] = true;
$settings['kco_style'] = true;
$settings['kco'] = $style + $settings['kco'];
$options[OPTION] = $settings;

switch ($argv[1]) {
case 'admin':
    require __DIR__.'/azom_checkout_admin.php';
    break;
case 'privacy':
    require __DIR__.'/azom_dk_privacy_smoke.php';
    break;
case 'settings':
    $old = 'Jeg har lest og godtar nettstedet [terms]';
    check(terms_text($old,'da') === 'Jeg har læst og accepterer [terms]', 'localize imported terms label');
    check(terms_text($old,'nb') === $old, 'preserve Norwegian terms');
    check(terms_text('My [terms]','da') === 'My [terms]', 'keep custom terms');
    check(terms_text('','da') === '', 'no implicit terms');
    check(OPTION === 'azom_checkout_settings_v1', 'settings isolated from other plugins');
    check(defaults()['kco_style'] === false, 'provider styling requires opt-in');
    $settings['texts'] = [
        'da'=>['heading'=>'<b>Din bestilling</b>'],
        'nb'=>['heading'=>'<b>Din bestilling på nett</b>'],
    ];
    $settings['language'] = 'da';
    check(labels(clean($settings))['heading'] === 'Din bestilling', 'Danish plain text');
    $settings['language'] = 'nb';
    check(labels(clean($settings))['heading'] === 'Din bestilling på nett', 'Bokmål plain text');
    $settings['language'] = 'de';
    check(clean($settings)['language'] === defaults()['language'], 'invalid language fallback');
    $settings['texts']['da']['heading'] = str_repeat('ø', 70);
    check(clean($settings)['texts']['da']['heading'] === str_repeat('ø', 65), 'Unicode length limit');
    $settings['kco_style'] = 'false';
    check(!clean($settings)['kco_style'], 'invalid opt-in value');
    break;
case 'links':
    foreach ([10,11,12,13,14,15] as $id) {
        $pages[$id] = (object) [
            'ID'=>$id, 'post_type'=>'page', 'post_status'=>$id === 14 ? 'private' : 'publish',
            'post_password'=>$id === 15 ? 'protected' : '',
        ];
    }
    check(contact_url(['contact_page'=>13]) === 'https://store.test/13/', 'published custom page');
    foreach ([0,10,11,14,15,99] as $id) {
        check(contact_url(['contact_page'=>$id]) === 'https://store.test/12/', 'safe contact fallback');
    }
    unset($pages[12]);
    check(contact_url(['contact_page'=>14]) === '', 'hide contact link when there is no public page');
    break;
case 'disabled':
    unset($options[OPTION]);
    check(kco_request($body) === $body, 'fresh install must not override provider settings');
    foreach (['enabled','kco_style'] as $switch) {
        $options[OPTION] = [$switch=>false] + $settings;
        check(kco_request($body) === $body, 'disabled switch '.$switch);
    }
    break;
case 'returns':
    $_GET = [];
    check(!provider_return(), 'normal checkout');
    foreach (['kco_confirm','kco_wc_order_id','kco-external-payment','pay_for_order','order-pay','order-received','authorization_token'] as $key) {
        $_GET = [$key=>'1'];
        check(provider_return(), 'leave payment return to the provider: '.$key);
    }
    $_GET = ['confirm'=>'yes','kco_wc_order_id'=>'42'];
    check(provider_return(), 'Kustom payment confirmation');
    check(kco_request($body) === $body, 'confirmation must not be styled');
    $_GET = [];
    $existing = ['merchant_reference2'=>123] + $body;
    check(kco_request($existing) === $existing, 'keep previously created order unchanged');
    check($accepted['kco_wc_api_request_args']===2, 'Kustom payment hook accepts order id');
    check(kco_request($body,123)===$body, 'hosted order without merchant reference');
    class ExpressCreatorFixture { public static function is_creating() {return true;} }
    class_alias(ExpressCreatorFixture::class,'Krokedil\KustomCheckout\Express\OrderCreator');
    check(kco_request($body)===$body, 'Kustom express checkout is separate');
    break;
case 'review':
    $cart = new class {
        public $items=['abc'=>['quantity'=>1,'line_total'=>100], 'def'=>['quantity'=>2,'line_total'=>200]];
        public $coupons=['welcome'];
        public $total=329;
        function get_cart(){ return $this->items; }
        function get_applied_coupons(){ return $this->coupons; }
        function get_total($context){ return $this->total; }
        function needs_shipping(){ return true; }
        function is_empty(){ return !$this->items; }
    };
    $session = new class {
        public $values=['chosen_shipping_methods'=>['flat_rate:1']];
        function set($k,$v){ $this->values[$k]=$v; }
        function get($k,$d){ return $this->values[$k]??$d; }
    };
    $woo= (object)compact('cart','session');
    $errors=new class {
        public $codes=[];
        function add($code,$message){ $this->codes[]=$code; }
    };
    $shown=current_review();
    $cart->items=array_reverse($cart->items,true);
    check(current_review()===$shown,'stable when order of rows changes');
    $_POST=['azck_review'=>$shown];
    validate_review([], $errors);
    $cart->items['abc']['quantity']=2;
    check(current_review()!==$shown, 'quantity change');
    validate_review([], $errors);
    check($errors->codes===['azck_review_changed'] && $session->values['refresh_totals'], 'stale checkout prompts review');
    $cart->items['abc']['quantity']=1;
    $session->values['chosen_shipping_methods']=['flat_rate:2'];
    check(current_review()!==$shown,'delivery change even at same price');
    $session->values['chosen_shipping_methods']=['flat_rate:1'];
    $cart->coupons=[];
    check(current_review()!==$shown,'coupon removed');
    $cart->coupons=['welcome'];
    $cart->total=0;
    check(current_review()!==$shown,'zero price');
    $options[OPTION]['enabled']=false;
    validate_review([], $errors);
    $options[OPTION]['enabled']=true;
    $_POST=[];
    validate_review([], $errors);
    check(count($errors->codes)===1,'disabled or unrelated checkout does not intercept');
    $cart->items=[];
    $expired=['form.woocommerce-checkout'=>'expired'];
    check(Azom\Checkout\review_fragments($expired)===$expired,'unverified nonce keeps native recovery');
    $fired['woocommerce_checkout_update_order_review_expired']=1;
    $empty=Azom\Checkout\review_fragments($expired);
    check(str_contains($empty['#azck-availability'],'data-empty-cart="https://store.test/cart/"'),'verified empty cart');
    break;
case 'klarna':
    check(in_array('Azom\\Checkout\\kp_request', $filters['kp_wc_api_request_body_args'] ?? [], true),
        'Klarna Payments session hook registered');
    $kp = ['merchant_urls'=>['authorization'=>'https://store.test/authorize/']] + $body;
    check(kp_request($kp) === $kp, 'Kustom styling must not affect Klarna');
    $options[OPTION]['kp_style'] = true;
    $settings['kp']['color_text'] = '#112233';
    $options[OPTION]['kp'] = $settings['kp'] + ['merchant_urls'=>[], 'auto_capture'=>true];
    $expected = $kp;
    $expected['options'] += $settings['kp'];
    check(kp_request($kp, null) === $expected, 'only four allowlisted Klarna colors');
    check(kp_request($expected, 0) === $expected, 'session update is idempotent');
    check(kp_request($body) === $body, 'unrelated request');
    check(kp_request($kp, 120) === $kp, 'skip existing order');
    $options[OPTION]['enabled'] = false;
    check(kp_request($kp) === $kp, 'global switch');
    break;
case 'passthrough':
    foreach ([null, false, 'raw', [], ['order_amount'=>123], ['options'=>['test'=>true]]] as $other) {
        check(kco_request($other) === $other, 'non-checkout request must pass unchanged');
    }
    foreach (['options','order_lines','merchant_urls','purchase_currency'] as $key) {
        $incomplete = $body;
        unset($incomplete[$key]);
        check(kco_request($incomplete) === $incomplete, 'request missing '.$key);
    }
    foreach (['options','order_lines','merchant_urls'] as $key) {
        $malformed = [$key=>'unexpected'] + $body;
        check(kco_request($malformed) === $malformed, 'invalid type for '.$key);
    }
    break;
case 'checkout':
    check(in_array('Azom\\Checkout\\kco_request', $filters['kco_wc_api_request_args'] ?? [], true),
        'WooCommerce create and update filter registered');
    $options[OPTION]['kco'] += [
        'order_amount'=>1, 'order_lines'=>[], 'merchant_urls'=>[],
        'allow_separate_shipping_address'=>false, 'additional_checkbox'=>[], 'auto_capture'=>true,
    ];
    $out = kco_request($body);
    $expected = $body;
    $expected['options'] = array_replace($body['options'], $style);
    check(kco_request($out) === $out, 'repeated updates are idempotent');
    ksort($out['options']);
    ksort($expected['options']);
    check($out === $expected, 'preserve accounting, callbacks and all other provider options');
    break;
case 'invalid':
    $settings['kco']['color_button'] = '#ff00ff;background:red';
    $settings['kco']['color_header'] = ['#123456'];
    $settings['kco']['arbitrary'] = 'discard';
    foreach (['-3'=>0, '99'=>24, 'bad'=>8] as $radius=>$expectedRadius) {
        $settings['kco']['radius_border'] = (string) $radius;
        $safe = clean($settings)['kco'];
        check(!isset($safe['arbitrary']), 'style keys use an allowlist');
        check($safe['radius_border'] === $expectedRadius, 'radius bounds');
        foreach (['color_button','color_header'] as $key) {
            check(preg_match('/^#[a-f0-9]{6}$/iD', $safe[$key]) === 1, 'color validation '.$key);
        }
    }
    break;
default:
    exit(2);
}
echo 'ok';
