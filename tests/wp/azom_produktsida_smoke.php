<?php
/** Standalone product-page regression suite using only synthetic items. Run with PHP 8.1+. */
use Azom\Product\ProductSelection;
use const Azom\Product\{BUTTONS,COPY,FILMS,LANGS,PRODUCT_TEXT,TOGGLES};
use function Azom\Product\{accessories,adapt,bundle_candidates,chapters,copy_data,defaults,description,
    eligible,guaranteed,ink,parse_editor,parse_videos,product_defaults,related_skus,render_page,resolve,
    review_widget,videos,warranty,without_guarantees};

define('ABSPATH', __DIR__);
function add_filter(...$args) {}
function add_action(...$args) {}
function is_admin(){return false;}
function get_option($key,$fallback=[]){return $GLOBALS['azp_test_options'][$key]??$fallback;}
function wp_strip_all_tags($s){return strip_tags($s);}
function sanitize_text_field($s){return trim(strip_tags($s));}
function sanitize_textarea_field($s){return trim(strip_tags($s));}
function wp_parse_url($s,$part){return parse_url($s,$part);}
function wp_kses_post($s){return $s;}
function wp_kses($s,$allowed){return strip_tags($s,array_keys($allowed));}
function wpautop($s){return $s;}
function esc_html($s){return htmlspecialchars((string)$s,ENT_QUOTES|ENT_SUBSTITUTE,'UTF-8');}
function esc_attr($s){return esc_html($s);}
function esc_url($s){return esc_html($s);}
function esc_url_raw($s){return $s;}
function get_stylesheet_directory_uri(){return home_url('/theme');}
function plugins_url($path,$file){return home_url('/plugin/'.$path);}
function wp_send_json_success($data,$status=null,$flags=0){
    echo json_encode(['success'=>true,'data'=>$data],$flags|JSON_THROW_ON_ERROR);
}
function home_url($path='/'){return 'https://store.invalid'.$path;}
function is_email($s){return filter_var($s,FILTER_VALIDATE_EMAIL);}
function wp_json_encode($value){return json_encode($value,JSON_THROW_ON_ERROR);}
function wc_get_product($id){return $GLOBALS['catalog'][$id]??null;}
function wc_get_product_id_by_sku($sku){
    foreach ($GLOBALS['catalog'] as $p) if ($p->get_sku()===$sku) return $p->get_id();
    return 0;
}
function has_term($term,$taxonomy,$id){return $id===7206 ? $term==='spillere' : $term==='tilbehor';}
function post_password_required($id){return false;}
function wc_placeholder_img_src(){return 'https://store.invalid/placeholder.png';}
function wc_price($n){return $n.' kr.';}
function wc_get_cart_url(){return home_url('/cart/');}
function wc_get_checkout_url(){return home_url('/checkout/');}
function nocache_headers(){}
function wc_get_formatted_variation($values,$flat,$names){return implode(', ',$values);}
function wc_get_price_to_display($p){return $p->get_price();}
function get_woocommerce_currency(){return 'DKK';}
function wc_get_price_decimals(){return 2;}
function wc_get_price_decimal_separator(){return ',';}
function wc_get_price_thousand_separator(){return '.';}
function get_woocommerce_price_format(){return '%2$s&nbsp;%1$s';}
function get_woocommerce_currency_symbol(){return 'kr.';}
function wp_unslash($s){return $s;}
function wp_verify_nonce($s,$action){return $s==='valid'&&$action==='azp-choice-7206';}
function wc_add_notice($message,$type){$GLOBALS['notices'][]=$type;}
function wc_add_to_cart_message($items,$quantity){}
function apply_filters($hook,$pass,$id,$qty){return $id!==($GLOBALS['refuse']??null);}
function WC(){
    static $woo;
    if (!$woo) $woo=(object)['cart'=>new class {
        public $items=[],$rows=[];
        public function get_cart(){return $this->rows;}
        public function is_empty(){return !$this->rows;}
        public function get_cart_item_quantities(){return $this->items;}
        public function add_to_cart($id,$qty){$this->items[$id]=($this->items[$id]??0)+$qty;return 'ok';}
    }];
    return $woo;
}
class WC_Product {
    public $categories=[15],$cross=[], $type='simple',$status='publish',$stock=8,$visible=true;
    public $description='<p>Mock</p>',$excerpt='',$price='299';
    function __construct(public int $id, public string $name, public string $sku) {}
    function get_id(){return $this->id;}
    function get_name(){return $this->name;}
    function get_sku(){return $this->sku;}
    function get_category_ids(){return $this->categories;}
    function get_description(){return $this->description;}
    function get_short_description(){return $this->excerpt;}
    function get_status(){return $this->status;}
    function get_catalog_visibility(){return $this->visible?'visible':'hidden';}
    function is_type($types){return in_array($this->type,(array)$types,true);}
    function get_cross_sell_ids(){return $this->cross;}
    function get_children(){return [21,22];}
    function get_variation_attributes(){return ['attribute_colour'=>$this->name];}
    function get_image_id(){return 0;}
    function get_gallery_image_ids(){return [];}
    function get_image(...$attrs){return '<img src="https://store.invalid/pic.png" alt="">';}
    function get_permalink(){return home_url('/product/'.$this->id);}
    function is_visible(){return $this->visible;}
    function is_purchasable(){return $this->price!=='';}
    function is_in_stock(){return $this->stock>0;}
    function is_on_backorder($qty){return false;}
    function get_stock_status(){return $this->stock?'instock':'outofstock';}
    function get_stock_managed_by_id(){return $this->id;}
    function has_enough_stock($n){return $this->stock>=$n;}
    function get_min_purchase_quantity(){return 1;}
    function get_max_purchase_quantity(){return -1;}
    function is_sold_individually(){return false;}
    function get_price(){return $this->price;}
    function get_price_html(){return wc_price($this->price);}
    function has_attributes(){return false;}
    function supports($feature){return true;}
}

require dirname(__DIR__,2).'/wordpress-plugin/azom-produktsida/azom-produktsida.php';

function check($ok,$label){
    if (!$ok) throw new RuntimeException('Failed '.$label);
}
function reject($func,$label){
    try {$func();} catch (InvalidArgumentException $expected) {return;}
    throw new RuntimeException('Accepted '.$label);
}
function posted(){
    $data=defaults();
    $data['rules']=array_fill_keys($data['rules'],'1');
    $item=product_defaults();
    foreach (LANGS as $code=>$_){
        $data['labels'][$code]=array_fill_keys(array_keys(COPY),'');
        $item['text'][$code]=array_fill_keys(array_keys(PRODUCT_TEXT),'');
    }
    foreach ($data['profiles'] as &$style) foreach (TOGGLES as $k=>$_) $style[$k]=$style[$k]?'1':'';
    unset($style);
    $data['item']=$item;
    $data['complete']='yes';
    return $data;
}

$player=new WC_Product(7206,'Test <b>DAX3</b> | Bil | GPS | 8 års garanti',FILMS[7206][0]);
$player->description='<ul><li>Musik via USB</li><li>3 års garanti</li><li>Håndfri</li><li>Musik via USB</li></ul>'.
    '<p>EGNET TIL:</p><p>Bil 1</p><p><strong>Pakkens indhold:</strong></p><p>Frontskærm</p>'.
    '<p>Du kan kun bestille et kablet bakkamera.</p>[wiserrw_product_review][jgm-all-reviews]'.
    '<script>alert(1)</script><iframe src="https://bad.invalid"></iframe>';
$player->excerpt='<ul><li>5 års garanti</li><li>Digital radio</li></ul>';
$catalog=[$player->id=>$player,11=>new WC_Product(11,'Bakkamera','201014'),
    12=>new WC_Product(12,'DAB+','201016'),13=>new WC_Product(13,'Diverse','13'),
    14=>new WC_Product(14,'Kundespecifik bestilling','14'),
    15=>new WC_Product(15,'Ekspresfragt','15'),16=>new WC_Product(16,'Særmodel','16'),
    17=>new WC_Product(17,'Varer med valg','17'),18=>new WC_Product(18,'Kabel','18')];
$catalog[13]->stock=0;
$catalog[16]->visible=false;
$catalog[17]->type='variable';
$catalog[21]=new WC_Product(21,'','test1');
$catalog[22]=new WC_Product(22,'','test2');
$catalog[21]->type=$catalog[22]->type='variation';
check(Azom\Product\ambiguous_variants($catalog[17]),'duplicate wildcard options detected');
$catalog[21]->name='Sort';
$catalog[22]->name='Hvid';
check(!Azom\Product\ambiguous_variants($catalog[17]),'distinct options');
$catalog[18]->description='Betaling af den aftalte specialbestilling';
$catalog[19]=new WC_Product(19,'Adapter','19');
check(!Azom\Product\restricted_sale($catalog[19]),'an ordinary part without an order-page registry');
define('AzomDK\Search\ORDER_PAGES',[19]);
check(Azom\Product\restricted_sale($catalog[19]) && eligible($catalog[19]),'special-order link is still editable but never recommended');
$player->cross=[13,14,15,16,18,19];
$s=defaults();
$orig=resolve($s,$player);
check($orig['layout']==='focus' && $orig['style']['extras']==='open','defaults');
check($orig['style']['add']==='bundle','opt-in purchases');
check(parse_editor(posted(),$s,7206)===$s,'unchanged form round-trip');
check(!eligible($catalog[14]) && !eligible($catalog[15]) && !eligible($catalog[16]),'internal items');
check(warranty($player)===['short'=>['5'],'long'=>['3']],'conflicting warranties');
check(!guaranteed(without_guarantees($player->excerpt)) && str_contains(without_guarantees($player->excerpt),'Digital radio'),'legacy list');
$copy=copy_data($player,$orig);
check($copy['tags']===['GPS'] && $copy['points']===['Musik via USB','Håndfri'],'unique safe claims');
check(str_contains($copy['fit'],'kablet'),'model warning');
$body=description($player,$copy,$orig);
check(!preg_match('/iframe|alert|wiserrw|jgm-|garanti/',$body),'remove guarantees from duplicated selling points');
check(str_contains($player->description,'3 års garanti') && str_contains($player->excerpt,'5 års garanti'),'original terms preserved');
check(without_guarantees('<p>Garantivilkår</p>')==='<p>Garantivilkår</p>','plain text terms preserved');
check(array_keys(chapters($body,$orig))===['cars','included'],'description index');
check(str_contains($body,'id="azp-part-cars"'),'anchor generated');
$models='<h3 id="azp-part-cars" tabindex="-1">Modeller</h3><ul>'.str_repeat('<li>Bil 2001-2005</li>',5).'</ul>';
check(str_contains(Azom\Product\model_search($models,$orig,false),'azp-model-query'),'search available');
check(str_contains(Azom\Product\model_search($models,$orig,false),'data-find-saved='),'opt-in search button with Bilfinder');
foreach (['saved_car','fit_dialog','compatibility'] as $required) {
    $disabled=$orig;
    $disabled['style'][$required]=false;
    check(!str_contains(Azom\Product\model_search($models,$disabled,false),'data-find-saved='),'model shortcut dependencies');
}
check(Azom\Product\fit_contact($orig)===home_url('/contact/'),'ordinary contact link without integration');
$rawModels='<p><strong><em><br />PASSER TIL:</em></strong></p><p>VW <strong>Golf</strong> 2001-2005<br />PEUGEOT 307 (kontakt os før køb)</p>';
check(array_keys(chapters($rawModels,$orig))===['cars'] && substr_count($rawModels,'<li>')===2 && str_contains($rawModels,'kontakt os før køb'),'imported rows and caution');
$ford='<h4><strong>PASSER TIL:</strong><br />(Er din bilmodel med?)</h4><ul><li>Ford Transit 2005+</li></ul>';
check(array_keys(chapters($ford,$orig))===['cars'] && str_contains($ford,'Er din bilmodel med?'),'keep heading warning');
$mazda='<p>PASSER TIL:<br /><em>MAZDA</em><strong> 3 2014+</strong></p><p>Bemærk!</p>';
check(Azom\Product\open_years($mazda)===['MAZDA 3 2014+'],'review imported open year');
check(Azom\Product\open_years($ford)===['Ford Transit 2005+'] && !Azom\Product\open_years($rawModels),'open years only');
check(substr_count(Azom\Product\year_advice($rawModels,$orig),'azp-year-help')===1,'manual check for undated row');
$checked=Azom\Product\year_advice($ford,$orig);
check(str_contains($checked,'Ford Transit 2005+') && str_contains($checked,'azp-year-help') && Azom\Product\year_advice($checked,$orig)===$checked,'unique confirmation link');
$noAdvice=$orig;
$noAdvice['style']['year_help']=false;
check(Azom\Product\year_advice($ford,$noAdvice)===$ford,'disable year assistance');
check(array_keys(chapters($mazda,$orig))===['cars','important'] && str_contains($mazda,'<li>MAZDA 3 2014+</li>') && str_contains($mazda,'>Bemærk</h3>'),'inline model with following warning');
$other='<p>PASSER TIL:</p><p>Tjek udstyr.</p>';
check(Azom\Product\normalize_car_lists($other)===$other,'leave prose intact');
$missing=new WC_Product(3371,'Test','x');
$missing->description='Vælg farve øverst.';
check(Azom\Product\missing_colour($missing) && str_contains(Azom\Product\colour_help($missing->description,$orig),'/contact/'),'avoid unavailable colour choice');
$missing->type='variable';
check(!Azom\Product\missing_colour($missing),'keep working choices');
class AzpFieldFixture {
    public static array $groups=[];
    public static function get_field_groups_of_product($p){return self::$groups[$p->get_id()]??[];}
    public static function product_has_field_group($p){return !empty(self::get_field_groups_of_product($p));}
}
class_alias(AzpFieldFixture::class,'SW_WAPF\Includes\Classes\Field_Groups');
$custom=new WC_Product(9876,'Sample','sample');
$custom->description='Fås i farverne sort og hvid/sølv';
$field=(object)['id'=>'test','type'=>'select','label'=>'Vælg farve:','required'=>true,'conditionals'=>[],
    'pricing'=>(object)['enabled'=>false],'options'=>['choices'=>[
        ['slug'=>'a','label'=>'Sort','pricing_type'=>'none'],
        ['slug'=>'b','label'=>'Grå/hvid','pricing_type'=>'none'],
    ]]];
AzpFieldFixture::$groups[9876]=[(object)['fields'=>[$field]]];
$select='<select data-azp-kind="colour" required><option value="">Vælg</option><option value="a">Sort</option><option value="b">Grå/hvid</option></select>';
check(!Azom\Product\missing_colour($custom) && Azom\Product\colour_difference($custom)===['Sort','Grå/hvid'],'field exists but description differs');
check(!Azom\Product\selectable($custom),'never submit an accessory that requires its own field group');
check(Azom\Product\initial_action($custom,$select)==='choose_colour','mobile action before required colour');
$pickerStyle=Azom\Product\profile('focus');
$pickerForm=str_replace('<select ','<select class="wapf-input" ',$select).Azom\Product\field_buttons($select,$field);
$pickerSpec=Azom\Product\picker_spec($custom,$pickerForm,$pickerStyle);
check($pickerSpec===['kind'=>'colour','values'=>[['a','Sort'],['b','Grå/hvid']]],'repeat only verified colour choices');
foreach (['field_buttons','mobile_picker','breakdown','review_sheet'] as $setting) {
    check(!Azom\Product\picker_spec($custom,$pickerForm,[$setting=>false]+$pickerStyle),'picker off for '.$setting);
}
check(!Azom\Product\picker_spec($custom,$pickerForm.' data-wapf-price="1"',$pickerStyle),'no proxy for priced controls');
$field->conditionals=[['id'=>'other']];
check(!Azom\Product\picker_spec($custom,$pickerForm,$pickerStyle),'conditional controls stay native');
$field->conditionals=[];
$field->pricing->enabled=true;
check(!Azom\Product\picker_spec($custom,$pickerForm,$pickerStyle),'no proxy for product fees');
$field->pricing->enabled=false;
$field->type='radio';
$field->label='Type';
check(Azom\Product\picker_spec($custom,'<input class="wapf-input" value="a"><input class="wapf-input" value="b">',$pickerStyle)['kind']==='type','known radio type');
$field->type='select';
$field->label='Vælg farve:';
$catalog[9876]=$custom;
$entry=['id'=>'test','type'=>'select','raw'=>'b','value_cart'=>'Grå/hvid'];
$itemLine=['quantity'=>1,'product_id'=>9876,'azp_product_choice'=>true,'wapf'=>[$entry]];
check(Azom\Product\cart_choices($custom,$itemLine,'nb')===['Farge'=>'Grå/hvid'],'known option label with native product value');
check(Azom\Product\cart_choice_labels([],$itemLine)===[['key'=>'Farve','value'=>'Grå/hvid']],'render public catalogue choice once');
check(count(Azom\Product\cart_choice_labels([['key'=>'Vælg farve','value'=>'Grå/hvid']],$itemLine))===1,'avoid duplicate native metadata');
foreach ([['type'=>'text'],['id'=>'other'],['raw'=>'unknown'],['raw'=>['b']],['value_cart'=>'other'],['price'=>[100]]] as $reject) {
    $wrong=array_replace($itemLine,['wapf'=>[array_replace($entry,$reject)]]);
    check(!Azom\Product\cart_choice_labels([],$wrong),'reject unverified product field');
}
check(!Azom\Product\cart_choice_labels([],array_replace($itemLine,['azp_product_choice'=>false])),'leave unrelated cart rows unchanged');
$azp_test_options[Azom\Product\OPTION]=defaults();
$azp_test_options[Azom\Product\OPTION]['profiles']['focus']['cart_choices']=false;
check(!Azom\Product\cart_choice_labels([],$itemLine),'cart label switch');
$azp_test_options[Azom\Product\OPTION]['default']='original';
check(!Azom\Product\cart_choice_labels([],$itemLine),'no added labels for original layout');
unset($azp_test_options);
WC()->session=new class {
    public $flash;
    function get($key){return $this->flash;}
    function __unset($key){$this->flash=null;}
};
WC()->cart->rows=['abc'=>$itemLine,'extra'=>['product_id'=>11]];
$flash=['id'=>9876,'key'=>'abc','qty'=>1,'extras'=>['extra','removed'],'at'=>time()];
WC()->session->flash=$flash;
check(Azom\Product\added_items($custom,'da')===['quantity'=>1,'choices'=>['Grå/hvid'],'extras'=>1],'receipt uses actual rows');
check(Azom\Product\added_items($custom,'da')===null,'one-time receipt');
WC()->session->flash=array_replace($flash,['key'=>'missing']);
check(Azom\Product\added_items($custom,'da')===null,'receipt ignores missing rows');
WC()->session->flash=array_replace($flash,['at'=>time()-180]);
check(Azom\Product\added_items($custom,'da')===null,'expired receipt');
unset($catalog[9876]);
check(substr_count(Azom\Product\field_buttons($select,$field),'role="radio"')===2,'two native field choices');
check(Azom\Product\field_buttons(str_replace('value="a"','value="other"',$select),$field)==='','incompatible field fallback');
$field->pricing->enabled=true;
check(Azom\Product\field_buttons($select,$field)==='','priced field fallback');
$field->pricing->enabled=false;
$field->conditionals=[(object)[]];
check(Azom\Product\field_buttons($select,$field)==='','conditional field fallback');
$field->conditionals=[];
$field->label='Vælg model:';
check(str_contains(Azom\Product\field_buttons($select,$field),'azp-field-model'),'model options');
check(Azom\Product\missing_colour($custom),'model field does not explain colour');
$models=clone $field;
$models->options['choices'][0]['label']='Audi A4 S4 A5 S5 (B8) (2008-2016)';
$models->options['choices'][1]['label']='Audi Q5 (2010-2016)';
$modelCaption='AUDI A4 S4 A5 S5 (2008-2016) Q5 (2010-2016)';
$modelButtons=Azom\Product\field_buttons($select,$models,$modelCaption);
check(str_contains($modelButtons,'azp-model-pair') && str_contains($modelButtons,'(B8) (2008-2016)'),'matched model caption retains platform and years in the choices');
foreach (['',$modelCaption.' med adapter',str_replace('2010','2011',$modelCaption),str_replace('Q5','Q7',$modelCaption)] as $different) {
    check(!str_contains(Azom\Product\field_buttons($select,$models,$different),'azp-model-pair'),'keep manual or different caption');
}
check(!Azom\Product\repeats_model_pair($modelCaption,array_reverse($models->options['choices'])),'preserve model-year associations');
$models->options['choices'][1]['label']='Ford Q5 (2010-2016)';
check(!Azom\Product\repeats_model_pair($modelCaption,$models->options['choices']),'do not merge different makes');
check(Azom\Product\clean_lists('<li><strong>First<br>- Second<br>- Third</strong></li>')==='<li>First</li><li>Second</li><li>Third</li>','imported bullets');
$caption='<p>DAB+ NORGE med MX5</p>';
check(str_contains(Azom\Product\link_captions($caption,['vWmVoVm9bIM']),'#azp-video-vWmVoVm9bIM'),'linked film caption');
check(Azom\Product\link_captions($caption,[])===$caption,'no dangling film link');
$dab=Azom\Product\price_references('<p>Vælg DAB+ under "Tilbehør" (500 kr.)</p><p>1.500 kr.</p>');
check(str_contains($dab,'299 kr.') && str_contains($dab,'1.500 kr.'),'only DAB price');
$nok=Azom\Product\price_references('<p>DAB+-pakke (500 NOK).</p><li>Antenne købes separat (500 NOK)</li><p>USB (500 NOK)</p>');
check(substr_count($nok,'299 kr.')===2 && substr_count($nok,'500 NOK')===1,'imported NOK amounts only for DAB');
$contact='<p><a>info@azom.no</a></p>';
check(str_contains(Azom\Product\old_links($contact,11022,['frame_email'=>'test@store.invalid']),'mailto:test@store.invalid'),'frame contact');
check(Azom\Product\old_links($contact,7206,['frame_email'=>'test@store.invalid'])===$contact,'contact only for the known model');
check(related_skus($player)===['201014'],'wired camera only');
check(accessories($player,$orig)===[$catalog[11]],'eligible suggestions only');
$withoutAuto=$orig;
$withoutAuto['rules']=[];
check(accessories($player,$withoutAuto)===[],'optional recommendations');
$mx=new WC_Product(9464,'AZOM MX4 | Test','test-mx4');
$mx->description='<p>EGNET TIL</p><ul><li>VW Caddy fra 2017 kræver 52-bens adapterkabel</li><li>VW Golf</li></ul>';
$catalog[7272]=new WC_Product(7272,'Q AZOM ISO-kabel med 52-polet stik','');
$mxConfig=resolve(defaults(),$mx);
check(accessories($mx,$mxConfig)===[$catalog[7272]],'verified optional cable');
$mxBody=description($mx,copy_data($mx,$mxConfig),$mxConfig);
chapters($mxBody,$mxConfig);
$mxLinks=Azom\Product\cable_references($mxBody,$mx,[$catalog[7272]],$mxConfig);
check(substr_count($mxLinks,'href="#azp-extra-7272"')===1 && str_contains($mxLinks,'<li>VW Golf</li>'),'only link mentioned rows');
check(Azom\Product\cable_references($mxBody,$mx,[],$mxConfig)===$mxBody,'no dangling accessory');
$mxConfig['style']['iso_cable']=false;
check(!accessories($mx,$mxConfig),'cable toggle');
$mxConfig=resolve(defaults(),$mx);
$mxConfig['individual']['exclude']=[7272];
check(!accessories($mx,$mxConfig),'cable exclusion');
$catalog[7272]->name='Other product';
check(!accessories($mx,resolve(defaults(),$mx)),'no cable when item identity changes');
check(str_contains(Azom\Product\extra_copy($catalog[11],'da')[1],'nyt bakkamera') &&
    str_contains(Azom\Product\extra_copy($catalog[11],'nb')[1],'nytt ryggekamera'),'localized accessory');
check(Azom\Product\extra_copy($catalog[18],'da')===['',''],'no claims for unknown items');
$edit=posted();
$edit['item']['text']['da']['extra_line']='Et manuelt valg';
$saved=parse_editor($edit,$s,11);
check(Azom\Product\extra_copy($catalog[11],'da',$saved['products'])[0]==='Et manuelt valg','custom accessory text');
$edit['item']['text']['nb']['extra_info']='5 års garanti';
reject(fn()=>parse_editor($edit,$s,11),'warranty in accessory copy');
check(ink('#ffffff')==='#000000' && ink('#111111')==='#ffffff','contrast');

$data=posted();
$data['categories']=[15=>'kit'];
$data['item']['text']['da']=['title'=>'Hej {modell} {sku}','highlights'=>"5 års garanti\n{passform} med USB\nGaranti for livet"]+$data['item']['text']['da'];
$data['item']['picked']=['12','11'];
$data['item']['source']='manual';
$data['item']['videos']="https://youtu.be/0123456789A\nhttps://www.youtube.com/watch?v=0123456789A";
$changed=parse_editor($data,$s,7206);
$cfg=resolve($changed,$player);
check($cfg['layout']==='kit' && $cfg['origin']==='Kategori','category priority');
check($cfg['individual']['video_ids']===['0123456789A'],'movie dedupe');
check(copy_data($player,$cfg)['points']===['Bil med USB'],'manual claims');
check(copy_data($player,$cfg)['title']==='Hej Test DAX3 '.$player->sku,'tokens');
check(accessories($player,$cfg)===[$catalog[12],$catalog[11]],'manual order');
$changed['products'][7206]['layout']='studio';
check(resolve($changed,$player)['layout']==='studio','product priority');
check(resolve($changed,$player,'original')['layout']==='original','preview priority');
check(parse_editor(posted(),$changed,11)['products'][7206]===$changed['products'][7206],'other settings preserved');
foreach (['http://youtu.be/0123456789A','https://youtube.com.evil.invalid/watch?v=0123456789A',
          'https://youtube.com/watch?v[]=0123456789A','javascript:alert(1)','x'] as $bad){
    reject(fn()=>parse_videos($bad),'untrusted movie');
}
check(count(FILMS)===98 && array_sum(array_map(fn($v)=>count($v[2]),FILMS))===190,'verified movie map');
foreach (FILMS as $entry) foreach ($entry[2] as $id) {
    check(parse_videos($id)===[$id] && isset(Azom\Product\FILM_LABELS[$id]),'movie allowlist');
}
check(videos($player,product_defaults())===FILMS[7206][2],'SKU match');
$another=clone $player;
$another->sku='other';
check(!videos($another,product_defaults()),'wrong SKU');
foreach ([
    ['complete'=>'no'],['default'=>'no'],['lang'=>'sv'],['paths'=>['terms'=>'//test.invalid']],
    ['frame_email'=>"a@store.invalid\nCc: test@store.invalid"],
    ['profiles'=>['kit'=>['background'=>'#abc; color:red;']]],['item'=>['picked'=>['7206']]],
    ['item'=>['picked'=>['11'],'exclude'=>['11']]],['labels'=>['da'=>['cart'=>str_repeat('a',72)]]],
] as $bad) reject(fn()=>parse_editor(array_replace_recursive(posted(),$bad),$s,7206),'invalid settings');
$widget="<div id='wiser_review_main' data-type='example' class='wiser_review wsr_main'><div>Ratings</div></div>";
$rating='<div class="wiser_review wsr_rating"></div>';
check(review_widget('<div>'.$widget.$widget.'</div>','wsr_main')===$widget,'single quoted nested Wiser');
check(review_widget($rating,'wsr_rating')===$rating,'double quoted Wiser');
check(adapt('<main>unchanged</main>',$player,$orig,false)==='<main>unchanged</main>','theme mismatch fallback');

$fragments=['form'=>'<form><button class="single_add_to_cart_button">Add</button></form>',
    'rating'=>$rating,'carousel'=>'<div>carouselWidget</div>','reviews'=>$widget];
$renders=0;
foreach (['focus','kit','studio'] as $layout) foreach (LANGS as $lang=>$_) foreach (BUTTONS as $cta=>$_name) {
    $settings=defaults();
    $settings['lang']=$lang;
    $settings['profiles'][$layout]['buttons']=$cta;
    $style=resolve($settings,$player,$layout);
    ob_start();
    render_page($player,$style,$fragments,true);
    $html=ob_get_clean();
    check(substr_count($html,'<h1 ')==1 && substr_count($html,"id='wiser_review_main'")===1,'single title and reviews');
    check(str_contains($html,'azp-'.$layout) && str_contains($html,'lang="'.$lang.'"'),'layout language');
    check(str_contains($html,'class="azp-section azp-description" data-columns') &&
        substr_count($html,'<div class="azp-copy-body">')===1,'desktop lists and single store intro insertion point');
    check(str_contains($html,'id="azp-extras"') && strpos($html,'id="azp-extras"')<strpos($html,'wiser_review_main'),'open accessories before reviews');
    if ($style['style']['reviews']==='both') check(strpos($html,'id="azp-extras"')<strpos($html,'carouselWidget'),'before carousel');
    check(str_contains($html,'class="azp-choice"') && !str_contains($html,' checked'),'no preselection');
    check(str_contains($html,'class="azp-jump"') && str_contains($html,'class="azp-breakdown"'),'shortcuts and itemized costs');
    check(str_contains($html,'azp-second azp-fast')===($cta==='fast'),'checkout option');
    check(!str_contains($html,'<script') && !str_contains($html,'<iframe') && !str_contains($html,'name="azp_choice"'),'passive preview');
    $renders++;
}
$focus=resolve(defaults(),$player,'focus');
check(Azom\Product\SCENES['description']==='Produktbeskrivning','description preview choice');
$single=posted();
unset($single['profiles']['focus']['desktop_columns']);
$settings=parse_editor($single,defaults(),7206);
check(!$settings['profiles']['focus']['desktop_columns'] && $settings['profiles']['kit']['desktop_columns'] &&
    $settings['profiles']['studio']['desktop_columns'],'independent list layout per design');
ob_start();render_page($player,resolve($settings,$player,'focus'),$fragments,true);$oneColumn=ob_get_clean();
check(!str_contains($oneColumn,'data-columns') && str_contains($oneColumn,'href="#azp-part-cars"') &&
    str_contains($oneColumn,'<div class="azp-copy-body">'),'single column preserves links and store intro');
check($focus['style']['mobile']==='buy' && $focus['style']['mobile_direct'] && $focus['style']['mobile_early'],'mobile defaults');
$legacy=posted();
$legacy['profiles']['focus']['mobile']='compact';
$legacy['profiles']['focus']['mobile_direct']='';
$legacy['profiles']['focus']['mobile_early']='';
$legacy['profiles']['focus']['mobile_fold']='';
$legacy['profiles']['focus']['terms_sheet']='';
$previous=resolve(parse_editor($legacy,defaults(),7206),$player);
ob_start();render_page($player,$previous,$fragments,true);$oldMobile=ob_get_clean();
check(str_contains($oldMobile,'azp-mobile-compact') && !str_contains($oldMobile,'azp-mobile-buy') &&
    !str_contains($oldMobile,'azp-dock-buy') && str_contains($oldMobile,'data-early="0"') &&
    !str_contains($oldMobile,'azp-terms-dialog'),'previous mobile style and optional controls');
$picture=['src'=>'/main.jpg','full'=>'/large.jpg','width'=>960,'height'=>840,'thumb'=>'/thumb.jpg','alt'=>'Radio',
    'srcset'=>'/main-320.jpg 320w, /main.jpg 960w'];
ob_start();Azom\Product\render_gallery([$picture,$picture],[],$focus);$photos=ob_get_clean();
check(str_contains($photos,'aria-controls="azp-thumbs"') && str_contains($photos,'data-tap-zoom') &&
    str_contains($photos,'fetchpriority="high"') && substr_count($photos,$picture['srcset'])===3 &&
    substr_count($photos,'loading="lazy"')===2,'mobile gallery sizes and expansion');
check(str_contains($photos,'azp-viewer') && substr_count($photos,'data-scale=')===3 && !str_contains($photos,'src="/large.jpg"'),'viewer stays lazy');
ob_start();Azom\Product\render_gallery([$picture],[],['scene'=>'gallery']+$focus);$examplePhoto=ob_get_clean();
check(str_contains($examplePhoto,' open>') && str_contains($examplePhoto,'src="/large.jpg"') &&
    !str_contains($examplePhoto,'data-turn=') && !str_contains($examplePhoto,'azp-filmstrip'),'single photo preview');
$simpleGallery=$focus;
$simpleGallery['style']['detail_zoom']=false;
$simpleGallery['style']['tap_zoom']=false;
$simpleGallery['style']['mobile_fold']=false;
ob_start();Azom\Product\render_gallery([$picture,$picture],[],$simpleGallery);$photos=ob_get_clean();
check(!str_contains($photos,'azp-gallery-toggle') && !str_contains($photos,'data-tap-zoom') && !str_contains($photos,'azp-viewer')
    && str_contains($photos,'class="azp-zoom '),'manual zoom and visible thumbnails');
ob_start();render_page($player,$focus,$fragments,true);$mobile=ob_get_clean();
check(str_contains($mobile,'azp-mobile-buy') && str_contains($mobile,'azp-dock-buy') &&
    str_contains($mobile,'class="azp-dock-review"') && str_contains($mobile,'data-early="1"') &&
    str_contains($mobile,'data-sheet="azp-terms-dialog"'),'mobile tray and contextual help');
$alternative=$focus;
$alternative['paths']['terms']='/custom-terms/';
$alternative['style']['mobile_extras']=false;
ob_start();render_page($player,$alternative,$fragments,true);$custom=ob_get_clean();
check(str_contains($custom,'azp-copy-first') && str_contains($custom,'https://store.invalid/custom-terms/') &&
    !str_contains($custom,'azp-terms-dialog'),'custom terms remain a link');
$unavailable=clone $player;
$unavailable->stock=0;
ob_start();render_page($unavailable,$focus,array_replace($fragments,['form'=>'']),true);$out=ob_get_clean();
check(!str_contains($out,'azp-sticky') && !str_contains($out,'azp-dock-buy') && !str_contains($out,'class="azp-choice"'),'no sticky purchase on unavailable items');
$paid=$fragments;
$paid['form']=str_replace('<form>','<form><input data-wapf-price="12">',$fragments['form']);
ob_start();render_page($player,$focus,$paid,true);$out=ob_get_clean();
check(!str_contains($out,'azp-sticky') && !str_contains($out,'class="azp-choice"') && str_contains($out,'single_add_to_cart_button'),'priced fields defer to the full native form');
foreach (['quick','bundle','review','quantity','terms','added'] as $scene) {
    $cfg=resolve(defaults(),$player);
    $cfg['scene']=$scene;
    ob_start();render_page($player,$cfg,$fragments,true);$preview=ob_get_clean();
    check(str_contains($preview,' azp-sheet-example"')===in_array($scene,['quick','terms','review'],true),'sheet examples only');
    check(str_contains($preview,'class="azp-terms-answers"')===($scene==='terms'),'terms preview only');
    check(str_contains($preview,'class="azp-confirmed"')===($scene==='added'),'confirmation preview only');
    check(str_contains($preview,' checked')===in_array($scene,['bundle','review'],true),'sample preview only');
    if ($scene==='quick') check(str_contains($preview,'class="azp-prospect"') && str_contains($preview,'<strong>598 kr.</strong>'),'inspect total before selecting');
    if ($scene==='review') check(str_contains($preview,'class="azp-review-price"') && str_contains($preview,'<strong>598 kr.</strong>'),'same prices in summary example');
    if ($scene==='bundle') check(str_contains($preview,'class="single_add_to_cart_button">Læg valgte i kurv</button>') &&
        str_contains($preview,'Dit valg (1) · 598 kr.'),'main purchase action and selected total');
    check(str_contains($preview,'class="azp-quantity-total"')===($scene==='quantity'),'multiple quantity example only');
    if ($scene==='quantity') {
        check(str_contains($preview,'2 × 299 kr.') && str_contains($preview,'<strong>598 kr.</strong>'),'multiple quantity preview prices');
        check(!Azom\Product\quantity_example($player,$cfg,false),'preview never changes customer quantity');
        $lowStock=clone $player;
        $lowStock->stock=1;
        check(!Azom\Product\quantity_example($lowStock,$cfg,true),'respect available units in example');
        $cfg['style']['quantity_total']=false;
        check(!Azom\Product\quantity_example($player,$cfg,true),'respect disabled totals');
    }
    check(!str_contains($preview,'name="azp_choice"'),'example cannot submit extras');
}
$radio=clone $player;
$radio->description='<p>DAB+ (tilvalg). Ønsker du CarPlay, kan det købes under tilbehør.</p>';
$tags=['DAB+','CarPlay / Android Auto','GPS'];
check(Azom\Product\feature_tags($tags,$radio,$focus)===['DAB+ · tilvalg','CarPlay / Android Auto · tilvalg','GPS'],'explicit extras only');
check(Azom\Product\feature_tags($tags,$player,$focus)===$tags,'no optional claim based on a title alone');
$noTag=$focus;
$noTag['style']['optional_tags']=false;
check(Azom\Product\feature_tags($tags,$radio,$noTag)===$tags,'optional badges off');
$radio->name='Radio | Seat | DAB+ | GPS';
$radio->description='<p>DAB+ under tilbehør (500 kr.)</p>';
$inline=$focus;
$inline['individual']['source']='manual';
$inline['individual']['picked']=[12];
ob_start();render_page($radio,$inline,$fragments,false);$out=ob_get_clean();
check(substr_count($out,'class="azp-inline"')===2 && substr_count($out,'data-sheet="azp-quick-12"')===3 &&
    substr_count($out,'id="azp-quick-12"')===1 && !str_contains($out,' checked'),'DAB price, feature and list use one real choice');
foreach ([['inline_extras'=>false],['quickview'=>false],['add'=>'detail'],['extras'=>'off']] as $override) {
    $cfg=$inline;
    $cfg['style']=$override+$cfg['style'];
    ob_start();render_page($radio,$cfg,$fragments,true);$out=ob_get_clean();
    check(!str_contains($out,'class="azp-inline"') && str_contains($out,'299 kr.'),'ordinary price link when quick choice unavailable');
}
check(!str_contains(Azom\Product\price_references($radio->description,11),'data-sheet'),'never open a different accessory');
$catalog[77]=new WC_Product(77,'Adapter til originalt kamera','201022');
function wp_create_nonce($action){return 'test-'.(string)$action;}
$filterItems=[$catalog[77],$catalog[11],$catalog[12],$catalog[13],$catalog[7272]];
ob_start();Azom\Product\render_extras($filterItems,$focus,$player,$filterItems,false);$filtered=ob_get_clean();
check(substr_count($filtered,' data-group=')===5 && substr_count($filtered,' data-filter=')===4 &&
    str_contains($filtered,'data-filter="all" aria-pressed="true"') && !str_contains($filtered,' checked') &&
    !preg_match('~data-group="\w+" hidden~',$filtered),'all extras visible with no paid defaults');
ob_start();Azom\Product\render_extras($filterItems,['scene'=>'filter']+$focus,$player,[],true);$filtered=ob_get_clean();
check(substr_count($filtered,'data-group="equipment" hidden')===2 && substr_count($filtered,'data-group="camera"')===2
    && str_contains($filtered,'data-filter="camera" aria-pressed="true"'),'accessory filter preview');
$filterOff=$focus;
$filterOff['style']['extra_filter']=false;
foreach ([[$filterItems,$filterOff],[array_slice($filterItems,0,4),$focus],[array_fill(0,5,$catalog[11]),$focus]] as [$items,$cfg]) {
    ob_start();Azom\Product\render_extras($items,$cfg,$player,[],true);$filtered=ob_get_clean();
    check(!str_contains($filtered,'azp-filters') && !str_contains($filtered,' data-group='),'no redundant filters');
}
$pair=$focus;
$pair['individual']['source']='manual';
$pair['individual']['picked']=[11,77];
$pair['scene']='cameras';
ob_start();render_page($player,$pair,$fragments,true);$out=ob_get_clean();
check(substr_count($out,' data-camera')===2 && substr_count($out,' checked')===2 && str_contains($out,'class="azp-camera-hint" role="presentation">'),'camera pair preview');
check(str_contains($out,'<strong>897 kr.</strong>') && str_contains($out,'Tjek, om du har brug for begge dele.'),'camera guidance and price');
foreach (['review_sheet','camera_check','breakdown'] as $toggle) {
    $off=$pair;
    if ($toggle!=='camera_check') $off['scene']='review';
    $off['style'][$toggle]=false;
    ob_start();render_page($player,$off,$fragments,true);$out=ob_get_clean();
    check(!str_contains($out,'id="azp-selection"') && !str_contains($out,' checked'),'respect setting '.$toggle);
}
$pair['individual']['picked']=[11];
ob_start();render_page($player,$pair,$fragments,true);$out=ob_get_clean();
check(!str_contains($out,' checked') && !str_contains($out,' data-camera'),'no pair example when adapter absent');
unset($catalog[77]);
$comparison=$focus;
$comparison['style']['compare_price']=false;
$comparison['scene']='quick';
ob_start();render_page($player,$comparison,$fragments,true);$out=ob_get_clean();
check(!str_contains($out,'azp-prospect') && str_contains($out,'azp-toggle-extra'),'optional price comparison');
$form=posted();
$form['profiles']['focus']['review_sheet']='';
$form['labels']['nb']['camera_note']=str_repeat('Sjekk kamera. ',12);
$edited=Azom\Product\parse_editor($form,defaults(),$player->id);
check(!$edited['profiles']['focus']['review_sheet'] && $edited['profiles']['kit']['review_sheet'],'independent review toggle');
check(str_starts_with($edited['labels']['nb']['camera_note'],'Sjekk kamera.'),'long editable note');
check(bundle_candidates($player,$orig,['11'])===[11=>$catalog[11]],'valid bundle');
foreach ([['13'],['14'],['12'],['11','11'],[[]],['17'],['18']] as $bad){
    check(!bundle_candidates($player,$orig,$bad),'reject extra');
}
$_POST=['add-to-cart'=>'7206','azp_extras'=>['11']];
check(!ProductSelection::validate(true,7206,1),'choice token');
$_POST['azp_choice']='valid';
$refuse=11;
check(!ProductSelection::validate(true,7206,1),'third party rejection');
$refuse=null;
WC()->cart->items=[11=>8];
check(!ProductSelection::validate(true,7206,1),'cart quantity counted');
WC()->cart->items=[];
check(ProductSelection::validate(true,7206,2),'validated selection');
ProductSelection::add('key',7206);
ProductSelection::add('other',7206);
check(WC()->cart->items===[11=>1],'only one of each selected accessory');

// Simulate the shop's HTML output filter. It must not be able to inject scripts into JSON.
if (!class_exists('WP_HTML_Tag_Processor')) {
    class WP_HTML_Tag_Processor {
        function __construct(private string $html){}
        function next_tag(){return false;}
        function get_updated_html(){return $this->html;}
    }
}
$_POST=[];
foreach (['','description'] as $scene) {
    ob_start();
    Azom\Product\preview_response($mobile,['scene'=>$scene]+$focus);
    $wire=ob_get_clean();
    $filtered=str_replace('<head>','<head><script id="mock-consent"></script>',$wire);
    check($wire===$filtered && !str_contains($wire,'<html'),'preview passes through HTML filters unchanged');
    $preview=json_decode($filtered,true,512,JSON_THROW_ON_ERROR)['data'];
    check(str_contains($preview['html'],'<head>') && str_contains($preview['html'],'id="azp-description"') &&
        str_contains($preview['html'],'data-columns') && !str_contains($preview['html'],'<script'),'preview decodes intact');
    check(str_contains($preview['html'],'id="azp-buy"')===($scene===''),'description preview isolates requested section');
}
echo $renders." renders and product page tests passed\n";
