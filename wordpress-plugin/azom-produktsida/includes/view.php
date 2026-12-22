<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

function icon(string $name): string {
    $paths=[
        'prev'=>'M15 5l-7 7 7 7', 'next'=>'M9 5l7 7-7 7',
        'tick'=>'M5 12l4 4L19 6', 'close'=>'M5 5l14 14M19 5L5 19',
        'plus'=>'M12 5v14M5 12h14', 'minus'=>'M5 12h14', 'down'=>'M5 9l7 7 7-7',
        'zoom'=>'M10 3a7 7 0 1 0 .1 14A7 7 0 0 0 10 3ZM15 15l6 6M10 7v6M7 10h6',
        'play'=>'M7 4v16l13-8z', 'send'=>'M4 12h15m-6-6 6 6-6 6',
        'link'=>'M9 15l6-6m-5-2 2-2a5 5 0 0 1 7 7l-2 2m-3 3-2 2a5 5 0 0 1-7-7l2-2',
        'box'=>'M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5M12 12v10M8 5l9 5',
        'book'=>'M12 6C8 3 4 4 2 5v14c3-1 6-1 10 1 4-2 7-2 10-1V5c-2-1-6-2-10 1zM12 6v14',
        'help'=>'M21 11a9 9 0 0 1-9 9c-1.6 0-3-.3-4-.8L3 21l1.5-5A9 9 0 1 1 21 11ZM9 9a3 3 0 1 1 5 2l-2 1.5V13M12 16h.1',
        'tiles'=>'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
    ];
    return '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="'.$paths[$name].'"/></svg>';
}

function ink(string $hex): string {
    $v=0;
    foreach ([1=>.2126,3=>.7152,5=>.0722] as $i=>$w) {
        $x=hexdec(substr($hex,$i,2))/255;
        $v+=$w*($x<=.04045?$x/12.92:(($x+.055)/1.055)**2.4);
    }
    return $v>.179?'#000000':'#ffffff';
}

function render_gallery(array $images, array $films, array $config): void {
    $image=$images[0];
    $style=$config['style'];
    $count=count($images);
    $nb=$config['lang']==='nb';
    $mobile=$style['mobile_images']?cover_srcset($image):'';
    $sizes='(max-width: 520px) calc(100vw - 46px), (max-width: 900px) min(94vw, 680px), (max-width: 1320px) 46vw, 620px';
    ?>
    <div class="azp-gallery azp-gallery-<?php echo esc_attr($style['thumbnails']); ?>" aria-label="<?php echo $nb?'Produktbilder':'Produktbilleder'; ?>"<?php if ($style['zoom'] && $style['tap_zoom']) echo ' data-tap-zoom'; ?>>
        <div class="azp-photo">
            <?php if ($mobile): ?><picture class="azp-responsive">
                <source media="(max-width: 900px)" type="image/webp" srcset="<?php echo esc_attr($mobile); ?>" sizes="<?php echo esc_attr($sizes); ?>">
            <?php endif; ?>
            <img class="azp-main-img" fetchpriority="high" sizes="<?php echo esc_attr($sizes); ?>"<?php if (!empty($image['srcset'])): ?> srcset="<?php echo esc_attr($image['srcset']); ?>"<?php endif; ?> src="<?php echo esc_url($image['src']); ?>" alt="<?php echo esc_attr($image['alt']); ?>" width="<?php echo $image['width']; ?>" height="<?php echo $image['height']; ?>">
            <?php if ($mobile): ?></picture><?php endif; ?>
            <?php if ($style['zoom']): ?>
                <a class="azp-zoom azp-icon" href="<?php echo esc_url($image['full']); ?>" aria-label="<?php echo $nb?'Forstørr bildet':'Forstør billedet'; ?>"><?php echo icon('zoom'); ?></a>
            <?php endif; ?>
            <?php if ($count>1): ?>
                <button class="azp-icon azp-prev" data-turn="-1" type="button" aria-label="Forrige"><?php echo icon('prev'); ?></button>
                <button class="azp-icon azp-next" data-turn="1" type="button" aria-label="<?php echo $nb?'Neste':'Næste'; ?>"><?php echo icon('next'); ?></button>
                <span class="azp-count" aria-live="polite">1 / <?php echo $count; ?></span>
                <?php if ($style['mobile']==='buy' && $style['mobile_fold'] && $style['thumbnails']!=='dots'): ?>
                    <button class="azp-gallery-toggle" type="button" aria-controls="azp-thumbs" aria-label="<?php echo esc_attr($config['labels']['gallery_toggle']); ?>" aria-expanded="false"><?php echo icon('tiles'); ?><span aria-live="polite">1 / <?php echo $count; ?></span></button>
                <?php endif; ?>
            <?php endif; ?>
            <?php if ($films): ?><a href="#azp-films" class="azp-watch"><?php echo icon('play'); ?>Se video<?php echo count($films)>1?' ('.count($films).')':''; ?></a><?php endif; ?>
        </div>
        <?php if ($count>1): ?>
            <div class="azp-thumbs" id="azp-thumbs" <?php if ($style['thumbnails']==='dots') echo 'hidden'; ?>>
                <?php foreach ($images as $i=>$pic): ?>
                    <a href="<?php echo esc_url($pic['full']); ?>" data-photo="<?php echo esc_url($pic['src']); ?>" data-srcset="<?php echo esc_attr($pic['srcset']??''); ?>" data-alt="<?php echo esc_attr($pic['alt']); ?>" aria-current="<?php echo $i?'false':'true'; ?>" aria-label="<?php echo esc_attr(($nb?'Bilde ':'Billede ').($i+1).' / '.$count); ?>">
                        <?php if ($style['thumbnails']!=='dots'): ?><img loading="lazy" decoding="async" src="<?php echo esc_url($pic['thumb']); ?>" width="82" height="70" alt=""><?php endif; ?>
                    </a>
                <?php endforeach; ?>
            </div>
        <?php endif; ?>
        <?php if ($style['zoom'] && $style['detail_zoom']): ?>
            <?php render_viewer($images,$config); ?>
        <?php elseif ($style['zoom']): ?>
            <dialog class="azp-dialog" aria-label="<?php echo $nb?'Produktbilde':'Produktbillede'; ?>">
                <button type="button" class="azp-icon azp-dismiss" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
                <img alt="" width="1100" height="900">
                <?php if ($count>1): ?>
                    <button class="azp-icon azp-prev" data-turn="-1" type="button" aria-label="Forrige"><?php echo icon('prev'); ?></button>
                    <button class="azp-icon azp-next" data-turn="1" type="button" aria-label="<?php echo $nb?'Neste':'Næste'; ?>"><?php echo icon('next'); ?></button>
                <?php endif; ?>
            </dialog>
        <?php endif; ?>
    </div>
    <?php
}

function render_viewer(array $images,array $config): void {
    $nb=$config['lang']==='nb';
    $preview=($config['scene']??'')==='gallery';
    $count=count($images);
    $title=$nb?'Produktbilde':'Produktbillede';
    $labels=$config['labels'];
    ?>
    <dialog class="azp-dialog azp-viewer" aria-label="<?php echo $title; ?>"<?php if ($preview) echo ' open'; ?>>
        <div class="azp-view-head">
            <strong><?php echo $title; ?></strong>
            <span aria-live="polite" aria-atomic="true">1 / <?php echo $count; ?></span>
            <button type="button" class="azp-icon azp-dismiss" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
        </div>
        <div class="azp-canvas" tabindex="0" role="region" aria-label="<?php echo $title; ?>" aria-describedby="azp-view-help">
            <div class="azp-plane"><img draggable="false" alt="<?php echo esc_attr($images[0]['alt']); ?>"<?php if ($preview): ?> src="<?php echo esc_url($images[0]['full']); ?>"<?php endif; ?>></div>
        </div>
        <p id="azp-view-help" data-move="<?php echo esc_attr($labels['gallery_move']); ?>"><?php echo esc_html($labels['gallery_detail']); ?></p>
        <div class="azp-view-controls">
            <?php if ($count>1): ?><button class="azp-icon" data-turn="-1" type="button" aria-label="Forrige"><?php echo icon('prev'); ?></button><?php endif; ?>
            <div role="group" aria-label="Zoom">
                <?php foreach ([1,2,3] as $factor): ?><button type="button" data-scale="<?php echo $factor; ?>" aria-pressed="<?php echo $factor===1?'true':'false'; ?>"><?php echo $factor; ?>×</button><?php endforeach; ?>
            </div>
            <?php if ($count>1): ?><button class="azp-icon" data-turn="1" type="button" aria-label="<?php echo $nb?'Neste':'Næste'; ?>"><?php echo icon('next'); ?></button><?php endif; ?>
        </div>
        <?php if ($count>1 && $config['style']['thumbnails']!=='dots'): ?>
            <div class="azp-filmstrip" aria-label="<?php echo $nb?'Produktbilder':'Produktbilleder'; ?>">
                <?php if ($preview): foreach ($images as $i=>$pic): ?>
                    <button type="button" aria-current="<?php echo $i?'false':'true'; ?>"><img loading="lazy" src="<?php echo esc_url($pic['thumb']); ?>" alt=""></button>
                <?php endforeach; endif; ?>
            </div>
        <?php endif; ?>
    </dialog>
    <?php
}

function extra_group($item): string {
    return match ((string)$item->get_sku()) {
        '300010','300420','201016'=>'media',
        '201014','201022','201018'=>'camera',
        default=>'equipment',
    };
}

function render_extras(array $items, array $config, $main, array $choices, bool $preview): void {
    if (!$items) return;
    $style=$config['style'];
    $labels=$config['labels'];
    $nb=$config['lang']==='nb';
    $fold=$style['extras']==='fold';
    $choose=(bool)$choices;
    $review=$choose && $style['breakdown'] && $style['review_sheet'];
    $cameras=$style['camera_check']?array_filter($choices,static fn($p)=>in_array($p->get_sku(),['201014','201022'],true)):[];
    if (count($cameras)!==2) $cameras=[];
    $formId='azp-form-'.$main->get_id();
    $scene=$preview?($config['scene']??''):'';
    $sample=[];
    if ($preview && $choose && $main->is_type('simple')) {
        if ($scene==='bundle' || ($scene==='review' && $review)) $sample=array_slice($choices,0,2);
        if ($scene==='cameras' && $cameras) {
            $sample=$items=$cameras;
            $fold=false;
        }
    }
    $groups=[];
    if ($style['extra_filter'] && count($items)>=5) {
        $groups=array_intersect(['media','camera','equipment'],array_map(__NAMESPACE__.'\extra_group',$items));
        if (count($groups)<2) $groups=[];
    }
    $filter='all';
    if ($scene==='filter' && $groups) {
        $fold=false;
        $filter=in_array('camera',$groups,true)?'camera':reset($groups);
    }
    $parts=$sample?array_merge([$main],$sample):[];
    $exampleId=0;
    $summaryName=explode('|',plain($main->get_name()))[0];
    ?>
    <section id="azp-extras" class="azp-extras azp-<?php echo esc_attr($style['extras']); ?>">
    <?php if ($fold): ?><details><summary><?php echo esc_html($labels['extras']); ?> (<?php echo count($items); ?>)<?php echo icon('down'); ?></summary>
    <?php else: ?><h2><?php echo esc_html($labels['extras']); ?> <span><?php echo count($items); ?></span></h2><?php endif; ?>
    <p class="azp-hint"><?php echo esc_html($labels['hint']); ?></p>
    <?php if ($choose): ?>
        <p class="azp-unit"><?php echo esc_html($labels['unit']); ?></p>
        <?php if (!$preview): ?><input type="hidden" form="<?php echo $formId; ?>" name="azp_choice" value="<?php echo esc_attr(wp_create_nonce('azp-choice-'.$main->get_id())); ?>"><?php endif; ?>
    <?php endif; ?>
    <?php if ($groups): ?>
        <div class="azp-filters" role="group" aria-label="<?php echo esc_attr($labels['extras']); ?>">
            <?php foreach (array_merge(['all'],$groups) as $group): ?>
                <button type="button" data-filter="<?php echo $group; ?>" aria-pressed="<?php echo $group===$filter?'true':'false'; ?>" aria-controls="azp-items"><?php echo esc_html($labels['filter_'.$group]); ?></button>
            <?php endforeach; ?>
        </div>
        <div class="azp-filter-info"<?php if ($filter==='all') echo ' hidden'; ?>>
            <span role="status" aria-atomic="true"><?php if ($filter!=='all'):
                echo count(array_filter($items,static fn($item)=>extra_group($item)===$filter)).($nb?' av ':' af ').count($items);
            endif; ?></span>
            <button type="button"><?php echo esc_html($labels['filter_reset']); ?></button>
        </div>
    <?php endif; ?>
    <ul class="azp-items" id="azp-items">
    <?php foreach ($items as $item):
        $title=plain($item->get_name());
        $url=$item->get_permalink();
        [$line,$info]=extra_copy($item,$config['lang'],$config['products']);
        $context=match ($item->get_sku()) {
            '201022'=>$labels['factory'],
            '201016','201020'=>$labels['with_player'],
            default=>'',
        };
        $canChoose=in_array($item,$choices,true);
        $popup=$style['quickview'] && ($line!=='' || $info!=='');
        $example=$popup && $scene==='quick' && !$exampleId;
        if ($example) $exampleId=$item->get_id();
        $quick=$style['add']==='quick' && selectable($item) && $item->supports('ajax_add_to_cart')
            && $context==='' && !in_array($item->get_sku(),['300010','300420'],true);
        ?>
        <li class="azp-item" id="azp-extra-<?php echo $item->get_id(); ?>" tabindex="-1"<?php
            if (in_array($item,$cameras,true)) echo ' data-camera';
            if ($groups) {
                $group=extra_group($item);
                echo ' data-group="'.$group.'"';
                if ($filter!=='all' && $filter!==$group) echo ' hidden';
            }
        ?>>
            <a class="azp-extra-info" href="<?php echo esc_url($url); ?>"<?php if($popup) echo ' data-sheet="azp-quick-'.$item->get_id().'"'; ?>>
                <?php echo $item->get_image('woocommerce_thumbnail',['class'=>'azp-extra-img','loading'=>'lazy','alt'=>'']); ?>
                <span>
                    <span class="azp-extra-copy"><strong><?php echo esc_html($title); ?></strong>
                        <?php if ($style['explain_extras'] && $line!==''): ?><small class="azp-extra-context"><?php echo esc_html($line); ?></small><?php endif; ?>
                        <?php if ($context!=='' && (!$style['explain_extras'] || $item->get_sku()!=='201022')): ?><small class="azp-extra-context"><?php echo esc_html($context); ?></small><?php endif; ?>
                    </span>
                    <span class="azp-extra-price"><?php echo wp_kses_post($item->get_price_html()); ?>
                        <?php if ($popup): ?><small class="azp-more"><?php echo esc_html($labels['info']); ?></small><?php endif; ?>
                    </span>
                </span>
            </a>
            <?php if ($canChoose): ?>
                <label class="azp-choice">
                    <input type="checkbox" name="azp_extras[]" form="<?php echo $formId; ?>" value="<?php echo $item->get_id(); ?>" data-price="<?php echo esc_attr(wc_get_price_to_display($item)); ?>" aria-label="<?php echo esc_attr($labels['choose'].' '.$title); ?>"<?php if (in_array($item,$sample,true)) echo ' checked'; ?>>
                    <span><?php echo esc_html($labels['choose']); ?></span><span><?php echo esc_html($labels['selected']); ?></span>
                </label>
            <?php elseif ($quick): ?>
                <form method="post" class="azp-extra-form" action="<?php echo esc_url($url); ?>">
                    <button type="submit" class="azp-add add_to_cart_button ajax_add_to_cart product_type_simple" name="add-to-cart" value="<?php echo $item->get_id(); ?>" data-product_id="<?php echo $item->get_id(); ?>" data-product_sku="<?php echo esc_attr($item->get_sku()); ?>" data-quantity="1" aria-label="<?php echo esc_attr($labels['add'].' '.$title); ?>"><?php echo icon('plus'); ?><span><?php echo esc_html($labels['add']); ?></span></button>
                </form>
            <?php else: ?>
                <a class="azp-add" href="<?php echo esc_url($url); ?>" aria-label="<?php echo esc_attr('Se '.$title); ?>">Se <?php echo icon('next'); ?></a>
            <?php endif; ?>
            <?php if ($popup && (!$preview || $example)) extra_dialog($item,$line,$info,$context,$canChoose,$config,$example,$main); ?>
        </li>
        <?php if ($cameras && $item===end($cameras)): ?>
            <li class="azp-camera-hint" role="presentation"<?php if ($scene!=='cameras' || !$sample) echo ' hidden'; ?>>
                <p class="azp-camera-note" role="status"><?php echo esc_html($labels['camera_note']); ?></p>
            </li>
        <?php endif; ?>
    <?php endforeach; ?>
    </ul>
    <?php if ($choose): ?>
        <div class="azp-together" id="azp-combination" tabindex="-1"<?php if(!$sample)echo ' hidden'; ?> data-format="<?php echo esc_attr(wp_json_encode(price_format())); ?>" data-base="<?php echo $main->is_type('variable')?'':esc_attr(wc_get_price_to_display($main)); ?>">
            <?php if ($style['breakdown']): ?>
                <div class="azp-breakdown" data-product="<?php echo esc_attr(trim($summaryName)); ?>" data-remove="<?php echo esc_attr($labels['remove']); ?>">
                    <h3><?php echo esc_html($labels['selection']); ?></h3>
                    <ul><?php sample_lines($parts); ?></ul>
                </div>
            <?php endif; ?>
            <div class="azp-estimate" role="status"><span><?php echo esc_html($labels['total']); ?></span><strong><?php
                echo esc_html(sample_price($parts));
            ?></strong></div>
            <button type="button" class="azp-order"><?php echo icon('plus').esc_html($labels['bundle']); ?></button>
            <a href="#azp-buy" class="azp-choose-option" hidden><?php echo $nb?'Velg variant først':'Vælg variant først'; ?> ↑</a>
        </div>
    <?php endif; ?>
    <div class="azp-feedback" role="status"></div>
    <?php if ($fold): ?></details><?php endif; ?>
    </section>
    <?php if ($review && (!$preview || ($sample && $scene==='review'))) review_dialog($config,$parts,$main); ?>
    <?php
}

function render_films(array $ids, string $title, bool $nb): void {
    if (!$ids) return;
    ?>
    <section id="azp-films" class="azp-section azp-films">
        <h2><?php echo esc_html($title); ?></h2>
        <p><?php echo $nb?'Videoene viser eksempler. Modell og utstyr kan variere. YouTube lastes først når du velger en video.':'Videoerne viser eksempler. Model og udstyr kan variere. YouTube indlæses først, når du vælger en video.'; ?></p>
        <div class="azp-film-grid">
            <?php foreach ($ids as $i=>$id):
                $label=FILM_LABELS[$id][$nb?1:0]??('Video '.($i+1)); ?>
                <div id="azp-video-<?php echo esc_attr($id); ?>" class="azp-film-slot">
                    <a class="azp-film" data-film="<?php echo esc_attr($id); ?>" href="<?php echo esc_url('https://www.youtube.com/watch?v='.$id); ?>" target="_blank" rel="noopener noreferrer">
                        <span class="azp-film-play"><?php echo icon('play'); ?></span><span><?php echo esc_html($label); ?><small>YouTube ↗</small></span>
                    </a>
                </div>
            <?php endforeach; ?>
        </div>
    </section>
    <?php
}

function guide_target($product, array $config): array {
    $path=$config['paths']['guide'];
    $label=$config['labels']['guide'];
    $base=home_url($path);
    if (!in_array($path,['/opsaetningsvejledning/','/instruktioner/'],true)
        || !function_exists('AzomDK\Instruktioner\public_product')
        || !function_exists('AzomDK\Instruktioner\is_guide')) return [$base,$label];
    $page=get_page_by_path('instruktioner',OBJECT,['page']);
    if (!\AzomDK\Instruktioner\is_guide($page) || !is_post_publicly_viewable($page)) return [$base,$label];
    $row=\AzomDK\Instruktioner\public_product(get_post($product->get_id()));
    if (!$row) return [get_permalink($page),$label];
    $blocked=!empty($row['stop']) || ($row['kind']??'')==='hold';
    if (function_exists('AzomDK\Instruktioner\stopped_item') && function_exists('AzomDK\Instruktioner\assemble_item')) {
        $library=\AzomDK\Instruktioner\guide_library();
        if ($library) {
            [$item,$cars]=\AzomDK\Instruktioner\assemble_item($row,$library);
            $blocked=$blocked || \AzomDK\Instruktioner\stopped_item($item,$cars,$library);
        }
    }
    if ($blocked) $label=$config['lang']==='nb'?'Viktig før montering':'Vigtigt før montering';
    return [add_query_arg('vare',$product->get_id(),get_permalink($page)).'#montering',$label];
}

function render_page($product, array $config, array $fragments, bool $preview): void {
    // Let Advanced Product Fields quote chargeable options. A static unit price would understate the total.
    if (str_contains($fragments['form'],'data-wapf-price=')) {
        $config['style']['sticky']='off';
        $config['style']['quantity_total']=false;
        $config['style']['add']='detail';
    }
    $style=$config['style'];
    $nb=$config['lang']==='nb';
    $labels=$config['labels'];
    $copy=copy_data($product,$config);
    $items=accessories($product,$config);
    $available=$product->is_purchasable() && $product->is_in_stock() && str_contains($fragments['form'],'single_add_to_cart_button');
    $choices=$available && $style['add']==='bundle'?array_filter($items,__NAMESPACE__.'\selectable'):[];
    $config['inline']=[];
    if ($style['inline_extras'] && $style['quickview']) {
        foreach ($choices as $item) {
            $sku=(string)$item->get_sku();
            if (!in_array($sku,OPTIONAL_SKUS,true)) continue;
            [$line,$info]=extra_copy($item,$config['lang'],$config['products']);
            if ($line!=='' || $info!=='') $config['inline'][$sku]=(int)$item->get_id();
        }
    }
    $body=description($product,$copy,$config);
    $colourHelp=$style['colour_help'] && missing_colour($product);
    $hasFields=str_contains($fragments['form'],'wapf-input');
    if ($style['colour_help'] && $hasFields && colour_difference($product)) {
        if ($copy['body']==='') $body=preg_replace(COLOUR_COPY,$nb?'Se fargene ved kjøpsknappen':'Se farvevalg ved købsknappen',$body);
        $copy['points']=preg_grep(COLOUR_COPY,$copy['points'],PREG_GREP_INVERT);
    }
    $termsSheet=$style['help'] && $style['terms_sheet'] && $config['paths']['terms']===PATHS['terms'][1];
    if ($colourHelp && $copy['body']==='') $body=colour_help($body,$config);
    $chapters=$style['contents'] || $style['compatibility'] || $style['model_search'] || $style['iso_cable'] ? chapters($body,$config) : [];
    if (isset($chapters['cars'])) $body=cable_references($body,$product,$items,$config);
    if (isset($chapters['cars'])) $body=year_advice($body,$config);
    $fit=$style['compatibility'] && isset($chapters['cars']);
    $fitSheet=$fit && $style['fit_dialog'] && preg_match('~<h3 id="azp-part-cars"[^>]*>[^<]+</h3>\s*<(?:ul|ol)>~su',$body);
    if ($style['model_search'] && isset($chapters['cars'])) $body=model_search($body,$config,$preview);
    if ($copy['extraTitle']!=='' && $copy['extraBody']!=='') {
        $chapters['extra']=$copy['extraTitle'];
        $body.='<h3 id="azp-part-extra" tabindex="-1">'.esc_html($copy['extraTitle']).'</h3>'.wpautop(esc_html($copy['extraBody']));
    }
    $films=$style['films']==='off'?[]:videos($product,$config['individual']);
    if ($style['description']==='clean') $body=link_captions($body,$films);
    $config['picker']=$available && ($choices || $style['sticky']!=='off') ? picker_spec($product,$fragments['form'],$style) : [];
    $bundleExample=$preview && ($config['scene']??'')==='bundle' && $product->is_type('simple')?array_slice($choices,0,2):[];
    if ($bundleExample && $style['bundle_label']) {
        $fragments['form']=cart_button_label($fragments['form'],$labels['bundle']);
    }
    $cta=$style['buttons'];
    $price=$product->get_price_html();
    $css='--ap-action:'.$style['accent'].';--ap-on:'.ink($style['accent']).';--ap-bg:'.$style['background'].';--ap-r:'.(int)$style['radius'].'px';
    $text=static fn($key)=>esc_html($labels[$key]);
    $url=static fn($key)=>esc_url(home_url($config['paths'][$key]));
    $specs=$style['specs'] && $product->has_attributes();
    $reviews=$style['reviews']!=='off' ? $fragments['reviews'] : '';
    $carousel=$style['reviews']==='both' || ($style['reviews']==='full' && !$reviews) ? $fragments['carousel'] : '';
    ?>
    <article id="azp-product" class="azp azp-<?php echo esc_attr($config['layout']); ?> azp-btn-<?php echo esc_attr($style['design']); ?>" style="<?php echo esc_attr($css); ?>" lang="<?php echo $config['lang']; ?>" data-steps="<?php echo (int)$style['steps']; ?>" data-preview="<?php echo (int)$preview; ?>">
        <div class="azp-wrap">
            <?php
            $receipt=$preview ? null : added_items($product,$config['lang']);
            if ($preview && ($config['scene']??'')==='added' && $available) {
                $receipt=['quantity'=>1,'choices'=>[],'extras'=>0];
            }
            if ($receipt):
                $details=[$receipt['quantity'].' × '.$copy['title'],...$receipt['choices']];
                $extraLabel=$receipt['extras']?' + '.$receipt['extras'].' stk. tilbehør':'';
            ?>
                <div class="azp-success" role="status">
                    <div class="azp-confirmed">
                        <span><?php echo icon('tick').$text('added'); ?></span>
                        <?php if ($style['added_details']): ?><small><?php echo esc_html(implode(' · ',$details).$extraLabel); ?></small><?php endif; ?>
                    </div>
                    <a href="<?php echo esc_url(wc_get_cart_url()); ?>"><?php echo $text('basket'); ?></a>
                    <a href="<?php echo esc_url(wc_get_checkout_url()); ?>"><?php echo $text('checkout').icon('send'); ?></a>
                </div>
            <?php endif; ?>
            <div class="azp-lead azp-mobile-<?php echo esc_attr($style['mobile']); ?><?php if ($style['mobile']==='buy') echo ' azp-mobile-compact'.($style['mobile_extras']?'':' azp-copy-first'); ?>">
                <?php render_gallery(gallery($product),$films,$config); ?>
                <div class="azp-side">
                    <section class="azp-summary">
                        <?php if ($style['sku'] && $product->get_sku() || $style['copy']): ?>
                        <div class="azp-kicker">
                            <?php if ($style['sku'] && $product->get_sku()): ?><span>Varenr. <?php echo esc_html($product->get_sku()); ?></span><?php endif; ?>
                            <?php if ($style['copy']): ?><button type="button" class="azp-copy"><?php echo icon('link'); ?> <?php echo $nb?'Kopier lenke':'Kopiér link'; ?></button><?php endif; ?>
                        </div>
                        <?php endif; ?>
                        <h1 class="azp-title"><?php echo esc_html($copy['title']); ?></h1>
                        <?php if ($copy['subtitle']): ?><p class="azp-sub"><?php echo esc_html($copy['subtitle']); ?></p><?php endif; ?>
                        <?php if ($fit || ($items && $style['jump_extras'])): ?>
                            <div class="azp-shortcuts">
                                <?php if ($fit): ?><a class="azp-fit" href="#azp-part-cars"<?php if($fitSheet) echo ' data-sheet="azp-fit-dialog"'; ?>><?php echo $text('cars').icon('down'); ?></a><?php endif; ?>
                                <?php if ($items && $style['jump_extras']): ?><a class="azp-jump" href="#azp-extras"><?php echo $text('extras'); ?><span><?php echo count($items); ?></span><?php echo icon('down'); ?></a><?php endif; ?>
                            </div>
                        <?php endif; ?>
                        <?php if ($style['chips'] && $copy['tags']): ?>
                            <ul class="azp-tags">
                                <?php foreach (feature_tags($copy['tags'],$product,$config) as $i=>$tag):
                                    $original=$copy['tags'][$i];
                                    $quickId=$tag!==$original?($config['inline'][OPTIONAL_SKUS[$original]??'']??0):0; ?>
                                    <?php if ($quickId): ?>
                                        <li class="azp-tag-action"><a class="azp-inline" data-sheet="azp-quick-<?php echo $quickId; ?>" href="#azp-extra-<?php echo $quickId; ?>"><?php echo esc_html($tag).icon('next'); ?></a></li>
                                    <?php else: ?><li><?php echo esc_html($tag); ?></li><?php endif; ?>
                                <?php endforeach; ?>
                            </ul>
                        <?php endif; ?>
                        <?php if ($style['rating'] && $style['reviews']!=='off' && $fragments['rating']): ?><div class="azp-rating"><?php echo $fragments['rating']; ?></div><?php endif; ?>
                        <?php if ($copy['intro']): ?><p class="azp-intro"><?php echo esc_html($copy['intro']); ?></p><?php endif; ?>
                        <?php if ($copy['points']): ?>
                            <ul class="azp-points"><?php foreach ($copy['points'] as $point): ?><li><?php echo icon('tick'); ?><span><?php echo esc_html($point); ?></span></li><?php endforeach; ?></ul>
                        <?php endif; ?>
                        <?php if ($copy['fit']): ?><p class="azp-note"><?php echo esc_html($copy['fit']); ?></p><?php endif; ?>
                        <?php if ($colourHelp): ?><p class="azp-note"><a class="azp-sheet-link" href="<?php echo $url('contact'); ?>"><?php echo icon('help').$text('colour').icon('send'); ?></a></p><?php endif; ?>
                        <div class="azp-buy" id="azp-buy" tabindex="-1" data-colour="<?php echo esc_attr($labels['choose_colour']); ?>"
                             data-model="<?php echo esc_attr($labels['choose_model']); ?>" data-options="<?php echo esc_attr($labels['options']); ?>">
                            <?php if ($available): ?><span class="azp-feedback" role="status" data-pending="<?php echo esc_attr($labels['pending']); ?>"></span><?php endif; ?>
                            <div class="azp-money">
                                <div class="azp-price"><?php echo wp_kses_post($price); ?></div>
                                <?php if ($style['stock'] && !$product->is_type('variable')):
                                    $stock=$product->is_on_backorder(1)?($nb?'Restordre':'I restordre'):($product->is_in_stock()?'På lager':($nb?'Utsolgt':'Udsolgt')); ?>
                                    <span class="azp-stock azp-stock-<?php echo esc_attr($product->get_stock_status()); ?>"><?php echo esc_html($stock); ?></span>
                                <?php endif; ?>
                            </div>
                            <?php if ($preview && ($config['scene']??'')==='saved' && $available && $fitSheet && str_contains($body,' data-find-saved=')): ?>
                                <div class="azp-saved-example"><strong>Min bil · Bilfinder</strong>
                                    <button type="button" class="azp-saved"><?php echo $text('find_saved'); ?></button>
                                </div>
                            <?php endif; ?>
                            <div class="azp-native"><?php echo $fragments['form']; ?></div>
                            <?php if ($hasFields): ?><p role="status" class="azp-field-hint" hidden></p><?php endif; ?>
                            <?php $quantityExample=quantity_example($product,$config,$preview);
                            if ($available && $style['quantity_total'] && (!$preview || $quantityExample) && !$product->is_sold_individually()):
                                $unit=$product->is_type('variable')?'':wc_get_price_to_display($product); ?>
                                <div class="azp-quantity-total" role="status"<?php if (!$quantityExample) echo ' hidden'; ?> data-format="<?php echo esc_attr(wp_json_encode(price_format())); ?>" data-base="<?php echo esc_attr($unit); ?>">
                                    <span><?php if ($quantityExample) echo '2 × '.esc_html(plain(wc_price($unit))); ?></span><span><?php echo $text('total'); ?> <strong><?php if ($quantityExample) echo esc_html(plain(wc_price(2*$unit))); ?></strong></span>
                                </div>
                            <?php endif; ?>
                            <?php if ($available && !$preview): ?><input type="hidden" name="azp_return" form="azp-form-<?php echo $product->get_id(); ?>" value="<?php echo $product->get_id(); ?>"><?php endif; ?>
                            <?php if ($available && $product->is_type('variable')): ?><p class="azp-option-hint" role="status" data-loading="<?php echo esc_attr($labels['checking_choices']); ?>"><?php echo $nb?'Velg en variant for å fortsette.':'Vælg en variant for at fortsætte.'; ?></p><?php endif; ?>
                            <?php if ($choices): ?>
                                <a class="azp-count-chosen" href="#azp-combination" data-caption="<?php echo esc_attr($labels['selection']); ?>"
                                   <?php if ($bundleExample && $style['breakdown'] && $style['review_sheet']) echo 'aria-haspopup="dialog"'; ?>
                                   <?php if ($style['bundle_label']): ?>data-bundle-label="<?php echo esc_attr($labels['bundle']); ?>"<?php endif; ?>
                                   <?php if (!$bundleExample) echo 'hidden'; ?>><?php
                                    if ($bundleExample) echo $text('selection').' ('.count($bundleExample).') · '.esc_html(sample_price(array_merge([$product],$bundleExample)));
                                ?></a>
                            <?php endif; ?>
                            <?php if ($available && $cta==='fast'): ?><button type="button" class="azp-second azp-fast"><?php echo $text('now').icon('send'); ?></button><?php endif; ?>
                            <?php if ($available && $cta==='pair' && $items): ?><a class="azp-second" href="#azp-extras"><?php echo $text('extras').icon('down'); ?></a><?php endif; ?>
                            <?php if ($cta==='advice' || !$available): ?>
                                <details class="azp-advice"><summary><?php echo icon('help').($available?$text('fit'):$text('contact')).icon('down'); ?></summary>
                                    <?php if ($fit): ?><a href="#azp-part-cars"<?php if($fitSheet) echo ' data-sheet="azp-fit-dialog"'; ?>><?php echo $text('cars').icon('down'); ?></a><?php endif; ?>
                                    <p><?php echo $text('advice'); ?></p><a href="<?php echo $available?esc_url(fit_contact($config)):$url('contact'); ?>"><?php echo $text('contact'); ?> →</a>
                                </details>
                            <?php endif; ?>
                        </div>
                        <div class="azp-links">
                            <?php if ($style['details'] && ($body || $specs)): ?><a href="#azp-description"><?php echo $text('description').icon('down'); ?></a><?php endif; ?>
                            <?php if ($style['help']): [$instructions,$label]=guide_target($product,$config); ?>
                                <a href="<?php echo $url('terms'); ?>"<?php if ($termsSheet) echo ' data-sheet="azp-terms-dialog"'; ?>><?php echo icon('box').$text('terms'); ?></a>
                                <a href="<?php echo esc_url($instructions); ?>"><?php echo icon('book').esc_html($label); ?></a>
                            <?php endif; ?>
                        </div>
                    </section>
                        <?php if ($style['extras']!=='grid') render_extras($items,$config,$product,$choices,$preview); ?>
                </div>
            </div>
            <?php if ($style['extras']==='grid') render_extras($items,$config,$product,$choices,$preview); ?>
            <?php if ($carousel): ?><div class="azp-spotlight"><?php echo $carousel; ?></div><?php endif; ?>
            <?php if ($style['films']==='before') render_films($films,$labels['films'],$nb); ?>
            <?php if ($body || $specs): ?>
            <section id="azp-description" class="azp-section azp-description"<?php if ($style['desktop_columns']) echo ' data-columns'; ?>>
                <div class="azp-overview">
                    <h2><?php echo $text('description'); ?></h2>
                    <?php if ($style['contents'] && count($chapters)>1): ?>
                        <nav aria-label="<?php echo esc_attr($labels['description']); ?>">
                            <?php foreach ($chapters as $slug=>$label): ?><a href="#azp-part-<?php echo $slug; ?>"><?php echo esc_html($label).icon('down'); ?></a><?php endforeach; ?>
                            <a href="#azp-buy"><?php echo $text('back'); ?> ↑</a>
                        </nav>
                    <?php endif; ?>
                </div>
                <div class="azp-copy-body">
                    <?php if ($style['heading']==='auto' && $copy['name']!==$copy['title']): ?><p class="azp-fullname"><?php echo esc_html($copy['name']); ?></p><?php endif; ?>
                    <?php echo $body; ?>
                    <?php if ($specs): ?><div class="azp-specs"><?php wc_display_product_attributes($product); ?></div><?php endif; ?>
                </div>
            </section>
            <?php endif; ?>
            <?php if ($style['films']==='after') render_films($films,$labels['films'],$nb); ?>
            <?php if ($reviews): ?><section class="azp-section azp-reviews" id="azp-reviews"><h2><?php echo $text('reviews'); ?></h2><?php echo $reviews; ?></section><?php endif; ?>
        </div>
        <?php if ($fitSheet && (!$preview || ($config['scene']??'')==='fit')) fit_dialog($config,$preview,$body); ?>
        <?php if ($termsSheet && (!$preview || ($config['scene']??'')==='terms')) terms_dialog($config,$preview); ?>
        <?php if ($preview && ($config['scene']??'')==='quick' && !$items && $style['quickview'] && has_term('tilbehor','product_cat',$product->get_id())) {
            [$line,$info]=extra_copy($product,$config['lang'],$config['products']);
            if ($line!=='' || $info!=='') extra_dialog($product,$line,$info,'',$available && selectable($product),$config,true);
        } ?>
        <?php if ($config['picker'] && ((!$preview && !$choices) || ($preview && ($config['scene']??'')==='picker'))) {
            review_dialog($config,$preview?[$product]:[],$product);
        } ?>
        <?php if ($style['sticky']!=='off' && $available): ?>
            <div class="azp-sticky azp-sticky-<?php echo esc_attr($style['sticky']); ?>" hidden
                 <?php if (!$style['quantity_total'] && !$product->is_sold_individually()): ?>
                 data-format="<?php echo esc_attr(wp_json_encode(price_format())); ?>" data-base="<?php echo $product->is_type('variable')?'':esc_attr(wc_get_price_to_display($product)); ?>"
                 <?php endif; ?>
                 data-early="<?php echo (int)$style['mobile_early']; ?>" data-direct="<?php echo (int)$style['mobile_direct']; ?>"
                 data-cart="<?php echo esc_attr($labels['cart']); ?>" data-bundle="<?php echo esc_attr($labels['bundle']); ?>"
                 data-options="<?php echo esc_attr($labels['options']); ?>" data-colour="<?php echo esc_attr($labels['choose_colour']); ?>"
                 data-amount="<?php echo esc_attr($labels['amount_error']); ?>">
                <span id="azp-dock-product"><?php echo esc_html($copy['title']); ?></span>
                <div class="azp-dock-total"><strong id="azp-dock-price"><?php echo wp_kses_post($price); ?></strong>
                    <a class="azp-dock-review" hidden></a>
                    <?php if ($preview && $style['mobile_direct'] && $product->is_type('simple')): ?>
                        <small class="azp-dock-title" hidden><?php echo esc_html($copy['title']); ?></small>
                    <?php else: ?><small hidden></small><?php endif; ?>
                </div>
                <a href="#azp-buy" data-selection="<?php echo esc_attr($labels['selection']); ?>"><?php echo $text('back'); ?></a>
                <?php if ($style['mobile_direct']): ?>
                    <button class="azp-dock-buy" type="button" aria-describedby="azp-dock-product azp-dock-price" hidden><?php echo $text(initial_action($product,$fragments['form'])); ?></button>
                <?php endif; ?>
            </div>
        <?php endif; ?>
    </article>
    <?php
}
