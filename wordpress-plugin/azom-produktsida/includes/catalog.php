<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

function plain($value): string {
    $text = html_entity_decode(wp_strip_all_tags((string)$value), ENT_QUOTES|ENT_HTML5, 'UTF-8');
    return trim(preg_replace('/[\s\x{00a0}]+/u',' ', $text));
}

function internal_item($product): bool {
    return (bool)preg_match('/\bkund(?:e|er|en)?\b|\bkund(?:e)?(?:best|ord)|best[ie]lling|specialord|spesialord|ekstra betaling|faktura|fraktkost|fragtomkost|\bekspress?[- ]?fra[kg]t\b|\b(?:ekstra|extra|till[äæ]gg)\s+fra[kg]t\b/iu', plain($product->get_name()));
}

function eligible($product): bool {
    return $product instanceof \WC_Product && $product->is_type(['simple','variable'])
        && $product->get_status()==='publish' && $product->get_catalog_visibility()!=='hidden'
        && !post_password_required($product->get_id()) && !internal_item($product);
}

function warranty($product): array {
    $facts=[];
    foreach (['short'=>$product->get_short_description(), 'long'=>$product->get_description()] as $source=>$raw) {
        preg_match_all('/\b(\d{1,2})\s*års?\s*(?:\w+\s+)?garanti(?:en)?\b/iu', plain(str_replace('<',' <',$raw)), $matches);
        $facts[$source] = array_values(array_unique($matches[1]));
    }
    return count(array_unique(array_merge(...array_values($facts))))>1 ? $facts : [];
}

// A translated attribute name can leave several variations matching the same choice.
function ambiguous_variants($product): bool {
    if (!$product->is_type('variable')) return false;
    $seen=[];
    foreach ($product->get_children() as $id) {
        $variation=wc_get_product($id);
        if (!$variation || !$variation->is_type('variation') || $variation->get_status()!=='publish') continue;
        $attributes=$variation->get_variation_attributes();
        ksort($attributes);
        $value=serialize($attributes);
        if (isset($seen[$value])) return true;
        $seen[$value]=true;
    }
    return false;
}

function guaranteed(string $text): bool {
    return (bool)preg_match('/garanti|warrant(?:y|ies)|guarantee|garanter|reklamationsret|reklamasjonsrett/iu',$text);
}

function without_guarantees(string $html): string {
    $html=preg_replace_callback('~<li\b[^>]*>(?:(?!<li\b|</li>).)*</li>~isu',static fn($m)=>guaranteed(plain($m[0]))?'':$m[0],$html);
    return preg_replace('~<(ul|ol)\b[^>]*>\s*</\1>~iu','',$html);
}

function lines(string $value): array {
    return array_values(array_filter(array_map(__NAMESPACE__.'\plain', preg_split('/\R/u',$value)), 'strlen'));
}

function highlights(string $raw, int $max): array {
    preg_match_all('~<li\b[^>]*>(.*?)</li>~isu',$raw,$found);
    $points=[];
    foreach ($found[1] as $entry) {
        $point = plain($entry);
        if ($point==='' || guaranteed($point) || preg_match('/gratis (fragt|frakt)|\d+\s*(?:x|×)\s|^\d+\s*stk|https?:|\[.+\]/iu',$point)
            || !preg_match('/^.{4,145}$/usD',$point)) continue;
        $points[$point]=$point;
        if (count($points)>=$max) break;
    }
    return array_values($points);
}

function name_parts(string $name): array {
    return array_values(array_filter(array_map('trim', explode('|',$name)), 'strlen'));
}

function copy_data($product, array $config): array {
    $style=$config['style'];
    $manual=$config['individual']['text'][$config['lang']]??[];
    $name=plain($product->get_name());
    $parts=name_parts($name);
    $title=$style['heading']==='auto' ? ($parts[0]??$name) : $name;
    $subtitle=$style['heading']==='auto' ? ($parts[1]??'') : '';
    $tags=$style['heading']==='auto' ? array_values(array_filter(array_slice($parts,2),static fn($s)=>!guaranteed($s))) : [];
    $tokens=['{namn}'=>$name,'{modell}'=>$parts[0]??$name,'{sku}'=>$product->get_sku(),'{passform}'=>$parts[1]??''];
    foreach ($manual as $k=>$value) $manual[$k]=strtr($value,$tokens);
    $title=trim($manual['title']??'') ?: $title;
    $subtitle=trim($manual['subtitle']??'') ?: $subtitle;
    $intro=$manual['intro']??'';
    $fit=$manual['fit']??'';
    if (!$fit && $style['compatibility'] && preg_match('~kun bestille et kablet bakkamera~iu',plain($product->get_description()))) {
        $fit=$config['lang']==='nb'?'Velg kun kablet ryggekamera.':'Vælg kun et kablet bakkamera.';
    }
    $max=(int)$style['points'];
    $points=[];
    if ($style['summary']!=='off') {
        $points=array_filter(lines($manual['highlights']??''),static fn($s)=>!guaranteed($s));
        if (!$points && empty($manual['highlights'])) {
            if ($style['summary']==='auto') $points=highlights($product->get_description(),$max);
            if (!$points) $points=highlights($product->get_short_description(),$max);
        }
    }
    $points=array_slice(array_values(array_unique($points)),0,$max);
    $body=$manual['body']??'';
    $extraTitle=$manual['extra_title']??'';
    $extraBody=$manual['extra_body']??'';
    return compact('name','title','subtitle','tags','intro','fit','points','body','extraTitle','extraBody');
}

function description($product, array $copy, array $config): string {
    if ($copy['body']!=='') return wpautop(esc_html($copy['body']));
    $raw=without_guarantees($product->get_description() ?: $product->get_short_description());
    // Reviews are rendered once, outside the editorial copy. Never execute arbitrary pasted shortcodes.
    $raw=preg_replace('~\[(?:wiserrw_[\w-]+|jgm-[\w-]+)[^\]]*\]~iu','',$raw);
    $raw=preg_replace('~<(script|style|iframe)\b[^>]*>.*?</\1>~is','',$raw);
    $raw=preg_replace('~(?:https?://)?(?:www\.)?(?:youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)[\w-]{11}[^\s<"\']*~i','',$raw);
    $allow=[
        'p'=>[], 'em'=>[], 'i'=>[], 'br'=>[], 'ul'=>[], 'ol'=>[], 'li'=>[], 'b'=>[], 'strong'=>[],
        'h2'=>[], 'h3'=>[], 'h4'=>[], 'h5'=>[], 'h6'=>[], 'blockquote'=>[], 'table'=>[], 'tr'=>[],
        'thead'=>[], 'tbody'=>[], 'th'=>['colspan'=>true], 'td'=>['colspan'=>true],
        'a'=>['href'=>true], 'img'=>['alt'=>true,'src'=>true,'width'=>true,'height'=>true,'loading'=>true],
    ];
    $html=wp_kses(wpautop($raw),$allow);
    $html=preg_replace('~<(p|h[2-6]|li)>(?:\s|&nbsp;|<br\s*/?>|</?(?:strong|b|i|em)>|\.)*</\1>~iu','',$html);
    if ($config['style']['smart_links']) $html=old_links($html,$product->get_id(),$config);
    // Preserve the words inside dictionary popovers left by the former translation tool.
    $html=preg_replace('~<a>(.*?)</a>~is','$1',$html);
    if ($config['style']['live_prices']) $html=price_references($html,$config['inline']['201016']??0);
    if ($config['style']['description']==='clean') {
        $html=clean_lists($html);
        $html=preg_replace('~<p>\s*(?:<strong>)?【([^【】<]{2,100})】(?:</strong>)?\s*(?:<br\s*/?>)?~iu','<h3>$1</h3><p>',$html);
        $html=preg_replace('~<p>\s*<strong>([^<]{2,85})</strong>\s*<br\s*/?>~iu','<h3>$1</h3><p>',$html);
        $html=preg_replace('~<p>\s*</p>~iu','',$html);
    }
    return trim($html);
}

function videos($product, array $item): array {
    if ($item['video_mode']==='off') return [];
    if ($item['video_mode']==='replace') return $item['video_ids'];
    $id=$product->get_id();
    $entry=FILMS[$id]??null;
    $ids=[];
    if ($entry && (string)$product->get_sku()===$entry[0] &&
        ($entry[0]!=='' || preg_match('/\b'.preg_quote($entry[1],'/').'\b/i',plain($product->get_name())))) {
        $ids=$entry[2];
    }
    preg_match_all('~(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/|shorts/))([\w-]{11})~i',
        $product->get_description().' '.$product->get_short_description(),$matches);
    return array_slice(array_values(array_unique(array_merge($item['video_ids'],$matches[1],$ids))),0,8);
}

// Qualify only the exact feature names for which the source copy explicitly describes an extra.
const OPTIONAL_SKUS=['DAB+'=>'201016','CarPlay / Android Auto'=>'300010'];

function feature_tags(array $tags,$product,array $config): array {
    if (!$tags || !$config['style']['optional_tags']) return $tags;
    $keys=OPTIONAL_SKUS;
    if (!array_intersect($tags,array_keys($keys))) return $tags;
    $optional=related_skus($product);
    foreach ($tags as $i=>$tag) {
        if (isset($keys[$tag]) && in_array($keys[$tag],$optional,true)) {
            $tags[$i]=$tag.' · '.$config['labels']['optional'];
        }
    }
    return $tags;
}

// Never infer universal compatibility. Restrict automatic suggestions to the named accessory types.
function related_skus($product): array {
    if (has_term('tilbehor','product_cat',$product->get_id())) return [];
    $facts=plain(str_replace('<',' <',$product->get_description()));
    if (!has_term('spillere','product_cat',$product->get_id()) && !preg_match('~bilradioen.{0,70}under tilbehør~iu',$facts)) return [];
    $candidates=[];
    if (preg_match('~(?:ønsker du|hvis du (?:ønsker|vil have)|vil du have).{0,14}CarPlay.{0,74}under tilbehør~iu',$facts)) $candidates[]='300010';
    if (preg_match('~(?:ønsker du|hvis du (?:ønsker|vil have)|vil du have).{0,16}premium.{1,190}under tilbehør~iu',$facts)) $candidates[]='300420';
    if (preg_match('/DAB\+?\s*(?:digitalradio|radio)?\s*\((?:valgfrit|ekstraudstyr|tilvalg|ekstrautstyr|valgfri)/iu',$facts)
        || dab_reference($product->get_description())) $candidates[]='201016';
    if (preg_match('/\b(?:VW|Volkswagen|Skoda|Škoda|Seat)\b/iu',plain($product->get_name()))
        && preg_match('/originalt bakkamera.{0,80}konverteringsadapter/iu',$facts)) $candidates[]='201022';
    if (preg_match('/bakkamera|ryggekamera/iu',$facts) && !preg_match('/(?:ikke|uden|uten)\s+(?:understøttelse (?:af|av) )?(?:bak|rygge)kamera/iu',$facts)) $candidates[]='201014';
    if (preg_match('/front- og bak|frontkamera/iu',$facts) && !preg_match('/dashcam|dashkamera|indbygget frontkamera/iu',plain($product->get_name()).' '.$facts)) $candidates[]='201018';
    if (preg_match('/dæktryk|dekktrykk|tpms/iu',$facts)) $candidates[]='201017';
    if (preg_match('/\bOBD(?: II|2)?\b.{0,54}købes separat under/iu',$facts)) $candidates[]='201020';
    return $candidates;
}

function accessories($product, array $config): array {
    $item=$config['individual'];
    if ($item['source']==='off' || $config['style']['extras']==='off') return [];
    $ids=$item['picked'];
    if ($item['source']==='auto') {
        $ids=array_merge($ids,$product->get_cross_sell_ids());
        foreach (related_skus($product) as $sku) {
            if (!in_array((int)$sku,$config['rules'],true)) continue;
            $id=wc_get_product_id_by_sku($sku);
            if ($id && has_term('tilbehor','product_cat',$id)) $ids[]=$id;
        }
        if ($config['style']['iso_cable'] && mentions_iso_cable($product)) {
            $cable=wc_get_product(ISO_CABLE_ID);
            if (iso_cable($cable)) $ids[]=ISO_CABLE_ID;
        }
    }
    $items=[];
    foreach (array_unique($ids) as $id) {
        if (!$id || $id===$product->get_id() || in_array($id,$item['exclude'],true)) continue;
        $candidate=wc_get_product($id);
        if (!eligible($candidate) || restricted_sale($candidate) || !$candidate->is_visible() || !$candidate->is_purchasable()
            || !$candidate->is_in_stock() || $candidate->is_on_backorder(1)) continue;
        $items[]=$candidate;
        if (count($items)>=(int)$config['style']['limit']) break;
    }
    return $items;
}

function gallery($product): array {
    $ids=array_unique(array_filter(array_merge([$product->get_image_id()],$product->get_gallery_image_ids())));
    $images=[];
    foreach ($ids as $id) {
        $source=wp_get_attachment_image_src($id,'large');
        if (!$source) continue;
        $images[]=[
            'attachment'=>(int)$id, 'src'=>$source[0], 'width'=>(int)$source[1] ?: 800, 'height'=>(int)$source[2] ?: 800,
            'srcset'=>wp_get_attachment_image_srcset($id,'large') ?: '',
            'thumb'=>wp_get_attachment_image_url($id,'woocommerce_gallery_thumbnail') ?: $source[0],
            'full'=>wp_get_attachment_image_url($id,'full') ?: $source[0],
            'alt'=>plain(get_post_meta($id,'_wp_attachment_image_alt',true)) ?: plain($product->get_name()),
        ];
    }
    if (!$images) {
        $url=wc_placeholder_img_src();
        $images[]=['src'=>$url,'thumb'=>$url,'full'=>$url,'alt'=>plain($product->get_name()),'width'=>800,'height'=>800];
    }
    return $images;
}
