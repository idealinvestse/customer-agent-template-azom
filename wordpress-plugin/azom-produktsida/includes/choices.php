<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

// This item has no SKU. Verify both the catalog identity and the model-specific source wording.
const ISO_CABLE_ID=7272;
const ISO_PATTERN='~\b52[-\s](?:pin|bens?|polet)\b~iu';

function fit_contact(array $config): string {
    $path=$config['paths']['contact'];
    // Keep custom destinations intact. Only the topic travels to Contact, never the entered car or search.
    if ($config['style']['car_topic'] && $path===PATHS['contact'][1] && function_exists('AzomDK\Contact\get_settings')) {
        return add_query_arg('emne','compatibility',home_url($path));
    }
    return home_url($path);
}

function quantity_example($product,array $config,bool $preview): bool {
    if (!$preview || ($config['scene']??'')!=='quantity' || !$config['style']['quantity_total']
        || !$product->is_type('simple') || $product->is_sold_individually()
        || !$product->is_purchasable() || !$product->is_in_stock()
        || !$product->has_enough_stock(2) || $product->get_min_purchase_quantity()!=1) return false;
    $max=$product->get_max_purchase_quantity();
    return $max==-1 || $max>=2;
}

function mentions_iso_cable($main): bool {
    return in_array($main->get_id(),[9464,6168,6132,3449,3394,3395,3391],true)
        && preg_match('~\bMX4\b~iu',plain($main->get_name()))
        && preg_match(ISO_PATTERN,plain($main->get_description()));
}

function iso_cable($item): bool {
    return eligible($item) && $item->get_id()===ISO_CABLE_ID
        && has_term('tilbehor','product_cat',ISO_CABLE_ID)
        && preg_match('~\bISO[- ]kabel\b.*\b52-polet\b~iu',plain($item->get_name()));
}

function cable_references(string $html, $main, array $items, array $config): string {
    if (!$config['style']['iso_cable'] || !mentions_iso_cable($main) || !array_filter($items,__NAMESPACE__.'\iso_cable')) return $html;
    $link=' <a class="azp-cable" href="#azp-extra-'.ISO_CABLE_ID.'">'.esc_html($config['labels']['see_cable']).'</a>';
    // A row can cover several model years. Retain all of it, including any narrower adapter condition.
    return preg_replace_callback('~(<h3 id="azp-part-cars"[^>]*>[^<]+</h3>\s*<(?:ul|ol)>)(.*?)(</(?:ul|ol)>)~su',
        static fn($block)=>$block[1].preg_replace_callback('~<li>(.*?)</li>~su',
            static fn($row)=>preg_match(ISO_PATTERN,plain($row[1]))?'<li>'.$row[1].$link.'</li>':$row[0],$block[2]).$block[3],$html,1);
}

// Short, factual choices from the accessory descriptions. Never infer compatibility, discounts or inclusion.
const EXTRA_COPY=[
    '300010'=>[
        ['Trådløs forbindelse til din telefon','Tilføjer indbygget, trådløs Apple CarPlay og Android Auto til bilradioen. Vælg pakken, når du bestiller radioen.'],
        ['Trådløs tilkobling til telefonen','Legger til innebygd, trådløs Apple CarPlay og Android Auto i bilradioen. Velg pakken når du bestiller radioen.'],
    ],
    '300420'=>[
        ['Lydprocessor og RCA-udgange','Til dig, der vil justere lyden eller bruge en ekstern forstærker. Bilradioen leveres med indbygget DSP og RCA-lavniveauudgange.'],
        ['Lydprosessor og RCA-utganger','For deg som vil justere lyden eller bruke en ekstern forsterker. Bilradioen leveres med innebygd DSP og RCA-lavnivåutganger.'],
    ],
    '201016'=>[
        ['Digitalradio via USB','DAB/DAB+-modtageren tilsluttes via USB og understøtter automatisk kanalsøgning. Aktiv filmantenne er ekstraudstyr.'],
        ['Digitalradio via USB','DAB/DAB+-mottakeren kobles til via USB og støtter automatisk kanalsøk. Aktiv filmantenne er tilleggsutstyr.'],
    ],
    '201014'=>[
        ['Kablet kamera med 170° synsvinkel','Til dig, der vil montere et nyt bakkamera. Kameraet bruger 12 V og har RCA-videoudgang. Du kan vælge mellem PAL og NTSC.'],
        ['Kablet kamera med 170° synsvinkel','For deg som vil montere et nytt ryggekamera. Kameraet bruker 12 V og har RCA-videoutgang. Du kan velge mellom PAL og NTSC.'],
    ],
    '201022'=>[
        ['Behold bilens originale bakkamera','En konverter fra RGB til AV til udvalgte modeller fra VW, Seat og Skoda. Tjek kameraets stik og signal før køb. Adapteren sendes sammen med bilradioen.'],
        ['Behold bilens originale ryggekamera','En omformer fra RGB til AV for utvalgte modeller fra VW, Seat og Skoda. Sjekk kameraets kontakt og signal før kjøp. Adapteren sendes sammen med bilradioen.'],
    ],
    '201018'=>[
        ['Frontkamera med USB og 140° synsvinkel','Vis billedet fra frontkameraet på bilradioens skærm i realtid. Kameraet overfører videosignalet via USB.'],
        ['Frontkamera med USB og 140° synsvinkel','Vis bildet fra frontkameraet på skjermen til bilradioen i sanntid. Kameraet overfører videosignalet via USB.'],
    ],
    '201017'=>[
        ['Se dæktrykket på bilradioen','Sensorer måler dæktrykket og viser det på bilradioen. Kontrollér, hvilken type sensor du har brug for, inden du bestiller.'],
        ['Se dekktrykket på bilradioen','Sensorer måler dekktrykket og viser det på bilradioen. Sjekk hvilken type sensor du trenger før du bestiller.'],
    ],
    '201020'=>[
        ['Læs bilens fejlkoder','Adapteren kan vise fejlkoder og motordata. Hvilke data der er tilgængelige, afhænger af bilen. Tjek, at bilen understøtter OBD2.'],
        ['Les bilens feilkoder','Adapteren kan vise feilkoder og motordata. Hvilke data som er tilgjengelige, avhenger av bilen. Sjekk at bilen støtter OBD2.'],
    ],
    'iso52'=>[
        ['Kun til modeller med 52-polet stik','Kontrollér bilens stik og bemærkningerne i modellisten. Nogle modeller og årgange kræver dette ISO-kabel.'],
        ['Kun for modeller med 52-polet kontakt','Kontroller bilens kontakt og merknadene i modellisten. Enkelte modeller og årsmodeller krever denne ISO-kabelen.'],
    ],
];

function extra_copy($item, string $lang, array $products=[]): array {
    $manual=$products[$item->get_id()]['text'][$lang]??[];
    $key=iso_cable($item)?'iso52':(string)$item->get_sku();
    [$line,$info]=EXTRA_COPY[$key][$lang==='nb'?1:0]??['',''];
    $line=$manual['extra_line']??$line;
    $info=$manual['extra_info']??$info;
    return [guaranteed($line)?'':$line,guaranteed($info)?'':$info];
}

function detail_picture($item): string {
    $id=$item->get_image_id();
    $url=$id?wp_get_attachment_image_url($id,'woocommerce_single'):false;
    return $url?:wc_placeholder_img_src();
}

function extra_dialog($item,string $line,string $info,string $context,bool $choose,array $config,bool $example,$main=null): void {
    $id=$item->get_id();
    $nb=$config['lang']==='nb';
    $text=static fn($k)=>esc_html($config['labels'][$k]);
    $title='azp-quick-title-'.$id;
    $tag=$example?'div':'dialog';
    ?>
    <<?php echo $tag; ?> class="azp-sheet azp-quick<?php if($example)echo ' azp-sheet-example'; ?>" id="azp-quick-<?php echo $id; ?>" aria-labelledby="<?php echo $title; ?>">
        <div class="azp-sheet-head">
            <span><?php echo $text('extras'); ?></span>
            <button type="button" class="azp-sheet-close" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
        </div>
        <div class="azp-sheet-body">
            <img class="azp-sheet-photo" width="360" height="210" alt="" <?php echo $example?'src':'data-photo'; ?>="<?php echo esc_url(detail_picture($item)); ?>">
            <h3 id="<?php echo $title; ?>"><?php echo esc_html(plain($item->get_name())); ?></h3>
            <p class="azp-sheet-price"><?php echo wp_kses_post($item->get_price_html()); ?></p>
            <p><?php echo nl2br(esc_html($info?:$line)); ?></p>
            <?php if ($context!==''): ?><p class="azp-sheet-note"><?php echo icon('box').esc_html($context); ?></p><?php endif; ?>
            <a class="azp-sheet-link" href="<?php echo esc_url($item->get_permalink()); ?>"><?php echo $text('full').icon('send'); ?></a>
        </div>
        <?php if ($choose): ?>
            <div class="azp-sheet-foot">
                <?php if ($main && $config['style']['compare_price']):
                    $show=$example && $main->is_type('simple'); ?>
                    <div class="azp-prospect" data-with="<?php echo $text('with_extra'); ?>" data-without="<?php echo $text('without_extra'); ?>"<?php if (!$show) echo ' hidden'; ?>>
                        <span><?php echo $text('with_extra'); ?></span>
                        <strong><?php if ($show) echo esc_html(plain(wc_price(wc_get_price_to_display($main)+wc_get_price_to_display($item)))); ?></strong>
                    </div>
                <?php endif; ?>
                <button class="azp-toggle-extra" type="button" data-choose="<?php echo $text('choose'); ?>" data-remove="<?php echo $text('remove'); ?>"><?php echo icon('plus'); ?><span><?php echo $text('choose'); ?></span></button>
            </div>
        <?php endif; ?>
    </<?php echo $tag; ?>>
    <?php
}

// Preview uses a static sample. In the shop the single WooCommerce form is the source of every row.
function sample_lines(array $parts,bool $extrasOnly=false): void {
    foreach ($parts as $index=>$part): ?>
        <li><span><?php if (!$index || $extrasOnly) echo '1 × '; ?><?php echo esc_html(trim(explode('|',plain($part->get_name()))[0])); ?></span>
            <strong><?php echo esc_html(plain(wc_price(wc_get_price_to_display($part)))); ?></strong>
            <?php if ($index || $extrasOnly): ?><button type="button" disabled>×</button><?php endif; ?>
        </li>
    <?php endforeach;
}

function sample_price(array $parts): string {
    return $parts?plain(wc_price(array_sum(array_map(static fn($v)=>wc_get_price_to_display($v),$parts)))):'';
}

function review_dialog(array $config,array $parts,$main): void {
    $nb=$config['lang']==='nb';
    $text=static fn($k)=>esc_html($config['labels'][$k]);
    $tag=$parts?'div':'dialog';
    $steps=$parts && $config['style']['steps'] && !$main->is_sold_individually();
    $picker=$config['picker']??[];
    $title=trim(explode('|',plain($main->get_name()))[0]);
    $unpriced=$parts && $main->is_type('variable');
    ?>
    <<?php echo $tag; ?> class="azp-sheet azp-selection<?php if ($parts) echo ' azp-sheet-example'; ?>" id="azp-selection" aria-labelledby="azp-selection-title"<?php if ($picker): ?>
        data-product="<?php echo esc_attr($title); ?>" data-format="<?php echo esc_attr(wp_json_encode(price_format())); ?>" data-base="<?php echo $main->is_type('variable')?'':esc_attr(wc_get_price_to_display($main)); ?>"
    <?php endif; ?>>
        <div class="azp-sheet-head">
            <h3 id="azp-selection-title"><?php echo $text('selection'); ?></h3>
            <button type="button" class="azp-sheet-close" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
        </div>
        <div class="azp-sheet-body">
            <div class="azp-review-main">
                <span><?php if ($parts) echo '1 × '.esc_html($title); ?></span>
                <strong><?php if ($parts) echo $unpriced?wp_kses_post($main->get_price_html()):esc_html(sample_price([$main])); ?></strong>
            </div>
            <?php if ($picker): ?>
                <div class="azp-picker" role="group" aria-labelledby="azp-picker-title"<?php if (!$parts) echo ' hidden'; ?>>
                    <strong id="azp-picker-title"><?php echo $text('choose_'.$picker['kind']); ?></strong>
                    <div><?php foreach ($picker['values'] as [$value,$name]): ?>
                        <button type="button" aria-pressed="false" data-value="<?php echo esc_attr($value); ?>"><?php echo esc_html($name); ?></button>
                    <?php endforeach; ?></div>
                    <small role="status" hidden></small>
                </div>
            <?php endif; ?>
            <div class="azp-adjust"<?php if (!$steps) echo ' hidden'; ?>>
                <div class="azp-stepper" role="group" aria-label="<?php echo $nb?'Antall hovedprodukter':'Antal hovedprodukter'; ?>"<?php if (!$steps) echo ' hidden'; ?>>
                    <button type="button" aria-label="<?php echo $nb?'Reduser antall':'Sænk antal'; ?>">−</button>
                    <span>1</span>
                    <button type="button" aria-label="<?php echo $nb?'Øk antall':'Øg antal'; ?>">+</button>
                </div>
                <button type="button" class="azp-edit" hidden><?php echo $text('edit_choice'); ?></button>
            </div>
            <ul class="azp-lines"><?php sample_lines(array_slice($parts,1),true); ?></ul>
            <?php if ($config['style']['camera_check']): ?><p class="azp-camera-note" hidden><?php echo $text('camera_note'); ?></p><?php endif; ?>
        </div>
        <div class="azp-sheet-foot">
            <div class="azp-restore" hidden>
                <span role="status" data-removed="<?php echo $text('removed'); ?>"></span>
                <button type="button"><?php echo $text('undo'); ?></button>
            </div>
            <div class="azp-review-price" role="status"<?php if ($unpriced) echo ' hidden'; ?>><span><?php echo $text('total'); ?></span><strong><?php if (!$unpriced) echo esc_html(sample_price($parts)); ?></strong></div>
            <button class="azp-review-action" type="button" data-cart="<?php echo $text('cart'); ?>" data-bundle="<?php echo $text('bundle'); ?>"<?php if ($parts && $picker) echo ' disabled'; ?>><?php echo icon('plus'); ?><span><?php echo $text(count($parts)===1?'cart':'bundle'); ?></span></button>
        </div>
    </<?php echo $tag; ?>>
    <?php
}

function terms_dialog(array $config,bool $example): void {
    $nb=$config['lang']==='nb';
    $tag=$example?'div':'dialog';
    ?>
    <<?php echo $tag; ?> id="azp-terms-dialog" class="azp-sheet azp-terms<?php if($example)echo ' azp-sheet-example'; ?>" aria-labelledby="azp-terms-title">
        <div class="azp-sheet-head">
            <h3 id="azp-terms-title"><?php echo esc_html($config['labels']['terms']); ?></h3>
            <button type="button" class="azp-sheet-close" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
        </div>
        <div class="azp-sheet-body">
            <p class="azp-terms-status" role="status">Henter vilkår…</p>
            <div class="azp-terms-answers"></div>
        </div>
        <div class="azp-sheet-foot">
            <a class="azp-sheet-link" target="_blank" rel="noopener" href="<?php echo esc_url(home_url($config['paths']['terms'])); ?>"><?php echo esc_html($config['labels']['terms_full']).icon('send'); ?></a>
        </div>
    </<?php echo $tag; ?>>
    <?php
}

function fit_dialog(array $config,bool $example,string $body): void {
    $text=static fn($k)=>esc_html($config['labels'][$k]);
    $nb=$config['lang']==='nb';
    $tag=$example?'div':'dialog';
    ?>
    <<?php echo $tag; ?> class="azp-sheet azp-fit-dialog<?php if ($example) echo ' azp-sheet-example'; ?>" id="azp-fit-dialog" aria-labelledby="azp-fit-title">
        <div class="azp-sheet-head">
            <h2 id="azp-fit-title"><?php echo $text('fit'); ?></h2>
            <button type="button" class="azp-sheet-close" aria-label="<?php echo $nb?'Lukk':'Luk'; ?>"><?php echo icon('close'); ?></button>
        </div>
        <div class="azp-sheet-body">
            <p class="azp-fit-intro"><?php echo $text('check_models'); ?></p>
            <div class="azp-fit-rows"><?php
                if ($example && preg_match('~<h3 id="azp-part-cars"[^>]*>.*?</h3>\s*(?:<div class="azp-models".*?</div>.*?</div>\s*)?(<(?:ul|ol)>.*?</(?:ul|ol)>)~su',$body,$matches)) {
                    echo $matches[1];
                }
            ?></div>
        </div>
        <div class="azp-sheet-foot">
            <a class="azp-sheet-link" href="#azp-part-cars"><?php echo $text('all_models').icon('down'); ?></a>
            <a class="azp-contact" href="<?php echo esc_url(fit_contact($config)); ?>"><?php echo $text('contact').icon('send'); ?></a>
        </div>
    </<?php echo $tag; ?>>
    <?php
}
