<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

/** Per-source preparation. A worker can create a hidden draft, never apply a revision or publish. */
final class Studio
{
    /** A human may retract a published product in Woo and later return to this studio. */
    public static function reopened(string $next, string $previous, \WP_Post $post): void
    {
        if ($next !== 'draft' || !in_array($previous, ['publish', 'trash'], true) || $post->post_type !== 'product') {
            return;
        }
        global $wpdb;
        $ref = (string) get_post_meta($post->ID, '_azom_mekede_external_id', true);
        if ($ref !== '') {
            $table = Store::table('items');
            $wpdb->query($wpdb->prepare("UPDATE $table SET state='review',revision=revision+1,changed_at=%d,note=%s
                WHERE state='published' AND wc_id=%d AND external_id=%s", time(),
                'Återställd till utkast i WooCommerce. Granska igen före publicering.', $post->ID, $ref));
        }
    }

    public static function autofill(): bool
    {
        global $wpdb;
        $config = Settings::get();
        if (!$config['auto'] || !$config['ai'] || Settings::paused() || get_option('azmk_ai_stop', '')) {
            return false;
        }
        $items = Store::table('items');
        // Only one product pipeline at a time, including delayed retries and manual work.
        if ($wpdb->get_var("SELECT id FROM $items WHERE state='queued' LIMIT 1")) {
            return false;
        }
        $id = (int) (Store::automatic(1)[0]['id'] ?? 0);
        if (!$id) {
            return false;
        }
        try {
            self::prepare($id, 0, 'ai', true);
            return true;
        } catch (ConnectionStop $error) {
            Budget::pauseConnection($error, $id);
            return false;
        } catch (BudgetStop|Busy) {
            return false;
        }
    }

    /** Some galleries open with a promotional tile listing just one of several configurations. */
    public static function preferred(array $gallery): int
    {
        return isset($gallery[0], $gallery[1]) && preg_match('~/uploads/allimg/[\w/-]+-L\.jpe?g$~iD', $gallery[0])
            && preg_match('~/uploads/\d+/~', $gallery[1]) ? 1 : 0;
    }

    public static function prepare(int $id, int $revision, string $mode, bool $auto = false, ?int $photo = null,
        array $editorial = [], string $batch = ''): void
    {
        if ($batch !== '' && ($mode !== 'ai' || $auto || !preg_match('/\A[a-f0-9]{20}\z/', $batch))) {
            throw new RuntimeException('Omgången för AI-utkast kunde inte verifieras.');
        }
        Store::lock('item:' . $id, static function () use ($id, $revision, $mode, $auto, $photo, $editorial, $batch): void {
            $item = Store::one($id, $revision ?: null);
            if ($item['wc_id'] && !current_user_can('edit_post', (int) $item['wc_id'])) {
                throw new RuntimeException('Du får inte ändra den kopplade produkten.');
            }
            if (!empty($item['work']['proposed']) && $item['state'] !== 'changed') {
                throw new RuntimeException('Använd eller välj bort det aktuella förslaget innan du begär ett nytt.');
            }
            if (Settings::paused() || !in_array($mode, ['ai', 'template', 'image', 'editorial'], true)
                || in_array($item['state'], ['queued', 'ignored', 'published'], true)
                || ($item['wc_id'] && get_post_status((int) $item['wc_id']) !== 'draft')
                || ($auto && ($item['kind'] !== 'player' || $item['state'] !== 'new' || $item['wc_id']))) {
                throw new RuntimeException('Produkten är inte tillgänglig för den här åtgärden.');
            }
            if ($item['kind'] === 'unknown') {
                throw new RuntimeException('Välj först om modellen är en spelare eller ett tillbehör.');
            }
            $config = Settings::get();
            if ($auto && !Settings::autofillAllowed($item, $config)) {
                throw new BudgetStop('Produkten omfattas inte längre av inställningarna för automatisk förberedelse.');
            }
            if (in_array($mode, ['ai', 'image'], true)) {
                Settings::credentials(!$auto);
                if (!$auto && $mode === 'ai' && $config['text_auth'] === 'chatgpt'
                    && !Connection::ready($config['chat_profile'], $config['chat_model'], true)) {
                    throw new RuntimeException('Manuella ChatGPT-jobb behöver startas av den som anslöt kontot.');
                }
                if ($mode === 'image' && !$config['generate']) {
                    throw new RuntimeException('Aktivera bildgenerering i inställningarna.');
                }
                Budget::available($config, $id, $mode === 'ai' ? Budget::quote($config) : Budget::imageQuote($config), $mode === 'ai');
            }
            $urls = array_values(array_unique($item['source']['gallery']));
            $preferred = self::preferred($urls);
            $photo ??= $mode === 'image' ? 0 : $preferred;
            if ($photo < 0 || ($mode !== 'image' && $photo > 0 && !isset($urls[$photo]))) {
                throw new RuntimeException('Välj ett befintligt foto från produktens galleri.');
            }
            if ($photo && $mode !== 'image') {
                if ($preferred) {
                    unset($urls[0]); // Keep it as evidence in the source panel, outside the shop gallery.
                }
                $first = $urls[$photo];
                unset($urls[$photo]);
                array_unshift($urls, $first);
            }
            $token = Catalogue::token();
            $work = [
                'token' => $token, 'mode' => $mode, 'auto' => $auto, 'source_hash' => $item['source_hash'],
                'urls' => array_slice($urls, 0, $config['gallery']), 'photos' => [], 'generated' => 0,
                'warnings' => [], 'copy' => [], 'refs' => [], 'proposed' => false,
                'generate' => $mode === 'ai' && $config['generate'], 'errors' => [],
            ];
            $task = $work['urls'] ? 'photo' : 'copy';
            if ($mode === 'editorial') {
                if ($item['wc_id'] || $auto || empty($editorial['copy']) || $editorial['source_hash'] !== $item['source_hash']) {
                    throw new RuntimeException('Ett redaktionellt underlag kan bara skapa ett nytt utkast med aktuell källa.');
                }
                $work['editorial'] = $editorial;
            }
            if ($mode === 'image') {
                $old = $item['work'];
                if (empty($old['copy']) || empty($old['photos']) || !$item['wc_id']
                    || ($old['source_hash'] ?? '') !== $item['source_hash'] || !empty($old['proposed'])
                    || !isset($old['photos'][$photo])) {
                    throw new RuntimeException('Förbered först ett aktuellt utkast med ett originalfoto.');
                }
                $work = array_replace($old, ['mode' => 'image', 'auto' => false, 'token' => $token,
                    'generated' => 0, 'generate' => true, 'reference_index' => $photo]);
                unset($work['errors']['image']);
                $task = 'image';
            }
            if ($batch !== '') {
                $work['batch'] = $batch;
            } else {
                unset($work['batch']);
            }
            $series = $item['series'];
            if (empty($item['work']['series_override']) && $mode !== 'image') {
                $series = Settings::match($item['source'], $config['rules']);
            }
            $work['series'] = $series;
            $work['route'] = in_array($mode, ['ai', 'image'], true) ? Settings::routeId($config) : '';
            unset($work['image_account']);
            if ($work['route'] !== '' && AI::usesCodexImage($config)) {
                $work['image_account'] = Settings::imageAccount($config);
            }
            $work['series_override'] = (bool) ($item['work']['series_override'] ?? false);
            $work['kind_override'] = (bool) ($item['work']['kind_override'] ?? false);
            if ($item['wc_id']) {
                $work['restore'] = $item['work']['restore'] ?? [
                    'work' => $item['work'], 'state' => $item['state'], 'category_id' => $item['category_id'],
                ];
            }
            $item = Store::save($item, ['state' => 'queued', 'series' => $item['wc_id'] ? $item['series'] : $series, 'note' => '', 'work' => $work]);
            try {
                self::next($item, $task);
            } catch (Throwable $e) {
                self::restore($item, 'Kunde inte köa arbetet. Försök igen.');
                throw $e;
            }
            Store::event('prepare', match ($mode) {
                'template' => 'Danskt mallutkast köat utan AI-kostnad.',
                'editorial' => 'Danskt underlag köat för granskning utan API-anrop.',
                'image' => 'Nytt bildförslag köat.',
                default => $auto ? 'Ny spelare köad automatiskt.' : 'AI-utkast köat för granskning.',
            }, $id);
        });
    }

    private static function next(array $item, string $task, int $index = 0): void
    {
        $work = $item['work'];
        // Reserve the cover for a completed text before admitting more text jobs in a batch.
        $priority = $task === 'image' && $work['mode'] === 'ai' ? 1 : 2;
        $payload = [
            'auto' => $work['auto'], 'index' => $index, 'hash' => $item['source_hash'],
            'route' => $work['route'] ?? '',
        ];
        if (!empty($work['batch']) && $task !== 'draft') {
            $payload['batch'] = $work['batch'];
        }
        if ($task === 'image' && !empty($work['image_account'])) {
            $payload['image_account'] = $work['image_account'];
        }
        Worker::enqueue($task, (int) $item['id'], $payload, $work['token'], $task . ':' . $index, $priority);
    }

    public static function fail(array $job, string $error): void
    {
        $id = (int) $job['item_id'];
        try {
            $item = Store::one($id);
            if ($item['state'] === 'queued' && ($item['work']['token'] ?? '') === $job['run_id']) {
                if (in_array($job['task'], ['copy', 'image', 'image_wait'], true)
                    && $item['work']['mode'] === 'ai' && !empty($item['work']['copy'])) {
                    // Copy is initially empty, so this is a committed result even if the
                    // worker died before enqueuing the next step. Do not replay a model.
                    $work = $item['work'];
                    $work['errors'][$work['generate'] && empty($work['generated']) ? 'image' : 'queue'] = $error;
                    $item = Store::save($item, ['work' => $work]);
                    self::next($item, 'draft');
                    return;
                }
                self::restore($item, $error);
            }
        } catch (Throwable) {
            Store::event('item_error', 'Kontrollera kopplingen mellan kön och produkten.', $id);
        }
    }

    public static function restore(array $item, string $message): void
    {
        global $wpdb;
        $values = $item['work']['restore'] ?? ['state' => 'failed'];
        if ($item['wc_id'] && ($values['work']['source_hash'] ?? '') !== $item['source_hash']) {
            $values['state'] = 'changed';
        }
        Store::save($item, $values + ['note' => $message]);
        if ($item['state'] === 'queued' && !empty($item['work']['token'])) {
            // Retire only this run. An outstanding image result is settled separately
            // by the worker so its charge cannot be lost or counted twice.
            $table = Store::table('jobs');
            $wpdb->query($wpdb->prepare("UPDATE $table SET status='done',finished=%d
                WHERE item_id=%d AND run_id=%s AND status='waiting' AND task<>'image_wait'",
                time(), (int) $item['id'], $item['work']['token']));
        }
    }

    /** A non-null result identifies a still-running server-side photo edit. */
    public static function execute(array $job): ?string
    {
        $id = (int) $job['item_id'];
        $item = Store::one($id);
        $work = $item['work'];
        if ($item['state'] !== 'queued' || ($work['token'] ?? '') !== $job['run_id']
            || $item['source_hash'] !== $job['payload']['hash']) {
            return null; // A cancelled or superseded job has no authority over this revision.
        }
        if (!empty($work['batch']) && !in_array($job['task'], ['draft', 'image_wait'], true)
            && get_option('azmk_ai_stop', '')) {
            throw new BatchPaused();
        }
        if ($work['auto'] && !in_array($job['task'], ['draft', 'image_wait'], true)) {
            $settings = Settings::get();
            if (!$settings['auto'] || !$settings['ai'] || get_option('azmk_ai_stop', '')
                || !Settings::autofillAllowed($item, $settings)) {
                throw new BudgetStop('Automatiken är avstängd eller urvalet har ändrats. Granska produkten och starta vid behov manuellt.');
            }
        }
        $source = self::source($item);
        $series = $work['series'];
        $task = $job['task'];
        $step = 0;
        switch ($task) {
            case 'photo':
                $index = (int) $job['payload']['index'];
                $url = $work['urls'][$index];
                try {
                    $jpeg = Media::clean(Fetch::photo($url));
                    $alt = AI::fallback($source, $series)['alt'] . ' – billede ' . ($index + 1);
                    $photo = Media::attach($jpeg, $item['external_id'], $url, $alt);
                    if (!in_array($photo, $work['photos'], true)) {
                        $work['photos'][] = $photo;
                    }
                } catch (RuntimeException $error) {
                    if ($error instanceof FetchFailure && $error->retryAfter > 0
                        && $job['attempts'] < Worker::MAX_ATTEMPTS) {
                        throw $error;
                    }
                    $work['warnings'][] = 'Original ' . ($index + 1) . ' saknas. ' . Worker::message($error);
                }
                $step = $index + 1;
                $next = isset($work['urls'][$step]) ? 'photo' : 'copy';
                break;
            case 'copy':
                if ($work['mode'] === 'editorial') {
                    $work['copy'] = $work['editorial']['copy'];
                    $work['generated'] = $work['editorial']['generated'];
                    $work['warnings'] = array_merge($work['warnings'], $work['editorial']['warnings']);
                    unset($work['editorial']);
                } elseif ($work['mode'] === 'template') {
                    $work['copy'] = AI::fallback($source, $series);
                    $work['copy']['route'] = 'template';
                } else {
                    // A missing first photo must not silently promote another angle to AI reference.
                    $selected = self::selectedPhoto($work);
                    if (!$selected && $work['generate'] && $work['photos']) {
                        $work['errors']['image'] = 'Det valda originalet saknas. Välj ett nytt underlag för bildförslaget.';
                    }
                    [$references, $links, $skipped] = Media::references($source, $selected);
                    $work['refs'] = $links;
                    if ($skipped) {
                        $work['warnings'][] = $skipped . ' bildunderlag kunde inte läsas. Kontrollera uppgifterna hos MEKEDE.';
                    }
                    try {
                        $job['payload']['with_image'] = $work['generate'] && $selected && !$work['errors'];
                        $work['copy'] = Budget::call($job, 'copy',
                            static fn(array $config): array => AI::copy($source, $series, $references, $config));
                    } catch (AIFailure $e) {
                        self::routeFailure($item, $work, $task, $e);
                        $work['copy'] = AI::fallback($source, $series);
                    }
                }
                if (!$work['photos']) {
                    $work['warnings'][] = 'Inget originalfoto godkändes. Lägg till en riktig produktbild manuellt innan publicering.';
                }
                $next = $work['generate'] && $work['photos'] && !$work['errors'] ? 'image' : 'draft';
                break;
            case 'image_wait':
            case 'image':
                try {
                    $original = Media::reference(self::selectedPhoto($work), $item['external_id']);
                    $ticket = $task === 'image_wait' ? ($job['payload']['ticket'] ?? '') : null;
                    $result = Budget::call($job, 'image', static fn(array $config): array => AI::image($original, $config, $ticket));
                    if (isset($result['pending'])) {
                        return $result['pending'];
                    }
                    $work['generated'] = Media::attach(Media::clean($result['bytes']), $item['external_id'], 'generated', $work['copy']['alt']);
                    $work['image_route'] = $result['route'];
                } catch (AIFailure $e) {
                    self::routeFailure($item, $work, 'image', $e);
                } catch (Busy|BatchPaused $e) {
                    throw $e;
                } catch (RuntimeException $e) {
                    // A budget edit, changed original or failed media import must not discard paid copy.
                    $work['errors']['image'] = 'Bildförslaget kunde inte sparas. ' . Worker::message($e);
                }
                if ($work['mode'] === 'image' && isset($work['errors']['image'])) {
                    self::restore($item, $work['errors']['image']);
                    return null;
                }
                $next = 'draft';
                break;
            case 'draft':
                self::draft($item);
                return null;
            default:
                throw new RuntimeException('Okänd åtgärd i produktkön.');
        }
        $item = Store::save($item, ['work' => $work]);
        self::next($item, $next, $step);
        return null;
    }

    private static function selectedPhoto(array $work): int
    {
        if ($work['mode'] === 'image') {
            return (int) ($work['photos'][$work['reference_index'] ?? 0] ?? 0);
        }
        $photo = (int) ($work['photos'][0] ?? 0);
        return $photo && isset($work['urls'][0]) && get_post_meta($photo, '_azmk_origin', true) === $work['urls'][0]
            ? $photo : 0;
    }

    private static function routeFailure(array $item, array &$work, string $task, AIFailure $e): void
    {
        $error = ($task === 'copy' ? 'Text' : 'Bild') . ' misslyckades. ' . Worker::message($e);
        $work['errors'][$task] = $error;
        Store::event('ai_failed', $error, (int) $item['id']);
        // Don't generate an entire batch of template drafts after one provider outage.
        update_option('azmk_ai_stop', $error, false);
    }

    public static function source(array $item): array
    {
        $source = $item['source'];
        $source['kind'] = $item['kind'];
        // Keep the supplier's verbatim model in the catalogue. Localize only the Danish shop copy.
        if ($source['brand'] === 'BMW') {
            $source['model'] = preg_replace('/^([EFG]\d{2})\s+([1-9])\s+series$/iD', '$2-serie $1', $source['model']);
            $source['model'] = preg_replace('/^([1-9])\s+series\b/i', '$1-serie', $source['model']);
        }
        if (isset($source['years'])) {
            $source['years'] = Source::normalizeYears($source['years']);
        }
        if (!empty($item['work']['vehicle'])) {
            $source = array_replace($source, array_intersect_key($item['work']['vehicle'], Editor::VEHICLE));
        }
        if (!empty($item['work']['manual_specs'])) {
            $source['specs'] = $item['work']['copy']['extracted_specs'] ?? [];
        } else {
            $source['specs'] += $item['work']['copy']['extracted_specs'] ?? [];
        }
        return $source;
    }

    public static function images(array $work): array
    {
        return array_values(array_unique(array_filter(array_merge([(int) ($work['generated'] ?? 0)], $work['photos'] ?? []))));
    }

    /** Existing drafts get a proposal only. No queue task is permitted to replace human edits. */
    private static function draft(array $item): void
    {
        $work = $item['work'];
        unset($work['batch']);
        $source = self::source($item);
        $work['copy']['source_hash'] = $item['source_hash'];
        $work['copy']['azom_model'] = $work['series'];
        $work['copy']['brand_category_id'] = $item['brand'] ? Settings::category($item['kind'], $item['brand']) : 0;
        $category = (int) $item['category_id'] ?: Settings::category($item['kind']);
        $wc = (int) $item['wc_id'];
        if ($work['mode'] !== 'image') {
            $own = $wc ?: Woo::find($item['external_id']);
            $sameTitle = get_posts(['post_type' => 'product', 'title' => $work['copy']['title'],
                'post__not_in' => $own ? [$own] : [], 'post_status' => array_keys(get_post_stati()),
                'fields' => 'ids', 'numberposts' => 1]);
            if ($sameTitle) {
                $work['duplicate'] = (int) $sameTitle[0];
                $work['warnings'][] = 'Samma titel finns redan i butiken. Jämför produkterna och välj en egen titel.';
                $work['copy']['title'] = mb_substr($work['copy']['title'], 0, 144) . ' (Kladde ' . $item['external_id'] . ')';
            }
        }
        if ($wc) {
            $work['proposed'] = true;
            $state = 'review';
            $note = 'Nytt förslag. WooCommerce-utkastet är oförändrat.';
        } else {
            $wc = Woo::draft($source, $work['copy'], self::images($work), $category);
            $check = Woo::inspect($wc, $item['external_id']);
            if ($check['status'] !== 'draft' || $check['source_hash'] !== $item['source_hash']) {
                throw new RuntimeException('En tidigare koppling kräver manuell granskning. Ingen befintlig produkt har skrivits över.');
            }
            $state = $work['errors'] || !$work['photos'] || in_array($work['mode'], ['template', 'editorial'], true) ? 'review' : 'draft';
            $note = $work['errors'] ? implode(' ', $work['errors']) : ($work['mode'] === 'template' ? 'Mallutkast utan AI.' : '');
        }
        Store::save($item, ['wc_id' => $wc, 'work' => $work, 'state' => $state, 'note' => $note, 'category_id' => $category]);
        Store::event($work['proposed'] ? 'proposal' : 'draft', $note ?: 'Dolt WooCommerce-utkast skapat.', (int) $item['id']);
    }

    public static function mapping(array $item, string $kind, string $series, int $category): void
    {
        if (in_array($item['state'], ['queued', 'published'], true) || !in_array($kind, ['player', 'accessory'], true)
            || ($category && !(get_term($category, 'product_cat') instanceof \WP_Term))) {
            throw new RuntimeException('Kontrollera typ, kategori och aktuell status.');
        }
        $work = $item['work'];
        $work['series_override'] = true;
        $work['kind_override'] = true;
        $fields = ['kind' => $kind, 'series' => Settings::series($series), 'category_id' => $category, 'work' => $work];
        if ($item['wc_id']) {
            $fields['state'] = 'changed';
            $fields['note'] = 'Ny modellkoppling. Ta fram ett nytt förslag för att uppdatera utkastet.';
            $fields['work']['proposed'] = false;
        }
        Store::save($item, $fields);
        Store::event('mapping', 'Produkttyp, kategori och AZOM-serie sparade.', (int) $item['id']);
    }

    public static function apply(array $item, string $expected): void
    {
        $work = $item['work'];
        if (empty($work['proposed']) || $item['state'] !== 'review' || $work['source_hash'] !== $item['source_hash']) {
            throw new RuntimeException('Det finns inget aktuellt förslag att använda.');
        }
        if ($work['mode'] === 'image') {
            $generated = (int) $work['generated'];
            Woo::cover((int) $item['wc_id'], $item['external_id'], $expected, $generated, $generated);
            $work['confirmed_cover'] = $generated;
        } else {
            Woo::apply((int) $item['wc_id'], $item['external_id'], $expected, self::source($item),
                $work['copy'], self::images($work), (int) $item['category_id']);
        }
        $work['proposed'] = false;
        unset($work['restore']);
        Store::save($item, ['work' => $work, 'series' => $work['series'], 'state' => 'draft', 'note' => 'Förslaget har använts i utkastet.']);
        Store::event('apply', 'Innehållet i utkastet har uppdaterats efter granskning.', (int) $item['id']);
    }

    public static function blockers(array $item, array $woo): array
    {
        $blockers = $woo['blockers'];
        if (!empty($item['work']['proposed']) || !in_array($item['state'], ['draft', 'review'], true)
            || $woo['source_hash'] !== $item['source_hash']) {
            $blockers[] = 'Det finns ett nyare underlag eller en öppen ändring att hantera.';
        }
        if (!$woo['category_ids']) {
            $blockers[] = 'Välj produktkategori i WooCommerce.';
        }
        if (empty($item['work']['confirmed_cover']) || (int) $item['work']['confirmed_cover'] !== (int) $woo['image_id']) {
            $blockers[] = 'Välj huvudbild och bekräfta med ”Använd vald huvudbild”.';
        }
        if ($item['kind'] === 'player' && (empty($item['work']['copy']['configuration'])
            || ($woo['configuration'] ?? '') !== $item['work']['copy']['configuration'])) {
            $blockers[] = 'Välj vilken konfiguration du vill sälja och spara den i den danska produkttexten.';
        }
        if (stripos($woo['title'], 'Kladde ') !== false) {
            $blockers[] = 'Byt arbetsnamn och kontrollera att produkten inte är en dubblett.';
        }
        return $blockers;
    }
}
