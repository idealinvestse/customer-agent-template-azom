<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

// This preview never calls WC_Shortcode_Checkout, order queries or receipt_hooks.
function preview(array $options, string $state, bool $physical): string {
    $lang = $options['language'];
    $da = $lang === 'da';
    ob_start();
    ?>
    <!doctype html><html lang="<?php echo esc_attr($lang); ?>"><head>
    <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src <?php echo esc_attr(home_url('/')); ?>">
    <style><?php readfile(__DIR__.'/tak.css'); ?>body{margin:0}a,button{pointer-events:none}</style></head>
    <body class="azt-page">
    <?php page_start($options); ?>
    <main class="woocommerce">
    <?php
    $total = '2.499,00 kr.';
    receipt_view($options, [
        'state'=>$state, 'number'=>'DK-10482', 'date'=>'17.12.2026', 'payment'=>'Visa',
        'total'=>$total, 'pay_url'=>in_array($state, ['pending','failed'], true) ? '#pay' : '',
        'physical'=>$physical, 'shipping'=>$physical ? ($da ? 'Gratis hjemmelevering' : 'Gratis hjemlevering') : '',
    ], static function (array $copy) use ($physical, $total, $da, $options, $state) {
        $text = static fn($key)=>esc_html($copy[$key]); ?>
        <?php if (!$physical && $state==='complete'): ?>
            <section class="woocommerce-order-downloads"><h2><?php echo $text('downloads'); ?></h2>
                <table class="shop_table order_details"><thead><tr><th><?php echo $text('remaining'); ?></th><th><?php echo $text('expires'); ?></th><th><?php echo $text('download'); ?></th></tr></thead>
                <tbody><tr><td>3</td><td><?php echo $text('never'); ?></td><td>AZOM.pdf</td></tr></tbody></table>
            </section>
        <?php endif; ?>
        <section class="woocommerce-order-details">
            <h2 class="woocommerce-order-details__title"><?php echo $text('details'); ?></h2>
            <table class="shop_table order_details">
            <thead><tr><th><?php echo $text('product'); ?></th><th><?php echo $text('sum'); ?></th></tr></thead>
            <tbody><tr><td>
                <?php if (!in_array('thumb',$options['hidden'],true)): ?><span class="azt-sample-thumb" aria-hidden="true">AZOM</span><?php endif; ?>
                <?php echo $physical ? 'AZOM DAX3 · CarPlay &amp; Android Auto' : ($da ? 'Digital vejledning' : 'Digital veiledning'); ?> × 1
            </td><td>2.499,00 kr.</td></tr></tbody>
            <tfoot>
                <tr><th><?php echo $text('subtotal'); ?></th><td>2.499,00 kr.</td></tr>
                <?php if ($physical): ?><tr><th><?php echo $text('freight'); ?></th><td>0,00 kr.</td></tr><?php endif; ?>
                <tr><th><?php echo $text('sum'); ?></th><td><?php echo esc_html($total); ?><small>inkl. <?php echo $text('tax'); ?></small></td></tr>
            </tfoot></table>
            <?php if ($state==='complete'): ?><p class="order-again"><?php echo $text('again'); ?></p><?php endif; ?>
        </section>
        <section class="woocommerce-customer-details"><div class="col2-set">
            <?php foreach ($physical ? ['billing','shipping'] : ['billing'] as $key): ?>
                <div class="woocommerce-column--<?php echo esc_attr($key); ?>-address">
                    <h2><?php echo $text($key); ?></h2><address>Anna Eksempel<br>Eksempelvej 12<br>8000 Aarhus C</address>
                </div>
            <?php endforeach; ?>
        </div></section>
        <?php
    }); ?>
    </main>
    <?php page_end($options); ?>
    </body></html>
    <?php
    return ob_get_clean();
}
