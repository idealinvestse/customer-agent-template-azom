<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

function ink(string $hex): string {
    $luminance = 0;
    foreach ([1=>0.2126, 3=>0.7152, 5=>0.0722] as $i=>$weight) {
        $c = hexdec(substr($hex, $i, 2)) / 255;
        $luminance += $weight * ($c <= 0.04045 ? $c / 12.92 : (($c + 0.055) / 1.055) ** 2.4);
    }
    return $luminance > 0.179 ? '#000000' : '#ffffff';
}

function page_start(array $options): void {
    $lang = $options['language'];
    $copy = copy_for($options, $lang);
    $links = destinations($options, $lang);
    $style = '';
    foreach (['accent','hero','background'] as $name) {
        $color = $options[$name];
        $style .= "--$name:$color;--$name-ink:".ink($color).';';
    }
    $classes = ['azt', 'azt-'.$options['layout']];
    foreach ($options['hidden'] as $key) $classes[] = 'azt-hide-'.$key;
    $logo = !in_array('logo', $options['hidden'], true);
    $support = !in_array('support', $options['hidden'], true);
    ?>
    <div class="azt-surface" style="<?php echo esc_attr($style); ?>">
    <div class="<?php echo esc_attr(implode(' ', $classes)); ?>">
    <?php if ($logo || $support): ?>
    <header class="azt-bar">
        <?php if ($logo): ?><a href="<?php echo esc_url($links['home']); ?>"><img width="118" height="36" src="<?php echo esc_url($links['logo']); ?>" alt="<?php echo esc_attr($copy['logo']); ?>"></a><?php endif; ?>
        <?php if ($support): ?><a class="azt-support" href="<?php echo esc_url($links['support']); ?>"><?php echo esc_html($copy['support']); ?> <span aria-hidden="true">↗</span></a><?php endif; ?>
    </header>
    <?php endif;
}

function page_end(array $options): void {
    $lang = $options['language'];
    $links = destinations($options, $lang);
    $copy = copy_for($options, $lang);
    $footer = array_filter(['terms','privacy'], static fn($key)=>$links[$key] && !in_array($key, $options['hidden'], true));
    if ($footer) {
        echo '<footer class="azt-end">';
        foreach ($footer as $key) {
            echo '<a href="'.esc_url($links[$key]).'">'.esc_html($copy[$key]).'</a>';
        }
        echo '</footer>';
    }
    echo '</div></div>';
}

function extra_sections(array $options, array $data, array $copy, array $links): array {
    $sections = ['above'=>[], 'side'=>[], 'below'=>[]];
    $states = ['all', $data['state']];
    if (in_array($data['state'], ['paid','complete'], true)) $states[] = 'settled';
    if (in_array($data['state'], ['pending','hold'], true)) $states[] = 'unpaid';
    $kind = $data['physical'] ? 'physical' : 'digital';
    foreach ($options['extras'] as $id=>$rule) {
        if ($rule['place'] === 'off' || !in_array($rule['when'], $states, true)
            || !in_array($rule['kind'], ['all',$kind], true)) continue;
        $title = $copy[$id.'_title'];
        $body = $copy[$id.'_body'];
        $button = $copy[$id.'_button'];
        if ($title === '' && $body === '' && $button === '') continue;
        $html = '<section class="azt-card azt-extra azt-'.esc_attr($rule['style']).'">';
        if ($title !== '') $html .= '<h2>'.esc_html($title).'</h2>';
        if ($body !== '') $html .= '<p>'.esc_html($body).'</p>';
        if ($button !== '' && !empty($links[$id])) {
            $html .= '<a class="azt-cta" href="'.esc_url($links[$id]).'">'.esc_html($button).' →</a>';
        }
        $sections[$rule['place']][] = $html.'</section>';
    }
    return array_map(static fn($items)=>implode('', $items), $sections);
}

function receipt_view(array $options, array $data, callable $details): void {
    $lang = $options['language'];
    $copy = copy_for($options, $lang);
    $links = destinations($options, $lang);
    $show = static fn($key)=>!in_array($key, $options['hidden'], true);
    $text = static fn($key)=>esc_html($copy[$key]);
    $state = $data['state'];
    $paid = in_array($state, ['paid','complete'], true);
    $complete = $state === 'complete';
    $physical = $data['physical'];
    $extras = extra_sections($options, $data, $copy, $links);
    $meta = array_filter([
        'number'=>'#'.esc_html($data['number']), 'date'=>esc_html($data['date']),
        'payment'=>esc_html($data['payment'] ?: $copy['fallback']), 'total'=>wp_kses_post($data['total']),
    ], static fn($value,$key)=>$value !== '' && $show($key), ARRAY_FILTER_USE_BOTH);
    $cards = array_filter($options['cards'], $show);
    if (!in_array($state, ['paid','complete','pending','hold'], true)
        || !array_filter(['received','transaction','delivery'], $show)) {
        $cards = array_diff($cards, ['steps']);
    }
    if (!array_filter(['help_title','help_body','guide','contact'], $show)) $cards = array_diff($cards, ['help']);
    if (!$links['shop']) $cards = array_diff($cards, ['shop']);
    ?>
    <section class="azt-hero">
        <?php if ($show('map')): ?>
            <?php if ($links['illustration']): ?>
                <img class="azt-map" src="<?php echo esc_url($links['illustration']); ?>" alt="">
            <?php else: include __DIR__.'/map.php'; endif; ?>
        <?php endif; ?>
        <div class="azt-copy">
            <?php if ($show('badge')): ?>
                <div class="azt-status"><?php if ($show('icon')): ?><span aria-hidden="true"><?php echo $paid ? '✓' : 'i'; ?></span><?php endif; ?> <?php echo $text($state.'_badge'); ?></div>
            <?php endif; ?>
            <h1><?php echo $text($state.'_title'); ?></h1>
            <?php if ($show('intro')): ?><p><?php echo $text($state.'_intro'); ?></p><?php endif; ?>
        </div>
    </section>
    <?php if ($meta): ?>
        <div class="azt-meta">
            <?php foreach ($options['summary'] as $key): if (!isset($meta[$key])) continue; ?><div><?php echo $text($key); ?><b><?php echo $meta[$key]; ?></b></div><?php endforeach; ?>
        </div>
    <?php endif; ?>
    <?php if ($data['pay_url']): ?><a class="azt-cta" href="<?php echo esc_url($data['pay_url']); ?>"><?php echo $text('pay'); ?> →</a><?php endif; ?>
    <?php echo $extras['above']; ?>
    <div class="azt-grid">
        <div class="azt-card azt-details"><?php $details($copy); ?></div>
        <?php if ($cards || $extras['side'] !== ''): ?><aside>
        <?php echo $extras['side']; ?>
        <?php foreach ($cards as $card): ?>
            <?php if ($card === 'steps'): ?>
            <section class="azt-card"><?php if ($show('timeline')): ?><h2><?php echo $text('timeline'); ?></h2><?php endif; ?>
                <ol class="azt-steps">
                <?php if ($show('received')): ?><li class="done"><b><?php echo $text('received'); ?></b><?php echo $text('received_body'); ?></li><?php endif; ?>
                <?php if ($show('transaction')): ?><li class="<?php echo $paid?'done':''; ?>"><b><?php echo $text($paid?'registered':'awaiting'); ?></b><?php echo $text($paid?'registered_body':'awaiting_body'); ?></li><?php endif; ?>
                <?php if ($show('delivery')): ?><li class="<?php echo $complete?'done':''; ?>">
                    <b><?php echo $text($complete?'finished':($physical?'physical':'digital')); ?></b>
                    <?php echo $physical ? esc_html($data['shipping'] ?: $copy['physical_body']) : $text('digital_body'); ?>
                </li><?php endif; ?>
                </ol>
            </section>
            <?php elseif ($card === 'help'): ?>
            <section class="azt-card azt-help">
                <?php if ($show('help_title')): ?><h2><?php echo $text('help_title'); ?></h2><?php endif; ?>
                <?php if ($show('help_body')): ?><p><?php echo $text('help_body'); ?></p><?php endif; ?>
                <?php if ($show('guide')): ?><a class="azt-cta" href="<?php echo esc_url($links['guide']); ?>"><?php echo $text('guide'); ?> →</a><?php endif; ?>
                <?php if ($show('contact')): ?><a class="azt-link" href="<?php echo esc_url($links['contact']); ?>"><?php echo $text('contact'); ?> ↗</a><?php endif; ?>
            </section>
            <?php elseif ($card === 'print'): ?>
                <button type="button" class="azt-print"><?php echo $text('print'); ?></button>
            <?php elseif ($card === 'shop'): ?>
                <a class="azt-link" href="<?php echo esc_url($links['shop']); ?>"><?php echo $text('shop'); ?> →</a>
            <?php endif; ?>
        <?php endforeach; ?>
        </aside><?php endif; ?>
    </div>
    <?php echo $extras['below'];
}
