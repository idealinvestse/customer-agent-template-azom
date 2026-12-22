<?php
// Included only by the offline checkout fixture.
use const Azom\Checkout\OPTION;
use function Azom\Checkout\{copybook, defaults, revision, save, settings};

if (PHP_SAPI !== 'cli' || !defined('ABSPATH')) exit;
require dirname(__DIR__, 2).'/wordpress-plugin/azom-checkout/includes/admin.php';

class CheckoutResponse extends RuntimeException {
    public function __construct(public array $data, int $status) {
        parent::__construct('Checkout response', $status);
    }
}
function plugin_basename($file) { return basename($file); }
function esc_attr($value) { return htmlspecialchars($value,ENT_QUOTES); }
function current_user_can($permission) { return $permission==='manage_options' && $GLOBALS['allowed']; }
function check_admin_referer($action) { check($action==='azck-save', 'check form action'); $GLOBALS['verified']=true; }
function wp_create_nonce($action) { return 'fresh-'.$action; }
function wp_unslash($data) { return $data; }
function update_option($key,$data,$autoload) {
    check($GLOBALS['verified'] && $key===OPTION && !$autoload, 'only verified checkout settings');
    $GLOBALS['options'][$key]=$data;
}
function wp_send_json_success($data) { throw new CheckoutResponse($data,200); }
function wp_send_json_error($data,$status) { throw new CheckoutResponse($data,$status); }
function submit_checkout_settings(int $expected): array {
    $GLOBALS['verified']=false;
    $before=$GLOBALS['options'];
    try { save(); }
    catch (CheckoutResponse $response) {
        check($response->getCode()===$expected, 'expected '.$expected);
        if ($expected!==200) {
            check($before===$GLOBALS['options'], 'failed save leaves settings alone');
            check(array_keys($response->data)===['message'], 'return just an error message');
        }
        return $response->data;
    }
    throw new RuntimeException('No response');
}

$form=defaults();
foreach (['da','nb'] as $lang) $form['texts'][$lang]=array_fill_keys(array_keys(copybook()),'');
$form['texts']['nb']['heading']='  Min bestilling  ';
$form['contact_page']='0';
$form['radius']='12';
$form['kco']['radius_border']='10';
$form['language']='nb';
$_SERVER['REQUEST_METHOD']='POST';
$_POST=['azck_inline'=>'1','version'=>revision(),'azck_complete'=>'1','azck'=>$form];
$allowed=false;
submit_checkout_settings(409);
$allowed=true;
$result=submit_checkout_settings(200);
check(array_keys($result)===['settings','version','nonce'], 'limited response fields');
check($result['settings']===settings() && settings()['texts']['nb']['heading']==='Min bestilling', 'normalized settings');
check($result['nonce']==='fresh-azck-save' && $result['version']===revision(), 'fresh form values');
$_POST['azck']['language']='da';
submit_checkout_settings(409); // Another tab still has the previous revision.
$_POST['version']=$result['version'];
check(submit_checkout_settings(200)['settings']['language']==='da', 'next save without reload');
$_POST['version']=revision();
$_POST['azck_reset']=$_POST['azck_confirm']='1';
submit_checkout_settings(409); // Reset is allowed only on the explicit native form path.
unset($_POST['azck_reset'],$_POST['azck_complete']);
submit_checkout_settings(409);

function get_plugins() { return ['kco/main.php'=>['Version'=>'2.25.2']]; }
function is_plugin_active($file) { return $file==='kco/main.php'; }
function admin_url($path) { return 'https://store.test/wp-admin/'.$path; }
function sample_gateway(array $fields) {
    $GLOBALS['options']['woocommerce_kco_settings']=$fields;
    return Azom\Checkout\gateway_info('kco','kco/main.php',['kco'=>(object)['enabled'=>'yes']]);
}
$testPair=['test_merchant_id'=>'fixture-id','test_shared_secret'=>'fixture-only'];
check(sample_gateway($testPair+['testmode'=>'no'])['missing'],'test pair never satisfies production');
check(sample_gateway(['testmode'=>'yes','test_merchant_id'=>'fixture-id'])['missing'],'incomplete pair');
$sandbox=sample_gateway($testPair+['testmode'=>'yes']);
check(!$sandbox['missing'] && !str_contains(json_encode($sandbox),'fixture-'),'test credentials stay private');
$live=sample_gateway(['merchant_id'=>'fixture-id','shared_secret'=>'fixture-only','testmode'=>'no']);
check(!$live['missing'] && !str_contains(json_encode($live),'fixture-'),'production credentials stay private');

function wc_shipping_enabled() { return true; }
class WC_Shipping_Zones {
    static function get_zone_matching_package($pack) {
        check($pack['destination']['country']==='DK','Danish shipping check');
        return new class($pack['destination']['postcode']) {
            public function __construct(private string $code) {}
            function get_id() { return $this->code==='3700' ? 2 : 1; }
            function get_shipping_methods($enabled) {
                check($enabled,'exclude disabled shipping');
                return $GLOBALS['zones'][$this->get_id()]??[];
            }
        };
    }
}
$woo=(object)['countries'=>new class {
    function get_shipping_countries() { return ['DK'=>'Danmark']; }
}];
$zones=[1=>['flat_rate']];
[$ok,$note]=Azom\Checkout\delivery_check();
check(!$ok && str_contains($note,'3700'),'missing rate zone is actionable');
$zones[2]=['free_shipping'];
check(Azom\Checkout\delivery_check()[0],'matched enabled zones');

function wc_tax_enabled() { return true; }
function wc_prices_include_tax() { return true; }
class WC_Tax {
    static function find_rates($address) {
        check($address['country']==='DK' && $address['tax_class']==='','Danish standard rate');
        return $GLOBALS['rates'];
    }
}
$options['woocommerce_tax_display_shop']=$options['woocommerce_tax_display_cart']='incl';
foreach ([[],[['rate'=>20]],[['rate'=>25,'compound'=>'yes']],[['rate'=>25],['rate'=>10]]] as $rates) {
    check(!Azom\Checkout\vat_check()[0],'invalid Danish rate');
}
$rates=[['rate'=>'25.0000','compound'=>'no']];
check(Azom\Checkout\vat_check()[0],'inclusive Danish standard VAT');
$options['woocommerce_tax_display_cart']='excl';
check(!Azom\Checkout\vat_check()[0],'display tax in cart');

$woo->customer=new class {
    function get_billing_country() { return 'DK'; }
};
$s=defaults();
$t=Azom\Checkout\labels($s);
check(str_contains(Azom\Checkout\availability('<button class="azck-unavailable">',$s,$t),$t['unavailable']),'actual fragment decides availability');
check(str_contains(Azom\Checkout\availability('<button>',$s,$t),'hidden'),'free or available order');
