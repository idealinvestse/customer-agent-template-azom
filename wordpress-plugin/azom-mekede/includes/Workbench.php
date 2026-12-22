<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

/** Read models and a per-site, per-editor shortlist. No Woo writes, no supplier or model requests. */
final class Workbench
{
    public const FOCUS = [
        'variants' => 'Flera spelare med samma titel', 'mixed' => 'Spelare och tillbehör med samma titel',
        'fit' => 'Ofullständig passform', 'unmapped' => 'Saknar AZOM-serie', 'mapped' => 'Har AZOM-serie',
        'recent' => 'Upptäckt senaste veckan',
        'refine' => 'Ny tolkning av passform',
    ];
    public const NEEDS = [
        'price' => 'Saknar pris', 'stock' => 'Saknar saldo', 'configuration' => 'Saknar konfiguration',
        'cover' => 'Huvudbild att välja', 'proposal' => 'Förslag att granska',
    ];

    /** A conservative estimate for new products. Real charges are still gated by the ledger. */
    public static function capacity(array $settings): int
    {
        if (!$settings['ai'] || Settings::paused() || get_option('azmk_ai_stop', '')) {
            return 0;
        }
        $usage = Budget::usage();
        $units = [(int) $settings['per_day'] - $usage['today']];
        if (in_array($settings['text_auth'], AI::PLAN_ROUTES, true)) {
            $units[] = $settings['chat_limit'] - $usage['chat_calls'];
        }
        if (AI::usesCodexImage($settings)) {
            $units[] = $settings['codex_image_limit'] - $usage['codex_images'];
            $units[] = $settings['codex_image_day'] - $usage['codex_images_today'];
        }
        if ($quote = Budget::quote($settings)) {
            $units[] = intdiv($settings['limit'] - $usage['spent'], $quote);
        }
        // The ledger sees completed attempts and reservations. Also account for the original
        // photos and unreserved copy steps that another editor has just put in the queue.
        global $wpdb;
        $table = Store::table('items');
        $pending = 0;
        foreach ($wpdb->get_col("SELECT work FROM $table WHERE state='queued'") ?: [] as $json) {
            $work = Store::unpack($json);
            if (($work['mode'] ?? '') === 'ai' && empty($work['copy'])) {
                $pending++;
            }
        }
        return max(0, min($units) - $pending);
    }

    private static function key(): string
    {
        return '_azmk_shortlist_' . get_current_blog_id();
    }

    public static function saved(): array
    {
        $raw = get_user_meta(get_current_user_id(), self::key(), true);
        return is_array($raw) ? array_values(array_unique(array_filter(array_map('intval', $raw), static fn($v) => $v > 0))) : [];
    }

    public static function fitUpdates(): array
    {
        global $wpdb;
        $table = Store::table('items');
        $changes = [];
        $last = 0;
        do {
            $rows = $wpdb->get_results($wpdb->prepare(
                "SELECT id,title,brand,model,years FROM $table
                 WHERE kind='player' AND state='new' AND wc_id=0 AND work='[]' AND id>%d ORDER BY id LIMIT 300",
                $last
            ), ARRAY_A);
            if ($wpdb->last_error || !is_array($rows)) {
                throw new RuntimeException('Passformen kunde inte jämföras. Prova igen.');
            }
            foreach ($rows as $item) {
                $last = (int) $item['id'];
                $candidate = Source::fitment($item['title']);
                foreach (['brand', 'model', 'years'] as $key) {
                    if ($candidate[$key] !== $item[$key]) {
                        $changes[$last] = $candidate;
                        break;
                    }
                }
            }
        } while (count($rows) === 300);
        return $changes;
    }

    /** A comparison uses supplier evidence only. Keep the same item order across every field. */
    public static function compare(string $selection): array
    {
        if (!preg_match('/\A[1-9]\d{0,15}(?:,[1-9]\d{0,15}){1,3}\z/', $selection)) {
            throw new RuntimeException('Välj två till fyra källsidor att jämföra.');
        }
        $ids = explode(',', $selection);
        if (count(array_unique($ids)) !== count($ids)) {
            throw new RuntimeException('Välj olika källsidor för jämförelsen.');
        }
        $columns = [];
        $fields = [];
        foreach ($ids as $id) {
            $item = Store::one((int) $id);
            $source = $item['source'];
            $url = $source['url'] ?? '';
            $gallery = $source['gallery'] ?? [];
            $photo = $gallery[Studio::preferred($gallery)] ?? '';
            $columns[] = [
                'id' => (int) $id, 'external' => $item['external_id'], 'title' => $item['title'],
                'url' => $url && Source::canonical($url) === $url && str_ends_with($url, '/' . $item['external_id'] . '.html') ? $url : '',
                'image' => $photo && Source::asset($photo) === $photo ? $photo : '',
            ];
            $data = [
                'Typ' => match ($item['kind']) { 'player' => 'Spelare', 'accessory' => 'Tillbehör', default => 'Osorterat' },
                'Källkategori' => $item['category'], 'AZOM-serie' => $item['series'], 'Bilmärke' => $item['brand'],
                'Modell' => $item['model'], 'Årsmodell' => $item['years'],
                'Originalfoton' => (string) count($gallery), 'Specifikationsbilder' => (string) count($source['spec_images'] ?? []),
            ];
            foreach ($source['specs'] ?? [] as $key => $value) {
                if (is_string($key) && is_scalar($value)) {
                    $data['Spec. · ' . $key] = (string) $value;
                }
            }
            foreach ($source['spec_conflicts'] ?? [] as $key) {
                $data['Spec. · ' . $key] = 'Flera uppgifter. Kontrollera varianten.';
            }
            foreach ($data as $label => $value) {
                $fields[$label][(int) $id] = $value;
            }
        }
        $rows = [];
        foreach ($fields as $label => $values) {
            $cells = array_map(static fn($id) => $values[(int) $id] ?? '', $ids);
            $rows[] = ['label' => $label, 'values' => $cells, 'diff' => count(array_unique($cells)) > 1];
        }
        return ['columns' => $columns, 'rows' => $rows];
    }

    public static function select(array $ids, bool $add): string
    {
        $user = get_current_user_id();
        if (!$user || !$ids || count($ids) > 24) {
            throw new RuntimeException('Välj mellan en och 24 produkter.');
        }
        return Store::lock('shortlist:' . $user, static function () use ($user, $ids, $add): string {
            wp_cache_delete($user, 'user_meta');
            $old = self::saved();
            $set = array_fill_keys($old, true);
            foreach ($ids as $id) {
                if (!ctype_digit((string) $id) || (int) $id < 1) {
                    throw new RuntimeException('Ogiltig produkt i urvalet.');
                }
                if ($add) {
                    Store::one((int) $id);
                    $set[(int) $id] = true;
                } else {
                    unset($set[(int) $id]);
                }
            }
            $new = array_keys($set);
            if (count($new) > 1000) {
                throw new RuntimeException('Din lista rymmer 1 000 produkter. Ta bort några innan du fortsätter.');
            }
            if ($old !== $new && !update_user_meta($user, self::key(), $new)) {
                throw new RuntimeException('Din lista kunde inte sparas. Försök igen.');
            }
            return 'Din lista har nu ' . count($new) . ' produkter.';
        }, 2);
    }

    /** Inspect only simple list signals. Full publication validation always runs on the individual draft. */
    public static function needs(array $item, array $meta): array
    {
        $work = $item['work'];
        $needs = [];
        if ($item['state'] === 'review' && !empty($work['proposed'])) {
            $needs[] = 'proposal';
        }
        $work = $work['restore']['work'] ?? $work;
        if (!preg_match('/\A(?:0|[1-9]\d{0,7})(?:\.\d{1,2})?\z/', $meta['_regular_price'] ?? '') || (float) $meta['_regular_price'] <= 0) {
            $needs[] = 'price';
        }
        if (($meta['_manage_stock'] ?? '') !== 'yes' || !preg_match('/\A(?:0|[1-9]\d{0,7})\z/', $meta['_stock'] ?? '')) {
            $needs[] = 'stock';
        }
        if ($item['kind'] === 'player') {
            $configuration = (string) ($work['copy']['configuration'] ?? '');
            $raw = $meta['_product_attributes'] ?? '';
            // Only read arrays of scalar Woo attributes. Never instantiate objects from postmeta.
            $attributes = str_starts_with($raw, 'a:') && strlen($raw) < 262144
                ? @unserialize($raw, ['allowed_classes' => false, 'max_depth' => 8]) : [];
            $attribute = $attributes['konfiguration'] ?? null;
            if ($configuration === '' || !is_array($attribute) || empty($attribute['is_visible'])
                || !empty($attribute['is_taxonomy']) || !empty($attribute['is_variation'])
                || ($attribute['name'] ?? '') !== 'Konfiguration' || ($attribute['value'] ?? '') !== $configuration) {
                $needs[] = 'configuration';
            }
        }
        if (empty($work['confirmed_cover']) || (int) $work['confirmed_cover'] !== (int) ($meta['_thumbnail_id'] ?? 0)) {
            $needs[] = 'cover';
        }
        return $needs;
    }

    /**
     * Bound memory when the entire catalogue has drafts. Do not hydrate WC products, rescan their
     * media, deserialize arbitrary postmeta or run per-row queries to filter a list.
     */
    public static function signals(array $ids = [], string $filter = ''): array
    {
        global $wpdb;
        $table = Store::table('items');
        $only = $ids ? ' AND i.id IN (' . implode(',', array_map('intval', $ids)) . ')' : '';
        $last = 0;
        $out = [];
        do {
            $items = $wpdb->get_results($wpdb->prepare(
                "SELECT i.id,i.kind,i.state,i.wc_id,i.work FROM $table i
                 INNER JOIN {$wpdb->posts} p ON p.ID=i.wc_id AND p.post_type='product' AND p.post_status='draft'
                 WHERE i.wc_id>0 AND i.id>%d $only ORDER BY i.id LIMIT 100", $last
            ), ARRAY_A);
            if ($wpdb->last_error || !is_array($items)) {
                throw new RuntimeException('Arbetslistan kunde inte läsas. Försök igen.');
            }
            if (!$items) {
                break;
            }
            $wc = implode(',', array_map('intval', array_column($items, 'wc_id')));
            $values = $wpdb->get_results(
                "SELECT post_id,meta_key,meta_value FROM {$wpdb->postmeta} WHERE post_id IN ($wc)
                 AND meta_key IN ('_regular_price','_stock','_manage_stock','_thumbnail_id','_product_attributes')", ARRAY_A
            );
            if ($wpdb->last_error || !is_array($values)) {
                throw new RuntimeException('Utkastens pris, lager eller bilder kunde inte läsas.');
            }
            $meta = [];
            foreach ($values as $entry) {
                $meta[(int) $entry['post_id']][$entry['meta_key']] = $entry['meta_value'];
            }
            foreach ($items as $item) {
                $last = (int) $item['id'];
                $item['work'] = Store::unpack($item['work']);
                $needs = self::needs($item, $meta[(int) $item['wc_id']] ?? []);
                if ($filter === '' || in_array($filter, $needs, true)) {
                    $out[$last] = $needs;
                }
            }
        } while (count($items) === 100);
        return $out;
    }

    public static function pending(string $filter): array
    {
        return isset(self::NEEDS[$filter]) ? array_keys(self::signals([], $filter)) : [];
    }

    public static function progress(array $item): array
    {
        global $wpdb;
        $queued = $item['state'] === 'queued';
        $work = $item['work'];
        $label = Store::STATES[$item['state']] ?? 'Uppdaterad';
        if ($queued) {
            $jobs = Store::table('jobs');
            $task = $wpdb->get_var($wpdb->prepare(
                "SELECT task FROM $jobs WHERE item_id=%d AND run_id=%s AND status IN ('waiting','running')
                 ORDER BY status='running' DESC,id DESC LIMIT 1", $item['id'], $work['token'] ?? ''
            ));
            $label = match ($task) {
                'photo' => 'Hämtar originalbilder', 'copy' => 'Förbereder dansk text och SEO',
                'image' => 'Förbereder ny huvudbild', 'image_wait' => 'Väntar på bilden från Codex',
                'draft' => 'Sparar utkastet', default => 'Förbereder produkten',
            };
        }
        return ['queued' => $queued, 'label' => $label, 'photos' => count($work['photos'] ?? []),
            'total' => count($work['urls'] ?? []), 'draft' => !empty($item['wc_id'])];
    }

    /** Dry run under the same conditions as Catalogue::remap. Return only non-secret product data. */
    public static function preview(array $input): array
    {
        global $wpdb;
        $settings = Settings::scope($input, Settings::get());
        if (!is_string($input['rules'] ?? null) || strlen($input['rules']) > 50000) {
            throw new RuntimeException('Kontrollera modellkopplingarna.');
        }
        $rules = Settings::parseRules($input['rules']);
        $table = Store::table('items');
        $result = ['changed' => 0, 'conflicts' => 0, 'skipped' => 0, 'eligible' => 0, 'checked' => 0,
            'examples' => [], 'collisions' => [], 'candidates' => []];
        $cursor = 0;
        do {
            $rows = $wpdb->get_results($wpdb->prepare(
                "SELECT id,external_id,kind,title,category,brand,model,years,wc_id,state,series,first_seen,
                    (wc_id=0 AND state='new' AND work='[]') AS untouched
                 FROM $table WHERE id>%d ORDER BY id LIMIT 300", $cursor
            ), ARRAY_A);
            if ($wpdb->last_error || !is_array($rows)) {
                throw new RuntimeException('Katalogen kunde inte läsas för förhandsvisning.');
            }
            foreach ($rows as $item) {
                $cursor = (int) $item['id'];
                $result['checked']++;
                $title = '#' . $item['external_id'] . ' · ' . $item['title'];
                if (!$item['untouched']) {
                    $result['skipped']++;
                } else {
                    $matches = Settings::matches($item, $rules);
                    $series = count($matches) === 1 ? (string) reset($matches) : '';
                    if (count($matches) > 1) {
                        $result['conflicts']++;
                        if (count($result['collisions']) < 5) {
                            $result['collisions'][] = $title . ' · ' . implode(' / ', $matches);
                        }
                    }
                    if ($series !== $item['series']) {
                        $result['changed']++;
                        if (count($result['examples']) < 5) {
                            $result['examples'][] = $title . ' · ' . ($item['series'] ?: 'Ej kopplad') . ' → ' . ($series ?: 'Ej kopplad');
                        }
                        $item['series'] = $series;
                    }
                }
                if ($item['state'] === 'new' && Settings::autofillAllowed($item, $settings)) {
                    $result['eligible']++;
                    if (count($result['candidates']) < 3) {
                        $result['candidates'][] = $title;
                    }
                }
            }
        } while (count($rows) === 300);
        return $result;
    }
}
