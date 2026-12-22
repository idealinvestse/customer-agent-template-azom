<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;
$options = settings();
$lang = $options['language'];
$switched = switch_to_locale(LOCALES[$lang]);
try {
?><!doctype html>
<html lang="<?php echo esc_attr($lang); ?>">
<head>
<meta charset="<?php bloginfo('charset'); ?>">
<meta name="viewport" content="width=device-width,initial-scale=1">
<?php wp_head(); ?>
</head>
<body <?php body_class('azt-page'); ?>>
<?php wp_body_open(); ?>
<?php page_start($options); ?>
<main class="woocommerce">
<?php
$override = static function ($path, $name, $args) {
    return $name === 'checkout/thankyou.php' && !empty($args['order']) && $args['order'] instanceof \WC_Order
        ? __DIR__.'/receipt.php' : $path;
};
add_filter('wc_get_template', $override, PHP_INT_MAX, 3);
try {
    \WC_Shortcode_Checkout::output([]);
} finally {
    remove_filter('wc_get_template', $override, PHP_INT_MAX);
}
?>
</main>
<?php page_end($options); ?>
<?php wp_footer(); ?>
</body></html>
<?php
} finally {
    if ($switched) restore_previous_locale();
}
