<?php
namespace Azom\Cart;
defined('ABSPATH') || exit;

function switches(): array {
    return [
        'enabled'=>['Använd Azoms varukorg',true],
        'steps'=>['Visa stegen i köpet',true],
        'photos'=>['Visa produktbilder',true],
        'links'=>['Länka till produktsidor',true],
        'sku'=>['Visa artikelnummer',true],
        'unit'=>['Visa styckpris',true],
        'auto'=>['Uppdatera antal direkt',true],
        'undo'=>['Låt kunden ångra borttagning',true],
        'codes'=>['Låt kunden ange rabattkod',true],
        'sticky'=>['Låt orderöversikten följa med på dator',true],
        'mobile'=>['Visa en fast kassarad på mobil när knappen inte syns',true],
        'tax'=>['Visa hur mycket moms som ingår',true],
        'back'=>['Visa länk för att fortsätta handla',true],
        'help'=>['Visa hjälp med passform',true],
        'policies'=>['Visa länkar till leverans, retur och villkor',true],
        'extras'=>['Visa kopplade tillbehör när de finns',true],
        'emptyHelp'=>['Visa kontaktlänk även när korgen är tom',true],
    ];
}
function choices(): array {
    return [
        'language'=>['Kundspråk',['da'=>'Danska','nb'=>'Norska (bokmål)']],
        'layout'=>['Layout',['standard'=>'Standard','compact'=>'Kompakt']],
        'button'=>['Kassaknapp',['brand'=>'Azomgrön','dark'=>'Mörkblå','custom'=>'Egen färg']],
        'coupon'=>['Rabattfält',['closed'=>'Hopfällt','open'=>'Öppet']],
        'limit'=>['Max antal tillbehör',['1'=>'1','2'=>'2','3'=>'3','4'=>'4']],
    ];
}
function destinations(): array {
    return [
        'shop'=>['Fortsätt handla','shop'],
        'contact'=>['Kontakt','contact'],
        'terms'=>['Leverans och retur','terms-of-use'],
        'conditions'=>['Köpvillkor','terms-of-use'],
    ];
}
// Swedish editing labels and separate customer dictionaries. A blank field restores its translation.
function copybook(): array {
    return [
        'heading'=>['Sidans rubrik','Din indkøbskurv','Handlekurven din'],
        'cart'=>['Första steget','Kurv','Handlekurv'],
        'pay'=>['Andra steget','Betaling','Betaling'],
        'done'=>['Sista steget','Bekræftelse','Bekreftelse'],
        'one'=>['En vara','vare','vare'],
        'many'=>['Flera varor','varer','varer'],
        'items'=>['Varor i korgen','Dine varer','Dine varer'],
        'unit'=>['Styckpris','pr. stk.','per stk.'],
        'sku'=>['Artikelnummer','Varenr.','Varenr.'],
        'qty'=>['Antal','Antal','Antall'],
        'minus'=>['Minska antal','Sænk antal','Reduser antall'],
        'plus'=>['Öka antal','Øg antal','Øk antall'],
        'update'=>['Uppdatera','Opdater','Oppdater'],
        'remove'=>['Ta bort','Fjern','Fjern'],
        'undo'=>['Ångra','Fortryd','Angre'],
        'continue'=>['Fortsätt handla','Fortsæt med at handle','Fortsett å handle'],
        'summary'=>['Rubrik för summering','Ordreoversigt','Ordreoversikt'],
        'subtotal'=>['Delsumma','Subtotal','Delsum'],
        'shipping'=>['Frakt','Fragt','Frakt'],
        'pending'=>['Frakt ej beräknad','Beregnes i kassen','Beregnes i kassen'],
        'terms'=>['Fraktvillkor','Se leveringsvilkår','Se leveringsvilkår'],
        'vat'=>['Tillkommande moms','Moms','Mva.'],
        'tax'=>['Inkluderad moms','Heraf moms','Herav mva.'],
        'total'=>['Totalt','I alt','Totalt'],
        'estimated'=>['Preliminärt belopp','Foreløbig total','Foreløpig sum'],
        'coupon'=>['Öppna rabattfält','Har du en rabatkode?','Har du en rabattkode?'],
        'code'=>['Rabattkod','Rabatkode','Rabattkode'],
        'apply'=>['Använd kod','Anvend','Bruk'],
        'discount'=>['Rabatt','Rabat','Rabatt'],
        'checkout'=>['Kassaknapp','Gå til kassen','Gå til kassen'],
        'note'=>['Valfri text under kassaknappen','',''],
        'help'=>['Rubrik för kundhjälp','Passer den til din bil?','Passer den til bilen din?'],
        'hint'=>['Hjälptext','Send os bilmærke, model og årgang. Så hjælper vi dig med at vælge det rigtige udstyr.','Send oss bilmerke, modell og årsmodell. Så hjelper vi deg med å velge riktig utstyr.'],
        'contact'=>['Kontaktknapp','Spørg os','Spør oss'],
        'returns'=>['Leverans och retur','Levering og retur','Levering og retur'],
        'conditions'=>['Köpvillkor','Handelsbetingelser','Kjøpsvilkår'],
        'combined'=>['Gemensam villkorslänk','Levering, retur og vilkår','Levering, retur og vilkår'],
        'extras'=>['Tillbehör','Relevant tilbehør','Aktuelt tilbehør'],
        'product'=>['Visa produkt','Se produkt','Se produkt'],
        'unavailable'=>['Vara ej tillgänglig','Varen er ikke tilgængelig','Varen er ikke tilgjengelig'],
        'empty'=>['Tom varukorg','Din kurv er tom','Handlekurven er tom'],
        'intro'=>['Text vid tom korg','Find en bilradio til din bil, eller gå på opdagelse i vores tilbehør.','Finn en bilradio til bilen din, eller utforsk tilbehøret vårt.'],
        'shop'=>['Knapp vid tom korg','Gå til shoppen','Gå til butikken'],
        'updated'=>['Uppdaterad korg','Kurven er opdateret.','Handlekurven er oppdatert.'],
        'removed'=>['Borttagen vara','Varen er fjernet.','Varen er fjernet.'],
        'restored'=>['Återställd vara','Varen er lagt tilbage.','Varen er lagt tilbake.'],
        'invalid'=>['Ogiltigt antal','Tjek antal og lagerstatus.','Sjekk antall og lagerstatus.'],
        'changed'=>['Ändrad i annan flik','Kurven er ændret. Tjek varerne, og prøv igen.','Handlekurven er endret. Sjekk varene og prøv igjen.'],
        'blocked'=>['Kontrollera korgen','Tjek varerne, før du går til kassen.','Sjekk varene før du går til kassen.'],
        'busy'=>['Pågående ändring','Opdaterer kurven…','Oppdaterer handlekurven…'],
        'error'=>['Vid avbrott','Vi kunne ikke bekræfte ændringen. Hent kurven igen, før du fortsætter.','Vi kunne ikke bekrefte endringen. Hent handlekurven på nytt før du fortsetter.'],
        'reload'=>['Ladda om','Hent kurven igen','Hent på nytt'],
    ];
}
function defaults(): array {
    $out = ['texts'=>['da'=>[],'nb'=>[]],'pairs'=>[],'pages'=>array_fill_keys(array_keys(destinations()),0),
            'color'=>'#a8d84f','radius'=>16];
    foreach (switches() as $key=>$parts) $out[$key]=$parts[1];
    foreach (choices() as $key=>$parts) $out[$key]=(string)array_key_first($parts[1]);
    $out['limit']='2';
    return $out;
}
function text_limit(string $key): int {
    return in_array($key,['hint','intro','note','changed','error','blocked'],true) ? 250 : 72;
}
function clean(array $input): array {
    $s=defaults();
    foreach (switches() as $key=>$_) $s[$key]=!empty($input[$key]);
    foreach (choices() as $key=>$parts) {
        $value=$input[$key]??null;
        if (is_string($value) && isset($parts[1][$value])) $s[$key]=$value;
    }
    if (is_string($input['color']??null) && preg_match('/^#[a-f0-9]{6}$/iD',$input['color'])) $s['color']=$input['color'];
    if (is_numeric($input['radius']??null)) $s['radius']=max(0,min(26,(int)$input['radius']));
    foreach (destinations() as $key=>$_) {
        $id=$input['pages'][$key]??0;
        if (is_numeric($id)) $s['pages'][$key]=max(0,(int)$id);
    }
    foreach (array_slice((array)($input['pairs']??[]),0,40) as $pair) {
        if (!is_array($pair) || count($pair)!==2 || !is_numeric($pair[0]??null) || !is_numeric($pair[1]??null)) continue;
        [$from,$to]=array_map('intval',$pair);
        if ($from>0 && $to>0 && $from!==$to && !in_array([$from,$to],$s['pairs'],true)) $s['pairs'][]=[$from,$to];
    }
    foreach (['da','nb'] as $lang) foreach (copybook() as $key=>$_) {
        $v=$input['texts'][$lang][$key]??null;
        if (is_string($v) && trim($v)!=='') $s['texts'][$lang][$key]=mb_substr(sanitize_text_field($v),0,text_limit($key));
    }
    return $s;
}
function settings(): array {
    $saved=get_option(OPTION,[]);
    return clean((is_array($saved)?$saved:[])+defaults());
}
function labels(array $s): array {
    $lang=$s['language'];
    return $s['texts'][$lang]+array_map(static fn($v)=>$v[$lang==='nb'?2:1],copybook());
}
function color(array $s): string {
    return match ($s['button']) {'custom'=>$s['color'], 'dark'=>'#222b39', default=>'#a8d84f'};
}
function contrast(string $hex): string {
    $l=0;
    foreach ([.2126,.7152,.0722] as $i=>$factor) {
        $v=hexdec(substr($hex,1+$i*2,2))/255;
        $l+=$factor*($v<=.04045?$v/12.92:(($v+.055)/1.055)**2.4);
    }
    return $l>.23?'#101722':($l>.179?'#000000':'#ffffff');
}
function url_for(array $s, string $key): string {
    $id=$s['pages'][$key];
    $post=$id ? get_post($id) : null;
    if (!$post || $post->post_type!=='page' || $post->post_status!=='publish' || $post->post_password || $id===wc_get_page_id('cart')) {
        if ($key==='shop') return wc_get_page_permalink('shop') ?: home_url('/');
        $post=get_page_by_path(destinations()[$key][1]);
    }
    return $post && $post->post_status==='publish' && !$post->post_password ? (string)get_permalink($post) : '';
}
