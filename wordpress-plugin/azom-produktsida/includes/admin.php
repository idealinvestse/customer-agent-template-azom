<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

add_action('admin_menu',static function () {
    $screen=add_menu_page('Produktsida','Produktsida',CAP,SLUG,__NAMESPACE__.'\editor','dashicons-products',59.65);
    add_action('admin_enqueue_scripts',static function ($hook) use ($screen) {
        if (!$screen || $hook!==$screen) return;
        wp_enqueue_style(SLUG,plugins_url('assets/admin.css',FILE),[],VERSION);
        wp_enqueue_script(SLUG,plugins_url('assets/admin.js',FILE),[],VERSION,true);
    });
},60);

function editor_url(int $id=0): string {
    return add_query_arg(['page'=>SLUG,'product_id'=>$id],admin_url('admin.php'));
}

function cover_summary(array $plan): string {
    $ready=count(array_filter($plan,__NAMESPACE__.'\cover_ready'));
    if (!$plan) return 'Den här bilden har inga lokala JPEG- eller PNG-storlekar som behöver förberedas.';
    if (!$ready) return 'WordPress ordinarie bildstorlekar används.';
    return 'Lättare kopior finns för '.$ready.' av '.count($plan).' bildstorlekar.'.($ready<count($plan)?' Övriga behåller ordinarie bild.':'');
}

add_action('wp_ajax_azp_mobile_images',static function () {
    $id=absint($_POST['product_id']??0);
    if (!$id || !current_user_can(CAP) || !current_user_can('edit_post',$id) || !current_user_can('upload_files')
        || !function_exists('wc_get_product') || !eligible($product=wc_get_product($id))) {
        wp_send_json_error('Du saknar behörighet att skapa bilder för den här produkten.',403);
    }
    $image=(int)$product->get_image_id();
    if (!$image || !current_user_can('edit_post',$image) || !check_ajax_referer('azp-mobile-'.$id.'-'.$image,'nonce',false)) {
        wp_send_json_error('Ladda om sidan och kontrollera att rätt huvudbild är vald.',403);
    }
    if (!cover_supported()) wp_send_json_error('Servern saknar stöd för WebP. Ordinarie bilder används.',400);
    $plan=cover_plan($image,(string)wp_get_attachment_image_srcset($image,'large'));
    foreach ($plan as $part) make_cover_copy($part);
    if (!$plan || !array_filter($plan,__NAMESPACE__.'\cover_ready')) {
        wp_send_json_error('Inga lättare kopior kunde sparas. Kontrollera bildformat och skrivbehörighet. Ordinarie bilder används.',422);
    }
    wp_send_json_success(cover_summary($plan));
});

add_filter('plugin_action_links_'.plugin_basename(FILE),static function ($links){
    if (current_user_can(CAP)) array_unshift($links,'<a href="'.esc_url(editor_url()).'">Redigera produktsidan</a>');
    return $links;
});
add_filter('post_row_actions',static function($links,$post){
    if ($post->post_type==='product' && current_user_can(CAP) && current_user_can('edit_post',$post->ID) && eligible(wc_get_product($post))) {
        $links['azp']='<a href="'.esc_url(editor_url($post->ID)).'">Produktsida</a>';
    }
    return $links;
},10,2);

add_action('admin_post_azp_save',static function () {
    if (!current_user_can(CAP)) wp_die('Behörighet saknas.','',['response'=>403]);
    check_admin_referer('azp-save');
    $id=absint($_POST['product_id']??0);
    if (!$id || !current_user_can('edit_post',$id) || !eligible(wc_get_product($id))) {
        wp_die('Välj en publicerad produkt du får redigera.','',['response'=>403]);
    }
    $before=options();
    if (($_POST['revision']??'')!==revision($before)) {
        wp_die('Någon har sparat en ny version. Ladda om sidan innan du fortsätter.','Ändringarna är inte sparade',['response'=>409,'back_link'=>true]);
    }
    if (!empty($_POST['undo'])) {
        $prev=get_option(OPTION.'_previous');
        if (!is_array($prev) || !isset($prev['profiles'])) wp_die('Ingen tidigare version finns.');
        $out=$prev;
    } else {
        try {
            $form=wp_unslash($_POST['azp']??[]);
            if (!is_array($form)) throw new \InvalidArgumentException('Ofullständigt formulär.');
            $out=parse_editor($form,$before,$id);
        } catch (\InvalidArgumentException $problem) {
            wp_die(esc_html($problem->getMessage()),'Kontrollera inställningarna',['response'=>400,'back_link'=>true]);
        }
    }
    if ($out!==$before) {
        update_option(OPTION.'_previous',$before,false);
        if (!update_option(OPTION,$out,false)) wp_die('Kunde inte spara. Kontrollera databasen.');
    }
    wp_safe_redirect(add_query_arg('saved',1,editor_url($id)));
    exit;
});

function choices(array $values, $current): void {
    foreach ($values as $key=>$name) echo '<option value="'.esc_attr($key).'" '.selected((string)$key,(string)$current,false).'>'.esc_html($name).'</option>';
}

function select_field(string $key, string $label, array $choices, $value): void {
    echo '<label>'.esc_html($label).'<select name="azp'.esc_attr($key).'">';
    choices($choices,$value);
    echo '</select></label>';
}

function input_field(string $key,string $label,string $value,int $max,string $hint='',int $rows=0): void {
    $attributes=' name="azp'.esc_attr($key).'" maxlength="'.(int)$max.'" placeholder="'.esc_attr($hint).'"';
    echo '<label>'.esc_html($label);
    if ($rows) echo '<textarea'.$attributes.' rows="'.$rows.'">'.esc_textarea($value).'</textarea>';
    else echo '<input type="text"'.$attributes.' value="'.esc_attr($value).'">';
    echo '</label>';
}

function inventory(): array {
    $products=[];
    $flags=[];
    $prices=[];
    $references=[];
    $variants=[];
    $colours=[];
    $differences=[];
    $years=[];
    $accessories=[];
    $clips=0;
    $ids=wc_get_products(['limit'=>-1,'status'=>'publish','type'=>['simple','variable'],'orderby'=>'title','order'=>'ASC','return'=>'ids']);
    foreach ($ids as $pid) {
        if (!current_user_can('edit_post',$pid)) continue;
        $p=wc_get_product($pid);
        if (!eligible($p)) continue;
        $products[$pid]=plain($p->get_name()).($p->get_sku()?' · '.$p->get_sku():'').' (#'.$pid.')';
        if (has_term('tilbehor','product_cat',$pid) && !restricted_sale($p)) $accessories[$pid]=$products[$pid];
        $durations=warranty($p);
        if ($durations) $flags[$pid]=$durations;
        if (ambiguous_variants($p)) $variants[$pid]=$products[$pid];
        if (missing_colour($p)) $colours[$pid]=$products[$pid];
        if ($actual=colour_difference($p)) $differences[$pid]=implode(', ',$actual);
        $open=open_years($p->get_description());
        if ($open) $years[$pid]=$open;
        if (dab_reference($p->get_description())) $prices[$pid]=$products[$pid];
        if ((isset(OLD_LINKS[$pid]) && preg_match('~href="https://(?:azomno\.urem\.org|azom\.dk)/produkt/~i',$p->get_description()))
            || ($pid===11022 && str_contains($p->get_description(),'info@azom.no'))) $references[$pid]=$products[$pid];
        if (videos($p,product_defaults())) $clips++;
    }
    return [$products,$accessories,$flags,$clips,$prices,$references,$variants,$colours,$years,$differences];
}

function editor(): void {
    if (!current_user_can(CAP) || !function_exists('wc_get_products')) wp_die('WooCommerce och butiksbehörighet krävs.');
    [$products,$accessories,$flags,$clips,$prices,$references,$variants,$colours,$years,$differences]=inventory();
    if (!$products) {
        echo '<div class="wrap"><h1>Produktsida</h1><p>Det finns inga publicerade produkter att visa.</p></div>';
        return;
    }
    $id=absint($_GET['product_id']??0);
    if (!isset($products[$id])) $id=isset($products[7206])?7206:array_key_first($products);
    $product=wc_get_product($id);
    $settings=options();
    $config=resolve($settings,$product);
    $item=$config['individual'];
    $lang=$settings['lang'];
    $effective=$config['layout'];
    $styleKey=$effective==='original'?'focus':$effective;
    $conflict=warranty($product);
    $categories=get_terms(['taxonomy'=>'product_cat','hide_empty'=>true,'orderby'=>'name']);
    $segments=['store'=>'Butik','design'=>'Utseende','item'=>'Produkt','content'=>'Texter','audit'=>'Kontroll'];
    $tips=['original'=>'Temats nuvarande sida','focus'=>'Öppna tillbehör vid köp','kit'=>'Mer plats för tillbehör','studio'=>'Stor bild och video'];
    $links=['inherit'=>'Ärv inställning']+LAYOUTS;
    $previewUrl=$product->get_permalink();
    $suggest=copy_data($product,resolve(defaults(),$product));
    ?>
    <div class="wrap azpa">
        <h1>Produktsida</h1>
        <?php if (isset($_GET['saved'])): ?><div class="notice notice-success is-dismissible"><p>Inställningarna är sparade.</p></div><?php endif; ?>
        <form action="<?php echo esc_url(admin_url('admin-post.php')); ?>" method="post" id="azpa-editor" data-view="<?php echo esc_url($previewUrl); ?>" data-nonce="<?php echo esc_attr(wp_create_nonce('azp-view-'.$id)); ?>" data-editor="<?php echo esc_url(editor_url()); ?>" data-terms="<?php echo esc_url(home_url(PATHS['terms'][1])); ?>">
            <input type="hidden" name="action" value="azp_save">
            <input type="hidden" name="product_id" value="<?php echo $id; ?>">
            <input type="hidden" name="revision" value="<?php echo esc_attr(revision($settings)); ?>">
            <?php wp_nonce_field('azp-save'); ?>
            <div class="azpa-toolbar">
                <label class="azpa-search">Hitta produkt
                    <input type="search" id="azpa-search" placeholder="Modell, SKU eller id" autocomplete="off">
                </label>
                <label class="azpa-choose">Produkt att visa och redigera
                    <select id="azpa-product"><?php choices($products,$id); ?></select>
                </label>
                <a class="button" rel="noopener" target="_blank" href="<?php echo esc_url($previewUrl); ?>">Öppna i butiken ↗</a>
                <span role="status" id="azpa-dirty"></span>
                <button class="button button-primary button-large" type="submit">Spara ändringar</button>
            </div>
            <div class="azpa-work">
                <div class="azpa-settings">
                    <div class="azpa-tabs">
                        <?php foreach ($segments as $key=>$label): ?><button type="button" data-tab="<?php echo $key; ?>" aria-pressed="<?php echo $key==='store'?'true':'false'; ?>"><?php echo $label; ?><?php if ($key==='audit' && $flags) echo ' ('.count($flags).')'; ?></button><?php endforeach; ?>
                    </div>
                    <div class="azpa-pane" data-pane="store">
                        <h2>Butikens standardvy</h2>
                        <p>Gäller alla vanliga produktsidor. En produkt kan ha ett eget val. Därefter gäller första matchande kategori i listan.</p>
                        <div class="azpa-layouts">
                            <?php foreach (LAYOUTS as $key=>$label): ?>
                            <label><input type="radio" name="azp[default]" value="<?php echo $key; ?>" <?php checked($settings['default'],$key); ?>>
                                <span class="azpa-tile">
                                    <span class="azpa-mini azpa-<?php echo $key; ?>" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
                                    <b><?php echo $label; ?></b><small><?php echo $tips[$key]; ?></small>
                                </span>
                            </label>
                            <?php endforeach; ?>
                        </div>
                        <?php select_field('[lang]','Kundspråk för tilläggets texter',LANGS,$lang); ?>
                        <p>Produktnamn, beskrivningar och recensioner kommer från butiken. Ange egna produkttexter på respektive språk under Produkt.</p>
                        <details><summary>Layout per produktkategori</summary>
                            <?php if (!is_wp_error($categories)) foreach ($categories as $term) {
                                select_field('[categories]['.$term->term_id.']',plain($term->name),$links,$settings['categories'][$term->term_id]??'inherit');
                            } ?>
                        </details>
                        <details><summary>Butikslänkar</summary>
                            <p>När Azoms instruktionssida är publicerad används en direktlänk till produktens monteringsguide vid standardvalet. En annan lokal sökväg ersätter den länken.</p>
                            <?php foreach (PATHS as $k=>[$label,$path]) input_field("[paths][$k]",$label,$settings['paths'][$k],320,$path); ?>
                            <?php input_field('[frame_email]','E-post för val av ram på DNX (#11022)',$settings['frame_email'],200,defaults()['frame_email']); ?>
                            <p>Adressen ersätter den gamla norska adressen i beskrivningen när länkrättning är på. Tomt fält återgår till butikens standard. Inget mejl skickas här.</p>
                        </details>
                        <details><summary>Automatiska tillbehör</summary>
                            <p>Visa förslag när beskrivningen anger att funktionen finns som tillval eller stöds. Egna val och WooCommerce-rekommendationer styrs separat under Produkt.</p>
                            <?php foreach (RECOMMENDATIONS as $sku=>$name): ?>
                                <label class="azpa-check"><input type="checkbox" name="azp[rules][<?php echo $sku; ?>]" value="1" <?php checked(in_array($sku,$settings['rules'],true)); ?>><?php echo esc_html($name.' · '.$sku); ?></label>
                            <?php endforeach; ?>
                        </details>
                        <details><summary>Ångra och återställ</summary>
                            <button class="button" type="button" id="azpa-reset">Ångra osparade ändringar</button>
                            <?php if (get_option(OPTION.'_previous')): ?>
                                <p>Återställning byter tillbaka hela tilläggets inställningar, även produktspecifika ändringar.</p>
                                <button class="button" type="submit" name="undo" value="1">Återställ föregående version</button>
                            <?php endif; ?>
                        </details>
                    </div>
                    <div class="azpa-pane" data-pane="design" hidden>
                        <h2>Anpassa layout</h2>
                        <label>Redigera och förhandsvisa
                            <select id="azpa-style"><?php choices(array_diff_key(LAYOUTS,['original'=>1]),$styleKey); ?></select>
                        </label>
                        <p>Varje layout sparas separat. Originalet behåller temats utseende. Garantipunkter filtreras bort i alla layouter. Du byter standardvy under Butik.</p>
                        <?php foreach ($settings['profiles'] as $name=>$profile): ?>
                            <div data-style="<?php echo $name; ?>" <?php if ($name!==$styleKey) echo 'hidden'; ?>>
                            <?php foreach ([
                                'Mobil och köprad'=>['mobile','sticky'],
                                'Köp och tillbehör'=>['buttons','design','extras','limit','add'],
                                'Galleri och innehåll'=>['thumbnails','heading','summary','points','films','description','reviews','radius'],
                            ] as $title=>$keys): ?>
                                <details open><summary><?php echo esc_html($title); ?></summary>
                                    <div class="azpa-pair">
                                    <?php foreach ($keys as $key) select_field("[profiles][$name][$key]",PROFILE_FIELDS[$key][0],PROFILE_FIELDS[$key][1],$profile[$key]); ?>
                                    </div>
                                    <?php $mobileOptions=['mobile_fold','mobile_extras','mobile_early','mobile_direct','field_buttons','mobile_picker'];
                                    $contentOptions=['zoom','tap_zoom','detail_zoom','mobile_images','desktop_columns'];
                                    if (in_array('mobile',$keys,true)): ?>
                                        <p>Köp i fokus tar mindre plats på små skärmar. Genvägen leder först till köpvalen. Efter att kunden passerat dem kan köpraden lägga produkten och valda tillbehör i varukorgen. Vid saknad variant får kunden välja den först.</p>
                                        <?php foreach ($mobileOptions as $k): ?>
                                            <label class="azpa-check"><input type="checkbox" name="azp[profiles][<?php echo $name; ?>][<?php echo $k; ?>]" value="1" <?php checked($profile[$k]); ?>><?php echo esc_html(TOGGLES[$k]); ?></label>
                                        <?php endforeach; ?>
                                        <p>Knappar för färg och modell använder produktens befintliga val i Advanced Product Fields. Villkorade val och pristillägg behåller sitt vanliga fält.</p>
                                        <p>Köpöversikten kan visa enkla produktval när delpriser och snabbvy för val är på. Prova till exempel DNX för Avensis. När kunden har valt kan färg eller modell ändras via köpraden.</p>
                                        <button type="button" class="button" data-scene="picker">Förhandsvisa produktval</button>
                                        <p>Välj en mobilstorlek i förhandsvisningen. Slå på Visa köprad för att se läget efter skroll. På dator leder köpraden alltid tillbaka till köpvalen.</p>
                                    <?php elseif (in_array('thumbnails',$keys,true)): ?>
                                        <?php foreach ($contentOptions as $k): ?>
                                            <label class="azpa-check"><input type="checkbox" name="azp[profiles][<?php echo $name; ?>][<?php echo $k; ?>]" value="1" <?php checked($profile[$k]); ?>><?php echo esc_html(TOGGLES[$k]); ?></label>
                                        <?php endforeach; ?>
                                        <p>Mobilbilder kan skapas under Produkt → Huvudbild på mobil. Bildvisaren behåller full storlek.</p>
                                        <button type="button" class="button" data-scene="gallery">Förhandsvisa bildvisaren</button>
                                        <p>Från 901 px kan listor med minst sex rader visas i två spalter. Brödtexten och filtrerade träffar visas i en spalt.</p>
                                        <button type="button" class="button" data-scene="description">Visa beskrivningen på dator</button>
                                    <?php endif; ?>
                                </details>
                            <?php endforeach; ?>
                            <?php $shopping=[
                                'Tillbehör och köpöversikt'=>['jump_extras','extra_filter','explain_extras','optional_tags','inline_extras','quickview','compare_price','camera_check','bundle_label','breakdown','review_sheet'],
                                'Köphjälp och snabbvyer'=>['quantity_total','added_details','cart_choices','fit_dialog','saved_car','car_topic','year_help','iso_cable','colour_help','terms_sheet'],
                            ];
                            foreach ($shopping as $section=>$keys): ?>
                                <details><summary><?php echo esc_html($section); ?></summary>
                                    <?php if (in_array('review_sheet',$keys,true)): ?>
                                        <p>Alla tillbehör visas först. Kunden kan filtrera på ljud och mobil, kamera eller övrig utrustning. Val och totalsumma följer med mellan grupperna. Redigera enskilda texter genom att öppna tillbehöret under Produkt.</p>
                                        <div class="azpa-examples">
                                            <b>Förhandsvisa utan att spara</b>
                                            <div><?php foreach (['filter'=>'Filter','inline'=>'Tillval i text','quick'=>'Snabbvy','bundle'=>'Köpknapp','review'=>'Val och antal','cameras'=>'Kameraråd'] as $example=>$title): ?>
                                                <button type="button" class="button" data-scene="<?php echo $example; ?>"><?php echo $title; ?></button>
                                            <?php endforeach; ?></div>
                                            <p data-choice-help role="status"></p>
                                        </div>
                                    <?php else: ?>
                                        <p>52-polig kabel visas bara vid en identifierad hänvisning, om tillbehöret är tillgängligt och ryms i listan.</p>
                                    <?php endif; ?>
                                    <?php foreach ($keys as $k): ?>
                                        <label class="azpa-check"><input type="checkbox" name="azp[profiles][<?php echo $name; ?>][<?php echo $k; ?>]" value="1" <?php checked($profile[$k]); ?>><?php echo esc_html(TOGGLES[$k]); ?></label>
                                    <?php endforeach; ?>
                                </details>
                            <?php endforeach; ?>
                            <details><summary>Färger och synlighet</summary>
                                <div class="azpa-pair">
                                    <?php foreach (['accent'=>'Knappfärg','background'=>'Sidbakgrund'] as $k=>$label): ?>
                                        <label><?php echo $label; ?><input type="color" name="azp[profiles][<?php echo $name; ?>][<?php echo $k; ?>]" value="<?php echo esc_attr($profile[$k]); ?>"></label>
                                    <?php endforeach; ?>
                                </div>
                                <?php foreach (array_diff_key(TOGGLES,array_flip(array_merge($mobileOptions,$contentOptions,...array_values($shopping)))) as $k=>$label): ?>
                                    <label class="azpa-check"><input type="checkbox" name="azp[profiles][<?php echo $name; ?>][<?php echo $k; ?>]" value="1" <?php checked($profile[$k]); ?>><?php echo $label; ?></label>
                                <?php endforeach; ?>
                            </details>
                            </div>
                        <?php endforeach; ?>
                    </div>
                    <div class="azpa-pane" data-pane="item" hidden>
                        <h2>Vald produkt</h2>
                        <p><?php echo esc_html($products[$id]); ?></p>
                        <?php select_field('[item][layout]','Egen layout',$links,$item['layout']); ?>
                        <?php select_field('[item][buttons]','Egna köpknappar',['inherit'=>'Följ layouten']+BUTTONS,$item['buttons']); ?>
                        <?php if ($image=(int)$product->get_image_id()):
                            $plan=cover_plan($image,(string)wp_get_attachment_image_srcset($image,'large')); ?>
                            <details><summary>Huvudbild på mobil</summary>
                                <p id="azpa-image-state" role="status"><?php echo esc_html(cover_summary($plan)); ?></p>
                                <p>Skapa kopior efter ett bildbyte. Kopior i WebP används direkt på skärmar upp till 900 pixlar när layouten tillåter det och filen blir minst 10 % mindre. Samma bild på andra produkter får också kopiorna. Originalet sparas oförändrat.</p>
                                <?php if ($plan && cover_supported() && current_user_can('upload_files') && current_user_can('edit_post',$image)): ?>
                                    <button type="button" class="button" id="azpa-images" data-nonce="<?php echo esc_attr(wp_create_nonce('azp-mobile-'.$id.'-'.$image)); ?>">Skapa mobilbilder</button>
                                <?php endif; ?>
                            </details>
                        <?php endif; ?>
                        <?php if ($conflict): ?><p class="azpa-alert">Motstridiga garantiuppgifter. Kontrollera originaltexterna under Kontroll.</p><?php endif; ?>
                        <?php if (isset($variants[$id])): ?><p class="azpa-alert">Flera varianter har samma attribut. Kontrollera variantvalen i WooCommerce.</p><?php endif; ?>
                        <?php if (isset($colours[$id])): ?><p class="azpa-alert">Texten nämner flera färger, men produkten saknar variantval. Kontrollera i WooCommerce.</p><?php endif; ?>
                        <?php if (isset($differences[$id])): ?><p class="azpa-alert">Beskrivningen nämner ”hvid/sølv”. I köpformuläret finns <?php echo esc_html($differences[$id]); ?>. Kontrollera färgnamnen i WooCommerce.</p><?php endif; ?>
                            <?php if (isset($years[$id])): ?><p class="azpa-alert">Kontrollera årsintervallen mot Bilfinder. Slutår saknas för <?php echo esc_html(implode(', ',$years[$id])); ?>.</p><?php endif; ?>
                        <?php if (isset($prices[$id])): ?><p class="azpa-alert">Produkttexten har ett inskrivet DAB+-pris. Kontrollera den aktuella artikeln under Kontroll.</p><?php endif; ?>
                        <details open><summary>Tillbehör och ordning</summary>
                            <?php select_field('[item][source]','Urval',['auto'=>'Mina val, WooCommerce och automatiska förslag','manual'=>'Endast mina val','off'=>'Inga tillbehör'],$item['source']); ?>
                            <p>Förslagen matchas mot produktens beskrivning. Kontrollera alltid passformen. Valordningen styr listan. Specialbeställningar och slutsålda artiklar föreslås inte.</p>
                            <?php foreach (['picked'=>'Prioritera artiklar','exclude'=>'Visa aldrig dessa artiklar'] as $key=>$label): ?>
                                <div class="azpa-picker" data-picker="<?php echo $key; ?>">
                                    <label><?php echo $label; ?><select><option value="">Välj en artikel…</option>
                                        <?php choices(array_diff_key($accessories,[$id=>true]),0); ?>
                                    </select></label>
                                    <ul>
                                        <?php foreach ($item[$key] as $chosen): ?>
                                            <li><input type="hidden" name="azp[item][<?php echo $key; ?>][]" value="<?php echo (int)$chosen; ?>"><span><?php echo esc_html($products[$chosen]??'#'.$chosen); ?></span><button type="button" aria-label="Ta bort">×</button></li>
                                        <?php endforeach; ?>
                                    </ul>
                                </div>
                            <?php endforeach; ?>
                        </details>
                        <details><summary>Produkttext och passform</summary>
                            <p>Tomma fält använder butikens uppgifter. Egna texter påverkar bara tilläggets layouter. Du kan använda {namn}, {modell}, {passform} och {sku}. Säljpunkter med garantilöften visas aldrig.</p>
                            <label>Redigera språk<select data-language><?php choices(LANGS,$lang); ?></select></label>
                            <?php foreach (LANGS as $code=>$name): ?>
                                <div data-lang="<?php echo $code; ?>" <?php if ($lang!==$code) echo 'hidden'; ?>>
                                    <?php [$line,$info]=extra_copy($product,$code);
                                    foreach (PRODUCT_TEXT as $k=>[$label,$max]) {
                                        if ($k==='extra_line') echo '<h3>När produkten visas som tillbehör</h3><p>Texter här används på alla produktsidor som föreslår den här varan. Tomt fält ger standardtext när sådan finns. Utan förklaring eller beskrivning öppnas varans egen sida.</p>';
                                        $hint=match($k){'title'=>$suggest['title'],'highlights'=>implode("\n",$suggest['points']),'extra_line'=>$line,'extra_info'=>$info,default=>''};
                                        input_field("[item][text][$code][$k]",$label,$item['text'][$code][$k]??'',$max,$hint, in_array($k,['title','subtitle','extra_title','extra_line'],true)?0:($k==='body'?10:4));
                                        if ($k==='highlights') echo '<p class="azpa-alert azpa-omitted" role="status" hidden></p>';
                                    } ?>
                                    <button type="button" class="button azpa-suggest">Hämta förslag från produkttexten</button>
                                </div>
                            <?php endforeach; ?>
                        </details>
                        <details><summary>Produktfilmer</summary>
                            <?php select_field('[item][video_mode]','Filmkälla',['auto'=>'Mina filmer och matchade filmer','replace'=>'Endast mina filmer','off'=>'Inga filmer'],$item['video_mode']); ?>
                            <?php input_field('[item][videos]','YouTube-länkar eller id, högst åtta',implode("\n",$item['video_ids']),2500,'En per rad',4); ?>
                            <p>Matchade filmer från produkten och azom.no</p>
                            <?php $matched=videos($product,product_defaults()); if (!$matched) echo '<p>Ingen film hittades.</p>'; ?>
                            <?php foreach ($matched as $film): ?><p><a rel="noopener noreferrer" target="_blank" href="<?php echo esc_url('https://www.youtube.com/watch?v='.$film); ?>"><?php echo esc_html(FILM_LABELS[$film][0]??$film); ?> ↗</a></p><?php endforeach; ?>
                        </details>
                    </div>
                    <div class="azpa-pane" data-pane="content" hidden>
                        <h2>Knappar och rubriker</h2>
                        <p>Gäller alla nya layouter. Lämna tomt för standardtext. Att byta redigeringsspråk här ändrar bara förhandsvisningen.</p>
                        <label>Redigera språk<select data-language><?php choices(LANGS,$lang); ?></select></label>
                        <?php foreach (LANGS as $code=>$name): ?>
                            <div data-lang="<?php echo $code; ?>" <?php if ($lang!==$code) echo 'hidden'; ?>>
                                <?php foreach (COPY as $key=>$parts) {
                                    $long=in_array($key,LONG_LABELS,true);
                                    input_field("[labels][$code][$key]",$parts[0],$settings['labels'][$code][$key]??'',$long?350:70,$parts[$code==='da'?1:2],$long?3:0);
                                } ?>
                            </div>
                        <?php endforeach; ?>
                    </div>
                    <div class="azpa-pane" data-pane="audit" hidden>
                        <h2>Kontrollera produkttexterna</h2>
                        <p><?php echo count($products); ?> produkter kan visas. <?php echo $clips; ?> har matchade filmer.</p>
                        <?php if ($variants): ?>
                            <div class="azpa-alert"><b>Varianter med samma val (<?php echo count($variants); ?>)</b>
                                <p>Kontrollera attribut och översättningar. Flera varianter kan ge samma val i varukorgen.</p>
                                <ul><?php foreach ($variants as $pid=>$label): ?><li><a href="<?php echo esc_url(get_edit_post_link($pid,'raw')); ?>"><?php echo esc_html($label); ?></a></li><?php endforeach; ?></ul>
                            </div>
                        <?php else: ?><p>Inga dubbletter bland publicerade variantval.</p><?php endif; ?>
                        <?php if ($conflict): ?>
                            <div class="azpa-alert"><b>Olika garantitider</b>
                                <p>Korttext · <?php echo esc_html(implode(', ',$conflict['short'])?:'–'); ?> år<br>Beskrivning · <?php echo esc_html(implode(', ',$conflict['long'])?:'–'); ?> år</p>
                                <a target="_blank" rel="noopener" href="<?php echo esc_url(get_edit_post_link($id,'raw')); ?>">Granska i WooCommerce ↗</a>
                            </div>
                        <?php endif; ?>
                        <p>Garantilöften utesluts från säljpunkterna. Kontrollera källtexterna innan du gör en ändring. Antalet i menyfliken avser olika garantitider.</p>
                        <?php if ($years): ?>
                            <details><summary>Bilmodeller utan slutår (<?php echo count($years); ?>)</summary>
                                <p>Ett plustecken efter ett årtal kan tolkas olika i produkttexten och Bilfinder. Kontrollera modellens årsintervall innan ni bekräftar passformen.</p>
                                <ul class="azpa-flags"><?php foreach ($years as $pid=>$lines): ?>
                                    <li><a href="<?php echo esc_url(get_edit_post_link($pid,'raw')); ?>" target="_blank" rel="noopener"><?php echo esc_html($products[$pid]); ?> ↗</a>
                                        <strong><?php echo esc_html(implode(' · ',$lines)); ?></strong></li>
                                <?php endforeach; ?></ul>
                            </details>
                        <?php endif; ?>
                        <?php if ($differences): ?>
                            <details open><summary>Olika färgnamn i text och köpval (<?php echo count($differences); ?>)</summary>
                                <p>Beskrivningen nämner ”hvid/sølv”. Jämför med färgvalen nedan. Med färghjälp på hänvisar de nya layouterna till köpknappen. Originaltext och val finns kvar i WooCommerce.</p>
                                <ul class="azpa-flags"><?php foreach ($differences as $pid=>$actual): ?><li>
                                    <a href="<?php echo esc_url(editor_url($pid)); ?>"><?php echo esc_html($products[$pid]); ?></a>
                                    <strong><?php echo esc_html($actual); ?></strong>
                                    <a href="<?php echo esc_url(get_edit_post_link($pid,'raw')); ?>" target="_blank" rel="noopener">Granska ↗</a>
                                </li><?php endforeach; ?></ul>
                            </details>
                        <?php endif; ?>
                        <?php if ($colours): ?>
                            <details><summary>Färguppgifter utan variantval (<?php echo count($colours); ?>)</summary>
                                <p>Produkterna är enkla varor i WooCommerce. Kontrollera vilka färger som säljs. Kunden kan få en kontaktlänk i de nya layouterna.</p>
                                <ul class="azpa-flags"><?php foreach ($colours as $pid=>$label): ?><li><a href="<?php echo esc_url(get_edit_post_link($pid,'raw')); ?>" target="_blank" rel="noopener"><?php echo esc_html($label); ?> ↗</a></li><?php endforeach; ?></ul>
                            </details>
                        <?php endif; ?>
                        <?php if ($prices): ?>
                            <details><summary>Inskrivet DAB+-pris (<?php echo count($prices); ?>)</summary>
                                <p>I texten står 500 kr. eller 500 NOK. Under Utseende kan du visa aktuellt pris i danska kronor vid tydliga hänvisningar. Saknas en köpbar DAB+-artikel döljs det äldre beloppet. Källtexten ligger kvar.</p>
                                <?php $dab=wc_get_product(wc_get_product_id_by_sku('201016')); if (eligible($dab)): ?>
                                    <p><a target="_blank" rel="noopener" href="<?php echo esc_url($dab->get_permalink()); ?>">DAB+ i butiken</a> · <?php echo wp_kses_post($dab->get_price_html()); ?></p>
                                <?php endif; ?>
                                <ul class="azpa-flags"><?php foreach ($prices as $pid=>$label): ?><li><a href="<?php echo esc_url(editor_url($pid)); ?>"><?php echo esc_html($label); ?></a></li><?php endforeach; ?></ul>
                            </details>
                        <?php endif; ?>
                        <?php if ($references): ?>
                            <details><summary>Äldre länkar och kontaktadresser (<?php echo count($references); ?>)</summary>
                                <p>Nya layouter kan byta ut kända gamla länkar. Om en ersättare saknas får kunden en kontaktlänk. E-post för val av ram finns under Butikslänkar.</p>
                                <ul class="azpa-flags"><?php foreach ($references as $pid=>$label): ?><li><a href="<?php echo esc_url(editor_url($pid)); ?>"><?php echo esc_html($label); ?></a></li><?php endforeach; ?></ul>
                            </details>
                        <?php endif; ?>
                        <details open><summary>Motstridiga garantitider (<?php echo count($flags); ?>)</summary>
                            <?php if ($flags): ?>
                            <label>Sök i garantilistan<input type="search" id="azpa-warranty-search" placeholder="Modell, artikelnummer eller id" autocomplete="off" aria-controls="azpa-warranty-list"></label>
                            <p role="status" id="azpa-warranty-count"></p>
                            <ul class="azpa-flags" id="azpa-warranty-list">
                                <?php foreach ($flags as $pid=>$values): ?>
                                    <li>
                                        <a href="<?php echo esc_url(editor_url($pid)); ?>#kontroll"><?php echo esc_html($products[$pid]); ?></a>
                                        <div class="azpa-durations">
                                            <span>Korttext <b><?php echo $values['short']?esc_html(implode(', ',$values['short']).' år'):'–'; ?></b></span>
                                            <span>Beskrivning <b><?php echo $values['long']?esc_html(implode(', ',$values['long']).' år'):'–'; ?></b></span>
                                            <a target="_blank" rel="noopener" href="<?php echo esc_url(get_edit_post_link($pid,'raw')); ?>" aria-label="<?php echo esc_attr('Granska '.$products[$pid].' i WooCommerce'); ?>">Granska ↗</a>
                                        </div>
                                    </li>
                                <?php endforeach; ?>
                            </ul>
                            <?php else: ?><p>Inga olika garantitider har hittats.</p><?php endif; ?>
                        </details>
                    </div>
                </div>
                <section class="azpa-preview">
                    <div class="azpa-preview-tools">
                        <label>Förhandsvisa<select id="azpa-mode"><?php choices([''=>'Aktuell inställning']+LAYOUTS,''); ?></select></label>
                        <label>Visa exempel<select id="azpa-scene"><?php choices(SCENES,''); ?></select></label>
                        <label>Skärm<select id="azpa-width"><?php choices([320=>'Mobil 320 × 568',360=>'Mobil 360 × 740',375=>'Mobil 375 × 667',390=>'Mobil 390 × 844',412=>'Mobil 412 × 915',768=>'Surfplatta 768 × 1 024',1024=>'Liten dator',1366=>'Dator'],390); ?></select></label>
                        <button class="button" type="button" id="azpa-expand" aria-expanded="false">Förstora</button>
                    </div>
                    <div class="azpa-preview-info">
                        <p id="azpa-status" role="status">Laddar produkt…</p>
                        <label class="azpa-check" id="azpa-height-control"><input type="checkbox" id="azpa-height" checked>Visa skärmhöjd</label>
                        <label class="azpa-check" id="azpa-bar-control" hidden><input type="checkbox" id="azpa-bar">Visa köprad</label>
                    </div>
                    <div class="azpa-canvas"><iframe title="Förhandsvisning av produktsidan" sandbox="" referrerpolicy="no-referrer"></iframe></div>
                    <p class="azpa-foot">Visar produktinnehåll utan butikens meny och sidfot. Köp, spårning och externa spelare är avstängda i förhandsvisningen.</p>
                </section>
            </div>
            <input type="hidden" name="azp[complete]" value="yes">
        </form>
    </div>
    <?php
}
