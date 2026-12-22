<?php
namespace Azom\Cart;
defined('ABSPATH') || exit;

function replace_cart(string $html, string $view): string {
    $range=cart_section($html);
    return $range ? substr_replace($html,$view,...$range) : $html;
}

function icon(string $name): string {
    $paths=[
        'arrow'=>'M4 12h16m-6-6 6 6-6 6',
        'back'=>'M20 12H4m6-6-6 6 6 6',
        'bag'=>'M5 7h14l2 14H3L5 7ZM9 10V6a3 3 0 0 1 6 0v4',
        'remove'=>'M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7',
        'tag'=>'M3 3h8l10 10-8 8L3 11V3Zm5 5h.01',
        'minus'=>'M5 12h14',
        'plus'=>'M5 12h14m-7-7v14',
        'down'=>'m6 9 6 6 6-6',
        'headset'=>'M3 13v-2a9 9 0 0 1 18 0v6a4 4 0 0 1-4 4h-5M3 12h4v6H5a2 2 0 0 1-2-2v-4Zm18 0h-4v6h3',
        'truck'=>'M3 17V5h11v12H8m6-9h4l4 5v4h-2m-6 0h2M8 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0m13 0a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
        'file'=>'M5 3h10l4 4v14H5zM9 9h3m-3 4h6m-6 4h6',
        'undo'=>'M9 5 3 11l6 6m-6-6h11a6 6 0 0 1 6 6v2',
        'check'=>'m5 12 4 4L19 6',
    ];
    return '<svg class="azc-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="'.$paths[$name].'"/></svg>';
}

function fields(array $s, string $action, string $key=''): void {
    echo '<input type="hidden" name="azc_do" value="'.esc_attr($action).'">';
    if ($key!=='') echo '<input type="hidden" name="item_key" value="'.esc_attr($key).'">';
    echo '<input type="hidden" name="azc_nonce" value="'.esc_attr($s['nonce']).'">';
    echo '<input type="hidden" name="azc_revision" value="'.esc_attr($s['revision']).'">';
}

function notices(array $list, array $s, array $t): void {
    foreach (['error','notice','success'] as $type) foreach ($list[$type]??[] as $notice) {
        $undo=$notice['data']['azc_undo']??'';
        ?>
        <div class="azc-feedback <?= $type==='error'?'azc-negative':'' ?>" <?= !empty($notice['data']['azc_quantity'])?'data-quantity-success':'' ?> tabindex="-1" role="<?= $type==='error'?'alert':'status' ?>">
            <?php if ($type==='success') echo icon('check'); ?>
            <span><?= wp_kses_post($notice['notice']) ?></span>
            <?php if ($undo && $s['undo']): ?>
                <form method="post" action="<?= esc_url(wc_get_cart_url()) ?>">
                    <?php fields($s,'undo',$undo); ?>
                    <button class="azc-link" type="submit" data-focus="undo"><?= icon('undo').esc_html($t['undo']) ?></button>
                </form>
            <?php endif; ?>
        </div>
        <?php
    }
}

function name_of($p): string {
    return trim(wp_strip_all_tags(html_entity_decode((string)$p->get_name(),ENT_QUOTES|ENT_HTML5,'UTF-8')));
}

function product_image($p): string {
    // The shop's square WooCommerce thumbnails crop wide frames and logos.
    return wp_kses_post($p->get_image('medium',[
        'class'=>'azc-picture','alt'=>'','loading'=>'lazy','decoding'=>'async','sizes'=>'116px',
    ]));
}
function quantity(string $key, array $row, array $s, array $t, string $name): void {
    $q=$row['quantity'];
    $limits=limits($row);
    $min=$limits['minimum'];
    $max=$limits['maximum'];
    $step=$limits['multiple_of'];
    if (!$limits['editable'] || $row['data']->is_sold_individually() || ($min==$max && $q==$min)) {
        echo '<span class="azc-meta">'.esc_html($t['qty'].' · '.$q).'</span>';
        return;
    }
    $id='azc-q-'.$key;
    ?>
    <form class="azc-change" method="post" action="<?= esc_url(wc_get_cart_url()) ?>">
        <?php fields($s,'quantity',$key); ?>
        <div class="azc-stepper">
            <button type="button" class="azc-step" data-step="-1" data-focus="minus-<?= esc_attr($key) ?>" aria-label="<?= esc_attr($t['minus'].' · '.$name) ?>" <?= $q-$step<$min?'disabled':'' ?>><?= icon('minus') ?></button>
            <label class="azc-sr" for="<?= esc_attr($id) ?>"><?= esc_html($t['qty'].' · '.$name) ?></label>
            <input id="<?= esc_attr($id) ?>" name="azc_qty" type="number" inputmode="<?= $step<1?'decimal':'numeric' ?>" min="<?= esc_attr($min) ?>" max="<?= esc_attr($max) ?>" step="<?= esc_attr($step) ?>" value="<?= esc_attr($q) ?>" data-focus="quantity-<?= esc_attr($key) ?>" required autocomplete="off">
            <button type="button" class="azc-step" data-step="1" data-focus="plus-<?= esc_attr($key) ?>" aria-label="<?= esc_attr($t['plus'].' · '.$name) ?>" <?= $q+$step>$max?'disabled':'' ?>><?= icon('plus') ?></button>
        </div>
        <button type="submit" class="azc-update azc-link" data-focus="update-<?= esc_attr($key) ?>"><?= esc_html($t['update']) ?></button>
    </form>
    <?php
}

function item(string $key, array $row, array $s, array $t): void {
    $p=apply_filters('woocommerce_cart_item_product',$row['data'],$row,$key);
    if (!$p instanceof \WC_Product || !$p->exists() || !apply_filters('woocommerce_cart_item_visible',true,$row,$key)) return;
    $name=wp_strip_all_tags(apply_filters('woocommerce_cart_item_name',name_of($p),$row,$key));
    $href=$s['links'] && $p->is_visible() ? apply_filters('woocommerce_cart_item_permalink',$p->get_permalink($row),$row,$key) : '';
    $sku=$s['sku']?$p->get_sku():'';
    $meta=wc_get_formatted_cart_item_data($row);
    $unit=apply_filters('woocommerce_cart_item_price',WC()->cart->get_product_price($p),$row,$key);
    $subtotal=apply_filters('woocommerce_cart_item_subtotal',WC()->cart->get_product_subtotal($p,$row['quantity']),$row,$key);
    ?>
    <li class="azc-item<?= $s['photos']?'':' azc-no-image' ?>" data-line="<?= esc_attr($key) ?>">
        <?php if ($s['photos']): ?><div class="azc-photo"><?= product_image($p) ?></div><?php endif; ?>
        <div class="azc-info">
            <h3><?php if ($href): ?><a href="<?= esc_url($href) ?>"><?= esc_html($name) ?></a><?php else: echo esc_html($name); endif; ?></h3>
            <?php if ($meta): ?><div class="azc-meta"><?= wp_kses_post($meta) ?></div><?php endif; ?>
            <?php if ($sku!==''): ?><span class="azc-meta"><?= esc_html($t['sku'].' '.$sku) ?></span><?php endif; ?>
            <?php if ($s['unit']): ?><span class="azc-meta"><?= wp_kses_post($unit).' '.esc_html($t['unit']) ?></span><?php endif; ?>
            <?php if (!$p->is_in_stock() || !$p->is_purchasable()): ?><strong class="azc-unavailable"><?= esc_html($t['unavailable']) ?></strong><?php endif; ?>
        </div>
        <div class="azc-tools">
            <?php quantity($key,$row,$s,$t,$name); ?>
            <form method="post" action="<?= esc_url(wc_get_cart_url()) ?>">
                <?php fields($s,'remove',$key); ?>
                <button class="azc-delete" type="submit" aria-label="<?= esc_attr($t['remove'].' · '.$name) ?>" data-focus="remove-<?= esc_attr($key) ?>"><?= icon('remove').esc_html($t['remove']) ?></button>
            </form>
        </div>
        <strong class="azc-line-price"><span class="azc-row-label"><?= esc_html($t['total']) ?></span><?= wp_kses_post($subtotal) ?></strong>
    </li>
    <?php
}

function suggestions(array $s, array $t): void {
    if (!$s['extras']) return;
    $cart=WC()->cart;
    $existing=array_merge(wp_list_pluck($cart->get_cart(),'product_id'),wp_list_pluck($cart->get_cart(),'variation_id'));
    $picked=[];
    foreach ($s['pairs'] as [$from,$to]) {
        if (in_array($from,$existing,true)) $picked[]=$to;
    }
    $ids=array_slice(array_diff(array_unique(array_merge($picked,$cart->get_cross_sells())),$existing),0,64);
    $products=[];
    foreach ($ids as $id) {
        $p=wc_get_product($id);
        if (!$p || !$p->is_visible() || !$p->is_purchasable() || !$p->is_in_stock() || $p->is_on_backorder(1)
            || $p->get_status()!=='publish' || post_password_required($id)) continue;
        $products[]=$p;
        if (count($products)>=(int)$s['limit']) break;
    }
    if (!$products) return;
    ?>
    <section class="azc-suggestions">
        <h2><?= esc_html($t['extras']) ?></h2>
        <div>
        <?php foreach ($products as $p): ?>
            <a class="azc-extra" href="<?= esc_url($p->get_permalink()) ?>">
                <?php if ($s['photos']) echo product_image($p); ?>
                <span><b><?= esc_html(name_of($p)) ?></b><?= wp_kses_post($p->get_price_html()) ?>
                    <span class="azc-link"><?= esc_html($t['product']).icon('arrow') ?></span>
                </span>
            </a>
        <?php endforeach; ?>
        </div>
    </section>
    <?php
}

function charge(string $label, string $amount, string $class=''): void {
    echo '<div class="azc-cost '.esc_attr($class).'"><span>'.esc_html($label).'</span><span>'.wp_kses_post($amount).'</span></div>';
}
function shipping(array $s, array $t, bool $including): bool {
    $cart=WC()->cart;
    if (!$cart->needs_shipping()) {
        foreach ($cart->get_cart() as $item) {
            if (!$item['data']->needs_shipping()) continue;
            $link=url_for($s,'terms');
            if ($link) charge($t['shipping'],'<a href="'.esc_url($link).'">'.esc_html($t['terms']).'</a>');
            return true;
        }
        return false;
    }
    $packages=WC()->shipping()->get_packages();
    $chosen=WC()->session ? WC()->session->get('chosen_shipping_methods',[]) : [];
    $known=$cart->show_shipping() && $cart->has_calculated_shipping() && $packages;
    foreach ($packages as $i=>$package) {
        if (!isset($chosen[$i],$package['rates'][$chosen[$i]])) $known=false;
    }
    if (!$known) {
        charge($t['shipping'],esc_html($t['pending']));
        return true;
    }
    charge($t['shipping'],wc_price((float)$cart->get_shipping_total()+($including?(float)$cart->get_shipping_tax():0)));
    return false;
}

function coupon_box(array $s, array $t, bool $retry): void {
    if (!$s['codes'] || !wc_coupons_enabled()) return;
    ?>
    <details class="azc-coupon" <?= $s['coupon']==='open' || $retry?'open':'' ?>>
        <summary data-focus="discount"><?= icon('tag') ?><span><?= esc_html($t['coupon']) ?></span><?= icon('down') ?></summary>
        <form method="post" action="<?= esc_url(wc_get_cart_url()) ?>">
            <?php fields($s,'apply'); ?>
            <label for="azc-code" class="azc-sr"><?= esc_html($t['code']) ?></label>
            <input type="text" name="azc_code" id="azc-code" placeholder="<?= esc_attr($t['code']) ?>" value="<?= esc_attr($retry?posted('azc_code'):'') ?>" maxlength="100" required autocomplete="off" spellcheck="false" autocapitalize="off" data-focus="code">
            <button type="submit" data-focus="apply"><?= esc_html($t['apply']) ?></button>
        </form>
    </details>
    <?php
}
function summary(array $s, array $t, bool $blocked, bool $retry): void {
    $cart=WC()->cart;
    $including=$cart->display_prices_including_tax();
    $total=wc_price($cart->get_total('edit'));
    $checkout=wc_get_checkout_url();
    $blocked=$blocked || !$checkout;
    ?>
    <aside class="azc-aside" aria-labelledby="azc-summary">
        <div class="azc-panel azc-summary">
            <h2 id="azc-summary"><?= esc_html($t['summary']) ?></h2>
            <?php
            charge($t['subtotal'],$cart->get_cart_subtotal());
            foreach ($cart->get_coupons() as $coupon):
                $code=$coupon->get_code();
                $discount=$cart->get_coupon_discount_amount($code,!$including);
                ?>
                <div class="azc-cost azc-discount">
                    <div><?= esc_html($t['discount'].($s['codes']?' · '.$code:'')) ?>
                    <form method="post" action="<?= esc_url(wc_get_cart_url()) ?>">
                        <?php fields($s,'uncoupon'); ?><input type="hidden" name="azc_code" value="<?= esc_attr($code) ?>">
                        <button class="azc-link" type="submit" data-focus="uncoupon-<?= esc_attr(md5($code)) ?>"><?= esc_html($t['remove']) ?></button>
                    </form></div>
                    <span><?= wp_kses_post(wc_price(-$discount)) ?></span>
                </div>
            <?php endforeach;
            foreach ($cart->get_fees() as $fee) charge($fee->name,wc_price($fee->total+($including?$fee->tax:0)));
            $estimate=shipping($s,$t,$including);
            $tax=$cart->get_total_tax();
            if (!$including && $tax) charge($t['vat'],wc_price($tax));
            coupon_box($s,$t,$retry);
            $label=$estimate?$t['estimated']:$t['total'];
            charge($label,$total,'azc-total');
            if ($including && $s['tax'] && $tax) charge($t['tax'],wc_price($tax),'azc-tax');
            if ($blocked): ?>
                <p class="azc-blocked"><?= esc_html($t['blocked']) ?></p>
            <?php else: ?>
                <a class="azc-primary azc-checkout" href="<?= esc_url($checkout) ?>"><?= esc_html($t['checkout']).icon('arrow') ?></a>
            <?php endif; ?>
            <?php if ($t['note']!==''): ?><p class="azc-note"><?= esc_html($t['note']) ?></p><?php endif; ?>
        </div>
        <?php
        $links=[];
        if ($s['policies']) {
            $terms=url_for($s,'terms');
            $conditions=url_for($s,'conditions');
            if ($terms) $links[$terms]=[$terms===$conditions?'combined':'returns','truck'];
            if ($conditions && $conditions!==$terms) $links[$conditions]=['conditions','file'];
        }
        if ($links): ?>
            <div class="azc-policies">
                <?php foreach ($links as $url=>[$text,$icon]): ?>
                    <a href="<?= esc_url($url) ?>"><?= icon($icon).esc_html($t[$text]) ?></a>
                <?php endforeach; ?>
            </div>
        <?php endif; ?>
    </aside>
    <?php if ($s['mobile'] && !$blocked): ?>
        <div class="azc-mobile" hidden>
            <span><?= esc_html($label) ?><strong><?= wp_kses_post($total) ?></strong></span>
            <a class="azc-primary azc-checkout" href="<?= esc_url($checkout) ?>"><?= esc_html($t['checkout']).icon('arrow') ?></a>
        </div>
    <?php endif;
}

function render(): string {
    $s=settings();
    $t=labels($s);
    $cart=WC()->cart;
    $messages=wc_get_notices();
    wc_clear_notices();
    $couponsBefore=$cart->get_applied_coupons();
    do_action('woocommerce_check_cart_items');
    // Woo removes expired codes during validation. Keep the warning, but only
    // block checkout for errors that still apply to the corrected basket.
    if (array_diff($couponsBefore,$cart->get_applied_coupons())) {
        $removedNotices=wc_get_notices();
        wc_clear_notices();
        do_action('woocommerce_check_cart_items');
        foreach ($removedNotices as $type=>$notices) foreach ($notices as $notice) {
            if (!wc_has_notice($notice['notice'],$type)) $messages[$type][]=$notice;
        }
    }
    $cart->calculate_totals();
    $blocked=wc_notice_count('error')>0;
    $messages=array_merge_recursive($messages,wc_get_notices());
    wc_clear_notices();
    // Every form belongs to the same snapshot. Avoid hashing the entire basket per row.
    $s['revision']=revision();
    $s['nonce']=wp_create_nonce('azc-change');
    $retry=posted('azc_do')==='apply' && !empty($messages['error']);
    $count=$cart->get_cart_contents_count();
    $empty=$cart->is_empty();
    $contact=url_for($s,'contact');
    $shop=url_for($s,'shop');
    $color=color($s);
    $style='--azc-cta:'.$color.';--azc-ink:'.contrast($color).';--azc-radius:'.$s['radius'].'px';
    ob_start();
    ?>
    <main id="azc" lang="<?= esc_attr($s['language']) ?>" class="azc-<?= esc_attr($s['layout']) ?>"
        data-auto="<?= (int)$s['auto'] ?>" data-sticky="<?= (int)$s['sticky'] ?>" data-busy="<?= esc_attr($t['busy']) ?>"
        data-count="<?= esc_attr($count) ?>" data-revision="<?= esc_attr($s['revision']) ?>"
        data-url="<?= esc_url(wc_get_cart_url()) ?>" style="<?= esc_attr($style) ?>">
        <div class="azc-wrap">
            <header class="azc-head">
                <h1 tabindex="-1"><?= esc_html($t['heading']) ?>
                    <?php if (!$empty): ?><span class="azc-count"><?= esc_html(wc_format_localized_decimal($count).' '.($count==1?$t['one']:$t['many'])) ?></span><?php endif; ?>
                </h1>
                <?php if ($s['steps'] && !$empty): ?>
                <ol class="azc-progress" aria-label="<?= esc_attr($t['cart']) ?>">
                    <?php foreach (['cart','pay','done'] as $n=>$key): ?>
                        <li <?= $n===0?'aria-current="step"':'' ?>><span><?= $n+1 ?></span><?= esc_html($t[$key]) ?></li>
                    <?php endforeach; ?>
                </ol>
                <?php endif; ?>
            </header>
            <div class="azc-status azc-sr" role="status" aria-live="polite"></div>
            <div class="azc-failure azc-feedback azc-negative" role="alert" tabindex="-1" hidden>
                <span><?= esc_html($t['error']) ?></span>
                <a href="<?= esc_url(wc_get_cart_url()) ?>" class="azc-link"><?= esc_html($t['reload']) ?></a>
            </div>
            <?php notices($messages,$s,$t); ?>
            <?php if ($empty): ?>
                <section class="azc-empty azc-panel">
                    <div class="azc-art"><?= icon('bag') ?></div>
                    <h2><?= esc_html($t['empty']) ?></h2>
                    <p><?= esc_html($t['intro']) ?></p>
                    <a class="azc-primary" href="<?= esc_url($shop) ?>"><?= esc_html($t['shop']).icon('arrow') ?></a>
                    <?php if ($contact && $s['emptyHelp']): ?><a class="azc-link" href="<?= esc_url($contact) ?>"><?= icon('headset').esc_html($t['contact']) ?></a><?php endif; ?>
                </section>
            <?php else: ?>
                <div class="azc-grid">
                    <section class="azc-products" aria-labelledby="azc-items">
                        <h2 id="azc-items" class="azc-sr"><?= esc_html($t['items']) ?></h2>
                        <ul class="azc-panel azc-list">
                            <?php foreach ($cart->get_cart() as $key=>$row) item($key,$row,$s,$t); ?>
                        </ul>
                        <?php if ($s['back']): ?><a class="azc-back" href="<?= esc_url($shop) ?>"><?= icon('back').esc_html($t['continue']) ?></a><?php endif; ?>
                    </section>
                    <?php summary($s,$t,$blocked,$retry); ?>
                    <?php if (($s['help'] && $contact) || $s['extras']): ?>
                        <div class="azc-below">
                            <?php if ($s['help'] && $contact): ?>
                                <section class="azc-help">
                                    <span><?= icon('headset') ?></span>
                                    <div><h2><?= esc_html($t['help']) ?></h2><p><?= esc_html($t['hint']) ?></p></div>
                                    <a href="<?= esc_url($contact) ?>"><?= esc_html($t['contact']).icon('arrow') ?></a>
                                </section>
                            <?php endif; ?>
                            <?php suggestions($s,$t); ?>
                        </div>
                    <?php endif; ?>
                </div>
            <?php endif; ?>
        </div>
    </main>
    <?php
    return (string)ob_get_clean();
}
