<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

// Only reached through WooCommerce's validated checkout/thankyou.php template.
$options = settings();
$state = match ($order->get_status()) {
    'processing' => $order->is_paid() ? 'paid' : 'pending',
    'completed' => $order->is_paid() ? 'complete' : 'other',
    'pending' => 'pending',
    'on-hold' => 'hold',
    'cancelled', 'failed', 'refunded' => $order->get_status(),
    default => 'other',
};
$date = $order->get_date_created();
receipt_view($options, [
    'state'=>$state,
    'number'=>$order->get_order_number(),
    'date'=>$date ? wc_format_datetime($date, 'd.m.Y') : '',
    'payment'=>$order->get_payment_method_title(),
    'total'=>$order->get_formatted_order_total(),
    'pay_url'=>$order->needs_payment() ? $order->get_checkout_payment_url() : '',
    'physical'=>(bool) ($order->needs_shipping_address() || $order->get_shipping_method()),
    'shipping'=>$order->get_shipping_method(),
], static function (array $copy) use ($order, $options) {
    $labels = [
        'Order details'=>$copy['details'], 'Product'=>$copy['product'], 'Total'=>$copy['sum'],
        'Billing address'=>$copy['billing'], 'Shipping address'=>$copy['shipping'],
        'Subtotal:'=>$copy['subtotal'].':', 'Shipping:'=>$copy['freight'].':',
        'Discount:'=>$copy['discount'].':', 'Tax'=>$copy['tax'], 'VAT'=>$copy['tax'],
        'Total:'=>$copy['sum'].':', 'Payment method:'=>$copy['payment'].':',
        'Note:'=>$copy['note'].':', 'Actions'=>$copy['actions'], 'Order again'=>$copy['again'],
        'Pay'=>$copy['pay'], 'Cancel'=>$copy['cancel'], 'Downloads'=>$copy['downloads'],
        'Download'=>$copy['download'], 'Downloads remaining'=>$copy['remaining'],
        'Expires'=>$copy['expires'], 'Never'=>$copy['never'], '(includes %s)'=>'(inkl. %s)',
    ];
    $translate = static fn($translated, $source)=>$labels[$source] ?? $translated;
    // Let WooCommerce decide whether to load customer details at all.
    $addresses = static function ($path, $name, $args) use ($order, $options) {
        if ($name === 'order/order-details-customer.php' && isset($args['order'])
            && $args['order'] instanceof \WC_Order && $args['order']->get_id() === $order->get_id()
            && array_intersect(['billing','shipping'], $options['hidden'])) {
            return __DIR__.'/addresses.php';
        }
        return $path;
    };
    $thumb = static function ($name, $item) use ($options) {
        if (in_array('thumb', $options['hidden'], true) || !$item instanceof \WC_Order_Item_Product) return $name;
        $product = $item->get_product();
        return ($product ? $product->get_image('woocommerce_thumbnail', ['class'=>'azt-thumb','alt'=>'']) : '').$name;
    };
    add_filter('gettext_woocommerce', $translate, 20, 2);
    add_filter('wc_get_template', $addresses, PHP_INT_MAX, 3);
    add_filter('woocommerce_order_item_name', $thumb, 20, 2);
    try {
        receipt_hooks($order);
    } finally {
        remove_filter('woocommerce_order_item_name', $thumb, 20);
        remove_filter('wc_get_template', $addresses, PHP_INT_MAX);
        remove_filter('gettext_woocommerce', $translate, 20);
    }
});

