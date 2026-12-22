<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;

function switches(): array {
    return [
        'enabled'=>['Använd Azoms kassa',true],
        'progress'=>['Visa stegen i köpet',true],
        'back'=>['Visa vägen tillbaka till varukorgen',true],
        'contact'=>['Visa kundservice i sidhuvudet',true],
        'links'=>['Visa villkor och integritetspolicy i sidfoten',true],
        'pictures'=>['Visa produktbilder i orderöversikten',true],
        'sku'=>['Visa artikelnummer när det finns',false],
        'edit'=>['Länka till varukorgen från orderöversikten',true],
        'help'=>['Visa hjälp under formuläret',true],
        'kco_style'=>['Skicka egna färger och hörnradie till Kustom',false],
        'kp_style'=>['Använd egna färger för Klarna Payments',false],
    ];
}
function choices(): array {
    return [
        'language'=>['Kundspråk',['da'=>'Danska','nb'=>'Norska (bokmål)']],
        'layout'=>['WooCommerce på dator',['columns'=>'Två kolumner','single'=>'En kolumn']],
        'spacing'=>['Avstånd',['normal'=>'Luftigt','compact'=>'Kompakt']],
        'header'=>['Sidhuvud',['dark'=>'Mörkblått','light'=>'Vitt']],
        'kco_layout'=>['Placering av Kustom på dator',['native'=>'Följ Kustom','stack'=>'Under orderöversikten','right'=>'Till höger','left'=>'Till vänster']],
    ];
}
function copybook(): array {
    return [
        'heading'=>['Sidans rubrik','Gå til betaling','Gå til betaling'],
        'intro'=>['Kort inledning (valfri)','',''],
        'cart'=>['Steg 1','Kurv','Handlekurv'],
        'checkout'=>['Steg 2','Betaling','Betaling'],
        'receipt'=>['Steg 3','Bekræftelse','Bekreftelse'],
        'steps'=>['Steg för skärmläsare','Dit køb','Kjøpet ditt'],
        'back'=>['Tillbaka','Tilbage til kurven','Tilbake til handlekurven'],
        'contact'=>['Kundservice','Kundeservice','Kundeservice'],
        'billing'=>['Fakturauppgifter','Dine oplysninger','Dine opplysninger'],
        'summary'=>['Orderöversikt','Din ordre','Bestillingen din'],
        'payment'=>['Betalningsalternativ','Betaling','Betaling'],
        'edit'=>['Ändra order','Rediger kurv','Endre handlekurv'],
        'coupon'=>['Öppna rabattfält','Har du en rabatkode?','Har du en rabattkode?'],
        'sku'=>['Artikelnummer','Varenr.','Varenr.'],
        'help'=>['Hjälprubrik','Har du brug for hjælp?','Trenger du hjelp?'],
        'hint'=>['Hjälptext','Er du i tvivl om udstyret passer til din bil? Spørg os, før du bestiller.','Er du usikker på om utstyret passer til bilen din? Spør oss før du bestiller.'],
        'ask'=>['Kontaktknapp','Kontakt os','Kontakt oss'],
        'terms'=>['Köpvillkor','Handelsbetingelser','Kjøpsvilkår'],
        'privacy'=>['Integritet','Privatlivspolitik','Personvern'],
        'unavailable'=>['Betalning saknas','Det er ikke muligt at betale lige nu.','Det er ikke mulig å betale akkurat nå.'],
        'address'=>['När adress saknas','Angiv din adresse for at se betalingsmulighederne.','Oppgi adressen din for å se betalingsmåtene.'],
        'updating'=>['Varukorgen uppdateras','Vi opdaterer din ordre …','Vi oppdaterer bestillingen din …'],
        'changed'=>['Ändrad varukorg','Din kurv er ændret. Tjek varerne og totalen, inden du bestiller.','Handlekurven er endret. Sjekk varene og totalen før du bestiller.'],
        'failed'=>['Uppdatering misslyckades','Vi kunne ikke opdatere din ordre. Prøv igen, inden du bestiller.','Vi kunne ikke oppdatere bestillingen din. Prøv igjen før du bestiller.'],
        'retry'=>['Försök uppdatera igen','Prøv igen','Prøv igjen'],
    ];
}
function colors(): array {
    return [
        'color_button'=>['Knapp','#a8d84f'],
        'color_button_text'=>['Knapptext','#132033'],
        'color_checkbox'=>['Kryssruta','#416525'],
        'color_checkbox_checkmark'=>['Bock i kryssruta','#ffffff'],
        'color_header'=>['Rubrik','#202735'],
        'color_link'=>['Länkar','#416525'],
        'color_background'=>['Bakgrund','#ffffff'],
    ];
}
function kp_colors(): array {
    return [
        'color_border'=>['Ram','#b3bfce'],
        'color_border_selected'=>['Vald ram','#416525'],
        'color_text'=>['Text','#202735'],
        'color_details'=>['Detaljer','#416525'],
    ];
}
function defaults(): array {
    $s=['texts'=>['da'=>[],'nb'=>[]],'accent'=>'#a8d84f','radius'=>16,'contact_page'=>0,'kco'=>['radius_border'=>8]];
    foreach (colors() as $key=>$v) $s['kco'][$key]=$v[1];
    foreach (kp_colors() as $key=>$v) $s['kp'][$key]=$v[1];
    foreach (switches() as $key=>$v) $s[$key]=$v[1];
    foreach (choices() as $key=>$v) $s[$key]=array_key_first($v[1]);
    return $s;
}
function hex($v): bool {
    return is_string($v) && preg_match('/^#[0-9a-f]{6}$/iD',$v)===1;
}
function pixels($val,int $fallback): int {
    return is_numeric($val) ? min(24,max(0,(int)$val)) : $fallback;
}
function text_limit(string $key): int {
    return in_array($key,['hint','intro','unavailable','address','changed','failed'],true)?220:65;
}
function clean(array $input): array {
    $s=defaults();
    foreach (switches() as $k=>$_) $s[$k]=in_array($input[$k]??false,[true,1,'1'],true);
    foreach (choices() as $k=>$parts) {
        $v=$input[$k]??null;
        if (is_string($v) && isset($parts[1][$v])) $s[$k]=$v;
    }
    if (hex($input['accent']??null)) $s['accent']=$input['accent'];
    $s['radius']=pixels($input['radius']??null,$s['radius']);
    $s['contact_page']=is_numeric($input['contact_page']??null)?max(0,(int)$input['contact_page']):0;
    $kco=$input['kco']??[];
    foreach (colors() as $key=>$_) if (hex($kco[$key]??null)) $s['kco'][$key]=$kco[$key];
    foreach (kp_colors() as $key=>$_) if (hex($input['kp'][$key]??null)) $s['kp'][$key]=$input['kp'][$key];
    $s['kco']['radius_border']=pixels($kco['radius_border']??null,$s['kco']['radius_border']);
    foreach (['da','nb'] as $lang) foreach (copybook() as $key=>$_) {
        $text=$input['texts'][$lang][$key]??'';
        $text=is_string($text)?sanitize_text_field($text):'';
        if (trim($text)!=='') $s['texts'][$lang][$key]=function_exists('mb_substr')
            ?mb_substr($text,0,text_limit($key)):implode('',array_slice(preg_split('//u',$text,-1,PREG_SPLIT_NO_EMPTY)?:[],0,text_limit($key)));
    }
    return $s;
}
function settings(): array {
    $value=get_option(OPTION,[]);
    return clean((is_array($value)?$value:[])+defaults());
}
function labels(array $s): array {
    $lang=$s['language'];
    return $s['texts'][$lang]+array_map(static fn($v)=>$v[$lang==='nb'?2:1],copybook());
}
function terms_text($text,string $language) {
    // Only the imported Norwegian default. Keep WooCommerce's link and any custom wording.
    return $language==='da' && $text==='Jeg har lest og godtar nettstedet [terms]'
        ?'Jeg har læst og accepterer [terms]':$text;
}
function luminance(string $hex): float {
    $l=0;
    foreach ([.2126,.7152,.0722] as $i=>$factor) {
        $v=hexdec(substr($hex,1+$i*2,2))/255;
        $l+=$factor*($v<=.04045?$v/12.92:(($v+.055)/1.055)**2.4);
    }
    return $l;
}
function ink(string $hex): string {
    $l=luminance($hex);
    return $l>.24?'#132033':($l>.179?'#000000':'#ffffff');
}
function contact_url(array $s): string {
    $page=$s['contact_page']?get_post($s['contact_page']):null;
    if (!$page || $page->post_type!=='page' || $page->post_status!=='publish' || $page->post_password
        || in_array($page->ID,[wc_get_page_id('checkout'),wc_get_page_id('cart')],true)) {
        $page=get_page_by_path('contact');
    }
    return $page && $page->post_status==='publish' && !$page->post_password?(string)get_permalink($page):'';
}
