<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

// The main product always goes through WooCommerce's native form. Only one of each selected extra is added.
function selectable($product): bool {
    return $product->is_type('simple') && !$product->is_sold_individually()
        && $product->get_min_purchase_quantity()==1 && $product->get_price()!==''
        && $product->is_purchasable() && $product->is_in_stock() && !$product->is_on_backorder(1)
        && !has_product_fields($product);
}

function price_format(): array {
    return [
        'decimals'=>wc_get_price_decimals(),
        'decimal'=>wc_get_price_decimal_separator(),
        'thousand'=>html_entity_decode(wc_get_price_thousand_separator(),ENT_QUOTES|ENT_HTML5,'UTF-8'),
        'currency'=>html_entity_decode(get_woocommerce_currency_symbol(),ENT_QUOTES|ENT_HTML5,'UTF-8'),
        'format'=>html_entity_decode(get_woocommerce_price_format(),ENT_QUOTES|ENT_HTML5,'UTF-8'),
    ];
}

function bundle_candidates($main, array $config, $raw): array {
    $id=$main->get_id();
    if (!eligible($main) || $config['layout']==='original' || $config['style']['add']!=='bundle'
        || !is_array($raw) || !$raw || count($raw)>(int)$config['style']['limit']) return [];
    $allowed=[];
    foreach (accessories($main,$config) as $p) if (selectable($p)) $allowed[$p->get_id()]=$p;
    $selected=[];
    foreach ($raw as $value) {
        if (!is_string($value) || !ctype_digit($value) || !isset($allowed[$value]) || isset($selected[$value])) return [];
        $selected[$value]=$allowed[$value];
    }
    return $selected;
}

final class ProductSelection {
    private static array $pending=[];
    private static array $receipts=[];
    private static bool $validating=false;

    public static function validate($passed,$id,$qty) {
        if (!$passed || self::$validating || !isset($_POST['azp_extras']) || !isset($_POST['add-to-cart'])
            || !is_string($_POST['add-to-cart']) || (int)$_POST['add-to-cart']!==(int)$id) return $passed;
        self::$pending=[];
        $settings=options();
        $nb=$settings['lang']==='nb';
        $nonce=$_POST['azp_choice']??'';
        $main=wc_get_product($id);
        $items=[];
        if ($main && is_string($nonce) && wp_verify_nonce(wp_unslash($nonce),'azp-choice-'.$id)) {
            $items=bundle_candidates($main,resolve($settings,$main),wp_unslash($_POST['azp_extras']));
        }
        $error=$nb?'Tilbehøret er endret. Oppdater siden og kontroller valgene dine.':'Tilbehøret er ændret. Opdater siden, og tjek dine valg.';
        if (!$items) {
            wc_add_notice($error,'error');
            return false;
        }
        // Check the whole selection before WooCommerce adds the main item. Preserve other extensions' validation.
        self::$validating=true;
        try {
            $inCart=WC()->cart->get_cart_item_quantities();
            foreach ($items as $itemId=>$item) {
                if (!$item->has_enough_stock(1+($inCart[$item->get_stock_managed_by_id()]??0))
                    || !apply_filters('woocommerce_add_to_cart_validation',true,$itemId,1)) {
                    wc_add_notice($error,'error');
                    return false;
                }
            }
        } finally {
            self::$validating=false;
        }
        self::$pending=[(int)$id=>$items];
        return true;
    }

    public static function add($key,$id,$qty=1): void {
        if (($_POST['azp_return']??'')===(string)$id && ($_POST['add-to-cart']??'')===(string)$id) {
            self::$receipts[$id]=['key'=>$key,'qty'=>$qty,'extras'=>[]];
        }
        if (!isset(self::$pending[$id])) return;
        $items=self::$pending[$id];
        self::$pending=[];
        $success=[];
        foreach ($items as $itemId=>$item) {
            $extra=WC()->cart->add_to_cart($itemId,1);
            if ($extra) {
                $success[$itemId]=1;
                if (isset(self::$receipts[$id])) self::$receipts[$id]['extras'][]=$extra;
            } else {
                // A last-minute inventory change must not send the customer to checkout with an incomplete selection.
                $message=options()['lang']==='nb'?'Tilbehøret ble ikke lagt til. Sjekk handlekurven.':'Tilbehøret blev ikke tilføjet. Tjek kurven.';
                wc_add_notice(esc_html(plain($item->get_name()).' · '.$message),'error');
            }
        }
        if ($success) wc_add_to_cart_message($success,true);
    }

    public static function receipt(int $id): array {
        return self::$receipts[$id]??[];
    }
}
add_filter('woocommerce_add_to_cart_validation',[ProductSelection::class,'validate'],999,3);
add_action('woocommerce_add_to_cart',[ProductSelection::class,'add'],6,3);

// Udesly's success template is empty. Redirect after a successful POST and show a one-time confirmation.
add_filter('woocommerce_add_to_cart_redirect',static function ($url,$product=null) {
    if (!$product instanceof \WC_Product || wp_doing_ajax() || !isset($_POST['add-to-cart'])
        || !is_string($_POST['add-to-cart']) || (int)$_POST['add-to-cart']!==$product->get_id()) return $url;
    $id=$product->get_id();
    $fast=$_POST['azp_fast']??'';
    if ($fast && is_string($fast) && wp_verify_nonce(wp_unslash($fast),'azp-fast-'.$id) && wc_notice_count('error')===0) {
        $config=resolve(options(),$product);
        if ($config['layout']!=='original' && $config['style']['buttons']==='fast') return wc_get_checkout_url();
    }
    if ($url || ($_POST['azp_return']??'')!==(string)$id || get_option('woocommerce_cart_redirect_after_add')==='yes'
        || !WC()->session || !eligible($product) || resolve(options(),$product)['layout']==='original') return $url;
    WC()->session->set('azp_added',['id'=>$id,'at'=>time()]+ProductSelection::receipt($id));
    return $product->get_permalink();
},20,2);

function added_items($product,string $lang): ?array {
    if (!WC()->session) return null;
    $flash=WC()->session->get('azp_added');
    $id=$product->get_id();
    if (!is_array($flash) || ($flash['id']??null)!==$id) return null;
    WC()->session->__unset('azp_added');
    if (time()-($flash['at']??0)>120 || !WC()->cart || WC()->cart->is_empty()) return null;
    $cart=WC()->cart->get_cart();
    $line=$cart[$flash['key']??'']??[];
    if ((int)($line['product_id']??0)!==$id || $line['quantity']<($flash['qty']??1)) return null;
    nocache_headers();
    $choices=array_values(cart_choices($product,$line,$lang));
    if (!empty($line['variation'])) $choices[]=plain(wc_get_formatted_variation($line['variation'],true,false));
    $extras=count(array_intersect($flash['extras']??[],array_keys($cart)));
    return ['quantity'=>$flash['qty'],'choices'=>array_filter($choices,'strlen'),'extras'=>$extras];
}
