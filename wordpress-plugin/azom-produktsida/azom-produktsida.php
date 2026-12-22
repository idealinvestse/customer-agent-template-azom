<?php
/**
 * Plugin Name: Azom – Produktsida
 * Description: Original, Fokus, Paket och Studio med tillbehör, köpknappar, produkttexter och filmer.
 * Version: 1.5.3
 * Requires at least: 6.5
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 * WC tested up to: 11.4
 */
namespace Azom\Product;
defined('ABSPATH') || exit;

const VERSION = '1.5.3';
const FILE = __FILE__;
const SLUG = 'azom-produktsida';
require_once __DIR__.'/includes/settings.php';
require_once __DIR__.'/includes/films.php';
require_once __DIR__.'/includes/fields.php';
require_once __DIR__.'/includes/editorial.php';
require_once __DIR__.'/includes/catalog.php';
require_once __DIR__.'/includes/mobile-images.php';
require_once __DIR__.'/includes/choices.php';
require_once __DIR__.'/includes/cart.php';
require_once __DIR__.'/includes/view.php';
require_once __DIR__.'/includes/theme.php';
if (is_admin()) require_once __DIR__.'/includes/admin.php';

add_action('before_woocommerce_init', static function () {
    if (class_exists(\Automattic\WooCommerce\Utilities\FeaturesUtil::class)) {
        \Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility('custom_order_tables', FILE, true);
    }
});

add_filter('template_include', static function ($template) {
    if (is_admin() || wp_doing_ajax() || !function_exists('is_product') || !is_product()
        || is_feed() || is_embed() || is_customize_preview() || !function_exists('udesly_wc_single_product_add_to_cart')
        || basename($template)!=='single-product.php') return $template;
    $id=(int)get_queried_object_id();
    $product=wc_get_product($id);
    if (!eligible($product)) return $template;
    $settings=options();
    $preview=isset($_POST['azp_preview']);
    $force='';
    if ($preview) {
        nocache_headers();
        if (!current_user_can(CAP) || !current_user_can('edit_post',$id)
            || !is_string($_POST['azp_preview']) || !wp_verify_nonce(wp_unslash($_POST['azp_preview']),'azp-view-'.$id)) {
            wp_send_json_error('Du saknar behörighet eller behöver ladda om sidan.',403);
        }
        try {
            $form=wp_unslash($_POST['azp']??[]);
            if (!is_array($form)) throw new \InvalidArgumentException('Ogiltigt formulär.');
            $settings=parse_editor($form,$settings,$id);
            $force=choice($_POST['azp_layout']??'', [''=>'Automatisk']+LAYOUTS, 'förhandsvisning');
            $scene=choice($_POST['azp_scene']??'', SCENES, 'exempel');
        } catch (\InvalidArgumentException $problem) {
            wp_send_json_error($problem->getMessage(),400);
        }
        show_admin_bar(false);
    }
    $config=resolve($settings,$product,$force);
    if ($preview) $config['scene']=$scene;
    if ($config['layout']==='original') {
        add_filter('get_the_excerpt',static function ($text,$post) use ($id) {
            return (int)$post->ID===$id ? without_guarantees((string)$text) : $text;
        },99,2);
        add_filter('the_content',static function ($html) use ($id) {
            return (int)get_the_ID()===$id ? without_guarantees((string)$html) : $html;
        },8);
        if (!$preview) return $template;
    }

    // The Udesly theme hard-codes its single product template. Keep the entire shop shell and native form.
    $GLOBALS['azp_render'] = compact('template','product','config','preview');
    if (!$preview) {
        add_action('wp_enqueue_scripts', static function () {
            wp_enqueue_style(SLUG,plugins_url('assets/product.css',FILE),[],VERSION);
            wp_enqueue_script(SLUG,plugins_url('assets/product.js',FILE),['jquery','wc-add-to-cart'],VERSION,true);
        },98);
    }
    return __DIR__.'/includes/adapter.php';
}, 999);

