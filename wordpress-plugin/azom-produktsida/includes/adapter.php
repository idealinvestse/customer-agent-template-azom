<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

$azpContext=$GLOBALS['azp_render'];
unset($GLOBALS['azp_render']);
ob_start();
include $azpContext['template'];
$azpMarkup=ob_get_clean();
echo adapt($azpMarkup,$azpContext['product'],$azpContext['config'],$azpContext['preview']);
