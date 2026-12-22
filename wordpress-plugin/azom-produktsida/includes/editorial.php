<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

// Only replace the identified import references. Source copy and WooCommerce price records remain untouched.
const OLD_LINKS=[
    7554=>['fiber-cable-adapter-mercedes'=>[7025,'fiberkabeladapter']],
    6746=>['q-azom-xbo-bobil-ekstra-ramme'=>[9166,'XBO']],
    5005=>['q-azom-xbo-bobil-ekstra-ramme'=>[9166,'XBO']],
    5927=>['fiberoptisk-iso-kabeladapter-mercedes-bmw-volvo-toyota-nissan'=>[7178,'fiberoptisk']],
    3449=>[
        'azom-52pin-connector-iso-high-end-kabel'=>[7272,'52-polet'],
        // The current 8 inch model does not confirm CD/DVD support. Direct questions to the shop.
        'azom-mx4-multimedia-bilstereo-vw-skoda-seat-8″-android-10-0-dab-gps-2din'=>[0,''],
    ],
];

function old_links(string $html, int $id, array $config): string {
    // The Danish frame selector still contains the original Norwegian shop's email as an inert link.
    $email=$config['frame_email']??'';
    if ($id===11022 && $email!=='' && is_email($email)) {
        $html=str_replace('<a>info@azom.no</a>','<a href="'.esc_url('mailto:'.$email).'">'.esc_html($email).'</a>',$html);
    }
    if (!isset(OLD_LINKS[$id])) return $html;
    return preg_replace_callback('~<a\s+href="https://(?:azomno\.urem\.org|azom\.dk)/produkt/([^/"]+)/?"[^>]*>(.*?)</a>~isu',
        static function($m) use ($id,$config) {
            $entry=OLD_LINKS[$id][rawurldecode($m[1])]??null;
            if (!$entry) return $m[0];
            [$target,$keyword]=$entry;
            $p=$target?wc_get_product($target):false;
            if (eligible($p) && stripos(plain($p->get_name()),$keyword)!==false) {
                $url=$p->get_permalink();
                $title=plain($p->get_name());
            } else {
                $url=home_url($config['paths']['contact']);
                $title=$config['labels']['contact'];
                if (!str_contains($m[2],'https://')) $title.=' · '.plain($m[2]);
            }
            return '<a href="'.esc_url($url).'">'.esc_html($title).'</a>';
        },$html);
}

// Match the specific legacy DAB amount in context, never a substring of a different price.
const DAB_QUOTE='~((?:\bDAB(?:\+|-antenne)|\bantenne købes separat)[^()]{0,156}?)\(500[\s\x{00a0}]*(?:kr\.|NOK)\)~iu';

function dab_reference(string $raw): bool {
    return (bool)preg_match(DAB_QUOTE,$raw);
}

function price_references(string $html,int $quickId=0): string {
    if (!dab_reference($html) || get_woocommerce_currency()!=='DKK') return $html;
    $dab=wc_get_product(wc_get_product_id_by_sku('201016'));
    if (!eligible($dab) || !$dab->is_type('simple') || !str_contains(strtoupper($dab->get_name()),'DAB')
        || !$dab->is_purchasable() || !$dab->is_in_stock() || $dab->get_price()==='') {
        return preg_replace_callback(DAB_QUOTE,static fn($m)=>rtrim($m[1]),$html);
    }
    $text=esc_html(plain(wc_price(wc_get_price_to_display($dab))));
    $context=$quickId && $quickId===$dab->get_id()?' class="azp-inline" data-sheet="azp-quick-'.$quickId.'" aria-label="DAB+ · '.esc_attr($text).'"':'';
    return preg_replace_callback(DAB_QUOTE,static fn($m)=>$m[1].'(<a href="'.esc_url($dab->get_permalink()).'"'.$context.'>'.$text.'</a>)',$html);
}

// Preserve the model rows supplied by the catalog, including rows that ask the shopper to contact Azom.
function normalize_car_lists(string $body): string {
    // Some headings contain a separate contact note on their second line.
    $body=preg_replace_callback('~<h4><strong>(PASSER TIL:)</strong>\s*<br\s*/?>\s*(\(Er din bilmodel[^<]{2,145}\))</h4>\s*(<ul>.*?</ul>)~isu',
        static fn($match)=>'<h4>'.$match[1].'</h4>'.$match[3].'<p><em>'.$match[2].'</em></p>',$body);
    $start='(?:\s|<(?:strong|b|em|i)>|<br\s*/?>)*+(?:passer til|egnet til)\s*:';
    $markup='(?:[^<]++|</?(?:strong|b|em|i)>|<br\s*/?>)*+';
    return preg_replace_callback('~<p>('.$start.$markup.')</p>(?:\s*<p>('.$markup.')</p>)?~iu',
        static fn($match)=>car_paragraph($match[1],$match[2]??''),$body);
}

function car_paragraph(string $first,string $second): string {
    $original='<p>'.$first.'</p>'.($second?'<p>'.$second.'</p>':'');
    $head=preg_split('~<br\s*/?>~iu',$first);
    while ($head && plain($head[0])==='') array_shift($head);
    if (!$head || !preg_match('/^(passer til|egnet til)\s*:$/iuD',plain(array_shift($head)),$label)) return $original;
    $inline=array_filter($head,static fn($line)=>plain($line)!=='');
    $rows=$inline?:preg_split('~<br\s*/?>~iu',$second);
    $rows=array_values(array_filter(array_map(__NAMESPACE__.'\plain',$rows),'strlen'));
    if (!$rows || count($rows)>160) return $original;
    foreach($rows as $line) {
        if (!preg_match('/\b(?:19|20)\d{2}\b|kontakt os før køb/iu',$line) || strlen($line)>450) return $original;
    }
    return '<p>'.esc_html($label[1]).'</p><ul><li>'.implode('</li><li>',array_map('esc_html',$rows)).'</li></ul>'
        .($inline && $second?'<p>'.$second.'</p>':'');
}

function missing_colour($product): bool {
    return $product->is_type('simple') && preg_match('~vælg farve øverst|fås i farverne sort og hvid/sølv~iu',plain($product->get_description()))
        && !colour_choices($product);
}

// A year followed by + is searchable, but it does not establish an upper bound for compatibility.
const OPEN_YEAR='~\b(?:19|20)\d{2}\s*\+\s*[.]?$~uD';

function open_years(string $raw): array {
    if (!preg_match('~(?:19|20)\d{2}\s*\+~u',$raw)) return [];
    preg_match_all('~<li(?:\s[^>]*)?>(.*?)</li>~isu',normalize_car_lists($raw),$matches);
    return array_values(array_unique(array_filter(array_map(__NAMESPACE__.'\plain',$matches[1]),
        static fn($line)=>strlen($line)<=240 && preg_match(OPEN_YEAR,$line))));
}

function year_advice(string $html, array $config): string {
    if (!$config['style']['year_help']) return $html;
    return preg_replace_callback('~(<h3 id="azp-part-cars"[^>]*>[^<]+</h3>\s*<(?:ul|ol)>)(.*?)(</(?:ul|ol)>)~su',
        static fn($block)=>$block[1].preg_replace_callback('~<li>(.*?)</li>~su',
            static function($row) use ($config) {
                if (str_contains($row[1],'<a ')) return $row[0];
                $text=plain($row[1]);
                $manual=preg_match('~\bkontakt (?:os|oss) f[øo]r (?:køb|kjøp)\b~iu',$text);
                if (!$manual && !preg_match(OPEN_YEAR,$text)) return $row[0];
                $link='<a class="azp-year-help" href="'.esc_url(fit_contact($config)).'">'.esc_html($config['labels']['confirm_year']).'</a>';
                return '<li>'.$row[1].' '.$link.'</li>';
            },$block[2]).$block[3],$html,1);
}

function colour_help(string $html,array $config): string {
    $link='<a href="'.esc_url(home_url($config['paths']['contact'])).'">'.esc_html($config['labels']['colour']).'</a>';
    return preg_replace_callback('~Vælg farve øverst\.?~iu',static fn()=>$link,$html);
}

function chapters(string &$body, array $config): array {
    if ($config['style']['fit_dialog'] || $config['style']['model_search']) $body=normalize_car_lists($body);
    $parts=[];
    $patterns=[
        'cars'=>'egnet til|passer til|passer for|kompatible (?:biler|bilmodeller)',
        'important'=>'bemærk|vigtigt|viktig|merk|obs',
        'features'=>'(?:vigtigste |viktigste |hoved)?(?:funktioner|funksjoner)|generelle oplysninger|generell informasjon',
        'specifications'=>'(?:tekniske )?(?:specifikationer|spesifikasjoner)',
        'included'=>'pakkens indhold|pakken indeholder|pakkens innhold|i pakken|pakken inneholder|med i pakken',
    ];
    $body=preg_replace_callback('~<(p|h[2-6])>((?:[^<]|</?(?:strong|b|em|i)>|<br\s*/?>){2,150})</\1>~iu',
        static function ($match) use ($patterns,&$parts,$config) {
            $title=trim(plain($match[2])," \t\n\r\0\x0B:!.");
            foreach ($patterns as $key=>$pattern) {
                if (!preg_match('~^(?:'.$pattern.')$~iuD',$title)) continue;
                $id='';
                if (!isset($parts[$key])) {
                    $parts[$key]=$config['labels'][$key];
                    $id=' id="azp-part-'.$key.'" tabindex="-1"';
                }
                return '<h3'.$id.'>'.esc_html($title).'</h3>';
            }
            return $match[0];
        },$body);
    return $parts;
}

function restricted_sale($product): bool {
    // Some historical order links have ordinary part names. Use the store's list when available.
    if (defined('AzomDK\Search\ORDER_PAGES') && in_array((int)$product->get_id(),\AzomDK\Search\ORDER_PAGES,true)) return true;
    return (bool)preg_match('~(?:betaling (?:af|for) den aftalte|vedrørende bestillingen|specialbestilling|spesialbestilling|den aftalte specialordre)~iu',
        plain($product->get_description()));
}

function model_search(string $html, array $config, bool $preview): string {
    $labels=$config['labels'];
    $saved=$config['style']['saved_car'] && $config['style']['fit_dialog'] && $config['style']['compatibility'];
    $search='<div class="azp-models" role="search"'.($preview?'':' hidden')
        .($saved?' data-find-saved="'.esc_attr($labels['find_saved']).'"':'').'>'
        .'<label for="azp-model-query">'.esc_html($labels['search']).'</label>'
        .'<div><input id="azp-model-query" placeholder="'.esc_attr($labels['search_hint']).'" type="search" autocomplete="off" maxlength="80">'
        .'<button type="button" class="azp-clear">'.esc_html($labels['clear']).'</button></div>'
        .'<p role="status" aria-live="polite"></p>'
        .'<a href="'.esc_url(fit_contact($config)).'" hidden>'.esc_html($labels['search_empty']).'</a></div>';
    return preg_replace_callback('~(<h3 id="azp-part-cars"[^>]*>[^<]+</h3>\s*)(<(?:ul|ol)>.*?</(?:ul|ol)>)~su',
        static fn($match)=>substr_count($match[2],'<li>')>=5?$match[1].$search.$match[2]:$match[0],$html,1);
}

function clean_lists(string $html): string {
    // Imported product intros often contain several separate dash points inside one long bold list item.
    return preg_replace_callback('~<li>((?:[^<]++|</?(?:strong|b|em|i)>|<br\s*/?>)++)</li>~iu',
        static function ($match) {
            if (strlen($match[1])>3500 || !str_contains($match[1],'<br')) return $match[0];
            $parts=preg_split('~<br\s*/?>\s*(?:</?(?:strong|b|i|em)>\s*)*[-–]\s+~iu',$match[1]);
            if (count($parts)<2) return $match[0];
            $rows='';
            foreach ($parts as $part) {
                $text=plain(str_replace('<br',' <br',$part));
                if ($text!=='') $rows.='<li>'.esc_html($text).'</li>';
            }
            return $rows;
        },$html);
}

function link_captions(string $html, array $films): string {
    if (!$films) return $html;
    return preg_replace_callback('~<(p|h[2-6])>((?:[^<]|</?(?:strong|b|em|i)>|<br\s*/?>){2,190})</\1>~iu',
        static function ($m) use ($films) {
            $caption=plain($m[2]);
            if (preg_match('~^DAB\+ NORGE\b.*MX5~iu',$caption)) $film='vWmVoVm9bIM';
            elseif (preg_match('~^\(?(?:Vores )?AZOM MX4.{0,50}Premium DSP~iu',$caption)) $film='GBq0qsFcwAY';
            else return $m[0];
            if (!in_array($film,$films,true)) return $m[0];
            return '<p class="azp-caption"><a href="#azp-video-'.$film.'">'.icon('play').esc_html($caption).'</a></p>';
        },$html);
}
