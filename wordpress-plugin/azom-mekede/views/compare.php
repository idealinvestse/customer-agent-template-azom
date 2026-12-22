<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

$different = count(array_filter($comparison['rows'], static fn($row) => $row['diff']));
?>
<section class="mk-panel mk-comparison" aria-labelledby="mk-compare-title">
    <div class="mk-split mk-listhead">
        <div>
            <h2 id="mk-compare-title">Jämför källsidor</h2>
            <p><?= $different ?> fält skiljer sig. Tomma uppgifter betyder att säkert underlag saknas. Kontrollera alltid kontakter och originalsystem.</p>
        </div>
        <a href="<?= self::link($base) ?>">Stäng jämförelsen</a>
    </div>
    <div class="mk-actions mk-compare-options">
        <?php if ($different) { ?>
            <label class="mk-check" data-only-changes hidden><input type="checkbox"><span>Visa bara skillnader</span></label>
        <?php } ?>
        <a href="<?= self::link(['photos' => $filters['photos'] ? '' : '1', 'compare_ids' => $query['compare_ids']] + $base) ?>">
            <?= $filters['photos'] ? 'Dölj originalfoton' : 'Visa originalfoton från MEKEDE' ?>
        </a>
    </div>
    <div class="mk-scroll" role="region" aria-label="Jämförelsetabell, bläddra i sidled för fler produkter" tabindex="0">
        <table class="mk-table">
            <caption class="screen-reader-text">Jämförelse av underlag från MEKEDE</caption>
            <thead>
                <tr>
                    <th scope="col">Källsida</th>
                    <?php foreach ($comparison['columns'] as $entry) { ?>
                        <th scope="col">
                            <?php if ($filters['photos'] && $entry['image']) { ?>
                                <img src="<?= esc_url($entry['image']) ?>" width="120" height="90" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async">
                            <?php } ?>
                            <a href="<?= self::link(['item' => $entry['id']] + $base) ?>">#<?= esc_html($entry['external']) ?> · <?= esc_html($entry['title']) ?></a>
                            <?php if ($entry['url']) { ?><small><a target="_blank" rel="noopener noreferrer" href="<?= esc_url($entry['url']) ?>"
                                aria-label="<?= esc_attr('Öppna MEKEDE #' . $entry['external'] . ' i en ny flik') ?>">MEKEDE ↗</a></small><?php } ?>
                        </th>
                    <?php } ?>
                </tr>
            </thead>
            <tbody>
            <?php foreach ($comparison['rows'] as $row) { ?>
                <tr data-difference="<?= $row['diff'] ? '1' : '0' ?>">
                    <th scope="row"><?= esc_html($row['label']) ?>
                        <?php if ($row['diff']) { ?><small>Skiljer sig</small><?php } ?></th>
                    <?php foreach ($row['values'] as $value) { ?>
                        <td><?= $value !== '' ? esc_html($value) : '<span class="mk-muted">Uppgift saknas</span>' ?></td>
                    <?php } ?>
                </tr>
            <?php } ?>
            </tbody>
        </table>
    </div>
</section>
