<?php
declare(strict_types=1);

namespace Azom\Mekede;

use Throwable;

defined('ABSPATH') || exit;

final class Views
{
    private static string $tab = '';
    private static array $context = [];
    private const KINDS = ['player' => 'Spelare', 'accessory' => 'Tillbehör', 'unknown' => 'Osorterat'];
    private const TABS = ['catalogue' => 'Katalog', 'drafts' => 'Utkast & granskning', 'pricing' => 'Pris & lager',
        'queue' => 'Kö & historik', 'settings' => 'Inställningar'];

    private static function start(string $op, array $item = [], string $hash = '', string $classes = ''): void
    {
        $id = (int) ($item['id'] ?? 0);
        $rev = (int) ($item['revision'] ?? 0);
        echo '<form method="post" class="mk-form ' . esc_attr($classes) . '" action="' . esc_url(admin_url('admin-post.php')) . '">';
        self::hidden(['action' => 'azmk', 'op' => $op, 'tab' => self::$tab, 'item' => $id,
            'revision' => $rev, 'snapshot' => $hash, 'azmk_nonce' => wp_create_nonce(Admin::nonce($op, $id, $rev, $hash))]);
        if ($id && self::$context) {
            self::hidden(self::$context, 'context');
        }
    }

    private static function hidden(array $fields, string $prefix = ''): void
    {
        foreach ($fields as $key => $value) {
            echo '<input type="hidden" name="' . esc_attr($prefix !== '' ? $prefix . '[' . $key . ']' : $key)
                . '" value="' . esc_attr((string) $value) . '">';
        }
    }

    private static function submit(string $text, string $style = 'primary', bool $disabled = false): void
    {
        echo '<button type="submit" class="mk-button mk-' . esc_attr($style) . '"'
            . disabled($disabled, true, false) . '>' . esc_html($text) . '</button>';
    }

    private static function action(string $op, string $label, string $style = 'secondary', array $item = [], array $fields = []): void
    {
        self::start($op, $item);
        self::hidden($fields);
        self::submit($label, $style);
        echo '</form>';
    }

    private static function select(string $key, string $label, array $choices, mixed $current, string $placeholder = ''): void
    {
        echo '<label class="mk-field"><span>' . esc_html($label) . '</span><select name="' . esc_attr($key) . '">';
        if ($placeholder !== '') {
            echo '<option value="">' . esc_html($placeholder) . '</option>';
        }
        foreach ($choices as $value => $text) {
            echo '<option value="' . esc_attr((string) $value) . '"' . selected((string) $value, (string) $current, false)
                . '>' . esc_html(html_entity_decode((string) $text, ENT_QUOTES | ENT_HTML5, 'UTF-8')) . '</option>';
        }
        echo '</select></label>';
    }

    private static function check(string $key, string $label, bool $isChecked = false, bool $required = false): void
    {
        echo '<label class="mk-check"><input type="checkbox" name="' . esc_attr($key) . '" value="1"'
            . checked($isChecked, true, false) . ($required ? ' required' : '') . '><span>' . esc_html($label) . '</span></label>';
    }

    private static function state(string $state): void
    {
        echo '<span class="mk-badge mk-' . esc_attr($state) . '">' . esc_html(Store::STATES[$state] ?? $state) . '</span>';
    }

    private static function when(int $timestamp): string
    {
        return $timestamp ? wp_date('Y-m-d H:i', $timestamp) : 'Aldrig';
    }

    /** Read-only hints for legacy store products that predate stable supplier IDs. Never a model mapping. */
    private static function related(array $item): array
    {
        global $wpdb;
        if ($item['kind'] !== 'player' || !$item['brand'] || !$item['model'] || !current_user_can('edit_products')) {
            return [];
        }
        preg_match_all('~[\pL\pN]+~u', $item['model'], $parts);
        $tokens = array_values(array_filter($parts[0], static fn($v) => mb_strlen($v) >= 2 && !is_numeric($v)
            && !preg_match('/^(series?|class|for|with|without|car|new|original|screen|inch|at|mt|auto|mk|android|plus)$/iD', $v)));
        if (!$tokens) {
            return [];
        }
        $brand = $item['brand'] === 'Mercedes-Benz' ? 'Mercedes' : $item['brand'];
        $names = $brand === 'Volkswagen' ? [$brand, 'VW'] : [$brand];
        $like = static fn(string $text) => '%' . $wpdb->esc_like($text) . '%';
        $candidates = $wpdb->get_results($wpdb->prepare(
            "SELECT ID,post_title FROM {$wpdb->posts} WHERE post_type='product' AND post_status='publish'
                AND ID<>%d AND (post_title LIKE %s OR post_title LIKE %s) AND post_title LIKE %s ORDER BY ID DESC LIMIT 40",
            $item['wc_id'], $like($names[0]), $like($names[1] ?? $names[0]), $like($tokens[0])
        ), ARRAY_A);
        $result = [];
        foreach ($candidates as $entry) {
            $title = html_entity_decode(wp_strip_all_tags($entry['post_title']), ENT_QUOTES | ENT_HTML5, 'UTF-8');
            if (preg_match('~(?<![\pL\pN])' . preg_quote($tokens[0], '~') . '(?![\pL\pN])~iu', $title)
                && current_user_can('edit_post', (int) $entry['ID'])) {
                $result[(int) $entry['ID']] = $title;
                if (count($result) >= 5) {
                    break;
                }
            }
        }
        return $result;
    }

    private static function usd(int $amount, int $decimals = 2): string
    {
        return number_format($amount / 1000000, $decimals, ',', ' ') . ' USD';
    }

    private static function link(array $args = []): string
    {
        return esc_url(Admin::link($args));
    }

    private static function alert(string $message, string $type = 'info'): void
    {
        echo '<div class="mk-note mk-' . esc_attr($type) . '" role="' . ($type === 'error' ? 'alert' : 'status')
            . '">' . esc_html($message) . '</div>';
    }

    public static function render(): void
    {
        if (!current_user_can('manage_woocommerce')) {
            wp_die('Du saknar behörighet.', '', ['response' => 403]);
        }
        $query = wp_unslash($_GET);
        $id = (int) ($query['item'] ?? 0);
        $tab = is_string($query['tab'] ?? null) ? $query['tab'] : 'catalogue';
        self::$tab = isset(self::TABS[$tab]) ? $tab : 'catalogue';
        self::$context = $id && isset($query['pg']) ? array_diff_key(Admin::filters($query), ['wc' => true])
            + ['pg' => min(100000, max(1, (int) $query['pg']))] : [];
        $settings = Settings::get();
        $admin = current_user_can('manage_options');
        $paused = Settings::paused();
        $noticeId = is_string($query['notice_id'] ?? null) ? $query['notice_id'] : '';
        $counts = Store::counts();
        $progress = Catalogue::progress();
        $queue = Worker::summary();
        $active = !$paused && ($queue['waiting'] || $queue['running']);
        $canPublish = Settings::publishing();
        ?>
        <div class="wrap mk" lang="sv" data-status-nonce="<?= esc_attr(wp_create_nonce('azmk_status')) ?>" data-refresh="<?= $active ? '1' : '0' ?>">
            <a class="screen-reader-text" href="#mk-main">Till arbetsytan</a>
            <header class="mk-header">
                <div class="mk-identity">
                    <span class="mk-mark" aria-hidden="true"><svg viewBox="0 0 42 42" width="38" height="38" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="9" width="32" height="22" rx="4"/><path d="M12 17v6M17 15v10M22 18v4M27 13v13M32 17v6M16 35h10"/></svg></span>
                    <div><span class="mk-kicker">AZOM DK <span aria-hidden="true">/</span> MEKEDE</span><h1>Produktstudio</h1></div>
                </div>
                <div class="mk-actions">
                    <span class="mk-chip <?= $canPublish ? '' : 'mk-locked' ?>"><span class="dashicons dashicons-<?= $canPublish ? 'yes-alt' : 'lock' ?>" aria-hidden="true"></span><?= $canPublish ? 'Manuell publicering' : 'Endast utkast' ?></span>
                    <?php if (!$id && self::$tab !== 'settings' && !$paused && !$progress['open']) {
                        self::action($counts['total'] ? 'discover' : 'scan', $counts['total'] ? 'Hämta nya modeller' : 'Inventera MEKEDE', 'primary');
                    } elseif ($active && !$id) { ?>
                        <a class="mk-button mk-primary" href="<?= self::link(['tab' => 'queue']) ?>">Följ kön <span data-mk="queue.waiting"><?= (int) $queue['waiting'] ?></span></a>
                    <?php } ?>
                </div>
            </header>
            <hr class="wp-header-end">
            <nav class="mk-tabs" aria-label="Produktstudio">
                <?php foreach (self::TABS as $key => $title) {
                    if ($key === 'settings' && !$admin) { continue; } ?>
                    <a href="<?= self::link(['tab' => $key]) ?>" <?= self::$tab === $key ? 'aria-current="page"' : '' ?>><?= esc_html($title) ?><?php if ($key === 'drafts') { ?> <span data-mk="counts.linked"><?= (int) $counts['linked'] ?></span><?php } ?></a>
                <?php } ?>
            </nav>
            <div id="mk-main" class="mk-main">
            <?php
            if (preg_match('/^[a-f0-9]{16}$/D', $noticeId)) {
                $key = 'azmk_notice_' . get_current_user_id() . '_' . $noticeId;
                $notice = get_transient($key);
                if (is_array($notice)) {
                    delete_transient($key);
                    self::alert($notice[1], $notice[0]);
                    if (!empty($notice[2])) {
                        echo '<details class="mk-panel mk-details" open><summary>Rader som inte kunde behandlas (' . count($notice[2]) . ')</summary><ul>';
                        foreach ($notice[2] as $failed => $detail) {
                            $ref = $detail['external'] !== '' ? 'MEKEDE #' . $detail['external'] : 'Rad ' . (int) $failed;
                            echo '<li><a href="' . self::link(['item' => (int) $failed, 'tab' => self::$tab]) . '">'
                                . esc_html($ref) . '</a> · ' . esc_html($detail['reason']) . '</li>';
                        }
                        echo '</ul></details>';
                    }
                }
            }
            if ($paused) {
                self::alert('Kön är pausad. Påbörjade anrop kan avslutas. Du kan fortsätta under Kö & historik.', 'warning');
            }
            if ($reason = get_option('azmk_ai_stop', '')) {
                self::alert('Automatisk AI-bearbetning stoppad. ' . $reason . ' Granska felet under Kö & historik.', 'warning');
            }
            if (!$settings['ai'] && $admin && !$id && self::$tab === 'catalogue') { ?>
                <div class="mk-info"><span><strong>AI är avstängd.</strong> Inventera kostnadsfritt eller skapa danska mallutkast.</span>
                    <a href="<?= self::link(['tab' => 'settings']) ?>">Anslut ChatGPT eller ange API-nyckel <span aria-hidden="true">→</span></a></div>
            <?php }
            try {
                if (!function_exists('wc_get_product')) {
                    self::alert('Aktivera WooCommerce innan du använder produktstudion.', 'error');
                } elseif ($id > 0) {
                    $item = Store::one($id);
                    require __DIR__ . '/../views/product.php';
                } elseif (self::$tab === 'settings' && $admin) {
                    require __DIR__ . '/../views/settings.php';
                } elseif (self::$tab === 'queue') {
                    require __DIR__ . '/../views/queue.php';
                } else {
                    require __DIR__ . '/../views/catalogue.php';
                }
            } catch (Throwable $e) {
                self::alert(Worker::message($e), 'error');
            }
            ?>
            <div data-mk-live class="screen-reader-text" role="status" aria-live="polite"></div>
            <footer class="mk-foot"><span>AZOM Produktstudio <?= esc_html(VERSION) ?></span><span>Danska · DKK · En produkt per källsida</span></footer>
            </div>
        </div>
        <?php
    }
}
