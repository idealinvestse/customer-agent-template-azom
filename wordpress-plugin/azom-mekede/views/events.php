<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;
if (!$events) { ?>
    <p>Här visas händelser när du börjar arbeta.</p>
<?php } else { ?>
    <ol class="mk-events">
        <?php foreach ($events as $entry) { ?>
            <li><span><time><?= esc_html(self::when((int) $entry['created'])) ?></time> · <?= $entry['actor'] ? 'Användare ' . (int) $entry['actor'] : 'Systemet' ?></span>
            <div><?php if ($entry['item_id']) { ?><a href="<?= self::link(['item' => $entry['item_id']]) ?>">#<?= (int) $entry['item_id'] ?></a> <?php } ?><?= esc_html($entry['detail']) ?></div></li>
        <?php } ?>
    </ol>
<?php } ?>
