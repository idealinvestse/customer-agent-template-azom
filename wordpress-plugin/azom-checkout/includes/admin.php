<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;

add_action('admin_menu',static function () {
    $id=add_menu_page('Azom – Kassa','Kassa','manage_options',SLUG,__NAMESPACE__.'\\admin_page','dashicons-credit-card',59);
    add_action('load-'.$id,__NAMESPACE__.'\\save');
    add_action('admin_enqueue_scripts',static function ($hook) use ($id) {
        if ($hook!==$id) return;
        wp_enqueue_style('azom-checkout-admin',asset('admin.css'),[],VERSION);
        wp_enqueue_script('azom-checkout-admin',asset('admin.js'),[],VERSION,true);
    });
});
add_filter('plugin_action_links_'.plugin_basename(FILE),static function ($links) {
    array_unshift($links,'<a href="'.esc_url(admin_url('admin.php?page='.SLUG)).'">Inställningar</a>');
    return $links;
});
function revision(?array $values=null): string {
    return wp_hash(serialize($values??settings()));
}
function inline_save(): bool {
    return ($_SERVER['REQUEST_METHOD']??'')==='POST' && ($_POST['azck_inline']??'')==='1';
}
function reject(string $message): void {
    if (inline_save()) wp_send_json_error(['message'=>$message],409);
    wp_die(esc_html($message),'Kassan sparades inte',['response'=>409,'back_link'=>true]);
}
function contrast_ratio(string $a,string $b): float {
    $a=luminance($a);
    $b=luminance($b);
    return (max($a,$b)+.05)/(min($a,$b)+.05);
}
function read_form(array $input): array {
    foreach (choices() as $key=>$v) {
        if (!is_string($input[$key]??null) || !isset($v[1][$input[$key]])) reject('Kontrollera valen i listorna.');
    }
    foreach (['da','nb'] as $lang) foreach (copybook() as $key=>$_) {
        if (!is_string($input['texts'][$lang][$key]??null)) reject('Alla texter kom inte fram. Ladda om sidan.');
    }
    foreach (['kco'=>colors(),'kp'=>kp_colors()] as $group=>$palette) foreach ($palette as $key=>$_) {
        if (!hex($input[$group][$key]??null)) reject('Kontrollera färgerna för betalning.');
    }
    if (!hex($input['accent']??null)) reject('Välj en knappfärg.');
    foreach ([$input['radius']??null,$input['kco']['radius_border']??null] as $n) {
        if (!is_string($n) || !ctype_digit($n) || (int)$n>24) reject('Hörnradien ska vara mellan 0 och 24 pixlar.');
    }
    if (!is_string($input['contact_page']??null) || !ctype_digit($input['contact_page'])) reject('Välj en giltig kontaktsida.');
    $s=clean($input);
    $id=$s['contact_page'];
    if ($id && (get_post_type($id)!=='page' || get_post_status($id)!=='publish' || get_post_field('post_password',$id)
        || in_array($id,[wc_get_page_id('checkout'),wc_get_page_id('cart')],true))) reject('Kontaktsidan måste vara publicerad och öppen.');
    if ($s['kco_style']) foreach (contrast_pairs() as [$a,$b,$ratio]) {
        if (contrast_ratio($s['kco'][$a],$s['kco'][$b])<$ratio) reject('Öka kontrasten mellan '.colors()[$a][0].' och '.colors()[$b][0].' i Kustom.');
    }
    if ($s['kp_style'] && contrast_ratio($s['kp']['color_text'],'#ffffff')<4.5) reject('Välj en mörkare textfärg för Klarna.');
    return $s;
}
function contrast_pairs(): array {
    return [
        ['color_button_text','color_button',4.5],['color_header','color_background',4.5],
        ['color_link','color_background',4.5],['color_checkbox_checkmark','color_checkbox',3],
    ];
}
function save(): void {
    if (($_SERVER['REQUEST_METHOD']??'')!=='POST') return;
    if (!current_user_can('manage_options') || !function_exists('WC')) reject('Det krävs administratörsbehörighet och WooCommerce.');
    check_admin_referer('azck-save');
    if (!is_string($_POST['version']??null) || !hash_equals(revision(),$_POST['version'])) reject('Någon har sparat en ny version. Kopiera dina ändringar innan du laddar om sidan.');
    if (empty($_POST['azck_complete']) || !is_array($_POST['azck']??null)) reject('Ofullständigt formulär. Tidigare inställningar finns kvar.');
    $reset=($_POST['azck_reset']??'')==='1';
    if ($reset && (inline_save() || ($_POST['azck_confirm']??'')!=='1')) reject('Bekräfta återställningen först.');
    $s=$reset?defaults():read_form(wp_unslash($_POST['azck']));
    update_option(OPTION,$s,false);
    if ($s!==settings()) reject('Kunde inte bekräfta att inställningarna sparades.');
    if (inline_save()) {
        // Only the normalized design settings, never data from a payment provider.
        wp_send_json_success(['settings'=>$s,'version'=>revision($s),'nonce'=>wp_create_nonce('azck-save')]);
    }
    $panel=$_POST['azck_panel']??'oversikt';
    if (!is_string($panel) || !isset(panels()[$panel])) $panel='oversikt';
    $args=['page'=>SLUG,'saved'=>$reset?'reset':'yes'];
    if (!$reset && $panel==='texter' && in_array($_POST['azck_editor']??'', ['da','nb'], true)) {
        $args['editor']=$_POST['azck_editor'];
    }
    wp_safe_redirect(add_query_arg($args,admin_url('admin.php')).'#azck-'.$panel,303);
    exit;
}
function panels(): array {
    return ['oversikt'=>'Översikt','utseende'=>'Utseende','texter'=>'Kundtexter','kustom'=>'Kustom Checkout','klarna'=>'Klarna Payments','test'=>'Test och drift'];
}
function toggle(array $s,string $k): void {
    ?><label class="ck-toggle"><input type="checkbox" name="azck[<?= esc_attr($k) ?>]" value="1" <?php checked($s[$k]); ?>><span><?= esc_html(switches()[$k][0]) ?></span></label><?php
}
function choice(array $s,string $k): void {
    [$name,$list]=choices()[$k];
    ?><label class="ck-field"><?= esc_html($name) ?><select name="azck[<?= esc_attr($k) ?>]">
        <?php foreach ($list as $v=>$label): ?><option value="<?= esc_attr($v) ?>" <?php selected($v,$s[$k]); ?>><?= esc_html($label) ?></option><?php endforeach; ?>
    </select></label><?php
}
function palette(array $s,string $group,array $colors): void {
    ?><div class="ck-pair"><?php foreach ($colors as $key=>[$name,$default]): ?>
        <label class="ck-field"><?= esc_html($name) ?><input type="color" name="azck[<?= esc_attr($group) ?>][<?= esc_attr($key) ?>]" value="<?= esc_attr($s[$group][$key]) ?>" data-original="<?= esc_attr($default) ?>"></label>
    <?php endforeach; ?></div>
    <button hidden type="button" class="button" data-palette="<?= esc_attr($group) ?>">Använd Azoms standardfärger</button>
    <p class="ck-warn" id="ck-contrast-<?= esc_attr($group) ?>" role="alert" hidden></p><?php
}
function wc_link(string $tab): string {
    return admin_url('admin.php?page=wc-settings&tab='.$tab);
}
// Kustom 2.21+ reads one pair per environment. Never pass the fields to the view.
function kco_configured(array $options): bool {
    $prefix=($options['testmode']??'no')==='yes'?'test_':'';
    foreach (['merchant_id','shared_secret'] as $name) {
        $value=$options[$prefix.$name]??null;
        if (!is_string($value) || trim($value)==='') return false;
    }
    return true;
}
function gateway_info(string $id,string $file,array $gateways): array {
    $plugins=get_plugins();
    $installed=isset($plugins[$file]);
    $active=$installed && is_plugin_active($file);
    $keys=['enabled','testmode','checkout_layout','show_subtotal_detail','quantity_fields','shipping_methods_in_iframe','checkout_flow','force_payment_method'];
    $raw=$active?(array)get_option('woocommerce_'.$id.'_settings',[]):[];
    $options=array_filter(array_intersect_key($raw,array_flip($keys)),'is_string');
    $version=$plugins[$file]['Version']??'';
    $missing=$id==='kco' && $active && version_compare($version,'2.21.0','>=') && !kco_configured($raw);
    $registered=isset($gateways[$id]);
    $enabled=$active && $registered && ($gateways[$id]->enabled??'')==='yes';
    $mode=match($options['testmode']??'') {'yes'=>'testläge','no'=>'produktionsläge',default=>'läge ej angivet'};
    $status=match (true) {
        !$installed=>'Ej installerat',
        !$active=>'Tillägget är inaktivt',
        !$registered=>'Aktivt tillägg, men betalmetoden saknas i WooCommerce',
        default=>($enabled?'På':'Av').' · '.$mode,
    };
    $action=$active?'Öppna betalinställningar':($installed?'Visa tillägg':'Visa officiellt tillägg');
    $url=$active?wc_link($registered?'checkout&section='.$id:'checkout'):($installed?admin_url('plugins.php'):'https://wordpress.org/plugins/'.dirname($file).'/');
    if ($missing) $status.=' · API-uppgifter saknas för valt läge';
    return compact('installed','active','options','enabled','mode','status','action','url','version','missing');
}
function delivery_check(): array {
    if (!wc_shipping_enabled() || !isset(WC()->countries->get_shipping_countries()['DK'])) {
        return [false,'Aktivera leverans till Danmark i WooCommerce.'];
    }
    // Match by zone, including postcode precedence. Never quote a carrier or create a session.
    $missing=[];
    $seen=[];
    foreach (['1050','3700','8000','9000'] as $postcode) {
        $zone=\WC_Shipping_Zones::get_zone_matching_package(['destination'=>[
            'country'=>'DK','state'=>'','postcode'=>$postcode,
        ]]);
        $seen[$zone->get_id()]??=(bool)$zone->get_shipping_methods(true);
        if (!$seen[$zone->get_id()]) $missing[]=$postcode;
    }
    return $missing ? [false,'Aktivt fraktsätt saknas för '.implode(', ',$missing).'. Kontrollera zonernas ordning.']
        : [true,'Fyra danska postnummer matchar zoner med aktiva fraktsätt. Kontrollera pris och villkor i kassan.'];
}
function vat_check(): array {
    if (!wc_tax_enabled()) return [false,'Automatisk momsberäkning är avstängd.'];
    if (!wc_prices_include_tax() || get_option('woocommerce_tax_display_shop')!=='incl' || get_option('woocommerce_tax_display_cart')!=='incl') {
        return [false,'Kontrollera att priserna anges och visas inklusive moms i både butik och kassa.'];
    }
    $rates=\WC_Tax::find_rates(['country'=>'DK','state'=>'','postcode'=>'1050','city'=>'København','tax_class'=>'']);
    $rate=reset($rates);
    if (count($rates)!==1 || (float)($rate['rate']??0)!==25.0 || ($rate['compound']??'')==='yes') {
        return [false,'Kontrollera standardsatsen för Danmark. För postnummer 1050 förväntas en sats på 25 %.'];
    }
    return [true,'Dansk standardsats 25 %. Priser anges och visas inklusive moms. Kontrollera eventuella undantag per produkt.'];
}
function checks(array $enabled,bool $testMode,?array $kco=null): array {
    $country=WC()->countries->get_base_country();
    $money=get_woocommerce_currency();
    [$physical,$delivery]=delivery_check();
    [$vat,$taxNote]=vat_check();
    $terms=wc_get_page_id('terms');
    $on=count($enabled);
    $missing=!empty($kco['missing']) && !empty($kco['enabled']);
    $payment=match (true) {
        !$on=>'Inga betalmetoder är aktiva. Kunder kan inte betala för sina varor.',
        $missing=>'Kustom saknar API-uppgifter för valt läge. Kontrollera anslutningen innan du tar emot betalningar.',
        $testMode=>'En aktiverad betalmetod är i testläge. Kontrollera vilka kunder som kan välja den.',
        default=>'Antal aktiverade betalmetoder i WooCommerce är '.$on.'. Testa med en dansk adress.',
    };
    $privacy=get_privacy_policy_url();
    $privacyId=(int)get_option('wp_page_for_privacy_policy');
    $policy=$privacy && $privacyId>0 && $privacyId!==$terms && !get_post_field('post_password',$privacyId)
        && wc_privacy_policy_page_id()===$privacyId;
    $supported=supported_page();
    return [
        ['Betalning',$on>0 && !$testMode && !$missing,$payment,$missing?$kco['url']:wc_link('checkout')],
        ['Frakt',$physical,$delivery,wc_link('shipping')],
        ['Kassasida',$supported,$supported?'Azoms kassamall hittades.':'Kontrollera sidan, temat och eventuellt kassablock.',wc_link('advanced')],
        ['Marknad',$country==='DK' && $money==='DKK' && isset(WC()->countries->get_allowed_countries()['DK']) && wc_get_price_decimals()===2,
            $country.' · '.$money.' · '.wc_get_price_decimals().' decimaler. För Danmark används DK och DKK med två decimaler.',wc_link('general')],
        ['Gästköp',get_option('woocommerce_enable_guest_checkout')==='yes','Kustom behöver kunna ta emot köp utan konto.',wc_link('account')],
        ['Köpvillkor',$terms>0 && get_post_status($terms)==='publish' && !get_post_field('post_password',$terms),'Villkoren ska finnas på en publicerad sida utan lösenord.',wc_link('advanced')],
        ['Integritetspolicy',$policy,$policy?'WordPress och WooCommerce länkar till samma publicerade sida.':'Välj en publicerad integritetssida med innehåll och utan lösenord.',admin_url('options-privacy.php')],
        ['Moms',$vat,$taxNote,wc_link(wc_tax_enabled()?'tax':'general')],
        ['HTTPS och länkar',wp_parse_url(wc_get_checkout_url(),PHP_URL_SCHEME)==='https' && get_option('permalink_structure'),'Kassan behöver HTTPS och läsbara permalänkar.',admin_url('options-permalink.php')],
    ];
}
function check_list(array $rows,bool $ok): void {
    if (!$rows) return;
    ?><ul class="ck-checks"><?php foreach ($rows as [$name,,$note,$url]): ?>
        <li>
            <span class="dashicons <?= $ok?'dashicons-yes-alt':'dashicons-warning' ?>" aria-hidden="true"></span>
            <div><a href="<?= esc_url($url) ?>" target="_blank" rel="noopener"><?= esc_html($name) ?><span aria-hidden="true"> ↗</span><span class="screen-reader-text"> (öppnas i ny flik)</span></a>
                <p><?= esc_html($note) ?></p></div>
        </li>
    <?php endforeach; ?></ul><?php
}
function gateway_card(array $info,string $name): void {
    ?><div class="ck-provider"><div><strong><?= esc_html($name) ?></strong>
    <p><?= esc_html(trim($info['version'].' · '.$info['status'],' ·')) ?></p></div>
    <a class="button" href="<?= esc_url($info['url']) ?>" target="_blank" rel="noopener" aria-label="<?= esc_attr($info['action'].' – '.$name.' (öppnas i ny flik)') ?>"><?= esc_html($info['action']) ?> ↗</a></div><?php
    if ($info['enabled'] && ($info['options']['testmode']??'')==='yes'): ?>
        <p class="ck-warn"><strong><?= esc_html($name) ?> är på i testläge.</strong> Kontrollera att riktiga kunder inte kan välja testbetalningar.</p>
    <?php endif;
}
function admin_page(): void {
    if (!current_user_can('manage_options')) reject('Du saknar behörighet.');
    if (!function_exists('WC')) {echo '<div class="wrap"><h1>Kassa</h1><p>Aktivera WooCommerce först.</p></div>';return;}
    $s=settings();
    // Read registration only. Customer availability checks can start gateway sessions.
    $gateways=WC()->payment_gateways()->payment_gateways();
    $kco=gateway_info('kco','klarna-checkout-for-woocommerce/klarna-checkout-for-woocommerce.php',$gateways);
    $kp=gateway_info('klarna_payments','klarna-payments-for-woocommerce/klarna-payments-for-woocommerce.php',$gateways);
    $enabled=array_filter($gateways,static fn($g)=>($g->enabled??'')==='yes' && ($g->id??'')!=='kco_ipp');
    $testMode=($kco['enabled'] && ($kco['options']['testmode']??'')==='yes')
        || ($kp['enabled'] && ($kp['options']['testmode']??'')==='yes');
    if (!$testMode) {
        foreach ($enabled as $g) {
            $opts=is_array($g->settings??null) ? $g->settings : [];
            if (($opts['testmode']??'')==='yes' || ($opts['sandbox']??'')==='yes') {
                $testMode=true;
                break;
            }
        }
    }
    $status=checks($enabled,$testMode,$kco);
    $pending=array_filter($status,static fn($row)=>!$row[1]);
    $passed=array_diff_key($status,$pending);
    $first=array_key_first($enabled);
    $mode=match (true) {
        !$enabled=>'none',
        $kco['enabled'] && ($kco['options']['checkout_flow']??'embedded')==='embedded'
            && ($first==='kco' || ($kco['options']['force_payment_method']??'no')==='yes')=>'kco',
        $kp['enabled'] && $first==='klarna_payments'=>'kp',
        default=>'woo',
    };
    $pages=get_pages(['post_status'=>'publish','sort_column'=>'post_title','exclude'=>[wc_get_page_id('checkout'),wc_get_page_id('cart')]]);
    require __DIR__.'/admin-view.php';
}
