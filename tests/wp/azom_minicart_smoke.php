<?php
// Synthetic shop, no WordPress installation, network access or customer data.
use function Azom\MiniCart\{admin_page, clean, contrast, copy_for, defaults, render};

if (PHP_SAPI !== 'cli') exit;
define('ABSPATH', __DIR__);
$scenario = $argv[1] ?? 'shop';
function add_action($name, $handler) { $GLOBALS['hooks'][$name][] = $handler; }
function add_filter($name, $handler) { $GLOBALS['filters'][$name][] = $handler; }
function get_option($key, $fallback = false) { return $GLOBALS['options'][$key] ?? $fallback; }
function is_admin() { return false; }
function is_feed() { return false; }
function is_embed() { return false; }
function wp_doing_ajax() { return false; }
function is_customize_preview() { return false; }
function is_cart() { return $GLOBALS['scenario'] === 'cart'; }
function is_checkout() { return $GLOBALS['scenario'] === 'checkout'; }
function is_wc_endpoint_url($name) { return $GLOBALS['scenario'] === $name; }
function wc_tax_enabled() { return false; }
function wc_coupons_enabled() { return $GLOBALS['scenario'] !== 'admin'; }
function wc_get_page_permalink($page) { return "https://shop.test/$page/"; }
function wc_get_cart_url() { return wc_get_page_permalink('cart'); }
function wc_get_checkout_url() { return wc_get_page_permalink('checkout'); }
function rest_url($path) { return 'https://shop.test/wp-json/' . $path; }
function get_stylesheet_directory() { return __DIR__; }
function sanitize_text_field($s) { return trim(strip_tags($s)); }
if (!function_exists('mb_substr')) {
    function mb_substr($s,$start,$length) { return implode('',array_slice(preg_split('//u',$s,-1,PREG_SPLIT_NO_EMPTY),$start,$length)); }
}
function wp_json_encode($v,$flags=0) { return json_encode($v,$flags|JSON_THROW_ON_ERROR); }
function wp_hash($v) { return hash('sha256',$v); }
function current_user_can($permission) { return $permission === 'manage_options'; }
function wp_nonce_field($action) { echo '<input type="hidden" name="_wpnonce" value="fixture">'; }
function esc_html($s) { return htmlspecialchars($s, ENT_QUOTES, 'UTF-8'); }
function esc_attr($s) { return esc_html($s); }
function esc_url($s) { return esc_html($s); }
function checked($s) { if ($s) echo 'checked'; }
function selected($a,$b) { if ($a === $b) echo 'selected'; }
function WC() {
    static $wc;
    return $wc ??= (object)['cart' => new class {
        public function is_empty() { return true; }
        public function get_cart_contents_count() { return 0; }
        public function get_cart_hash() { return ''; }
        public function display_prices_including_tax() { return true; }
    }, 'session'=>null];
}
function ensure_cart($ok, $what) {
    if (!$ok) throw new RuntimeException($what);
}
require dirname(__DIR__,2).'/wordpress-plugin/azom-minicart/azom-minicart.php';

$s = clean(['lang'=>'nb','texts'=>['nb'=>['title'=>'<i>Kurv</i>','note'=>str_repeat('ø',251)]],
    'width'=>900,'side'=>'other','color'=>'#ff0000;background:red']);
ensure_cart($s['width']===600 && $s['side']==='right' && $s['color']===defaults()['color'], 'invalid appearance');
ensure_cart(copy_for($s,'nb')['title']==='Kurv' && copy_for($s,'da')['title']==='Indkøbskurv', 'language isolation');
ensure_cart(copy_for($s,'nb')['note']===str_repeat('ø',250), 'text bound');
ensure_cart(contrast('#ffffff')==='#000000' && contrast('#18202c')==='#ffffff', 'button contrast');
$form = defaults();
$form['width'] = '480';
foreach (Azom\MiniCart\phrases() as $key=>$row) {
    if ($row[0]) $form['texts']['da'][$key] = $form['texts']['nb'][$key] = '';
}
unset($form['coupon']);
ensure_cart(Azom\MiniCart\complete_form($form), 'browser omits unchecked checkboxes');
unset($form['texts']['nb']['title']);
ensure_cart(!Azom\MiniCart\complete_form($form), 'missing localized input');
if ($scenario==='admin') {
    admin_page();
    return;
}
if ($scenario==='disabled') $options[Azom\MiniCart\OPTION] = ['enabled'=>false];
foreach ($hooks['wp'] as $hook) $hook();
if ($scenario==='disabled') {
    ensure_cart(empty($filters['fkcart_is_cart_enabled']) && empty($hooks['wp_footer']), 'disabled plugin took over the theme');
    return;
}
ensure_cart(!empty($filters['fkcart_is_cart_enabled']), 'competing drawer');
render();
render();
