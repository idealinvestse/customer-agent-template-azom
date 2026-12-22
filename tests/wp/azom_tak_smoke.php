<?php
// Synthetic WooCommerce and tracking fixtures. Run from the CLI only.

namespace Automattic\WooCommerce\GoogleListingsAndAds\Google {
class GlobalSiteTag {function bind(){add_action('woocommerce_before_thankyou',function(){ $GLOBALS['ads']++; });}}
}
namespace Google\Site_Kit\Core\Conversion_Tracking\Conversion_Event_Providers {class WooCommerce {function purchase(){throw new \Exception('duplicate');}}}
namespace {
use function AzomDK\Tak\{copy_for,default_settings,parse_settings,preview};
use const AzomDK\Tak\{EXTRAS,LANGUAGES,STATES,URLS,VISIBILITY};

if (PHP_SAPI !== 'cli') exit;
define('ABSPATH',__DIR__);
function add_action($h,$fn,$p=10,$n=1){global $wp_filter;$wp_filter[$h]??=new stdClass;$wp_filter[$h]->callbacks[$p][]=['function'=>$fn,'accepted_args'=>$n];}
function remove_action($h,$fn,$p){global $wp_filter;foreach($wp_filter[$h]->callbacks[$p] as $i=>$c)if($fn===$c['function'])unset($wp_filter[$h]->callbacks[$p][$i]);}
function do_action($h,$id){global $wp_filter;foreach($wp_filter[$h]->callbacks as $cs)foreach($cs as $c)$c['function']($id);}
function add_filter(...$a){add_action(...$a);}
function remove_filter(...$a){remove_action(...$a);}
function wp_get_environment_type(){return $GLOBALS['env'];}
function home_url($path=''){return 'https://'.$GLOBALS['host'].$path;}
function wp_parse_url(...$a){return parse_url(...$a);}
function wp_has_consent($k){return $GLOBALS['ok'];}
function wc_get_page_permalink($a,$default=''){return home_url($a==='terms'?'/terms-of-use/':'/shop/');}
function esc_url($s){return htmlspecialchars($s);}
function esc_html($s){return htmlspecialchars($s);}
function wc_get_order_status_name($s){return $s;}
function wp_kses_post($s){return $s;}
function wc_format_datetime(...$a){return '17. dec. 2026';}
class WC_Order {
function __construct(public $id, public $s){}
function get_id(){return $this->id;}
function get_status(){return $this->s;}
function has_status($s){return in_array($this->s,(array)$s);}
function is_paid(){return $this->has_status(['processing','completed']);}
function get_shipping_method(){return 'GLS · Levering til pakkeshop';}
function needs_shipping_address(){return true;}
function needs_payment(){return $this->has_status(['failed','pending']);}
function get_checkout_payment_url(){return '#pay';}
function get_date_created(){return true;}
function get_order_number(){return 'DK-10482';}
function get_payment_method(){return 'card';}
function get_payment_method_title(){return 'Visa';}
function get_formatted_order_total(){return '2.548,00 kr.';}
}
class WC_Facebookcommerce_EventsTracker {function inject_purchase_event(){$GLOBALS['fb']++;}}
function is_admin(){return true;}
function plugin_basename($file){return basename(dirname($file)).'/'.basename($file);}
function add_menu_page($title,$label,$capability,$slug,$callback,$icon,$position){
    if ($label!=='Tacksida' || $capability!=='manage_woocommerce' || $slug!=='azom-tak'
        || !is_callable($callback) || $position<=59 || $position>=60) {
        throw new Exception('Unexpected menu registration');
    }
    $GLOBALS['tak_menu']=true;
    return 'toplevel_page_'.$slug;
}
function get_option($key,$fallback){return $fallback;}
function esc_attr($value){return htmlspecialchars($value);}
function get_stylesheet_directory_uri(){return home_url('/theme');}
function get_privacy_policy_url(){return home_url('/privacy/');}
function sanitize_text_field($text){return trim(strip_tags($text));}

$plugin=dirname(__DIR__,2).'/wordpress-plugin/azom-tak/';
require $plugin.'azom-tak.php';
require $plugin.'preview.php';
do_action('admin_menu',null);
if(empty($GLOBALS['tak_menu'])) throw new Exception('Top-level Tacksida menu missing');
(new Automattic\WooCommerce\GoogleListingsAndAds\Google\GlobalSiteTag)->bind();
add_action('woocommerce_thankyou',[new Google\Site_Kit\Core\Conversion_Tracking\Conversion_Event_Providers\WooCommerce,'purchase']);
add_action('woocommerce_thankyou',[new WC_Facebookcommerce_EventsTracker,'inject_purchase_event'],40);
add_action('woocommerce_thankyou_card',function(){$GLOBALS['gateway']++;});
foreach(['processing','completed','failed','pending','cancelled','refunded','on-hold','deny','unknown','veto','stage','host'] as $i=>$case){
$host=$case==='host'?'example.org':'azom.dk';
$env=$case==='stage'?'staging':'production';
$ok=$case!=='veto';
$_COOKIE['cookieyes-consent']=$case==='unknown'?'':'consent:yes,advertisement:'.($case==='deny'?'no':'yes');
$order=new WC_Order($i+1,$i>=7?'processing':$case);
$gateway=$ads=$fb=0;
ob_start();include $plugin.'receipt.php';$body=ob_get_clean();
AzomDK\Tak\receipt_hooks($order);
if($gateway!==1||$ads!==intval($i<2)||$fb!==$ads||str_contains($body,'Tak for din ordre!')!==$order->is_paid()||str_contains($body,'Gå til betaling')!==$order->needs_payment())throw new Exception($case);
}

function expect_true(bool $value,string $label): void {
    if (!$value) throw new Exception($label);
}
$input=default_settings();
$input['show']=array_fill_keys(array_keys(array_merge(...array_values(VISIBILITY))), '1');
foreach(LANGUAGES as $lang=>$label){
    $input['text'][$lang]=copy_for(default_settings(),$lang);
    $input['urls'][$lang]=array_fill_keys(array_keys(array_merge(...array_values(URLS)) + EXTRAS), '');
}
expect_true(parse_settings($input)===default_settings(),'Default round trip');
foreach(['https://outside.invalid','//outside.invalid','/\\outside.invalid','javascript:void(0)'] as $url){
    $bad=$input;
    $bad['urls']['nb']['contact']=$url;
    try {
        parse_settings($bad);
        throw new Exception('Accepted an unsafe URL');
    } catch (InvalidArgumentException $expected) {}
}
foreach(['language'=>'sv','cards'=>['help','print','help','shop'],'accent'=>'red;display:none','text'=>[]] as $key=>$value){
    try {
        parse_settings(array_replace($input,[$key=>$value]));
        throw new Exception("Accepted invalid $key");
    } catch (InvalidArgumentException $expected) {}
}
$input['text']['nb']['paid_title']='<b>Hei & takk</b>';
$input['urls']['nb']['contact']='/kontakt/';
$input['text']['da']['paid_title']='';
$input['cards']=['print','steps','help','shop'];
unset($input['show']['shop'], $input['show']['date']);
$options=parse_settings($input);
$counts=[$ads,$fb,$gateway];
foreach(LANGUAGES as $lang=>$label){
    $options['language']=$lang;
    foreach(STATES as $state=>$name){
        foreach([true,false] as $physical){
            $html=preview($options,$state,$physical);
            $title=copy_for($options,$lang)[$state.'_title'];
            expect_true(str_contains($html,'<h1>'.esc_html($title).'</h1>'),"Title $lang $state");
            expect_true(!str_contains($html,'<div>Ordredato') && !str_contains($html,'/shop/'),'Hidden fields');
            expect_true(str_contains($html,'href="#pay"')===in_array($state,['pending','failed'],true),'Payment link');
            expect_true(str_contains($html,'/kontakt/')===($lang==='nb'),'Separate URLs');
            if ($state==='paid') {
                expect_true(str_contains($html,$lang==='nb'?'Hei &amp; takk':'Tak for din ordre!'),'Separate defaults and escaping');
                expect_true(strpos($html,'class="azt-print"')<strpos($html,'class="azt-steps"'),'Card order');
            }
        }
    }
}
expect_true([$ads,$fb,$gateway]===$counts,'Preview fired hooks');
$input['extras']['extra1']=['place'=>'above','when'=>'settled','kind'=>'physical','style'=>'banner'];
$input['extras']['extra2']=['place'=>'side','when'=>'failed','kind'=>'all','style'=>'highlight'];
$input['extras']['extra3']=['place'=>'below','when'=>'all','kind'=>'digital','style'=>'normal'];
$input['text']['da']['extra1_title']='Montering';
$input['text']['da']['extra1_button']='Find vejledning';
$input['urls']['da']['extra1']='/opsaetningsvejledning/';
$input['text']['da']['extra2_body']='Hjælp til betaling';
$input['text']['da']['extra3_title']='Digitalt køb';
$input['summary']=['total','payment','date','number'];
$configured=parse_settings($input);
foreach(STATES as $state=>$name){
    foreach([true,false] as $physical){
        $html=preview($configured,$state,$physical);
        $above=strpos($html,'Montering');
        expect_true(($above!==false)===($physical && in_array($state,['paid','complete'],true)), 'Paid physical only');
        if ($above!==false) expect_true($above<strpos($html,'class="azt-grid"') && str_contains($html,'Find vejledning'), 'Above details');
        expect_true(str_contains($html,'Hjælp til betaling')===($state==='failed'), 'Failure only');
        expect_true(str_contains($html,'Digitalt køb')===!$physical,'Digital only');
        if (!$physical) expect_true(strpos($html,'Digitalt køb')>strpos($html,'</aside>'),'Below details');
        expect_true(strpos($html,'Beløb i alt<b>')<strpos($html,'Ordrenummer<b>'), 'Summary order');
    }
}
$configured['language']='nb';
expect_true(!str_contains(preview($configured,'paid',true),'class="azt-card azt-extra'), 'No empty or cross-language section');
foreach(['summary','extras','urls'] as $case){
    $bad=$input;
    if ($case==='summary') $bad['summary'][0]='date';
    if ($case==='extras') $bad['extras']['extra2']['place']='invalid';
    if ($case==='urls') $bad['urls']['da']['extra1']='';
    try {
        parse_settings($bad);
        throw new Exception("Invalid $case was accepted");
    } catch (InvalidArgumentException $expected) {}
}
echo "16 conditional section scenarios passed\n";
echo "12 receipt and consent cases, 32 previews and validation passed\n";
}
