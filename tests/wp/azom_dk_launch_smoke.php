<?php
/** Standalone contracts for Denmark. No WordPress install, user records or live accounts. */
use AzomDK\Launch as L;
define('ABSPATH', __DIR__ . '/');
$root = dirname(__DIR__, 2) . '/wordpress-plugin/azom-dk-launch/';
$hooks = [];
$opts = ['woocommerce_default_country'=>'DK'];
$host = 'azom.dk';
$privs = ['manage_options', 'manage_woocommerce'];
$zone = 'DK';
$min = '0';
$requires = '';
function test($ok, $case) { if (!$ok) throw new RuntimeException($case); }
function home_url($path='') { return 'https://' . $GLOBALS['host'] . $path; }
function wp_parse_url($url,$bit) { return parse_url($url,$bit); }
function current_user_can($permission) { return in_array($permission, $GLOBALS['privs'], true); }
function get_option($key,$default=false) { return $GLOBALS['opts'][$key] ?? $default; }
function is_email($s) { return (bool)filter_var($s,FILTER_VALIDATE_EMAIL); }
function esc_html($s) { return htmlspecialchars($s,ENT_QUOTES|ENT_SUBSTITUTE,'UTF-8'); }
function esc_url($s) { return esc_html($s); }
function sanitize_text_field($s) { return trim(strip_tags($s)); }
function add_action($key,$callback,...$args) { $GLOBALS['hooks'][$key]=$callback; }
function add_filter(...$args) { add_action(...$args); }
function did_action($name) {return 1;}
function is_admin() {return false;}
function is_page($name) {return $name === ($GLOBALS['page'] ?? 'terms-of-use');}
function is_preview() {return false;}
function wc_shipping_enabled() {return true;}
function get_woocommerce_currency() {return 'DKK';}
function WC() {
    return (object)['countries'=>new class {
        public function get_countries(){return ['FI'=>'Finland'];}
        public function get_shipping_countries(){return ['DK'=>'Danmark'];}
    }];
}
class WC_Shipping_Zones {
    public static function get_zones() {
        return [[
            'zone_locations'=>[(object)['type'=>'country','code'=>$GLOBALS['zone']]],
            'shipping_methods'=>[new class {
                public $id='free_shipping';
                public function is_enabled(){return true;}
                public function get_option($key,$default) {return $key==='requires'?$GLOBALS['requires']:$GLOBALS['min'];}
                public function get_title(){return 'Gratis hjemmelevering';}
            }]]];
    }
}
require $root.'azom-dk-launch.php';
require $root.'admin.php';
$case = $argv[1] ?? '';
$p = L\defaults() + [];
$p = array_replace($p, ['country'=>'DK','name'=>'Ø & Sø ApS','street'=>'Test 1','number'=>'12345678',
    'postcode'=>'3700','city'=>'Rønne','mode'=>'company','vat'=>'DK12345678','email'=>'test@example.invalid']);
$before = <<<'HTML'
<p>Intro</p>

<h2>Sælger og dataansvarlig</h2>
<p>Test AB er sælger på azom.dk og dataansvarlig for behandlingen af dine personoplysninger i webshoppen.</p>
<p><strong>Test AB</strong><br>
Svensk organisationsnummer 111222-3333<br>
Kontor på Testgaden 2<br>
100 00 Testby, Sverige</p>
<p>Kontakt kundeservice for returadressen.</p>
HTML;
if ($case === 'permissions') {
    test(L\can_edit(), 'admin');
    foreach ([[],['manage_woocommerce'],['manage_options']] as $privs) {
        test(!L\can_edit() && L\process_form(['operation'=>'publish','profile'=>$p])[1], 'both capabilities required');
    }
    $privs=['manage_options','manage_woocommerce'];
    foreach (['azom.se','azom.no','azom.dk.example.com'] as $host) test(!L\can_edit(),'host');
    $host='azom.dk';
    test(isset(L\process_form(['operation'=>'publish','profile'=>$p])[1]['confirmed']), 'opt in');
    test(!isset($hooks['admin_menu']) && !isset($hooks['admin_post_nopriv_azom_dk_save_business']), 'no public handler');
    $stop=$hooks['woocommerce_gla_disable_gtag_tracking'];
    test($stop(false),'no unreviewed tag');
    $opts['gla_mc_setup_completed_at']='1';
    test(!$stop(false) && $stop(true),'respect existing filter');
} elseif ($case === 'profile') {
    [$data,$errors]=L\read_form($p+['enabled'=>'yes','merchant_id_eu'=>'fake']);
    test(!$errors && !isset($data['enabled']) && !isset($data['merchant_id_eu']),'allowlist');
    test(!L\publication_errors($data),'valid dk data');
    [$dk_spaced, $dk_err] = L\read_form(array_replace($p, ['country'=>'DK', 'postcode'=>'37 00']));
    test(!$dk_err && $dk_spaced['postcode']==='3700' && in_array('3700 Rønne', L\company_lines($dk_spaced), true),'normalize DK postcode spaces');
    [$se_spaced, $se_err] = L\read_form(array_replace($p, ['country'=>'SE', 'number'=>'111222-3333', 'postcode'=>'111 22', 'mode'=>'keep']));
    test(!$se_err && $se_spaced['postcode']==='111 22','preserve SE postcode spacing');
    foreach (['name'=>'<img>','number'=>['1'],'street'=>"Test\n1",'country'=>'zz','mode'=>'invalid'] as $key=>$v) {
        test(isset(L\read_form(array_replace($p,[$key=>$v]))[1][$key]),'invalid input '.$key);
    }
    foreach (['country'=>'','email'=>'?','number'=>'123','postcode'=>'13000','name'=>'','vat'=>'123'] as $key=>$v) {
        test(isset(L\publication_errors(array_replace($p,[$key=>$v]))[$key]),'publication validation '.$key);
    }
    $opts[L\DRAFT]=$p;
    test(!L\published() && L\footer_lines(['brand'])===['brand'],'private drafts');
    $opts[L\PROFILE]=$p;
    test(L\footer_lines([])[0]===$p['name'],'public profile');
    test(str_contains(L\identity_translation('Old','0605, Oslo'),'Ø &amp; Sø ApS'),'Danish footer');
    test(L\identity_translation('New','unrelated')==='New','unrelated strings untouched');
    $text='Test AB (reg.nr. 111222-3333) er sælger og dataansvarlig på azom.dk. Vi bruger dine oplysninger til at behandle din ordre. <a href="/policy/">Mere</a>';
    $new=L\identity_translation($text,'I forbindelse med din bestilling godtar du PUL (Personopplysningsloven)');
    test(!str_contains($new,'Test AB') && str_contains($new,'CVR 12345678') && str_ends_with($new,'Mere</a>'),'legal terms');
} elseif ($case === 'store') {
    $s=array_replace($p,['country'=>'SE','postcode'=>'111 22','number'=>'111222-3333']);
    test(isset(L\publication_errors($s)['mode']),'protect fiscal base');
    $s['mode']='keep';
    test(!L\publication_errors($s) && L\woo_address($s)===[],'optional sync');
    $s['mode']='separate';
    test(isset(L\publication_errors($s)['dk_postcode']),'require delivery address');
    $s=array_replace($s,['dk_street'=>'Adresse 1','dk_postcode'=>'3700','dk_city'=>'Rønne']);
    $a=L\woo_address($s);
    test(!L\publication_errors($s) && count($a)===4 && $a['woocommerce_store_city']==='Rønne'
        && !isset($a['woocommerce_default_country']) && !isset($a['woocommerce_kco_settings']),'address fields only');
    $pdf=L\invoice_settings(['shop_name'=>['da'=>'Bevar'],'footer'=>['default'=>'Bevar'],'logo'=>42],$s);
    test($pdf['shop_name']['da']==='Bevar' && $pdf['logo']===42 && $pdf['footer']['default']==='Bevar'
        && $pdf['shop_address_country']['default']==='SE' && $pdf['coc_number']===$s['number'],'independent invoices');
    $pdf=L\invoice_settings(['footer'=>['default'=>'www.azom.no']],$p);
    test(!str_contains($pdf['footer']['default'],'azom.no'),'legacy invoice');
} elseif ($case === 'privacy') {
    test(L\existing_identity($before)['data']['country']==='SE','public reference');
    $new=L\next_policy($before,[],$p);
    test(str_contains($new,'Ø &amp; Sø ApS') && !str_contains($new,'Test AB') && str_contains($new,'CVR 12345678')
        && str_starts_with($new,'<p>Intro</p>') && str_ends_with($new,'returadressen.</p>'),'one section only');
    test(L\next_policy($new,$p,$p)===$new,'idempotent');
    $second=L\next_policy($new,$p,array_replace($p,['name'=>'Andet ApS']));
    test(substr_count($second,'azom-dataansvarlig')===1 && !str_contains($second,'Ø &amp; Sø'),'replace previous value');
    test(L\next_policy($before.$before,[],$p)===null && L\next_policy('Manual',[],$p)===null
        && L\next_policy(str_replace('Rønne','Ændret',$new),$p,$p)===null,'preserve editor changes');
} elseif ($case === 'consent') {
    $src='https://www.googletagmanager.com/gtag/js?id=AW-12345';
    $kit='<script id="google_gtagjs-js" src="'.$src.'" async></script><script id="google_gtagjs-js-after">gtag("config", "AW-12345");</script>';
    $old='<script async src="'.$src.'"></script><script>window.dataLayer = window.dataLayer || [];'
        ." function gtag(){dataLayer.push(arguments);} gtag('js', new Date()); gtag('config', 'AW-12345'); </script>";
    $rest='</head><body><form><input name="payment_method"></form></body>';
    test(L\deduplicate_ads($kit.$old.$rest)===$kit.$rest,'duplicate destination only');
    $between='</head><!-- Google tag (gtag.js) -->'.$old.'<body><form></form></body>';
    test(!str_contains(L\deduplicate_ads($kit.$between),'<script async src="'.$src.'">')
        && str_contains(L\deduplicate_ads($kit.$between),'id="google_gtagjs-js"'),'deduplicate duplicate tag between head and body');
    foreach ([$old.$rest, $kit.$rest, $kit.str_replace('12345','23456',$old).$rest,
        str_replace('config','event',$kit).$old.$rest, $kit.str_replace('gtag(', 'custom(', $old).$rest,
        $kit.$rest.$old, $kit.$old] as $untouched) {
        test(L\deduplicate_ads($untouched)===$untouched,'preserve custom and unrelated tags');
    }
    $stale='<a class="banner-author">Vi bruger cookies. Ved at bruge hjemmesiden accepterer du vores brug af cookies.</a></body>';
    test(!str_contains(L\consent_markup($stale),'accepterer du'),'no implied consent');
    test(str_contains(L\cookie_button(true),'cky-banner-element') && str_contains(L\cookie_button(false),'type="button"'),'CMP revisit');
} elseif ($case === 'shipping') {
    $g=[['@type'=>'OnlineStore','@id'=>home_url('/#organization')],['@type'=>'Product']];
    $out=L\store_schema($g);
    $s=$out[0]['hasShippingService']['shippingConditions'];
    test($s['shippingDestination']['addressCountry']==='DK' && $s['shippingRate']['value']===0 &&
        $s['shippingRate']['currency']==='DKK' && $out[1]===$g[1],'DK only');
    test(L\store_schema($out)===$out,'no duplicate schema');
    $requires='coupon';
    test(L\store_schema($g)===$g,'coupon');
    $requires='';$min='699';
    test(L\store_schema($g)===$g,'minimum');
    $min='0';$zone='NO';
    test(L\store_schema($g)===$g,'wrong country');
    $zone='DK';$page='shop';
    test(L\store_schema($g)===$g,'single public page');
} elseif ($case === 'hardening') {
    require $root.'checks.php';
    define('ARRAY_A', 'ARRAY_A');
    function admin_url($path='') { return 'https://azom.dk/wp-admin/'.$path; }
    function wc_tax_enabled() { return true; }
    function wc_prices_include_tax() { return true; }
    function get_privacy_policy_url() { return 'https://azom.dk/privatliv/'; }
    function get_post_field($field,$id) { return 'Policy body'; }
    function get_post($id) {
        return $id === 55 ? (object)['ID'=>55,'post_type'=>'page','post_name'=>'privatliv','post_status'=>'publish','post_password'=>'','post_content'=>'Policy body'] : null;
    }
    function wp_hash($s) { return hash('sha256',$s); }
    class WC_Tax { public static function get_base_tax_rates($class) { return [['rate'=>'25']]; } }
    $opts = array_replace($opts, [
        'woocommerce_tax_display_shop'=>'incl', 'woocommerce_tax_display_cart'=>'incl',
        'wp_page_for_privacy_policy'=>55,
        'woocommerce_checkout_privacy_policy_text'=>'[privacy_policy]',
        'woocommerce_registration_privacy_policy_text'=>'[privacy_policy]',
        'gla_target_audience'=>'invalid-string',
        'woocommerce_kco_settings'=>false,
    ]);
    $rows = L\checks($p);
    $byTitle = [];
    foreach ($rows as $row) { $byTitle[$row[0]] = $row; }
    test(str_contains($byTitle['Integritet'][2], 'privatlivspolitik'), 'distinguish wrong-slug privacy page');
    test($byTitle['Google'][1]==='review' && $byTitle['Kustom'][1]==='paused', 'tolerate non-array options');

    $wpdb = new class {
        public string $options = 'wp_options';
        public string $posts = 'wp_posts';
        public string $last_error = '';
        public int $queried_post_id = -1;
        public function prepare($sql, ...$params) { return ['sql'=>$sql, 'params'=>$params]; }
        public function get_results($query, $mode) {
            return [['option_name'=>'wp_page_for_privacy_policy', 'option_value'=>'777']];
        }
        public function get_row($query, $mode) {
            $this->queried_post_id = (int) $query['params'][0];
            return ['ID'=>777];
        }
    };
    test(L\revision(true) !== '' && $wpdb->queried_post_id === 777, 'revision locks policy ID from locked rows');
} else {
    throw new RuntimeException('scenario');
}
echo 'ok';
