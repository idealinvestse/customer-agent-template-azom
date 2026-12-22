<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

// WooCommerce already checked the viewer. Omit hidden addresses from the HTML.
$options = settings();
$copy = copy_for($options, $options['language']);
$columns = [];
if (!in_array('billing', $options['hidden'], true)) {
    $columns['billing'] = [$order->get_formatted_billing_address(), $order->get_billing_phone(), $order->get_billing_email()];
}
if (!in_array('shipping', $options['hidden'], true) && !wc_ship_to_billing_address_only() && $order->needs_shipping_address()) {
    $columns['shipping'] = [$order->get_formatted_shipping_address(), $order->get_shipping_phone(), ''];
}
if ($columns): ?>
    <section class="woocommerce-customer-details"><div class="col2-set">
    <?php foreach ($columns as $type=>[$address,$phone,$email]): ?>
        <div class="woocommerce-column--<?php echo esc_attr($type); ?>-address">
            <h2><?php echo esc_html($copy[$type]); ?></h2>
            <address>
                <?php echo wp_kses_post($address); ?>
                <?php if ($phone): ?><p><?php echo esc_html($phone); ?></p><?php endif; ?>
                <?php if ($email): ?><p><?php echo esc_html($email); ?></p><?php endif; ?>
                <?php do_action('woocommerce_order_details_after_customer_address', $type, $order); ?>
            </address>
        </div>
    <?php endforeach; ?>
    </div></section>
<?php endif;
do_action('woocommerce_order_details_after_customer_details', $order);
