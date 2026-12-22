<?php
namespace Azom\Cart;
use Automattic\WooCommerce\StoreApi\Utilities\QuantityLimits;
defined('ABSPATH') || exit;

function posted(string $name): string {
    return is_string($_POST[$name]??null) ? sanitize_text_field(wp_unslash($_POST[$name])) : '';
}

function revision(): string {
    $cart=WC()->cart;
    // Use the basket identity, not the serialized customer address or a cached amount.
    $session=WC()->session;
    return wp_hash(wp_json_encode([
        $session ? $session->get_customer_id() : '',
        wp_list_pluck($cart->get_cart(),'quantity'),
        array_values($cart->get_applied_coupons()),
        $session ? $session->get('chosen_shipping_methods',[]) : [],
        $cart->get_total('edit'),
    ]));
}

function limits(array $row): array {
    $p=$row['data'];
    if (class_exists(QuantityLimits::class)) return (new QuantityLimits())->get_cart_item_quantity_limits($row);
    $max=$p->get_max_purchase_quantity();
    return ['minimum'=>max(1,$p->get_min_purchase_quantity()),'maximum'=>$max>0?$max:9999,
        'multiple_of'=>1,'editable'=>!$p->is_sold_individually()];
}

function enough_stock(array $row, $amount, $previous=0): bool {
    $p=$row['data'];
    $all=WC()->cart->get_cart_item_quantities();
    $existing=$all[$p->get_stock_managed_by_id()]??0;
    return $p->exists() && $p->is_purchasable() && $p->is_in_stock()
        && $p->has_enough_stock($existing-$previous+$amount)
        && (!$p->is_sold_individually() || ($amount===1 && $existing<=$previous));
}

function mutate(array $s, array $t): string {
    $cart=WC()->cart;
    $action=posted('azc_do');
    $key=posted('item_key');
    $deny=static function ($msg) {
        wc_add_notice(esc_html($msg),'error');
        return '';
    };
    if (!wp_verify_nonce(posted('azc_nonce'),'azc-change') || !hash_equals(revision(),posted('azc_revision'))) {
        return $deny($t['changed']);
    }

    if ($action==='apply' || $action==='uncoupon') {
        $code=wc_format_coupon_code(posted('azc_code'));
        if (!$code || !wc_coupons_enabled() || $cart->is_empty()) return $deny($t['changed']);
        if ($action==='apply') {
            if (!$s['codes']) return $deny($t['changed']);
            return $cart->apply_coupon($code) ? 'apply' : '';
        }
        if (!$cart->has_discount($code) || !$cart->remove_coupon($code)) return $deny($t['changed']);
        $cart->calculate_totals();
        wc_add_notice(esc_html($t['updated']),'success');
        return 'uncoupon';
    }

    $row=$cart->get_cart_item($key);
    if ($action==='undo' && $s['undo']) {
        $removed=$cart->get_removed_cart_contents()[$key]??null;
        if ($row || !$removed) return $deny($t['changed']);
        $removed['data']=wc_get_product($removed['variation_id']?:$removed['product_id']);
        if (!$removed['data'] || !enough_stock($removed,$removed['quantity'])) return $deny($t['invalid']);
        $range=limits($removed);
        if ($removed['quantity']<$range['minimum'] || $removed['quantity']>$range['maximum']) return $deny($t['invalid']);
        if (!$cart->restore_cart_item($key)) return $deny($t['changed']);
        wc_add_notice(esc_html($t['restored']),'success');
        return 'undo';
    }
    if (!$row) return $deny($t['changed']);
    if ($action==='remove') {
        if (!$cart->remove_cart_item($key)) return $deny($t['changed']);
        do_action('internal_woocommerce_cart_item_removed_from_user_request',$key,$cart);
        wc_add_notice(esc_html($t['removed']),'success',$s['undo']?['azc_undo'=>$key]:[]);
        return 'remove';
    }
    if ($action!=='quantity') return $deny($t['changed']);
    $raw=posted('azc_qty');
    if (!preg_match('/^\d{1,8}(?:[.]\d{1,6})?$/D',$raw)) return $deny($t['invalid']);
    $amount=wc_stock_amount($raw);
    $old=$row['quantity'];
    $range=limits($row);
    if ((float)$amount!==(float)$raw || !$range['editable'] || $row['data']->is_sold_individually()
        || $amount<=0 || $amount<$range['minimum'] || $amount>$range['maximum']
        || !enough_stock($row,$amount,$old)) return $deny($t['invalid']);
    if (class_exists(QuantityLimits::class)) {
        $valid=(new QuantityLimits())->validate_cart_item_quantity($amount,$row);
        if (is_wp_error($valid)) return $deny(wp_strip_all_tags($valid->get_error_message()));
    }
    if (!apply_filters('woocommerce_update_cart_validation',true,$key,$row,$amount)) {
        if (!wc_notice_count('error')) return $deny($t['invalid']);
        return '';
    }
    if ($amount!=$old) {
        $cart->set_quantity($key,$amount);
        do_action('internal_woocommerce_cart_item_updated_from_user_request',$key,$amount,$old,$cart);
    }
    wc_add_notice(esc_html($t['updated']),'success',['azc_quantity'=>true]);
    return 'quantity';
}

function handle_request(): void {
    $partial=($_SERVER['HTTP_X_AZOM_CART']??'')==='1';
    $write=($_SERVER['REQUEST_METHOD']??'GET')==='POST' && isset($_POST['azc_do']);
    if (!$partial && !$write) return;
    $s=settings();
    $t=labels($s);
    $result='';
    if ($write) {
        try {
            $result=mutate($s,$t);
        } catch (\Exception $exception) {
            wc_add_notice(esc_html($t['error']),'error');
        }
    }
    if ($partial) {
        $html=render();
        wp_send_json_success([
            'html'=>$html,'action'=>$result,'count'=>WC()->cart->get_cart_contents_count(),
            'rejected'=>$write && $result==='',
        ]);
    }
    // Standard POST/redirect/GET also works with scripting disabled.
    $url=wc_get_cart_url();
    if ($result==='remove' && $s['undo']) $url=add_query_arg('removed_item','1',$url);
    wp_safe_redirect($url,303);
    exit;
}
