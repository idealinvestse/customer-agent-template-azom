<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

use SW_WAPF\Includes\Classes\Field_Groups;

// Some simple products have their own required options in Advanced Product Fields.
function has_product_fields($product): bool {
    if (!is_callable([Field_Groups::class,'product_has_field_group'])) return false;
    try { return (bool)Field_Groups::product_has_field_group($product); }
    catch (\Throwable $e) { return true; } // Leave the full product form in charge if options cannot be verified.
}

function product_fields($product): array {
    if (!is_callable([Field_Groups::class,'get_field_groups_of_product'])) return [];
    $result=[];
    try { $groups=Field_Groups::get_field_groups_of_product($product); }
    catch (\Throwable $e) { return []; }
    foreach ($groups as $group) {
        foreach ($group->fields??[] as $field) {
            if (!in_array($field->type??'',['select','radio'],true) || !is_array($field->options??null)
                || !is_array($field->options['choices']??null) || empty($field->id) || !is_string($field->label??null)) continue;
            $result[$field->id]=$field;
        }
    }
    return $result;
}

function field_kind(string $label): string {
    if (preg_match('~\b(?:farve|farge|colour|color)\b~iu',$label)) return 'colour';
    if (preg_match('~\bmodell?\b~iu',$label)) return 'model';
    return 'options';
}

function initial_action($product,string $form): string {
    if ($product->is_type('variable')) return preg_match('~attribute_[^"]*(?:farve|farge|colour|color)~i',$form)?'choose_colour':'options';
    if (preg_match('~<select\b[^>]*data-azp-kind="(colour|model|options)"[^>]*>\s*<option value=""~i',$form,$match)) {
        return $match[1]==='options'?'options':'choose_'.$match[1];
    }
    return 'cart';
}

function colour_choices($product): array {
    foreach (product_fields($product) as $field) {
        if (field_kind($field->label)!=='colour') continue;
        $labels=array_filter(array_map(__NAMESPACE__.'\plain',array_column($field->options['choices'],'label')));
        if (count($labels)>1) return array_values($labels);
    }
    return [];
}

const COLOUR_COPY='~fås i farverne sort og hvid/sølv~iu';

function colour_difference($product): array {
    if (!$product->is_type('simple') || !preg_match(COLOUR_COPY,plain($product->get_description()))) return [];
    $labels=colour_choices($product);
    return $labels && !preg_grep('~^hvid/sølv$~iu',$labels)?$labels:[];
}

// Only fold a generated caption when both models and their exact year ranges remain in the buttons.
function repeats_model_pair(string $caption, array $choices): bool {
    if ($caption==='' || count($choices)!==2) return false;
    $make='';
    $segments=[];
    foreach ($choices as $choice) {
        $label=plain($choice['label']??'');
        // A button can add a platform code such as (B8). Keep it in the label.
        if (!preg_match('~^([A-Z0-9]+) ([A-Z0-9 -]{1,24})(?: \([A-Z]\d{1,2}\))? (\(\d{4}[-–]\d{4}\))$~iuD',$label,$parts)) return false;
        if ($make!=='' && strcasecmp($parts[1],$make)!==0) return false;
        $make=$parts[1];
        $segments[]=$parts[2].' '.$parts[3];
    }
    return strcasecmp($caption,$make.' '.implode(' ',$segments))===0;
}

// The original select remains the only successful control. Never mirror priced or conditional choices.
function field_buttons(string $select, $field, string $autoCaption=''): string {
    $choices=$field->options['choices']??[];
    $pricing=(array)($field->pricing??[]);
    if ($field->type!=='select' || empty($field->required) || !empty($field->conditionals) || !empty($pricing['enabled'])
        || count($choices)<2 || count($choices)>4 || preg_match('~\s(?:disabled|multiple|data-wapf-price)\b~i',$select)) return '';
    $kind=field_kind($field->label);
    if (!in_array($kind,['colour','model'],true)) return '';
    $buttons='';
    foreach ($choices as $option) {
        $slug=(string)($option['slug']??'');
        $label=plain($option['label']??'');
        if ($slug==='' || $label==='' || ($option['pricing_type']??'none')!=='none' || !empty($option['pricing_amount'])
            || !str_contains($select,'value="'.esc_attr($slug).'"')) return '';
        $buttons.='<button type="button" role="radio" aria-checked="'.(!empty($option['selected'])?'true':'false')
            .'" data-value="'.esc_attr($slug).'">'.esc_html($label).'</button>';
    }
    $pair=$kind==='model' && repeats_model_pair($autoCaption,$choices)?' azp-model-pair':'';
    return '<div class="azp-field-options azp-field-'.$kind.$pair.'" role="radiogroup" aria-required="true" aria-label="'
        .esc_attr(plain($field->label)).'">'.$buttons.'</div>';
}

function adapt_fields(string $form, $product, array $config): string {
    if (!str_contains($form,'wapf-input')) return $form;
    $fields=product_fields($product);
    if (!$fields) return $form;
    $autoCaption='';
    if ($config['style']['mobile']==='buy' && $config['style']['heading']==='auto'
        && trim($config['individual']['text'][$config['lang']]['subtitle']??'')==='') {
        $autoCaption=name_parts(plain($product->get_name()))[1]??'';
    }
    return preg_replace_callback('~<select\b[^>]*>.*?</select>~is',static function ($match) use ($fields,$config,$autoCaption) {
        $select=$match[0];
        if (!preg_match('~\bname="wapf\[field_([a-z0-9_-]+)\]"~i',$select,$id) || !isset($fields[$id[1]])) return $select;
        $field=$fields[$id[1]];
        $buttons=$config['style']['field_buttons']?field_buttons($select,$field,$autoCaption):'';
        $html=new \WP_HTML_Tag_Processor($select);
        if (!$html->next_tag('SELECT') || !$html->has_class('wapf-input')) return $select;
        $html->set_attribute('data-azp-kind',field_kind($field->label));
        if (!$html->get_attribute('aria-label')) $html->set_attribute('aria-label',plain($field->label));
        return $html->get_updated_html().$buttons;
    },$form);
}

// The picker only mirrors one verified group. The browser checks the source again before every change.
function picker_spec($product,string $form,array $style): array {
    if (!$style['mobile_picker'] || !$style['breakdown'] || !$style['review_sheet'] || str_contains($form,'data-wapf-price')) return [];
    $values=[];
    if ($product->is_type('variable')) {
        if (str_contains($form,'wapf-input') || substr_count($form,'class="variations-2"')!==1
            || initial_action($product,$form)!=='choose_colour' || ambiguous_variants($product)) return [];
        preg_match_all('~<label class="variation"[^>]*>([^<]+)<input\b[^>]*\bname="attribute_[^"]+"[^>]*\bvalue="([^"]+)"~iu',$form,$matches,PREG_SET_ORDER);
        foreach ($matches as $option) $values[]=[plain($option[2]),plain($option[1])];
        $kind='colour';
    } elseif (str_contains($form,'wapf-input')) {
        $fields=product_fields($product);
        if (count($fields)!==1) return [];
        $field=reset($fields);
        $kind=field_kind($field->label);
        if ($field->type==='select') {
            if (!$style['field_buttons'] || !str_contains($form,'class="azp-field-options azp-field-'.$kind)) return [];
        } elseif ($field->type==='radio' && preg_match('~^\s*type\s*:?\s*$~iu',$field->label)) {
            $kind='type';
        } else return [];
        if (empty($field->required) || !empty($field->conditionals) || !empty(((array)($field->pricing??[]))['enabled'])) return [];
        foreach ($field->options['choices'] as $entry) {
            if (($entry['pricing_type']??'none')!=='none' || !empty($entry['pricing_amount'])) return [];
            $value=(string)($entry['slug']??'');
            if (!str_contains($form,'value="'.esc_attr($value).'"')) return [];
            $values[]=[$value,plain($entry['label']??'')];
        }
    } else return [];
    if (count($values)<2 || count($values)>4) return [];
    foreach ([0,1] as $i) {
        $column=array_column($values,$i);
        if (in_array('',$column,true) || count(array_unique($column))!==count($column)) return [];
    }
    return compact('kind','values');
}

// Only known catalogue choices. Never surface custom text input, uploads, hidden fields or raw request values.
function cart_choices($product,array $line,string $lang): array {
    if (empty($line['wapf']) || !is_array($line['wapf']) || (int)($line['product_id']??0)!==$product->get_id()) return [];
    $result=[];
    $fields=product_fields($product);
    foreach ($line['wapf'] as $entry) {
        if (!is_array($entry) || !is_string($entry['raw']??null) || !is_string($entry['id']??null)) continue;
        $field=$fields[$entry['id']]??null;
        if (!$field || $field->type!==($entry['type']??'') || !empty($entry['price'])) continue;
        $label=plain($field->label);
        $name=match(true) {
            (bool)preg_match('~^(?:(?:vælg|velg|choose|select)\s+)?(?:farve|farge|colour|color):?$~iu',$label)=>$lang==='nb'?'Farge':'Farve',
            (bool)preg_match('~^(?:(?:vælg|velg|choose|select)\s+)?modell?:?$~iu',$label)=>$lang==='nb'?'Modell':'Model',
            (bool)preg_match('~^type:?$~iu',$label)=>'Type',
            default=>'',
        };
        if ($name==='') continue;
        foreach ($field->options['choices'] as $choice) {
            if (($choice['slug']??null)!==$entry['raw'] || ($choice['pricing_type']??'none')!=='none') continue;
            $value=plain($choice['label']??'');
            if ($value!=='' && $value===plain($entry['value_cart']??'')) $result[$name]=$value;
            break;
        }
    }
    return $result;
}

// Mark only rows from this product form, after WooCommerce has computed the cart key.
add_filter('woocommerce_add_cart_item',static function ($line) {
    if (empty($line['wapf']) || empty($line['product_id'])) return $line;
    $id=(string)$line['product_id'];
    if (($_POST['azp_return']??'')===$id && ($_POST['add-to-cart']??'')===$id) $line['azp_product_choice']=true;
    return $line;
});

function cart_choice_labels($data,$line): array {
    if (empty($line['azp_product_choice']) || empty($line['wapf']) || empty($line['product_id'])) return $data;
    $product=wc_get_product($line['product_id']);
    if (!eligible($product)) return $data;
    $config=resolve(options(),$product);
    if ($config['layout']==='original' || !$config['style']['cart_choices']) return $data;
    $existing=array_map(__NAMESPACE__.'\plain',array_column($data,'value'));
    foreach (cart_choices($product,$line,$config['lang']) as $key=>$value) {
        if (!in_array($value,$existing,true)) $data[]=['key'=>$key,'value'=>esc_html($value)];
    }
    return $data;
}
add_filter('woocommerce_get_item_data',__NAMESPACE__.'\cart_choice_labels',30,2);
