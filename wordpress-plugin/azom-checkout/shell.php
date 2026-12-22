<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;
$s=settings();
$t=labels($s);
$contact=contact_url($s);
$logo='images/Azom_Logo_Green.svg';
$style='--azck-accent:'.$s['accent'].';--azck-ink:'.ink($s['accent']).';--azck-radius:'.$s['radius'].'px';
?><!doctype html>
<html <?php language_attributes(); ?>>
<head>
<meta charset="<?php bloginfo('charset'); ?>">
<meta name="viewport" content="width=device-width,initial-scale=1">
<?php wp_head(); ?>
</head>
<body <?php body_class('azck-page'); ?> style="<?= esc_attr($style) ?>">
<?php wp_body_open(); ?>
<header class="azck-head azck-<?= esc_attr($s['header']) ?>" lang="<?= esc_attr($s['language']) ?>">
    <div class="azck-width">
        <a class="azck-brand" href="<?= esc_url(home_url('/')) ?>"><?php if (is_readable(get_template_directory().'/'.$logo)): ?>
            <img src="<?= esc_url(get_template_directory_uri().'/'.$logo) ?>" width="129" height="39" alt="Azom">
        <?php else: ?>AZOM<?php endif; ?></a>
        <div class="azck-tools azt-bar">
            <?php if ($s['contact'] && $contact): ?><a href="<?= esc_url($contact) ?>"><?= icon('support').esc_html($t['contact']) ?></a><?php endif; ?>
        </div>
    </div>
</header>
<?php
// The official gateway owns template selection, fields, nonce, validation, and all payment buttons.
$checkout=do_shortcode('[woocommerce_checkout]');
$kco=did_action('kco_wc_before_wrapper')>0;
// Kustom mirrors the address offscreen. Keep it in FormData, out of the tab order.
if ($kco && class_exists('WP_HTML_Tag_Processor')) {
    $tags=new \WP_HTML_Tag_Processor($checkout);
    while ($tags->next_tag('DIV')) {
        if ($tags->get_attribute('id')!=='kco-wc-form' || $tags->get_attribute('aria-hidden')!=='true') continue;
        $tags->set_attribute('inert',true);
        $checkout=$tags->get_updated_html();
        break;
    }
}
?>
<main id="azck" data-kco-layout="<?= esc_attr($s['kco_layout']) ?>" class="azck-width azck-<?= $kco?'kco':'classic' ?> azck-<?= esc_attr($s['layout'].' azck-'.$s['spacing']) ?>">
    <div class="azck-intro" lang="<?= esc_attr($s['language']) ?>">
        <?php if ($s['back']): ?><a href="<?= esc_url(wc_get_cart_url()) ?>"><?= icon('back').esc_html($t['back']) ?></a><?php endif; ?>
        <div>
            <h1><?= esc_html($t['heading']) ?></h1>
            <?php if ($s['progress']): ?>
                <ol aria-label="<?= esc_attr($t['steps']) ?>">
                <?php foreach (['cart','checkout','receipt'] as $i=>$key): ?>
                    <li <?= $i===1?'aria-current="step"':'' ?>><span><?= $i===0?icon('check'):$i+1 ?></span><?= esc_html($t[$key]) ?></li>
                <?php endforeach; ?>
                </ol>
            <?php endif; ?>
        </div>
        <?php if ($t['intro']!==''): ?><p><?= esc_html($t['intro']) ?></p><?php endif; ?>
    </div>
    <?php if (!$kco) echo availability($checkout,$s,$t); ?>
    <div id="azck-sync" class="azck-alert" role="status" tabindex="-1" hidden lang="<?= esc_attr($s['language']) ?>"
         data-updating="<?= esc_attr($t['updating']) ?>" data-changed="<?= esc_attr($t['changed']) ?>" data-failed="<?= esc_attr($t['failed']) ?>">
        <span></span> <button type="button" hidden><?= esc_html($t['retry']) ?></button>
    </div>
    <?php echo $checkout; ?>
    <?php if ($s['help'] && $contact): ?>
        <section class="azck-help" lang="<?= esc_attr($s['language']) ?>">
            <?= icon('support') ?>
            <div><h2><?= esc_html($t['help']) ?></h2><p><?= esc_html($t['hint']) ?></p></div>
            <a href="<?= esc_url($contact) ?>"><?= esc_html($t['ask']) ?></a>
        </section>
    <?php endif; ?>
</main>
<footer class="azck-foot azck-width" lang="<?= esc_attr($s['language']) ?>">
    <span>© <?= (int)wp_date('Y') ?> Azom</span>
    <?php if ($s['links']): foreach (['terms'=>wc_get_page_permalink('terms',''),'privacy'=>get_privacy_policy_url()] as $key=>$link):
        if (!$link || $link===home_url('/')) continue; ?>
        <a href="<?= esc_url($link) ?>"><?= esc_html($t[$key]) ?></a>
    <?php endforeach; endif; ?>
</footer>
<?php wp_footer(); ?>
</body></html>
