<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;

// Compare what was shown with WooCommerce's recalculated cart, never with posted prices.
// Use stable values only. Customer fields and payment tokens are deliberately absent.
function review_digest(array $items,array $coupons,array $shipping,string $currency,string $total): string {
    $rows=[];
    foreach ($items as $key=>$item) {
        $rows[$key]=[(string)$item['quantity'],(string)($item['line_total']??0),(string)($item['line_tax']??0)];
    }
    ksort($rows);
    sort($coupons,SORT_STRING);
    ksort($shipping);
    return wp_hash(serialize([$rows,$coupons,$shipping,$currency,$total]));
}

function current_review(): string {
    $cart=WC()->cart;
    return review_digest($cart->get_cart(),$cart->get_applied_coupons(),
        $cart->needs_shipping() && WC()->session ? (array)WC()->session->get('chosen_shipping_methods',[]) : [],
        get_woocommerce_currency(),wc_format_decimal($cart->get_total('edit'),wc_get_price_decimals()));
}

function review_input(): string {
    return '<input type="hidden" name="azck_review" id="azck-review-id" data-count="'
        .(int)WC()->cart->get_cart_contents_count().'" value="'.esc_attr(current_review()).'">';
}

// Woo verifies the checkout nonce and recalculates shipping and totals before this hook.
// Only our classic form carries this field. Do not intercept embedded or express flows.
function validate_review($data,$errors): void {
    if (!isset($_POST['azck_review']) || isset($_POST['woocommerce_checkout_update_totals'])
        || provider_return() || !WC()->cart || WC()->cart->is_empty()) return;
    $s=settings();
    if (!$s['enabled']) return;
    if (is_string($_POST['azck_review']) && hash_equals(current_review(),$_POST['azck_review'])) return;
    $errors->add('azck_review_changed',esc_html(labels($s)['changed']));
    WC()->session->set('refresh_totals',true);
}
add_action('woocommerce_after_checkout_validation',__NAMESPACE__.'\\validate_review',5,2);

function payment_title(array $t): string {
    if (!WC()->cart->needs_payment()) return '<span hidden id="azck-payment-title"></span>';
    return '<h3 id="azck-payment-title" class="azck-payment-title">'.esc_html($t['payment']).'</h3>';
}

function availability(string $payment,array $s,array $t): string {
    // The marker reflects Woo's actual available gateways for this address and amount.
    if (!str_contains($payment,'azck-unavailable')) {
        return '<div id="azck-availability" hidden></div>';
    }
    $contact=contact_url($s);
    $notice=WC()->customer && WC()->customer->get_billing_country() ? 'unavailable' : 'address';
    return '<div id="azck-availability" class="azck-alert" role="status" lang="'.esc_attr($s['language']).'">'
        .esc_html($t[$notice]).($contact?' <a href="'.esc_url($contact).'">'.esc_html($t['ask']).'</a>':'').'</div>';
}

function review_fragments(array $fragments): array {
    // WC uses the same replacement for a rejected nonce and a valid but emptied cart.
    // Only the latter reaches this filter after WC has verified the review nonce.
    if (isset($fragments['form.woocommerce-checkout']) && did_filter('woocommerce_checkout_update_order_review_expired')
        && WC()->cart && WC()->cart->is_empty()) {
        $fragments['#azck-availability']='<div id="azck-availability" hidden data-empty-cart="'
            .esc_url(wc_get_cart_url()).'"></div>';
        return $fragments;
    }
    if (!isset($fragments['.woocommerce-checkout-review-order-table'],$fragments['.woocommerce-checkout-payment'])
        || !WC()->cart || WC()->cart->is_empty()) return $fragments;
    $s=settings();
    $t=labels($s);
    $fragments['#azck-review-id']=review_input();
    $fragments['#azck-payment-title']=payment_title($t);
    $fragments['#azck-availability']=availability($fragments['.woocommerce-checkout-payment'],$s,$t);
    return $fragments;
}
