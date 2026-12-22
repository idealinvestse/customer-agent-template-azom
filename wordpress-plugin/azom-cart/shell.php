<?php
namespace Azom\Cart;
defined('ABSPATH') || exit;

// The current Udesly export hard-codes its cart instead of calling the_content.
// Preserve the rendered header, scripts, consent, mini-cart and footer verbatim.
$azc_before = wc_get_notices();
$azc_view = render();
ob_start();
include $GLOBALS['azom_cart_template'];
$azc_theme = (string)ob_get_clean();
$azc_out = replace_cart($azc_theme, $azc_view);
if ($azc_out === $azc_theme && $azc_before && function_exists('wc_set_notices')) {
    wc_set_notices($azc_before);
}
echo $azc_out;
