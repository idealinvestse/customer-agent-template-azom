<?php
/** Offline checks for the Danish WC/AIOSEO integration. No database or network required. */
use AzomDK\Search as S;
define('ABSPATH', __DIR__ . '/');
define('WP_PLUGIN_DIR', dirname(__DIR__, 2) . '/wordpress-plugin');
final class WP_Post {
    public $post_type = 'product', $post_password = '', $post_status = 'publish', $post_content = '', $post_excerpt = '', $post_name = '';
    public function __construct(public int $ID, public string $post_title) {}
}
final class WP_Term {
    public function __construct(public int $term_id, public string $description = '', public string $name = 'Mærke') {}
}
final class WP_Query {
    public int $found_posts=0, $max_num_pages=0;
    public function __construct(public array $args) {}
    public function get($name) {return $this->args[$name] ?? '';}
    public function set($name,$value) {$this->args[$name] = $value;}
    public function is_singular() {return !empty($this->args['singular']);}
    public function is_tax($type, $term = '') {return false;}
    public function is_preview() {return false;}
    public function is_main_query() {return empty($this->args['secondary']);}
    public function is_search() {return true;}
    public function is_feed() {return false;}
    public function is_post_type_archive($type = '') {return false;}
}
$wpdb = new class {
    public string $posts = 'wp_posts';
    public function prepare($sql,...$params) {return sprintf($sql,...$params);}
    public function get_col($sql) {return [99990];}
    public function get_var($sql) {return false;}
};
function home_url($path=''){return 'https://azom.dk'.$path;}
function wp_parse_url($url,$part){return parse_url($url,$part);}
function wc_get_page_id($key){return ['shop'=>3925,'checkout'=>3919,'cart'=>3928,'myaccount'=>3929][$key] ?? -1;}
function wc_get_page_permalink($key){return home_url('/shop/');}
function wc_get_product_visibility_term_ids(){return ['exclude-from-search'=>27];}
function wc_get_product_id_by_sku($sku){return array_search($sku,$GLOBALS['skus']??[],true) ?: 0;}
function wc_get_product($id){return new WC_Product($id,12,$id===83002?83001:0);}
function get_template(){return 'azom-no-woocommerce-26-1-5';}
function add_filter($hook,$callback,...$args){$GLOBALS['test_filters'][$hook][]=$callback;}
function wp_parse_id_list($ids){return array_values(array_unique(array_map('intval',(array)$ids)));}
function current_user_can($permission,...$args){return in_array($permission,$GLOBALS['caps']??[],true);}
function get_post_status($id){return 'publish';}
function wp_get_attachment_url($id){return $id === 89 ? '/thumbnail_pastedImage.png' : '/part.jpg';}
class WC_Product {
    public function __construct(private int $id,private int $img=12,private int $parent=0){}
    public function get_id(){return $this->id;}
    public function get_parent_id(){return $this->parent;}
    public function get_image_id(){return $this->img;}
    public function get_sku(){return $GLOBALS['skus'][$this->id]??'';}
    public function get_catalog_visibility(){return $this->id===83003?'catalog':'visible';}
}
function get_post($id){return $id === 6717 ? new WP_Post($id,'SALGSSTOP') : ($GLOBALS['test_posts'][$id] ?? null);}
function get_post_meta($id,$key,$single=false){
    return $id === 4629 && $key==='_wp_old_slug' && !$single ? ['golf-vw%e2%80%b3'] : ($single?'':[]);
}
function wp_doing_ajax(){return false;}
function is_admin(){return false;}
function wp_doing_cron(){return false;}
function wp_is_json_request(){return false;}
function is_wp_error($obj){return false;}
function wp_strip_all_tags($s){return strip_tags($s);}
function strip_shortcodes($s){return $s;}
function apply_filters($key,$value){return $GLOBALS['filters'][$key]??$value;}
function get_term($id,$tax){return new WP_Term($id,$id === 260 ? 'Redaktionel tekst' : '');}
function get_term_link($id,$tax=null){return home_url('/product-category/'.(int)$id.'/');}
function get_the_terms($id,$tax){return [];}
function get_the_post_thumbnail_url($id,$size){return home_url('/wp-content/uploads/item.jpg');}
function get_option($opt){return $opt === 'page_for_posts' ? 3925 : '1';}
function get_permalink($id){return home_url('/produkt/test/');}
function get_pagenum_link($page,$escape=true){return home_url('/shop/'.($page===1?'':"page/$page/")).($GLOBALS['test_query']??'');}
function untrailingslashit($url){return rtrim($url,'/');}
function trailingslashit($url){return rtrim($url,'/').'/';}
function user_trailingslashit($url,$type){return trailingslashit($url);}
function get_queried_object(){return $GLOBALS['obj'];}
function get_queried_object_id(){return get_queried_object()->ID;}
function get_query_var($name){return $name==='s'?($GLOBALS['test_term']??''):$GLOBALS['paged'];}
function is_singular($type=''){return !$GLOBALS['shop'];}
function is_shop(){return $GLOBALS['shop'];}
function is_tax($what){return false;}
function is_category($id){return false;}
function is_post_type_archive($what){return false;}
function is_front_page(){return !empty($GLOBALS['test_front']);}
function is_author(){return false;}
function is_attachment(){return false;}
function is_page($id=null){return isset($GLOBALS['test_page']) && $GLOBALS['test_page']===$id;}
function is_date(){return false;}
function is_search(){return isset($GLOBALS['test_term']);}
function is_cart(){return false;}
function is_checkout(){return false;}
function is_account_page(){return false;}
function wp_get_environment_type(){return $GLOBALS['env'];}
function aioseo() {
    return (object)['options'=>(object)['searchAppearance'=>(object)['advanced'=>(object)['globalRobotsMeta'=>(object)['default'=>true]]]],
        'helpers'=>new class {public function isSearchEnginesDiscouraged(){return false;}}];
}
function esc_attr($value){return htmlspecialchars($value,ENT_QUOTES);}
function esc_html($value){return htmlspecialchars($value,ENT_QUOTES);}
function esc_url($value){return htmlspecialchars($value,ENT_QUOTES);}
function plugins_url($path){return home_url('/wp-content/plugins/'.$path);}
function check_condition($ok,$msg){if(!$ok){throw new RuntimeException($msg);}}
function did_action($name){return 0;}
function add_action(...$args){}
require WP_PLUGIN_DIR.'/azom-dk-seo/azom-dk-seo.php';
$_SERVER['REQUEST_METHOD']='GET';
$_GET=[];
$case=$argv[1]??'product';
$env='production';
$shop=$case==='shop';
$paged=$shop?3:1;
$wp_rewrite=(object)['pagination_base'=>'page'];
$obj=new WP_Post($case==='payment'?S\ORDER_PAGES[0]:4629,'<strong>Q AZOM</strong> NY | Ny model');
$defs=['noindex'=>'noindex','nofollow'=>'nofollow','max-image-preview'=>'max-image-preview:large'];
if($case==='pagination'){
    $html='<div class="w-pagination-wrapper wrap-1 pagination">previous/next</div>';
    $nav=S\numbered_pages($html,3,9,false);
    check_condition(substr_count($nav,'aria-label="Side ')===8 && str_contains($nav,'aria-current="page">3</span>'),'all direct pages');
    check_condition(str_contains($nav,'/shop/" aria-label="Side 1"') && !str_contains($nav,'/page/1/'),'canonical first archive');
    check_condition(str_contains($nav,'/shop/page/9/"') && str_contains($nav,$html),'preserve theme controls');
    check_condition(S\numbered_pages($nav,3,9,false)===$nav && S\numbered_pages($html,1,1,false)===$html,'once for real pagination');
    check_condition(S\numbered_pages($html,1,9,true)===$html,'respect excluded archives');
    $large=S\numbered_pages($html,505,999,false);
    check_condition(substr_count($large,'<a href=')===6 && str_contains($large,'/shop/page/999/'),'bound large sequences');
    $_GET=['orderby'=>'popularity'];
    check_condition(S\numbered_pages($html,1,9,false)===$html,'no forced sort loss');
    $_GET=['utm_source'=>'chatgpt.com'];
    $test_query='?utm_source=chatgpt.com';
    $nav=S\numbered_pages($html,1,9,false);
    check_condition(str_contains($nav,'/shop/page/2/')&&!str_contains($nav,'utm_source'),'preserve pages without re-tagging visits');
    $test_query='?s=Golf+7&post_type=product&utm_source=chatgpt.com&ref=private&orderby=price';
    check_condition(S\page_href(2,true)===home_url('/shop/page/2/?s=Golf+7&post_type=product&orderby=price'),'preserve search and sort only');
    $test_query='?s=DAB%2B&post_type&ref=external';
    check_condition(S\page_href(2,true)===home_url('/shop/page/2/?s=DAB%2B'),'discard empty post type, preserve encoded plus sign');
} elseif($case==='catalog-search'){
    $skus=[83001=>'ABC-001',83002=>'ABC-001-B',83003=>'ABC-002',99990=>'ABC-003',6717=>'ABC-004'];
    check_condition(S\sku_product('ABC-001')===83001 && S\sku_product('ABC-001-B')===83001,'exact variant and parent SKU');
    foreach(['ABC-002','ABC-003','ABC-004','ABC','ABC-00','ABC 001'] as $term){
        check_condition(S\sku_product($term)===0,'reject hidden, private, retired and incomplete SKUs');
    }
    $test_term='ABC-001-B';
    $q=new WP_Query(['s'=>$test_term,'post__in'=>[83001,83002]]);
    S\public_lists($q);
    check_condition($q->get('post_type')==='product' && $q->get('post__in')===[83001] && $q->get('post_status')==='publish','storefront-only results');
    check_condition($q->get('tax_query')[0]['terms']===[27],'honor Woo visibility');
    $filter=$test_filters['posts_search'][0];
    check_condition(str_contains($filter('text',$q),'ID = 83001') && $filter('text',new WP_Query([]))==='text','limit replacement to this query');
    $q=new WP_Query(['s'=>$test_term,'post__in'=>[83003]]);
    S\public_lists($q);
    check_condition($q->get('post__in')===[0],'do not expand another filter');
    $q=new WP_Query(['s'=>'Golf','secondary'=>true]);
    S\public_lists($q);
    check_condition($q->get('post_type')==='','leave secondary query types intact');
    $q=new WP_Query(['s'=>'Golf']);
    $q->found_posts=11;
    $q->max_num_pages=2;
    $test_query='?s=Golf';
    $test_term='Golf & "stationcar"';
    $hero='<div class="category-hero search"><div class="archive-top-wrapper-1"><h1>virksomhed</h1></div></div>';
    $body='<div class="section-20"><p>Product</p></div><div class="tag">banner</div>';
    $out=S\search_markup($hero.$body,$q);
    check_condition(substr_count($out,'<h1>')===1 && str_contains($out,'Golf &amp; &quot;stationcar&quot;')&&!str_contains($out,'virksomhed'),'search phrase escaped, one heading');
    check_condition(str_contains($out,'11 produkter fundet')&&str_contains($out,'/shop/page/2/?s=Golf')&&str_contains($out,'Product'),'count, nav and existing cards');
    check_condition(S\search_markup($out,$q)===$out && S\search_markup($body,$q)===$body,'preserve other templates and new markup');
    check_condition(S\canonical(home_url('/shop/'))==='' && S\graph([['@type'=>'Product']])===[],'no misleading search URL or product schema');
    check_condition(str_contains(S\result_header('Volvo XC60',0),'vare=6717#montering')&&str_contains(S\result_header('Ukendt',0),'Spørg kundeservice'),'help for discontinued or unmatched models');
} elseif($case==='empty-search'){
    $test_term='';
    $q=new WP_Query(['s'=>'']);
    S\public_lists($q);
    check_condition($q->get('post_type')==='product' && in_array(6717,$q->get('post__not_in'),true),'empty search uses the same public products');
    check_condition(S\title('x')==='Søg i butikken | AZOM Danmark','no fabricated search text');
    $test_term='missing';
    $hero='<div class="category-hero search"><div class="archive-top-wrapper-1">Old</div></div>';
    $empty='<div class="w-dyn-empty"><div>Der blev ikke fundet nogen varer.</div></div>';
    $body='<div class="section-20"><div class="w-dyn-list">'.$empty.'</div></div><div class="tag">banner</div>';
    $out=S\search_markup($hero.$body,$q);
    check_condition(str_contains($out,'Ingen produkter fundet') && !str_contains($out,'w-dyn-empty') && !str_contains($out,'section-20'),'one no results message');
    $extra=S\search_markup($hero.str_replace($empty,'<p>Custom</p>'.$empty,$body),$q);
    check_condition(str_contains($extra,'Custom') && str_contains($extra,'banner'),'custom content survives');
} elseif($case==='recovery'){
    $button='<input type="submit" value="OK" class="button-azom create-new-pw w-button">';
    $keep='<input type="hidden" name="security" value="test"><input type="hidden" name="test" value="123">';
    $input='<input id="captcha_code" name="captcha_code" size="15" type="text" />';
    $markup=$button.$keep.'<p class="lost-form-captcha"><label><b>Captcha </b><span class="required">*</span></label>'
        .'<div style="clear:both;"></div><div style="clear:both;"></div><img src="local" width="100">'
        .'<label>Type the text displayed above:</label>'.$input.'</p>';
    $fixed=S\recovery_form($markup);
    check_condition(str_starts_with($fixed,$keep) && str_ends_with($fixed,$button) && substr_count($fixed,$input)===1,'preserve all fields and move submit after CAPTCHA');
    check_condition(str_contains($fixed,'for="captcha_code"') && str_contains($fixed,'src="local"'),'label and original image');
    check_condition(S\recovery_form($fixed)===$fixed && S\recovery_form($button.$keep)===$button.$keep,'other forms unchanged');
} elseif($case==='product-edit'){
    $obj=new WP_Post(3376,'Ny bilradio | Ny generation');
    $test_posts=[3376=>$obj];
    $sample='<h1 class="azp-title">Ny bilradio</h1><p class="azp-sub">Ny generation</p>'
        .'<div id="azp-description"><div class="azp-copy-body">Beskrivelse</div></div>';
    $out=S\product_markup($sample,3376);
    check_condition(str_contains($out,'/instruktioner/?vare=3376#montering') && str_contains($out,'Beskrivelse'),'editing a title keeps installation help');
    check_condition(!str_contains($out,'MT8127') && !str_contains($out,'azdk-product-intro"><p>'),'do not show specs and introduction for the older model');
} elseif($case==='help'){
    $answer='<p class="faq01_paragraph">Original <strong>text</strong> and <a href="/contact/">help</a>.</p>';
    $old='<div data-w-id="a1-2" class="faq01_click_wrap"><div class="faq01_block"><h3 class="faq01_h6">Hvilke vekselkurser bruger du?</h3><img src="plus.svg" class="faq01_icon"></div><div style="height:0px" class="faq01-comment">'.$answer.'</div></div>';
    $updated=S\terms_disclosures($old);
    check_condition(str_contains($updated,'<details')&&str_contains($updated,'betalingsmetoder')&&str_contains($updated,$answer),'native disclosure, matching title and original answer');
    check_condition(S\terms_disclosures($updated)===$updated && S\terms_disclosures($answer)===$answer,'preserve changed help content');
    $delivery=S\terms_disclosures(str_replace('Hvilke vekselkurser bruger du?','Hvilke forsendelsesmetoder tilbyder du?',$old));
    check_condition(str_contains($delivery,'id="leveringsvilkaar"') && str_contains($delivery,$answer),'direct link and original delivery terms');
    $test_page=3923;
    $support=S\storefront_copy('<p>Vælg emne nedenfor — vi svarer typisk inden for 24 timer.</p><span>Svar inden for 24 timer</span>'
        .'<div class="azc-faq-answer">Vi tilbyder gratis fragt på alle bestillinger. Tracking</div>');
    check_condition(substr_count($support,'24 timer')===1 && str_contains($support,'/terms-of-use/#leveringsvilkaar') && str_contains($support,'Tracking'),'one response estimate and shipping conditions');
    check_condition(str_contains($support,'uden minimumskøb eller fragttillæg') && !str_contains($support,'fjerntliggende'),'delivery has no threshold or remote fee');
    $test_page=3926;
    $terms=S\storefront_copy('Vi tilbyder altid alle vores kunder gratis hjemmelevering til en værdi af ca. 299 kr.'
        .' Hvis du bor i et såkaldt "Remote Area"-område, kan der i sjældne tilfælde blive lagt et tillæg på 99 kr. til leveringsprisen ved betaling.'
        .' Du kan betale med Klarna eller med VISA, Mastercard, American Express eller Discover via betalingsløsningen Stripe, som Azom.dk primært bruger til kortbetalinger. Flere vilkår.');
    check_condition(str_contains($terms,'gratis hjemmelevering i hele Danmark') && str_contains($terms,'i kassen') &&
        !preg_match('/99 kr|Remote Area|Klarna|Stripe/',$terms) && str_ends_with($terms,'Flere vilkår.'),'approved terms and no invented gateway');
    check_condition(S\storefront_copy($terms)===$terms,'idempotent Danish terms');
    $GLOBALS['test_front']=true;
    check_condition(S\storefront_copy('Gratis fragt med hjemmelevering i hele Europa.')==='Gratis hjemmelevering i hele Danmark.','no unsupported European rate');
    unset($GLOBALS['test_front']);
    $form='<form udesly-wp-ajax="register"><input name="Terms"><input type="submit" name="wp-submit"><input name="security"></form>';
    $policy=home_url('/ny-privatliv/');
    $note='<p>Se <a href="'.$policy.'">personoplysninger</a>.</p>';
    $changed=S\registration_privacy($form,$policy,$note);
    check_condition(str_contains($changed,$note) && strpos($changed,$note)<strpos($changed,'type="submit"'),'inline registration policy');
    check_condition(str_replace('<div class="woocommerce-privacy-policy-text">'.$note.'</div>','',$changed)===$form,'preserve all form fields');
    check_condition(S\registration_privacy($changed,$policy,$note)===$changed && S\registration_privacy($form,'',$note)===$form,'no duplicate or empty link');
    $login=str_replace('register','login',$form);
    check_condition(S\registration_privacy($login,$policy,$note)===$login,'other forms unchanged');
} elseif($case==='support'){
    $legacy='<span class="text-span-contact-footer">Danmark<br>Tångringsgatan 6,<br>784 30 Borlänge</span>';
    check_condition(str_contains(S\support_footer($legacy),'>AZOM Danmark</span>') && !str_contains(S\support_footer($legacy),'Borlänge'),'withhold unconfirmed address');
    $GLOBALS['filters']['azom_dk_store_contact_lines']=['Test & Test','<script>','Aarhus'];
    check_condition(str_contains(S\support_footer($legacy),'Test &amp; Test<br>&lt;script&gt;<br>Aarhus'),'escape business lines');
    unset($GLOBALS['filters']);
    $hours='<span class="text-span-contact-footer">Man. - fre. / 9.00-18.00</span>';
    $clock='<div class="footer_contact_wrap"><img src="/Time.svg" class="footer-icon-contact worktimes">'
        ."\n".'<div class="text_normal footer">'.$hours.'</div></div>';
    $label='<span class="text-span-kontakt-form">Kontaktformular</span></a>';
    $expected='<a class="footer_contact" href="https://azom.dk/contact/#azc-form-heading">Kundeservice</a>';
    $unchanged='<form class="cart"><button name="add-to-cart">Køb</button></form><a href="mailto:info@azom.dk">E-mail</a>';
    foreach(['class="footer_contact"','aria-current="page" class="footer_contact w--current"'] as $attrs){
        $form='<a href="https://azom.dk/contact/" '.$attrs.'>'.$label;
        $out=S\support_footer($clock.$unchanged.$form);
        check_condition($out===$unchanged.$expected,'only service link and unchanged purchase and email controls');
        check_condition(S\support_footer($out)===$out,'single service link after a second pass');
        check_condition(S\support_footer($form)===$form,'only update legacy footer');
    }
    check_condition(str_contains(S\support_footer($hours),$expected),'contact fallback for single-row theme');
    $test_page=3922;
    $about=str_repeat('<div class="paragraph-tiny-2 lighter">Man. - søn., 9.00-18.00<br></div>',4)
        .'<a href="https://azom.dk/contact/" target="_blank" class="contact_link online_form">Hurtig formular</a>';
    check_condition(S\support_details($about)==='<a class="contact_link online_form" href="https://azom.dk/contact/#azc-form-heading">Kundeservice</a>','About embeds one support link');
    $test_page=3923;
    $contact='<div class="azc-info-label">Åbningstid</div><div class="azc-info-val">Man.–søn. 09.00–17.00</div>'
        .'<div class="azc-info-hint">E-mail besvares løbende alle ugens dage</div>';
    check_condition(S\support_details($contact)==='<div class="azc-info-val"><a href="#azc-form-heading">Kundeservice</a></div>','contact link without unverified time or day');
    $edited=str_replace('Man.–søn. 09.00–17.00','Ny tekst',$contact);
    check_condition(S\support_details($edited)===$edited,'respect new editorial content');
} elseif($case==='links'){
    $item = static fn($slug) => '<div class="review-product"><a href="https://azom.dk/produkt/'.$slug.'/" class="review-product-link">GOLF &lt;strong&gt;VW&lt;/strong&gt;</a></div>';
    $review='<p class="review-content">God bilradio. &lt;strong&gt;Tak&lt;/strong&gt;!</p>';
    $input=$item('golf-vw%e2%80%b3').$review.$item('unrelated').$item('test');
    $repaired=S\review_links($input,4629,'Golf & radio');
    check_condition(substr_count($repaired, 'Golf &amp; radio')===2,'known past and current slugs');
    check_condition(substr_count($repaired, 'https://azom.dk/produkt/test/')===2,'direct canonical review link');
    check_condition(str_contains($repaired,$review.$item('unrelated')),'preserve customer content and unmatched targets');
    $strong=str_replace(['&lt;','&gt;'],['<','>'],$input);
    check_condition(substr_count(S\review_links($strong,4629,'Radio'),'class="review-product-link" href=')===2,'inline emphasis in imported review label');
    check_condition(S\review_links($input,4700,'Another model')!==$repaired,'scope by product ID');
    $other='<div class="main"><div class="section-20"><a href="/mine/">Editorial</a></div><div class="tag">banner</div></div>';
    check_condition(S\replace_card_section($other,'new')===$other,'leave authored content alone');
    $about='<div class="section_about_01"><div class="container_about01">Edited by the store</div></div><div class="section_03">Contact</div>';
    check_condition(S\about_markup($about)===$about,'respect a revised company page');
    $footer='<span class="text-span-contact-footer">Changed hours</span>';
    check_condition(S\support_details($footer)===$footer,'respect revised support hours');
    $old='<span class="text-span-contact-footer">Man. - fre. / 9.00-18.00</span>';
    check_condition(S\support_details($old)!==$old && S\support_details(S\support_details($old))===S\support_details($old),'handle legacy footer once');
} elseif($case==='feeds'){
    $args=['include'=>[99990,6717,4629]];
    check_condition(S\google_candidates($args)===$args,'do not filter ordinary product reads');
    $sync=['meta_query'=>['relation'=>'AND',['relation'=>'OR',['key'=>'_wc_gla_visibility','compare'=>'!=','value'=>'dont-sync-and-show']]]];
    check_condition(S\google_candidates($args+$sync)['include']===[4629],'sync candidates');
    check_condition(S\google_candidates($sync+['include'=>[99990]])['include']===[0],'empty set');
    check_condition(in_array(123,S\google_candidates($sync+['exclude'=>[123]])['exclude'],true),'honor other filters');
    $cfg=new class{
        public $currency='DKK';
        public function get_feed_country(){return 'DK';}
        public function get_feed_currency(){return $this->currency;}
    };
    check_condition(S\ctx_include(true,new WC_Product(4629),$cfg),'eligible');
    check_condition(!S\ctx_include(false,new WC_Product(4629),$cfg),'do not force inclusion');
    check_condition(!S\ctx_include(true,new WC_Product(4629,89),$cfg),'logo');
    check_condition(!S\ctx_include(true,new WC_Product(4629,12,99990),$cfg),'excluded parent');
    $cfg->currency='NOK';
    check_condition(!S\ctx_include(true,new WC_Product(4629),$cfg),'legacy currency');
    check_condition(!S\can_audit(),'guest');
    $caps=['edit_products'];
    check_condition(!S\can_audit(),'limited editor');
    $caps[]='manage_woocommerce';
    check_condition(S\can_audit(),'store manager');
} elseif($case==='shop'){
    check_condition(S\canonical('wrong')===home_url('/shop/page/3/'),'paginated canonical');
    check_condition(!isset(S\robots($defs)['noindex']),'catalog pagination');
    $env='staging';
    check_condition(isset(S\robots($defs)['noindex']),'staging noindex');
    check_condition(str_contains(S\seo_copy()[0],'side 3'),'pagination title');
    $row=['loc'=>home_url('/shop/')];
    check_condition(count(S\sitemap_posts([$row],'post'))===1,'one shop');
    check_condition(S\sitemap_posts([],'post')[0]['loc']===$row['loc'],'shop present');
} elseif($case==='payment'){
    check_condition(isset(S\robots([])['nosnippet'])&&isset(S\robots([])['noindex']),'payment robots');
    check_condition(S\schema_types(['product','review','breadcrumblist'])===[],'payment schema');
    check_condition(S\facebook(['og:title'=>'Private'])===[]&&S\twitter([1])===[],'payment sharing');
    check_condition(S\graph([['@type'=>'ItemPage']])===[],'payment graph');
} else {
    $cat=S\catalogue();
    $categories=S\categories();
    check_condition(!array_intersect(array_keys($cat),S\ORDER_PAGES),'non-public in catalog');
    check_condition(S\product_copy($obj)[2]===false,'changed text should not show an older guide');
    $obj->post_excerpt='[jgm-review-widget] [widget_123]';
    $copy=S\product_copy($obj);
    check_condition(!preg_match('/<|widget|^Q /',implode(' ',array_slice($copy,0,2))),'sanitization');
    $product=new class{
        public $sku='';
        public function get_id(){return 4629;}
        public function get_sku(){return $this->sku;}
        public function get_name(){return 'AZOM <strong>Ny model</strong>';}
    };
    $base=['sku'=>'4629','name'=>'<strong>old</strong>','image'=>['/thumbnail_pastedImage.png'],'offers'=>[['price'=>'3100.00','priceCurrency'=>'DKK','availability'=>'InStock']]];
    $offer=S\product_schema($base,$product);
    check_condition(!isset($offer['sku'])&&!isset($offer['image'])&&$base['offers']===$offer['offers'],'sku, logo and offer');
    $product->sku='4629';
    $offer=S\product_schema($base,$product);
    check_condition($offer['sku']==='4629','real merchant SKU equal to ID');
    check_condition(S\sitemap_term(['loc'=>'/tag'],259,'product_tag')===[],'empty tag');
    check_condition(S\sitemap_term(['loc'=>'/tag'],260,'product_tag')['loc']==='/tag','authored tag');
    $sample=(object)['image:loc'=>'/thumbnail_pastedImage.png'];
    $fixed=S\sitemap_entry(['loc'=>'/product','images'=>[$sample]],7686,'product');
    check_condition($fixed['images'][0]->{'image:loc'}==='/wp-content/uploads/item.jpg','logo in image map');
    check_condition(!S\product_photo('/Fiat-Ducato-Tjock-RAM.png',9172),'wrong vehicle');
    check_condition(S\release_stamp(['lastmod'=>'2027-01-02'])['lastmod']==='2027-01-02','respect future edits');
    $list=new WP_Query(['post_type'=>'product','post__in'=>[4629,99990,S\ORDER_PAGES[0]]]);
    S\public_lists($list);
    check_condition($list->get('post__in')===[4629],'search and grid');
    $one=new WP_Query(['post_type'=>'product','post__in'=>[S\ORDER_PAGES[0]]]);
    S\public_lists($one);
    check_condition($one->get('post__in')===[0],'empty allowed set cannot widen the query');
    $direct=new WP_Query(['singular'=>true,'post_type'=>'product','p'=>S\ORDER_PAGES[0]]);
    S\public_lists($direct);
    check_condition($direct->get('post__not_in')==='','direct URL');
    $_SERVER['REQUEST_METHOD']='POST';
    check_condition(!S\public_request(),'checkout writes');
    $_SERVER['REQUEST_METHOD']='GET';
    $_GET=['utm_source'=>'azom'];
    check_condition(!S\filtered_request(),'tracking tag');
    $_GET=['filter_model'=>'volvo'];
    check_condition(S\filtered_request(),'facets');
    $_GET=[];
    define('WP_CLI',true);
    check_condition(!S\public_request(),'administrative inventory');
    $wpcli=new WP_Query(['post_type'=>'product','post__in'=>[99990,4629]]);
    S\public_lists($wpcli);
    check_condition($wpcli->get('post__in')===[99990,4629],'administrative queries must see every product');
    $html='<div class="main"><div class="section-20"><a class="collection-item__card-blog">template</a></div><div data-w-id="123-445" class="tag">banner</div><footer>footer</footer></div>';
    $new=S\guide_markup($html);
    check_condition(substr_count($new,'<h1>')===1 && str_contains($new,'banner</div><footer>footer</footer>')&&!str_contains($new,'card-blog'),'guide scope');
    check_condition(S\guide_markup('<div class="main">different</div>')==='<div class="main">different</div>','unrecognized template');
    echo json_encode(['products'=>$cat,'categories'=>$categories,'guide'=>$new,'pages'=>S\main_pages()], JSON_THROW_ON_ERROR);
    exit;
}
echo 'ok';
