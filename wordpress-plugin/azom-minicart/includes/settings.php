<?php
namespace Azom\MiniCart;
defined('ABSPATH') || exit;

function toggles(): array {
    return [
        'enabled'=>['Aktivera minikorgen på alla butikssidor',true],
        'auto'=>['Öppna efter att en vara lagts till',true],
        'zero'=>['Visa nollan när korgen är tom',true],
        'photos'=>['Visa produktbilder',true],
        'products'=>['Länka till produktsidor',true],
        'quantity'=>['Låt kunden ändra antal',true],
        'remove'=>['Låt kunden ta bort varor',true],
        'coupon'=>['Visa rabattkoder när de är aktiverade i WooCommerce',true],
        'tax'=>['Visa hur mycket moms som ingår i priserna',true],
        'shipping'=>['Visa beräknad frakt när WooCommerce känner till priset',true],
        'cartLink'=>['Visa länk till hela varukorgen',true],
        'continue'=>['Visa knapp för att fortsätta handla',true],
        'recommend'=>['Visa upp till tre kompletterande produkter från WooCommerce',false],
    ];
}

function phrases(): array {
    return [
        'title'=>['Rubrik','Indkøbskurv','Handlekurv'],
        'empty'=>['Rubrik vid tom korg','Der er ingen varer i kurven.','Handlekurven er tom.'],
        'intro'=>['Text vid tom korg','Begynd at handle ved at lægge varer i kurven. De vises her.','Legg varer i handlekurven, så vises de her.'],
        'shop'=>['Till butiken','Gå til shoppen','Gå til butikken'],
        'pay'=>['Till kassan','Til betaling','Til kassen'],
        'view'=>['Till varukorgen','Se indkøbskurv','Se handlekurv'],
        'more'=>['Fortsätt handla','Fortsæt med at handle','Fortsett å handle'],
        'related'=>['Kompletterande produkter','Passer godt sammen med','Passer godt sammen med'],
        'note'=>['Valfri information under knapparna','',''],
        'close'=>['','Luk indkøbskurven','Lukk handlekurven'],
        'loading'=>['','Henter kurven…','Henter handlekurven…'],
        'busy'=>['','Opdaterer…','Oppdaterer…'],
        'updated'=>['','Kurven er opdateret','Handlekurven er oppdatert'],
        'failed'=>['','Vi kunne ikke opdatere kurven. Tjek den, før du fortsætter.','Vi kunne ikke oppdatere handlekurven. Sjekk den før du fortsetter.'],
        'changed'=>['','Kurven er ændret. Tjek varerne, og prøv igen.','Handlekurven er endret. Sjekk varene og prøv igjen.'],
        'expired'=>['','Kurven er hentet igen. Prøv ændringen igen.','Handlekurven er hentet på nytt. Prøv endringen igjen.'],
        'limited'=>['','Du kan ændre varerne i den fulde indkøbskurv.','Du kan endre varene i den fulle handlekurven.'],
        'review'=>['','Gennemgå kurven','Se gjennom handlekurven'],
        'issue'=>['','Tjek varerne i kurven, før du går til betaling.','Sjekk varene i handlekurven før du går til kassen.'],
        'retry'=>['','Prøv igen','Prøv igjen'],
        'remove'=>['','Fjern','Fjern'],
        'decrease'=>['','Sænk antal','Reduser antall'],
        'increase'=>['','Øg antal','Øk antall'],
        'quantity'=>['','Antal','Antall'],
        'coupon'=>['','Rabatkode','Rabattkode'],
        'apply'=>['','Anvend','Bruk'],
        'discount'=>['','Rabat','Rabatt'],
        'subtotal'=>['','Subtotal','Delsum'],
        'subtotalEx'=>['','Subtotal ekskl. moms','Delsum ekskl. mva.'],
        'vat'=>['','Moms','Mva.'],
        'delivery'=>['','Fragt','Frakt'],
        'pending'=>['','Beregnes ved betaling','Beregnes i kassen'],
        'fees'=>['','Gebyrer','Gebyrer'],
        'total'=>['','I alt','Totalt'],
        'estimated'=>['','Foreløbig total','Foreløpig sum'],
        'tax'=>['','Heraf moms','Herav mva.'],
        'edit'=>['','Rediger i kurven','Endre i handlekurven'],
        'back'=>['','Tilbage til betaling','Tilbake til kassen'],
        'backCart'=>['','Tilbage til kurven','Tilbake til handlekurven'],
        'customer'=>['','Valgte varer','Valgte varer'],
    ];
}

function defaults(): array {
    return array_map(static fn($v)=>$v[1],toggles()) + [
        'lang'=>'da', 'side'=>'right', 'position'=>'header', 'style'=>'standard',
        'color'=>'#253040', 'width'=>480, 'texts'=>['da'=>[],'nb'=>[]],
    ];
}

function contrast(string $hex): string {
    $l = 0;
    foreach ([0.2126,0.7152,0.0722] as $i=>$factor) {
        $c = hexdec(substr($hex,1+$i*2,2))/255;
        $l += $factor * ($c <= 0.04045 ? $c/12.92 : (($c+0.055)/1.055)**2.4);
    }
    return $l > 0.179 ? '#000000' : '#ffffff';
}

function clean(array $input): array {
    $out = defaults();
    foreach (toggles() as $key=>$_) $out[$key] = !empty($input[$key]);
    foreach (['lang'=>['da','nb'],'side'=>['right','left'],'style'=>['standard','compact'],'position'=>['header','floating']] as $k=>$valid) {
        if (in_array($input[$k] ?? '',$valid,true)) $out[$k] = $input[$k];
    }
    $out['width'] = min(600,max(350,(int)($input['width'] ?? 480)));
    if (is_string($input['color'] ?? null) && preg_match('/^#[0-9a-f]{6}$/iD',$input['color'])) $out['color'] = $input['color'];
    foreach (['da','nb'] as $lang) {
        foreach (phrases() as $key=>$row) {
            if (!$row[0]) continue;
            $value = $input['texts'][$lang][$key] ?? '';
            if (!is_string($value)) continue;
            $value = mb_substr(sanitize_text_field($value),0,in_array($key,['intro','note'],true) ? 250 : 70);
            if ($value !== '') $out['texts'][$lang][$key] = $value;
        }
    }
    return $out;
}

function settings(): array {
    $saved=get_option(OPTION,[]);
    return clean((is_array($saved) ? $saved : []) + defaults());
}

function copy_for(array $s,string $lang): array {
    return $s['texts'][$lang] + array_map(static fn($row)=>$row[$lang==='nb'?2:1],phrases());
}
