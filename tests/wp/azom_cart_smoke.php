<?php
// Synthetic products and session. No server, WordPress install or outbound requests.
use function Azom\Cart\{clean, defaults, labels, mutate, replace_cart, revision, shipping};

if (PHP_SAPI !== 'cli') exit;
define('ABSPATH', __DIR__);
function is_admin() { return false; }
function add_action(...$args) {}
function do_action(...$args) {}
function apply_filters($name,$value,...$args) { return $value; }
function wp_unslash($s) { return $s; }
function wp_hash($s) { return hash('sha256',$s); }
function wp_json_encode($v) { return json_encode($v,JSON_THROW_ON_ERROR); }
function wp_list_pluck($rows,$key) { return array_map(fn($r)=>$r[$key],$rows); }
function wp_verify_nonce($s,$action) { return $s==='valid' && $action==='azc-change'; }
function sanitize_text_field($s) { return trim(strip_tags($s)); }
if (!function_exists('mb_substr')) {
    function mb_substr($s,$offset,$len) {
        return implode('',array_slice(preg_split('//u',$s,-1,PREG_SPLIT_NO_EMPTY),$offset,$len));
    }
}
function esc_html($s) { return htmlspecialchars($s,ENT_QUOTES,'UTF-8'); }
function esc_attr($s) { return esc_html($s); }
function esc_url($s) { return esc_html($s); }
function wp_kses_post($s) { return $s; }
function wc_stock_amount($s) { return (int)$s; }
function wc_add_notice($text,$type,$data=[]) { $GLOBALS['messages'][]=$type; }
function wc_get_page_id($key) { return 10; }
function get_page_by_path($key) { return (object)['post_status'=>'publish','post_password'=>'']; }
function get_permalink($p) { return 'https://store.test/terms/'; }
function wc_get_product($id) { return $GLOBALS['product']; }
function wc_price($n) { return $n.' kr.'; }
function WC() { return $GLOBALS['shop']; }

class FixtureProduct {
    public int $stock=4;
    public bool $physical=true;
    public bool $single=false;
    public function exists() { return true; }
    public function is_purchasable() { return true; }
    public function is_in_stock() { return $this->stock>0; }
    public function get_stock_managed_by_id() { return 123; }
    public function get_min_purchase_quantity() { return 1; }
    public function get_max_purchase_quantity() { return $this->stock; }
    public function is_sold_individually() { return $this->single; }
    public function has_enough_stock($n) { return $n<=$this->stock; }
    public function needs_shipping() { return $this->physical; }
}
class FixtureCart {
    public array $rows=[];
    public array $removed=[];
    public bool $ships=false;
    public array $rates=[];
    public array $chosen=[];
    public function get_cart() { return $this->rows; }
    public function get_cart_item($key) { return $this->rows[$key]??[]; }
    public function get_applied_coupons() { return []; }
    public function get_total($context) { return 50*array_sum(wp_list_pluck($this->rows,'quantity')); }
    public function get_cart_item_quantities() { return [123=>array_sum(wp_list_pluck($this->rows,'quantity'))]; }
    public function set_quantity($key,$q) { $this->rows[$key]['quantity']=$q; }
    public function remove_cart_item($key) {
        $this->removed[$key]=$this->rows[$key];
        unset($this->rows[$key],$this->removed[$key]['data']);
        return true;
    }
    public function get_removed_cart_contents() { return $this->removed; }
    public function restore_cart_item($key) {
        $this->rows[$key]=$this->removed[$key]+['data'=>wc_get_product(123)];
        unset($this->removed[$key]);
        return true;
    }
    public function needs_shipping() { return $this->ships; }
    public function show_shipping() { return true; }
    public function has_calculated_shipping() { return true; }
    public function get_shipping_total() { return 40; }
    public function get_shipping_tax() { return 10; }
    public function get_customer_id() { return 'fixture'; }
    public function get($key,$default) { return $key==='chosen_shipping_methods'?$this->chosen:$default; }
    public function get_packages() { return [['rates'=>$this->rates]]; }
}
$root=dirname(__DIR__,2).'/wordpress-plugin/azom-cart';
require "$root/azom-cart.php";
require "$root/includes/actions.php";
require "$root/includes/view.php";

function check($ok,$msg) {
    if (!$ok) throw new RuntimeException($msg);
}
function change($action,$extra=[]) {
    $_POST=$extra+['azc_do'=>$action,'item_key'=>'line','azc_nonce'=>'valid','azc_revision'=>revision()];
    return mutate(defaults(),labels(defaults()));
}
function check_shipping($estimate,$expected) {
    ob_start();
    $result=shipping(defaults(),labels(defaults()),true);
    $html=ob_get_clean();
    check($result===$estimate && ($expected===''?$html==='':str_contains($html,$expected)),'shipping '.$expected);
}

$cart=new FixtureCart();
$shop=new class {
    public $cart, $session;
    public function shipping() { return $this->cart; }
};
$shop->cart=$shop->session=$cart;
$product=new FixtureProduct();
$cart->rows['line']=['product_id'=>123,'variation_id'=>0,'quantity'=>1,'data'=>$product];

switch ($argv[1]) {
case 'template':
    $start='<div class="top-1 cat-page"></div>';
    $body='<div class="section-22 cart-page-1">legacy</div>';
    $end='<div data-x="test" class="tag">footer</div>';
    $html='navigation'.$start.$body.$end;
    check(replace_cart($html,'cart')==='navigationcart'.$end,'preserve shell');
    foreach ([$start.$body,$start.$html,$body.$start.$end,$start.$body.'<footer>'.$end,'checkout'] as $other) {
        check(replace_cart($other,'cart')===$other,'unrecognized template stays unchanged');
    }
    break;
case 'options':
    $custom=['language'=>'nb','texts'=>['nb'=>['checkout'=>'<b>Kasse</b>','note'=>str_repeat('ø',260)]],
        'color'=>'#abcd;','radius'=>'99','limit'=>'0','pairs'=>[[1,2],[1,1],[1,2],[-1,2]]];
    $s=clean($custom+defaults());
    check($s['radius']===26 && $s['color']===defaults()['color'] && $s['limit']==='2','bounded options');
    check($s['pairs']===[[1,2]] && labels($s)['checkout']==='Kasse','safe copy and unique pairs');
    check(labels($s)['note']===str_repeat('ø',250),'unicode length');
    $s['language']='da';
    check(labels($s)['checkout']==='Gå til kassen','locale separation');
    break;
case 'shipping':
    check_shipping(true,'Se leveringsvilkår');
    $product->physical=false;
    check_shipping(false,'');
    $product->physical=$cart->ships=true;
    check_shipping(true,'Beregnes i kassen');
    $cart->rates=['normal'=>true];
    $cart->chosen=['old'];
    check_shipping(true,'Beregnes i kassen');
    $cart->chosen=['normal'];
    check_shipping(false,'50 kr.');
    break;
case 'actions':
    $stale=revision();
    check(change('quantity',['azc_qty'=>'2'])==='quantity','quantity');
    foreach (['0','-1','1.1','1e2','7',[],null] as $qty) {
        check(change('quantity',['azc_qty'=>$qty])==='','invalid quantity');
    }
    check(change('remove',['azc_nonce'=>'no'])==='','bad nonce');
    check(change('remove',['azc_revision'=>$stale])==='','stale tab');
    $cart->rows['variation']=$cart->rows['line'];
    check(change('quantity',['azc_qty'=>'3'])==='','stock shared across variations');
    unset($cart->rows['variation']);
    $product->single=true;
    check(change('quantity',['azc_qty'=>'3'])==='','single purchase only');
    $product->single=false;
    check(change('remove')==='remove' && !$cart->rows,'remove last');
    $product->stock=1;
    check(change('undo')==='' && !$cart->rows,'stock changed');
    $product->stock=3;
    check(change('undo')==='undo' && $cart->rows['line']['quantity']===2,'restore original quantity');
    check(change('undo')==='','duplicate undo');
    break;
default:
    exit(2);
}
echo 'ok';
