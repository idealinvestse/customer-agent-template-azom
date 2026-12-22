<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;

function stock_templates($located,$name) {
    if (!in_array($name,['notices/error.php','notices/notice.php','notices/success.php','cart/cart-shipping.php'],true)) return $located;
    $standard=WC()->plugin_path().'/templates/'.$name;
    if (is_readable($standard) && wp_normalize_path($located)===wp_normalize_path(get_template_directory().'/woocommerce/'.$name)) return $standard;
    return $located;
}
function prepare_templates(): void {
    static $done=false;
    if ($done) return;
    $done=true;
    remove_filter('wc_get_template','udesly_wc_alternative_template',10);
    remove_filter('woocommerce_form_field_args','udesly_wc_alter_input_fields',10);
    add_filter('wc_get_template',__NAMESPACE__.'\\stock_templates',20,2);
    $s=settings();
    $t=labels($s);
    add_filter('woocommerce_get_terms_and_conditions_checkbox_text',static fn($text)=>terms_text($text,$s['language']));
    add_filter('woocommerce_checkout_coupon_message',static function ($html) use ($t) {
        if (!str_contains($html,'class="showcoupon"')) return $html;
        return '<a href="#" role="button" aria-controls="woocommerce-checkout-form-coupon" aria-expanded="false" class="showcoupon">'.esc_html($t['coupon']).'</a>';
    });
    $decorate=static function ($name,$item) use ($s,$t) {
        $p=$item['data']??null;
        if (!$p instanceof \WC_Product) return $name;
        $image=$s['pictures']?$p->get_image('medium',['class'=>'azck-photo','sizes'=>'56px','alt'=>'','loading'=>'lazy','decoding'=>'async']):'';
        $code=$s['sku']?$p->get_sku():'';
        return $image.$name.($code!==''?'<small class="azck-sku">'.esc_html($t['sku'].' '.$code).'</small>':'');
    };
    add_action('woocommerce_review_order_before_cart_contents',static function () use ($decorate) {
        add_filter('woocommerce_cart_item_name',$decorate,30,2);
    },999);
    add_action('woocommerce_review_order_after_cart_contents',static function () use ($decorate) {
        remove_filter('woocommerce_cart_item_name',$decorate,30);
    },0);

    // Determine absence from the actual payment fragment. A free order still needs a button.
    $missing=false;
    add_action('woocommerce_before_template_part',static function ($name,$path,$located,$args) use (&$missing) {
        if ($name==='checkout/payment.php') {
            $missing=isset($args['available_gateways']) && !$args['available_gateways'] && WC()->cart && WC()->cart->needs_payment();
        }
    },10,4);
    add_action('woocommerce_after_template_part',static function ($name) use (&$missing) {
        if ($name==='checkout/payment.php') $missing=false;
    });
    add_filter('woocommerce_order_button_html',static function ($html) use (&$missing) {
        if (!$missing || !class_exists('WP_HTML_Tag_Processor')) return $html;
        $tags=new \WP_HTML_Tag_Processor($html);
        while ($tags->next_tag('BUTTON')) {
            if ($tags->get_attribute('id')!=='place_order') continue;
            $tags->set_attribute('disabled',true);
            $tags->set_attribute('aria-disabled','true');
            $tags->add_class('azck-unavailable');
            break;
        }
        return $tags->get_updated_html();
    },99);
    add_filter('woocommerce_no_available_payment_methods_message',static function ($message) use ($s,$t) {
        if (!WC()->customer || !WC()->customer->get_billing_country()) return esc_html($t['address']);
        $contact=contact_url($s);
        return esc_html($t['unavailable']).($contact?' <a href="'.esc_url($contact).'">'.esc_html($t['ask']).'</a>':'');
    });
    if (!wp_doing_ajax()) add_filter('gettext_woocommerce',static function ($translation,$original) use ($t) {
        return match ($original) {
            'Billing details','Billing &amp; Shipping'=>esc_html($t['billing']),
            'Your order'=>esc_html($t['summary']),
            default=>$translation,
        };
    },20,2);
    add_action('woocommerce_checkout_before_order_review_heading',static function () use ($s,$t) {
        echo '<div class="azck-review">';
        if ($s['edit']) echo '<a class="azck-edit" href="'.esc_url(wc_get_cart_url()).'">'.esc_html($t['edit']).'</a>';
    },0);
    add_action('woocommerce_checkout_after_order_review',static function () {
        echo review_input().'</div>';
    },999);
    add_action('woocommerce_review_order_before_payment',static function () use ($t) {
        echo payment_title($t);
    },5);
    add_filter('woocommerce_update_order_review_fragments',__NAMESPACE__.'\\review_fragments',25);
}
function icon(string $name): string {
    $paths=['back'=>'M20 12H4m6-6-6 6 6 6','check'=>'m5 12 4 4L19 6',
        'support'=>'M3 13v-2a9 9 0 0 1 18 0v6a4 4 0 0 1-4 4h-5M3 12h4v6H5a2 2 0 0 1-2-2v-4Zm18 0h-4v6h3',
        'bag'=>'M5 7h14l2 14H3L5 7ZM9 10V6a3 3 0 0 1 6 0v4'];
    return '<svg class="azck-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="'.$paths[$name].'"/></svg>';
}
