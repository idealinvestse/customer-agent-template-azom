<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

final class Admin
{
    private static string $screen = '';
    private static array $details = [];
    private static string $preview = '';
    private static string $revise = '';
    private static string $comparison = '';

    public static function hooks(): void
    {
        add_action('admin_menu', static function (): void {
            self::$screen = (string) add_menu_page('MEKEDE produktstudio', 'Produktstudio', 'manage_woocommerce', MENU,
                [Views::class, 'render'], 'dashicons-products', 56);
        });
        add_action('admin_enqueue_scripts', static function (string $hook): void {
            if (!$hook || $hook !== self::$screen) {
                return;
            }
            wp_enqueue_style(MENU, plugins_url('assets/studio.css', FILE), [], VERSION);
            wp_enqueue_script(MENU, plugins_url('assets/studio.js', FILE), [], VERSION, true);
            foreach (['workbench', 'editor'] as $name) {
                wp_enqueue_style(MENU . '-' . $name, plugins_url("assets/$name.css", FILE), [MENU], VERSION);
                wp_enqueue_script(MENU . '-' . $name, plugins_url("assets/$name.js", FILE), [MENU], VERSION, true);
            }
        });
        add_action('admin_post_azmk', [self::class, 'post']);
        add_action('wp_ajax_azmk_status', [self::class, 'status']);
        add_action('wp_ajax_azmk_preview', [self::class, 'preview']);
        add_action('admin_notices', [self::class, 'draftNotice']);
        add_filter('plugin_action_links_' . plugin_basename(FILE), static function (array $links): array {
            array_unshift($links, '<a href="' . esc_url(self::link()) . '">Öppna produktstudion</a>');
            return $links;
        });
    }

    public static function link(array $args = []): string
    {
        $args = array_filter($args, static fn($v, $k) => is_scalar($v) && ($k === 'kind' || $v !== '') && $v !== false, ARRAY_FILTER_USE_BOTH);
        return add_query_arg(['page' => MENU] + array_map(static fn($v) => rawurlencode((string) $v), $args), admin_url('admin.php'));
    }

    public static function filters(array $data): array
    {
        $filters = [];
        foreach (['q', 'kind', 'state', 'brand', 'category', 'sort', 'year', 'focus', 'need'] as $name) {
            $value = $data[$name] ?? '';
            $filters[$name] = is_string($value) ? mb_substr(sanitize_text_field($value), 0, 190) : '';
        }
        if (!isset(Store::STATES[$filters['state']])) {
            $filters['state'] = '';
        }
        if (!in_array($filters['kind'], ['player', 'accessory', 'unknown'], true)) {
            $filters['kind'] = '';
        }
        $filters['wc'] = in_array($data['tab'] ?? '', ['drafts', 'pricing'], true);
        $filters['photos'] = ($data['photos'] ?? '') === '1' ? '1' : '';
        $filters['mine'] = ($data['mine'] ?? '') === '1' ? '1' : '';
        if (!isset(Workbench::FOCUS[$filters['focus']])) {
            $filters['focus'] = '';
        }
        if (!isset(Workbench::NEEDS[$filters['need']])) {
            $filters['need'] = '';
        }
        if ($filters['year'] !== '' && !preg_match('/\A(?:19|20)\d{2}\z/', $filters['year'])) {
            $filters['year'] = '0'; // Invalid explicit year must never expand a selection to every product.
        }
        return $filters;
    }

    public static function draftNotice(): void
    {
        global $post, $wpdb;
        if (!$post || $post->post_type !== 'product' || $post->post_status !== 'draft'
            || !current_user_can('manage_woocommerce') || !metadata_exists('post', $post->ID, '_azom_mekede_external_id')) {
            return;
        }
        $id = (int) $wpdb->get_var($wpdb->prepare('SELECT id FROM ' . Store::table('items') . ' WHERE wc_id=%d', $post->ID));
        if ($id) {
            echo '<div class="notice notice-info"><p>MEKEDE-utkast. Spara textändringar som utkast här. Pris, lager, bildval och publicering bekräftas i <a href="'
                . esc_url(self::link(['item' => $id])) . '">Produktstudion</a>.</p></div>';
        }
    }

    public static function status(): void
    {
        if (!current_user_can('manage_woocommerce') || !check_ajax_referer('azmk_status', 'nonce', false)) {
            wp_send_json_error(null, 403);
        }
        $item = null;
        if (!empty($_POST['item']) && is_string($_POST['item']) && ctype_digit($_POST['item'])) {
            try {
                $item = Workbench::progress(Store::one((int) $_POST['item']));
            } catch (Throwable) {
                wp_send_json_error(null, 404);
            }
        }
        wp_send_json_success(['counts' => Store::counts(), 'scan' => Catalogue::progress(), 'item' => $item,
            'queue' => Worker::summary(), 'paused' => Settings::paused()]);
    }

    public static function preview(): void
    {
        if (!current_user_can('manage_woocommerce') || !current_user_can('manage_options')
            || !check_ajax_referer('azmk_preview', 'nonce', false) || ($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
            wp_send_json_error(null, 403);
        }
        try {
            $preview = Workbench::preview(wp_unslash($_POST));
        } catch (Throwable $e) {
            wp_send_json_error(['message' => Worker::message($e)], 422);
        }
        wp_send_json_success($preview);
    }

    public static function nonce(string $op, int $id, int $rev, string $hash): string
    {
        return implode('|', ['azmk', $op, $id, $rev, $hash]);
    }

    public static function post(): void
    {
        if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST' || !current_user_can('manage_woocommerce')) {
            wp_die('Du saknar rätt att använda produktstudion.', '', ['response' => 403]);
        }
        $data = wp_unslash($_POST);
        $op = is_string($data['op'] ?? null) ? sanitize_key($data['op']) : '';
        $id = (int) ($data['item'] ?? 0);
        $rev = (int) ($data['revision'] ?? 0);
        $hash = is_string($data['snapshot'] ?? null) ? $data['snapshot'] : '';
        check_admin_referer(self::nonce($op, $id, $rev, $hash), 'azmk_nonce');
        self::$details = [];
        self::$preview = '';
        self::$revise = '';
        self::$comparison = '';
        $tab = in_array($data['tab'] ?? '', ['settings', 'queue', 'drafts', 'pricing'], true) ? $data['tab'] : '';
        $args = ['tab' => $tab] + ($id ? ['item' => $id] : []);
        if (isset($data['context']) && is_array($data['context'])) {
            $args += array_diff_key(self::filters($data['context']), ['wc' => true]);
            $args['pg'] = max(1, (int) ($data['context']['pg'] ?? 1));
        }
        try {
            self::authorize($op);
            $message = self::handle($op, $data, $id, $rev, $hash);
            $kind = self::$details ? 'warning' : 'success';
        } catch (Throwable $e) {
            $message = Worker::message($e);
            $kind = 'error';
        }
        $interactive = in_array($op, ['edit', 'mapping', 'settings', 'commercial', 'price_preview'], true)
            && ($data['azmk_interactive'] ?? '') === '1';
        if ($interactive && $kind === 'error') {
            wp_send_json_error(['message' => $message], 422);
        }
        $token = bin2hex(random_bytes(8));
        if (self::$preview !== '') {
            $args['plan'] = self::$preview;
        } elseif (self::$revise !== '') {
            $args['revise'] = self::$revise;
        } elseif (self::$comparison !== '') {
            $args['compare_ids'] = self::$comparison;
        }
        set_transient('azmk_notice_' . get_current_user_id() . '_' . $token, [$kind, $message, self::$details], 90);
        $destination = self::link($args + ['notice_id' => $token]);
        if ($interactive) {
            wp_send_json_success(['url' => $destination]);
        }
        wp_safe_redirect($destination, 303);
        exit;
    }

    private static function authorize(string $op): void
    {
        if (!current_user_can('edit_products') || !current_user_can('upload_files')) {
            throw new RuntimeException('Du behöver behörighet att redigera produkter och ladda upp filer.');
        }
        if (in_array($op, ['settings', 'unlock', 'reset_ai', 'publish', 'resume', 'pause', 'run', 'stop_batch'], true)
            && !current_user_can('manage_options')) {
            throw new RuntimeException('Den här åtgärden kräver en administratör.');
        }
    }

    private static function handle(string $op, #[\SensitiveParameter] array $input, int $id, int $rev, string $hash): string
    {
        switch ($op) {
            case 'scan':
            case 'discover':
                Catalogue::start($op === 'scan');
                return 'Inventeringen har startat. Du kan lämna sidan medan kön arbetar.';
            case 'single':
                $url = trim($input['url'] ?? '');
                if ($url === '') {
                    throw new RuntimeException('Ange en produktlänk hos MEKEDE.');
                }
                Catalogue::start(true, $url);
                return 'Produktlänken är köad för kontroll.';
            case 'settings':
                Store::lock('budget', static function () use ($hash, $input): void {
                    Settings::refresh();
                    if (!hash_equals(Settings::snapshot(Settings::get()), $hash)) {
                        throw new RuntimeException('Inställningarna har ändrats. Ladda om sidan och kontrollera kontot och gränserna.');
                    }
                    Settings::save($input);
                }, 2);
                return 'Inställningarna är sparade.';
            case 'unlock':
                if (($input['consent'] ?? '') !== '1' || (defined('AZOM_MEKEDE_DRAFT_ONLY') && AZOM_MEKEDE_DRAFT_ONLY)) {
                    throw new RuntimeException('Utkastläget är låst. Kontrollera serverinställningen och bekräfta valet.');
                }
                Store::lock('budget', static function () use ($hash): void {
                    Settings::refresh();
                    $current = Settings::get();
                    if (!$current['draft_only'] || !hash_equals(Settings::snapshot($current), $hash)) {
                        throw new RuntimeException('Inställningarna har ändrats. Ladda om sidan och kontrollera utkastläget igen.');
                    }
                    $current['draft_only'] = false;
                    $current['revision'] = bin2hex(random_bytes(16));
                    if (!update_option('azmk_settings', $current, false)) {
                        throw new RuntimeException('Utkastläget kunde inte ändras.');
                    }
                }, 2);
                Store::event('unlock', 'Enskild manuell publicering aktiverad.');
                return 'Manuell publicering är tillåten efter granskning av varje produkt.';
            case 'pause':
            case 'resume':
                update_option('azmk_paused', $op === 'pause' ? '1' : '0', false);
                Store::event($op, $op === 'pause' ? 'Kön pausad.' : 'Kön återupptagen.');
                return Settings::paused() ? 'Kön är pausad. Påbörjade anrop kan avslutas.' : 'Kön körs igen.';
            case 'reset_ai':
                Settings::credentials(true);
                delete_option('azmk_ai_stop');
                Store::event('resume_ai', 'Automatisk AI-bearbetning har återställts efter fel.');
                return 'Stoppet är återställt. Misslyckade produkter måste du köa om manuellt.';
            case 'run':
                $processed = Worker::work(3, 10);
                return $processed ? $processed . ' jobb behandlades. Se resultat i kön.' : 'Inga jobb kunde starta just nu.';
            case 'retry':
                Worker::retry((int) ($input['job'] ?? 0));
                return 'Källhämtningen är köad igen.';
            case 'stop_batch':
                $cancelled = Worker::cancelBatch($hash);
                return $cancelled . ' väntande produkter stoppades. Redan beställda bilder och färdiga texter tas om hand.';
            case 'save_item':
            case 'drop_item':
                return Workbench::select([$id], $op === 'save_item');
            case 'price_preview':
                $preview = Pricing::preview($input);
                self::$preview = $preview['token'];
                return $preview['count'] . ' rader för granskning. Inget har sparats på produkterna ännu.';
            case 'price_cancel':
            case 'price_revise':
                self::$revise = Pricing::withdraw($hash, $op === 'price_revise');
                return $op === 'price_cancel' ? 'Granskningen har avbrutits. Inga priser har sparats.'
                    : 'Kontrollera dina rader och gör en ny förhandsgranskning.';
            case 'price_apply':
                if (($input['consent'] ?? '') !== '1') {
                    throw new RuntimeException('Bekräfta först att du har jämfört pris och saldo för de markerade utkasten.');
                }
                $result = Pricing::apply($hash);
                self::$details = $result['errors'];
                if (!$result['success']) {
                    throw new RuntimeException('Inga utkast kunde uppdateras. Kontrollera de angivna raderna.');
                }
                return 'Pris och saldo sparade i ' . $result['success'] . ' av ' . $result['count'] . ' utkast.';
            case 'export':
                self::export(self::filters(($input['context'] ?? []) + ['tab' => $input['tab'] ?? '']));
                exit;
            case 'bulk':
                if (($input['mode'] ?? '') === 'ai') {
                    return Store::lock('group_start', static function () use ($input): string {
                        Settings::refresh();
                        return self::bulk($input);
                    });
                }
                return self::bulk($input);
            case 'prepare':
            case 'template':
            case 'image':
                if (!$id || !$rev) {
                    throw new RuntimeException('Ladda om produkten före bearbetning.');
                }
                if ($op !== 'template' && !hash_equals(Settings::snapshot(Settings::get()), $hash)) {
                    throw new RuntimeException('Inställningarna har ändrats. Ladda om och kontrollera anslutningen före AI-arbetet.');
                }
                if (isset($input['photo']) && (!is_string($input['photo']) || !ctype_digit($input['photo']))) {
                    throw new RuntimeException('Välj ett originalfoto i listan.');
                }
                Studio::prepare($id, $rev, $op === 'prepare' ? 'ai' : $op, false, isset($input['photo']) ? (int) $input['photo'] : null);
                return 'Arbetet är köat. Följ produkten under Kö och historik.';
        }
        return Store::lock('item:' . $id, static function () use ($id, $rev, $hash, $op, $input): string {
            $item = Store::one($id, $rev);
            $wc = (int) $item['wc_id'];
            $external = $item['external_id'];
            if ($wc && !current_user_can('edit_post', $wc)) {
                throw new RuntimeException('Du får inte ändra den kopplade produkten.');
            }
            if ($op === 'mapping') {
                Studio::mapping($item, $input['kind'] ?? '', $input['series'] ?? '', (int) ($input['category_id'] ?? 0));
                return 'Modellkopplingen är sparad.';
            }
            if ($op === 'park' && !$wc && $item['state'] !== 'queued') {
                $next = $item['state'] === 'ignored' ? 'new' : 'ignored';
                $changes = ['state' => $next, 'note' => ''];
                if ($next === 'new' && empty($item['work']['series_override'])) {
                    Settings::refresh();
                    $changes['series'] = Settings::match($item['source'], Settings::get()['rules']);
                }
                Store::save($item, $changes);
                Store::event('park', Store::STATES[$next], $id);
                return $next === 'ignored' ? 'Produkten har parkerats och undantas från automatiken.' : 'Produkten är tillbaka i kön för nya modeller.';
            }
            if ($op === 'cancel' && $item['state'] === 'queued') {
                Studio::restore($item, 'Avbruten av användaren.');
                Store::event('cancel', 'Återstående bearbetning stoppad.', $id);
                return 'Återstående jobb för produkten har stoppats.';
            }
            if ($op === 'discard' && $wc && !empty($item['work']['restore']) && $item['state'] !== 'queued') {
                Studio::restore($item, 'Förslaget lades åt sidan. WooCommerce är oförändrat.');
                Store::event('discard', 'Förslag bortvalt. Det tidigare utkastet är kvar.', $id);
                return 'Det tidigare utkastet är kvar.';
            }
            if (!$wc || !$hash || $item['state'] === 'queued') {
                throw new RuntimeException('Läs om det aktuella utkastet för att fortsätta.');
            }
            switch ($op) {
                case 'commercial':
                    Woo::commercial($wc, $external, $hash, $input['price'] ?? '', $input['stock'] ?? '');
                    Store::event('commercial', 'Pris och lagersaldo bekräftade i DKK.', $id);
                    return 'Pris och saldo sparade på utkastet.';
                case 'cover':
                    $candidate = empty($item['work']['proposed']) ? (int) ($item['work']['generated'] ?? 0) : 0;
                    Woo::cover($wc, $external, $hash, (int) ($input['attachment'] ?? 0), $candidate);
                    $item['work']['confirmed_cover'] = (int) $input['attachment'];
                    Store::save($item, ['work' => $item['work']]);
                    Store::event('cover', 'Huvudbild vald.', $id);
                    return 'Huvudbilden är vald. Kontrollera galleriet före publicering.';
                case 'apply':
                case 'edit':
                    if (($input['consent'] ?? '') !== '1') {
                        throw new RuntimeException('Bekräfta att det granskade innehållet får ersätta utkastets innehåll.');
                    }
                    if ($op === 'apply') {
                        Studio::apply($item, $hash);
                    } else {
                        Editor::edit($item, $hash, $input);
                    }
                    return 'Utkastet är uppdaterat. Pris och saldo finns kvar.';
                case 'publish':
                    if (!Settings::publishing() || !current_user_can('publish_products')
                        || ($input['fit'] ?? '') !== '1' || ($input['images'] ?? '') !== '1'
                        || ($input['facts'] ?? '') !== '1' || ($input['consent'] ?? '') !== '1') {
                        throw new RuntimeException('Kontrollera utkastläget och godkänn samtliga punkter innan du publicerar.');
                    }
                    $snapshot = Woo::inspect($wc, $external);
                    $issues = Studio::blockers($item, $snapshot);
                    if ($issues) {
                        throw new RuntimeException(implode(' ', $issues));
                    }
                    Woo::publish($wc, $external, $hash);
                    Media::release($wc, $external, array_merge([$snapshot['image_id']], $snapshot['gallery_ids']));
                    Store::save($item, ['state' => 'published', 'note' => 'Publicerad efter manuell granskning.']);
                    Store::event('published', 'Granskad version ' . substr($hash, 0, 12) . ' publicerad.', $id);
                    return 'Produkten är publicerad i WooCommerce.';
            }
            throw new RuntimeException('Åtgärden är inte tillgänglig för den här produkten.');
        });
    }

    private static function bulk(array $input): string
    {
        $rows = $input['rows'] ?? [];
        $mode = $input['mode'] ?? '';
        if (!is_array($rows) || !$rows || count($rows) > 24 || !in_array($mode, ['ai', 'template', 'park', 'save', 'drop', 'series', 'compare', 'refine'], true)) {
            throw new RuntimeException('Markera mellan en och 24 produkter och välj en åtgärd.');
        }
        if ($mode === 'compare') {
            $selected = implode(',', array_keys($rows));
            Workbench::compare($selected);
            self::$comparison = $selected;
            return count($rows) . ' källsidor valda för jämförelse. Ingen produkt har ändrats.';
        }
        if ($mode === 'save' || $mode === 'drop') {
            return Workbench::select(array_keys($rows), $mode === 'save');
        }
        if ($mode === 'refine' && (($input['context']['focus'] ?? '') !== 'refine'
            || !current_user_can('manage_options') || ($input['fit_checked'] ?? '') !== '1')) {
            throw new RuntimeException('En administratör måste granska och bekräfta de nya tolkningarna av passform.');
        }
        $series = $mode === 'series' ? Settings::series($input['group_series'] ?? '') : '';
        if ($mode === 'series' && !$series) {
            throw new RuntimeException('Ange vilken AZOM-serie du har verifierat för de markerade produkterna.');
        }
        $batch = '';
        if ($mode === 'ai') {
            $settings = Settings::get();
            if (!is_string($input['settings_pin'] ?? null) || !hash_equals(Settings::snapshot($settings), $input['settings_pin'])) {
                throw new RuntimeException('Kontrollera aktuella AI-inställningar innan du startar gruppen.');
            }
            Settings::credentials(true);
            $capacity = Workbench::capacity($settings);
            if (count($rows) > $capacity) {
                throw new RuntimeException('Urvalet ryms inte i de återstående gränserna. Välj högst ' . $capacity . ' nya AI-utkast just nu.');
            }
            $batch = Catalogue::token();
        }
        $success = 0;
        $error = '';
        $kind = ($input['context']['kind'] ?? '') === 'accessory' ? 'accessory' : 'player';
        foreach ($rows as $id => $revision) {
            $item = null;
            try {
                if (!is_int($id) || $id < 1 || !is_scalar($revision) || !ctype_digit((string) $revision) || (int) $revision < 1) {
                    throw new RuntimeException('Ogiltig produkt eller version.');
                }
                $item = Store::one((int) $id, (int) $revision);
                if ($mode !== 'park' && $item['kind'] !== $kind) {
                    throw new RuntimeException('Välj en produkttyp i taget. Öppna tillbehör separat för import.');
                }
                if ($item['wc_id'] || $item['state'] === 'ignored') {
                    throw new RuntimeException('Bara aktiva produkter utan tidigare koppling kan behandlas i grupp.');
                }
                if ($mode === 'park') {
                    self::handle('park', [], (int) $id, (int) $revision, '');
                } elseif ($mode === 'refine') {
                    Store::lock('item:' . $id, static function () use ($id, $revision): void {
                        Catalogue::refineFit(Store::one($id, (int) $revision));
                    });
                } elseif ($mode === 'series') {
                    Store::lock('item:' . $id, static function () use ($id, $revision, $series): void {
                        $row = Store::one($id, (int) $revision);
                        if ($row['series'] !== '' || !empty($row['work']['series_override']) || $row['state'] === 'queued') {
                            throw new RuntimeException('Befintlig koppling, manuellt val eller köat arbete. Öppna produkten för att ändra serien.');
                        }
                        $row['work']['series_override'] = true;
                        Store::save($row, ['series' => $series, 'work' => $row['work']]);
                        Store::event('mapping', 'AZOM-serie vald i grupp. ' . $series, $id);
                    });
                } else {
                    Studio::prepare((int) $id, (int) $revision, $mode, false, null, [], $batch);
                }
                $success++;
            } catch (Throwable $e) {
                $error = Worker::message($e);
                self::$details[(int) $id] = ['external' => $item['external_id'] ?? '', 'reason' => $error];
            }
        }
        if (!$success) {
            throw new RuntimeException($error);
        }
        return $success . ' av ' . count($rows) . ' produkter behandlades.' . ($error ? ' Se över raderna nedan.' : '');
    }

    private static function export(array $filters): void
    {
        $filters = Store::selection($filters);
        nocache_headers();
        header('Content-Type: text/csv; charset=UTF-8');
        header('Content-Disposition: attachment; filename="azom-mekede-' . wp_date('Y-m-d') . '.csv"');
        $stream = fopen('php://output', 'wb');
        fwrite($stream, "\xEF\xBB\xBF");
        fputcsv($stream, ['MEKEDE-ID', 'Titel', 'Typ', 'Kategori', 'Bilmärke', 'Modell', 'År', 'AZOM-serie', 'Status', 'Woo-ID'], ';', '"', '');
        $offset = 0;
        do {
            $rows = Store::browse($filters, 250, $offset);
            foreach ($rows as $row) {
                $values = array_map(static function (string $key) use ($row): string {
                    $v = (string) $row[$key];
                    return preg_match('/^[\s\p{C}]*[=+@-]/u', $v) ? "'" . $v : $v;
                }, ['external_id', 'title', 'kind', 'category', 'brand', 'model', 'years', 'series', 'state', 'wc_id']);
                fputcsv($stream, $values, ';', '"', '');
            }
            $offset += count($rows);
        } while (count($rows) === 250 && $offset < 25000);
        fclose($stream);
    }
}
