<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

// Only inspect known theme and widget containers. Keep unrelated HTML byte-for-byte, including JSON-LD.
function div_fragment(string $html, string $marker): string {
    $pos=strpos($html,$marker);
    if ($pos===false) return '';
    $start=strrpos(substr($html,0,$pos+4),'<div');
    if ($start===false) return '';
    $depth=0;
    $offset=$start;
    while (preg_match('~</?div\b[^>]*>~i',$html,$match,PREG_OFFSET_CAPTURE,$offset)) {
        [$tag,$at]=$match[0];
        $depth+=$tag[1]==='/'?-1:1;
        $offset=$at+strlen($tag);
        if ($depth===0) return substr($html,$start,$offset-$start);
    }
    return '';
}

// Wiser's generated HTML uses either kind of quotes and inserts data attributes before its classes.
function review_widget(string $html, string $class): string {
    if (!preg_match_all('~<div\b[^>]*?\sclass\s*=\s*(["\'])([^"\']*\bwsr_[\w-]+\b[^"\']*)\1[^>]*>~i',$html,$matches,PREG_SET_ORDER)) return '';
    foreach ($matches as $tag) {
        $classes=preg_split('/\s+/',trim($tag[2]));
        if (in_array($class,$classes,true) && in_array('wiser_review',$classes,true)) return div_fragment($html,$tag[0]);
    }
    return '';
}

function cart_button_label(string $form,string $label): string {
    return preg_replace_callback('~(<button\b[^>]*class="[^"]*\bsingle_add_to_cart_button\b[^"]*"[^>]*>).*?(</button>)~s',
        static fn($m)=>$m[1].esc_html($label).$m[2],$form,1);
}

function native_form(string $form, $product, array $config, bool $preview): string {
    $nb=$config['lang']==='nb';
    if (!$product->is_in_stock()) {
        if ($config['style']['stock'] && !$product->is_type('variable')) return '';
        return '<p class="azp-option-hint">'.($nb?'Varen er utsolgt.':'Varen er udsolgt.').'</p>';
    }
    $label=$nb?'Antall':'Antal';
    $form=preg_replace('~<div class="wrap-2 trustbadge">.*?</div>~s','',$form);
    $form=preg_replace('~(<label [^>]*class="variations-label"[^>]*>).*?(</label>)~s','$1'.$label.'$2',$form);
    $form=str_replace('This product is out of stock.',$nb?'Varen er utsolgt.':'Varen er udsolgt.',$form);
    $form=cart_button_label($form,$config['labels']['cart']);
    $html=new \WP_HTML_Tag_Processor($form);
    $quantityId='azp-quantity-'.$product->get_id();
    while ($html->next_tag()) {
        if ($html->get_tag()==='LABEL' && $html->has_class('variations-label')) $html->set_attribute('for',$quantityId);
        if ($html->get_tag()==='INPUT' && $html->get_attribute('name')==='quantity') {
            $html->set_attribute('id',$quantityId);
            if (quantity_example($product,$config,$preview)) $html->set_attribute('value','2');
            $html->set_attribute('min',(string)max(1,(float)$html->get_attribute('min'),$product->get_min_purchase_quantity()));
            if ($product->is_sold_individually()) {
                $html->set_attribute('max','1');
                $html->set_attribute('readonly',true);
            } elseif ($html->get_attribute('type')==='number') {
                $html->set_attribute('required',true);
                $max=$product->get_max_purchase_quantity();
                $existing=(float)$html->get_attribute('max');
                if ($product->is_type('simple') && $max>0 && (!$existing || $max<$existing)) {
                    $html->set_attribute('max',(string)$max);
                }
            }
        }
        if ($html->get_tag()==='FORM' && $html->has_class('w-commerce-commerceaddtocartform')) {
            $html->set_attribute('id','azp-form-'.$product->get_id());
            if (!$preview && $config['style']['buttons']==='fast') {
                $html->set_attribute('data-azp-fast',wp_create_nonce('azp-fast-'.$product->get_id()));
            }
        }
    }
    $form=$html->get_updated_html();
    try { return adapt_fields($form,$product,$config); }
    catch (\Throwable $e) { return $form; }
}

function adapt(string $html, $product, array $config, bool $preview): string {
    $first='<div class="product-hero">';
    $last='<div class="section-more-product">';
    $begin=strpos($html,$first);
    $end=strpos($html,$last);
    if ($begin===false || $end===false || $end<=$begin || substr_count($html,$first)!==1 || substr_count($html,$last)!==1) {
        if ($preview) wp_send_json_error('Temats produktmall har ändrats. Originalet används.',409);
        return $html;
    }
    $source=substr($html,$begin,$end-$begin);
    if ($config['layout']==='original') {
        if ($preview) preview_response($source,$config);
        return $html;
    }
    $form=div_fragment($source,'<div class="wrap-2 add-to-cart">');
    if ($form==='' || ($product->is_purchasable() && $product->is_in_stock()
        && !str_contains($form,'single_add_to_cart_button') && !str_contains($form,'w-commerce-commerceaddtocartoutofstock'))) {
        if ($preview) wp_send_json_error('Köpformuläret kunde inte verifieras. Originalet används.',409);
        return $html;
    }

    $carousel=review_widget($source,'wsr_carousel_product');
    $rating=review_widget($source,'wsr_rating');
    $reviews=review_widget($source,'wsr_main');
    $form=native_form(str_replace([$carousel,$reviews,$rating],'',$form),$product,$config,$preview);
    // Older catalog entries still refer to Judge.me. Use the store's current review widget for those too.
    if (!$reviews && $config['style']['reviews']!=='off' && shortcode_exists('wiserrw_product_review')) {
        $reviews=review_widget(do_shortcode('[wiserrw_product_review id="'.(int)$product->get_id().'"]'),'wsr_main');
    }
    $fragments=compact('form','carousel','rating','reviews');
    $level=ob_get_level();
    try {
        ob_start();
        render_page($product,$config,$fragments,$preview);
        $page=ob_get_clean();
    } catch (\Throwable $e) {
        while (ob_get_level()>$level) ob_end_clean();
        if ($preview) wp_send_json_error('Kunde inte visa produkten. Originalmallen används.',500);
        return $html;
    }
    if ($preview) preview_response($page,$config);
    $after=substr($html,$end);
    if (!$config['style']['related'] || $config['style']['lazy_related']) {
        $related=div_fragment($after,$last);
        if ($related!=='') {
            $after=substr($after,strlen($related));
            if ($config['style']['related']) {
                // Only change the theme's below-the-fold product cards, never the main image or site header.
                $cards=new \WP_HTML_Tag_Processor($related);
                while ($cards->next_tag('IMG')) {
                    if ($cards->get_attribute('udy-el')!=='wc-featured-image-card') continue;
                    $cards->set_attribute('loading','lazy');
                    $cards->set_attribute('decoding','async');
                    $cards->set_attribute('fetchpriority','low');
                }
                $after=$cards->get_updated_html().$after;
            }
        }
    }
    return substr($html,0,$begin).$page.$after;
}

// A sandboxed product-only document: no analytics, cart submissions, third-party scripts or checkout links.
function preview_response(string $page, array $config): void {
    foreach (['wsr_rating'=>'Betyg','wsr_carousel_product'=>'Utvalt kundomdöme','wsr_main'=>'Kundomdömen'] as $class=>$label) {
        $widget=review_widget($page,$class);
        if ($widget!=='') $page=str_replace($widget,'<span class="azp-example">'.esc_html($label).' · Visas i butiken</span>',$page);
    }
    $page=preg_replace('~<(script|iframe|object|style|video|audio)\b[^>]*>.*?</\1>~is','',$page);
    $safe=new \WP_HTML_Tag_Processor($page);
    while ($safe->next_tag()) {
        foreach ($safe->get_attribute_names_with_prefix('on')??[] as $name) $safe->remove_attribute($name);
        foreach (['action','formaction','href','target','data-azp-fast','srcdoc','autofocus'] as $name) $safe->remove_attribute($name);
    }
    $css='';
    foreach (['normalize','components','azom-no-woocommerce'] as $file) {
        $css.='<link rel="stylesheet" href="'.esc_url(get_stylesheet_directory_uri().'/css/'.$file.'.css').'">';
    }
    $css.='<link rel="stylesheet" href="'.esc_url(plugins_url('assets/product.css',FILE).'?ver='.VERSION).'">';
    $site=esc_url_raw(home_url('/'));
    $policy="default-src 'none'; script-src 'none'; img-src $site data: https:; style-src $site https: 'unsafe-inline'; font-src $site https: data:; form-action 'none'; base-uri 'none'";
    $extra='body{margin:0}.product-hero{margin-top:0!important;padding-top:15px!important}.azp{margin-top:0!important} .azp-sticky{display:none!important}.azp .azp-gallery{top:12px!important}.azp-example{font-size:12px;padding:4px 8px;color:#516274;background:#f4f6f7;border:1px dashed #b6c1cb;border-radius:4px;display:inline-block}';
    if ($config['layout']==='original') {
        $extra.='.w-slider-mask>.w-slide:not(:first-child),.w-tab-pane:not(:first-child),.faq01-comment.tilbehor{display:none!important}.w-tab-pane:first-child{display:block!important}.azp-preview .single_add_to_cart_button,.azp-preview .product-hero [data-w-id]{opacity:1!important;transform:none!important}.azp-preview .single_add_to_cart_button{display:block!important;color:white!important;background-color:#65a042!important}';
    }
    $markup=$safe->get_updated_html();
    $example='';
    if (!empty($config['scene'])) {
        $scene=$config['scene'];
        $example='Exemplet saknas för den här produkten eller layouten.';
        if ($config['layout']==='original') {
            $example='Original använder temats produktsida. Välj Fokus, Paket eller Studio för att prova det här exemplet.';
        } elseif ($scene==='description') {
            $example='Välj en produkt med beskrivning eller specifikationer och kontrollera att de visas i layouten.';
            if (preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)
                && preg_match('~<section id="azp-description"[^>]*>.*?</section>~s',$markup,$section)) {
                $markup=$opening[0].'<div class="azp-wrap">'.$section[0].'</div></article>';
                $example='Produktbeskrivningen visas i vald skärmbredd. Butikens extra ingress och länkar kan tillkomma på produktsidan.';
            }
        } elseif ($scene==='gallery') {
            $example='Slå på bildförstoring och förstoring upp till 3 gånger under Galleri och innehåll.';
            if (preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)
                && preg_match('~<dialog class="azp-dialog azp-viewer".*?</dialog>~s',$markup,$viewer)) {
                $markup=$opening[0].$viewer[0].'</article>';
                $extra.='.azp-preview .azp-viewer[open]{position:fixed;inset:0;box-shadow:0 0 0 200vmax #1723378f}';
                $example='Första bilden i bildvisaren. I butiken kan kunden förstora och flytta bilden.';
            }
        } elseif ($scene==='inline') {
            $example='Välj en spelare med DAB+ som tillval, exempelvis MX4. Aktivera tillval i texten, snabbvy och köp tillsammans.';
            if (str_contains($markup,'class="azp-inline"') && preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)) {
                $chips=preg_match('~<ul class="azp-tags".*?</ul>~s',$markup,$tags)?$tags[0]:'';
                $price=preg_match('~<a\b[^>]*class="azp-inline"[^>]*aria-label="DAB\+[^"]*"[^>]*>.*?</a>~s',$markup,$link)?
                    '<p class="azp-copy-body">DAB+ · '.$link[0].'</p>':'';
                $markup=$opening[0].'<div class="azp-wrap"><div class="azp-summary">'.$price.$chips.'</div></div></article>';
                $example='Genvägar från texten. I butiken öppnas tillbehörets snabbvy med möjlighet att välja eller ta bort det.';
            }
        } elseif ($scene==='filter') {
            $example='Aktivera filtret och välj en produkt med minst fem synliga tillbehör från två grupper, till exempel MX4.';
            if (str_contains($markup,'class="azp-filters"') && preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)
                && preg_match('~<section id="azp-extras".*?</section>~s',$markup,$section)) {
                $markup=$opening[0].'<div class="azp-wrap">'.$section[0].'</div></article>';
                $example='Exempel med en grupp vald. Kunden ser alla tillbehör från början och behåller sina val vid filtrering.';
            }
        } elseif ($scene==='added' && str_contains($markup,'class="azp-success"')) {
            $example='Exempel med en produkt. I butiken visas bekräftelsen efter att WooCommerce har lagt till varan.';
        } elseif ($scene==='quantity' || $scene==='saved') {
            $saved=$scene==='saved';
            $example=$saved?'Välj en köpbar vara med sökbar modellista. Aktivera snabbvyn och genvägen från Bilfinder.':
                'Välj en enkel produkt som går att köpa i två exemplar och slå på totalsumman i en ny layout.';
            if (str_contains($markup,$saved?'class="azp-saved-example"':'class="azp-quantity-total"') && preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)) {
                $buy=div_fragment($markup,'<div class="azp-buy"');
                if ($buy!=='') {
                    $markup=$opening[0].'<div class="azp-wrap"><div class="azp-summary">'.$buy.'</div></div></article>';
                    $example=$saved?'Exempel på genvägen. Bilfinder visar kundens bil och eventuella varningar i butiken.':
                        'Exempel med två exemplar. Kunden väljer antal själv.';
                }
            }
        } elseif ($scene==='bundle' && str_contains($markup,'id="azp-combination" tabindex="-1" data-format=')
            && preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)) {
            $receipt=div_fragment($markup,'<div class="azp-together"');
            if ($receipt!=='') {
                $buy=div_fragment($markup,'<div class="azp-buy"');
                $markup=$opening[0].'<div class="azp-wrap"><div class="azp-summary">'.$buy.$receipt.'</div></div></article>';
                $example='Köpknappen och delpriserna efter ett tillval. Kunden börjar utan förval.';
            }
        } elseif ($scene==='cameras' && str_contains($markup,'class="azp-camera-hint" role="presentation">')
            && preg_match('~<article id="azp-product"[^>]*>~',$markup,$opening)
            && preg_match('~<section id="azp-extras".*?</section>~s',$markup,$section)) {
            $markup=$opening[0].'<div class="azp-wrap">'.$section[0].'</div></article>';
            $example='Utdrag med de två kameravalen. Rådet visas när kunden har valt båda. Inget väljs automatiskt.';
        } elseif ($scene==='picker' && !str_contains($markup,'class="azp-picker"')) {
            $example='Välj till exempel DNX för Avensis eller KLG. Slå på produktval, delpriser och snabbvy för val. För enkla vallistor behövs också knappar för färg och modell.';
        } elseif (str_contains($markup,' azp-sheet-example"')) {
            $example=match($scene){
                'fit'=>'Bilmodeller i snabbvy','terms'=>'Frågor från butikens villkorssida',
                'review'=>'Kunden väljer tillbehör själv och kan ångra den senaste borttagningen.',
                'picker'=>'Exempel före val. Knapparna följer butikens alternativ och lagerstatus. Kunden måste trycka på köpknappen separat.',
                default=>'Exempel på tillbehör',
            };
            $extra.='.azp-sheet-example{display:flex!important;position:fixed;inset:0;z-index:1000;margin:auto!important;height:fit-content;box-shadow:0 0 0 200vmax #1723378f!important}';
        } elseif (in_array($scene,['bundle','review','cameras'],true) && str_contains($markup,'name="variation_id"')) {
            $example='Välj en enkel produkt för prisexemplet. Variantpriser räknas vid kundens val.';
        } elseif ($scene==='review' || $scene==='cameras') {
            $enabled=$config['style'];
            $example=match(true) {
                $enabled['extras']==='off'=>'Tillbehör är dolda. Välj lista eller rutnät under Köp och tillbehör.',
                $enabled['add']!=='bundle'=>'Aktivera Välj och köp tillsammans under Köp och tillbehör.',
                $scene==='cameras' && !$enabled['camera_check']=>'Slå på påminnelsen för backkamera och adapter under Tillbehör och köpöversikt.',
                $scene==='cameras'=>'Välj en enkel produkt med både adapter och backkamera, till exempel MX4. Kontrollera att båda ryms i listan.',
                !$enabled['breakdown']=>'Slå på visning av delpriser under Tillbehör och köpöversikt.',
                !$enabled['review_sheet']=>'Slå på snabbvyn för val under Tillbehör och köpöversikt.',
                default=>'Välj en enkel produkt med minst ett valbart tillbehör, till exempel MX4.',
            };
        }
    }
    if ($config['layout']!=='original' && $config['style']['steps']) {
        $markup=preg_replace('~(<input\b(?=[^>]+type="number")(?=[^>]+name="quantity")(?![^>]*readonly)[^>]*>)~i',
            '<div class="azp-qty"><button type="button">−</button>$1<button type="button">+</button></div>',$markup,1);
    }
    $sticky=empty($config['scene']) && str_contains($markup,'class="azp-sticky ')?$config['style']['sticky']:'off';
    if ($sticky!=='off' && ($_POST['azp_bar']??'')==='yes') {
        $extra.='.azp-preview .azp .azp-sticky[hidden]{display:flex!important}@media(max-width:900px){.azp-preview .azp .azp-sticky[hidden]{display:grid!important}}';
        if ($config['style']['mobile_direct']) {
            $extra.='@media(max-width:900px){.azp-preview .azp .azp-sticky a[data-selection]{display:none!important}.azp-preview .azp .azp-sticky .azp-dock-buy[hidden]{display:flex!important}.azp-preview .azp .azp-sticky .azp-dock-title[hidden]{display:block!important}}';
        }
    } elseif (empty($config['scene']) && $config['layout']!=='original' && ($_POST['azp_device']??'')==='yes') {
        // The sandbox omits the live header. Reserve its measured height for a meaningful first-screen comparison.
        $extra.='@media(max-width:900px){.azp-preview .azp-wrap:before{content:"Meny och brödsmulor · ungefärlig höjd";display:grid;place-items:center;background:linear-gradient(#e9edf0 0 127px,transparent 127px);color:#4b606f;font:12px system-ui;height:187px}}'
            .'@media(max-width:520px){.azp-preview .azp-wrap:before{height:177px}.azp-preview .azp-wrap:has(.azp-mobile-buy):before{height:183px}}'
            .'@media(max-width:520px) and (max-height:690px){.azp-preview .azp-wrap:has(.azp-mobile-buy):before{height:173px}}';
    }
    $doc='<!doctype html><html lang="'.esc_attr($config['lang']).'"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="'.esc_attr($policy).'">'.$css.'<style>'.$extra.'</style></head><body class="single-product woocommerce azp-preview">'.$markup.'</body></html>';
    $omitted=[];
    $manual=$config['individual']['text'][$config['lang']]['highlights']??'';
    foreach (preg_split('/\R/u',$manual) as $index=>$point) {
        if (guaranteed(plain($point))) $omitted[]=$index+1;
    }
    // Keep literal HTML tags away from page-wide filters that inject scripts after <head>.
    wp_send_json_success(['html'=>$doc,'layout'=>LAYOUTS[$config['layout']],'origin'=>$config['origin'],
        'sticky'=>$sticky,'omitted'=>$omitted,'example'=>$example],null,JSON_HEX_TAG);
}
