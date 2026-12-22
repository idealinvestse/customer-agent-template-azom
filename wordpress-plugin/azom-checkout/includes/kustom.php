<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;

// The Krokedil filter also runs for upsells and confirmation requests.
// Only extend existing checkout options, never customer, shipping or payment data.
function kco_request($body,$orderId=null) {
    if ($orderId || !is_array($body) || !is_array($body['options']??null)
        || !isset($body['purchase_currency'],$body['order_lines'],$body['merchant_urls'],$body['order_amount'])
        || isset($body['merchant_reference2']) || provider_return()
        || !is_array($body['order_lines']) || !is_array($body['merchant_urls'])) return $body;
    $s=settings();
    if (!$s['enabled'] || !$s['kco_style']) return $body;
    $creator=\Krokedil\KustomCheckout\Express\OrderCreator::class;
    if (is_callable([$creator,'is_creating']) && $creator::is_creating()) return $body;
    foreach (colors() as $key=>$_) $body['options'][$key]=$s['kco'][$key];
    $body['options']['radius_border']=(string)$s['kco']['radius_border'];
    return $body;
}
add_filter('kco_wc_api_request_args',__NAMESPACE__.'\\kco_request',30,2);

// Separate Klarna Payments plugin. Only extend a pre-order session.
function kp_request($body,$orderId=null) {
    if ($orderId || !is_array($body) || provider_return()
        || !isset($body['merchant_urls']['authorization'],$body['purchase_currency'],$body['order_amount'],$body['order_lines'])
        || !is_array($body['order_lines']) || !is_array($body['options']??[])) return $body;
    $s=settings();
    if (!$s['enabled'] || !$s['kp_style']) return $body;
    foreach (kp_colors() as $key=>$_) $body['options'][$key]=$s['kp'][$key];
    return $body;
}
add_filter('kp_wc_api_request_body_args',__NAMESPACE__.'\\kp_request',30,2);
