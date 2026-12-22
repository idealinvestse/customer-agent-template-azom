<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

final class Catalogue
{
    /** A run traverses categories, subcategories and pagination, then follows distinct product IDs. */
    public static function start(bool $full = true, string $single = ''): string
    {
        return Store::lock('discovery', static function () use ($full, $single): string {
            if (Settings::paused()) {
                throw new RuntimeException('Fortsätt kön innan du startar en ny hämtning.');
            }
            if ($single !== '') {
                $url = Source::canonical($single);
                if (!preg_match('~^https://www\.mekede\.com/.+/(\d+)\.html$~D', $url, $m)) {
                    throw new RuntimeException('Ange en produktlänk hos MEKEDE som slutar med ett produktnummer och .html.');
                }
                $run = self::token();
                Worker::enqueue('product', 0, ['url' => $url, 'single' => true], $run, 'manual:' . $m[1], 1);
                Store::event('single', 'Källdata för MEKEDE ' . $m[1] . ' har köats.');
                return $run;
            }
            $previous = self::progress();
            if ($previous['open']) {
                throw new RuntimeException('En inventering pågår redan. Se förloppet i kön.');
            }
            $run = self::token();
            Worker::enqueue('index', 0, ['url' => ROOT_URL, 'full' => $full], $run, 'index:' . ROOT_URL, 5);
            update_option('azmk_scan', ['id' => $run, 'started' => time(), 'full' => $full], false);
            Store::event('scan', $full ? 'Full inventering startad.' : 'Sökning efter nya modeller startad.');
            return $run;
        });
    }

    public static function token(): string
    {
        return bin2hex(random_bytes(10));
    }

    public static function progress(): array
    {
        global $wpdb;
        $run = get_option('azmk_scan', []);
        $stats = ['open' => 0, 'completed' => 0, 'errors' => 0, 'indexes' => 0, 'products' => 0, 'finished' => 0];
        if (!empty($run['id'])) {
            $table = Store::table('jobs');
            $rows = $wpdb->get_results($wpdb->prepare(
                "SELECT task,status,COUNT(*) AS n,MAX(finished) AS latest FROM $table WHERE run_id=%s GROUP BY task,status", $run['id']
            ), ARRAY_A);
            foreach ($rows as $row) {
                $n = (int) $row['n'];
                $stats[$row['task'] === 'index' ? 'indexes' : 'products'] += $n;
                $stats[match ($row['status']) { 'done' => 'completed', 'error' => 'errors', default => 'open' }] += $n;
                $stats['finished'] = max($stats['finished'], (int) $row['latest']);
            }
        }
        return $stats + $run + ['id' => '', 'started' => 0, 'full' => false];
    }

    public static function fetch(array $job): void
    {
        $url = $job['payload']['url'];
        $html = Fetch::page($url, $resolved);
        $parsed = Source::parse($html, $resolved);
        $product = $parsed['product'];
        if ($job['task'] === 'product') {
            if (!$product) {
                throw new FetchFailure('Ingen säker produkt hittades. Kontrollera källänken.');
            }
            self::record($product, $job['payload']['category'] ?? '');
        } elseif ($product || !$parsed['links']) {
            throw new FetchFailure('Ingen katalog hittades. MEKEDE kan ha bytt sidmall.');
        }
        if ($parsed['links'] && empty($job['payload']['single'])) {
            self::expand($parsed['links'], $job['run_id'], (bool) ($job['payload']['full'] ?? true));
        }
    }

    private static function expand(array $links, string $run, bool $full): void
    {
        global $wpdb;
        $jobs = Store::table('jobs');
        $items = Store::table('items');
        $batch = [];
        $products = [];
        foreach ($links as $link) {
            $url = $link['url'];
            if (Source::canonical($url) !== $url || !str_starts_with($url, ROOT_URL)) {
                continue;
            }
            if ($link['kind'] === 'index') {
                $batch['index:' . $url] = ['index', ['url' => $url, 'full' => $full], 5];
            } elseif (preg_match('~/(\d{1,12})\.html$~D', $url, $m)) {
                $products[$m[1]] = $link;
            }
        }
        if (!$full && $products) {
            // Read only a small batch of stored pages at a time. An unchanged title
            // does not imply the same URL or category (both can change a mapping).
            foreach (array_chunk(array_map('intval', array_keys($products)), 32) as $ids) {
                $known = $wpdb->get_results("SELECT external_id,title,last_seen,source FROM $items WHERE external_id IN ('"
                    . implode("','", $ids) . "')", ARRAY_A);
                if (!is_array($known) || $wpdb->last_error) {
                    throw new RuntimeException('Kunde inte jämföra produktlänkarna med katalogen.');
                }
                foreach ($known as $row) {
                    $key = $row['external_id'];
                    $link = $products[$key];
                    $source = Store::unpack($row['source']);
                    // A listing may include a parent path the detail breadcrumb omits.
                    $sameCategory = $link['category'] === '' || $link['category'] === $source['category']
                        || ($source['category'] !== '' && str_ends_with($link['category'], ' / ' . $source['category']));
                    if ((int) $row['last_seen'] > time() - WEEK_IN_SECONDS && $row['title'] === $link['title']
                        && $source['url'] === $link['url'] && $sameCategory) {
                        unset($products[$key]);
                    }
                }
            }
        }
        foreach ($products as $id => $link) {
            $batch['product:' . $id] = ['product', ['url' => $link['url'], 'category' => $link['category'], 'full' => $full],
                match ($link['product_kind']) { 'player' => 10, 'accessory' => 20, default => 15 }];
        }
        $total = (int) $wpdb->get_var($wpdb->prepare("SELECT COUNT(*) FROM $jobs WHERE run_id=%s", $run));
        if ($total > 20000) {
            throw new RuntimeException('Inventeringen passerade säkerhetsgränsen på 20 000 sidor. Granska länkarna.');
        }
        foreach (array_chunk($batch, 100, true) as $chunk) {
            $rows = [];
            foreach ($chunk as $identity => [$task, $data, $priority]) {
                $rows[] = $wpdb->prepare("(%s,%s,%s,%s,%d,'waiting',%d)",
                    hash('sha256', $run . '|' . $identity), $run, $task, Store::json($data), $priority, time());
            }
            $insert = "INSERT INTO $jobs (job_key,run_id,task,payload,priority,status,due) VALUES "
                . implode(',', $rows) . ' ON DUPLICATE KEY UPDATE job_key=job_key';
            if ($wpdb->query($insert) === false) {
                throw new RuntimeException('Kunde inte köa de hittade sidorna.');
            }
        }
    }

    /** Recalculate the searchable catalogue after a rule edit, never touching mapped or prepared products. */
    public static function remap(array $rules): void
    {
        global $wpdb;
        $table = Store::table('items');
        $lastId = $changed = 0;
        $untouched = "wc_id=0 AND state='new' AND work='[]'";
        do {
            $rows = $wpdb->get_results($wpdb->prepare(
                "SELECT id,revision,title,category,series FROM $table WHERE $untouched AND id>%d ORDER BY id LIMIT 200", $lastId
            ), ARRAY_A);
            if ($wpdb->last_error || !is_array($rows)) {
                throw new RuntimeException('Reglerna sparades men katalogens modellkopplingar kunde inte läsas.');
            }
            $cases = $versions = [];
            foreach ($rows as $row) {
                $lastId = (int) $row['id'];
                $series = Settings::match($row, $rules);
                if ($series !== $row['series']) {
                    $cases[] = $wpdb->prepare('WHEN %d THEN %s', $lastId, $series);
                    $versions[] = $wpdb->prepare('(%d,%d)', $lastId, $row['revision']);
                }
            }
            if ($cases) {
                // Compare revisions again in the write so a simultaneous manual edit always wins.
                $n = $wpdb->query("UPDATE $table SET series=CASE id " . implode(' ', $cases)
                    . " ELSE series END, revision=revision+1 WHERE $untouched AND (id,revision) IN (" . implode(',', $versions) . ')');
                if ($n === false) {
                    throw new RuntimeException('Reglerna sparades men alla nya katalograder kunde inte uppdateras.');
                }
                $changed += $n;
            }
        } while (count($rows) === 200);
        Store::event('rules', 'Modellkopplingar uppdaterade på ' . $changed . ' nya katalograder.');
    }

    private static function fields(array $source): array
    {
        // Same-title comparisons span different page IDs. Compare location separately
        // and preserve existing hashes for unchanged pages without conflicting facts.
        $facts = array_intersect_key($source, array_flip(['title', 'kind', 'brand', 'model', 'years', 'specs', 'text', 'gallery', 'spec_images', 'detail_images']));
        if (!empty($source['spec_conflicts'])) {
            $facts['spec_conflicts'] = $source['spec_conflicts'];
        }
        $hash = hash('sha256', Store::json($facts));
        return [
            'title' => mb_substr($source['title'], 0, 254), 'kind' => $source['kind'],
            'category' => mb_substr($source['category'], 0, 190),
            'brand' => mb_substr($source['brand'], 0, 79), 'model' => mb_substr($source['model'], 0, 179),
            'years' => mb_substr($source['years'], 0, 79), 'source_hash' => $hash, 'source' => $source, 'last_seen' => time(),
        ];
    }

    /** Reinterpret only the original title. Do not treat this as another supplier observation. */
    public static function refineFit(array $item): void
    {
        if ($item['kind'] !== 'player' || $item['state'] !== 'new' || $item['wc_id'] || $item['work']
            || $item['source']['title'] !== $item['title']) {
            throw new RuntimeException('Bara nya, orörda spelare utan utkast kan uppdateras från sparad titel.');
        }
        $source = $item['source'];
        $hints = Source::fitment($item['title']);
        $after = [];
        foreach (['brand', 'model', 'years'] as $name) {
            if ($source[$name] !== $item[$name]) {
                throw new RuntimeException('Passformen har redan redigerats manuellt.');
            }
            if ($hints[$name] !== $item[$name]) {
                $after[$name] = $source[$name] = $hints[$name];
            }
        }
        if (!$after) {
            throw new RuntimeException('Det finns ingen ändring av passformen för den här raden.');
        }
        $source['warnings'] = array_values(array_unique(array_merge($source['warnings'], $hints['warnings'])));
        Store::save($item, $after + ['source' => $source, 'source_hash' => self::fields($source)['source_hash']]);
        Store::event('fit', 'Passformen har lästs om från den sparade titeln. Ingen ny hämtning gjordes.', (int) $item['id']);
    }

    public static function record(array $source, string $category = ''): int
    {
        global $wpdb;
        $table = Store::table('items');
        $ref = $source['external_id'];
        if (!preg_match('/^\d{1,12}$/D', $ref) || Source::canonical($source['url']) !== $source['url']
            || !str_ends_with($source['url'], '/' . $ref . '.html')) {
            throw new RuntimeException('Källans ID stämmer inte med produktsidan.');
        }
        $source = Source::withCategory($source, $category);
        $id = (int) $wpdb->get_var($wpdb->prepare("SELECT id FROM $table WHERE external_id=%s", $ref));
        if (!$id) {
            $values = self::fields($source);
            $values['source'] = Store::json($source);
            $values += [
                'external_id' => $ref, 'series' => Settings::match($source, Settings::get()['rules']),
                'first_seen' => time(), 'changed_at' => time(), 'note' => '', 'work' => '[]', 'previous' => '[]',
            ];
            if (1 !== $wpdb->insert($table, $values)) {
                throw new RuntimeException('Produkten kunde inte sparas i katalogen.');
            }
            return (int) $wpdb->insert_id;
        }
        Store::lock('item:' . $id, static function () use ($id, $wpdb, $table, $source): void {
            $old = Store::one($id);
            $before = $old['source'];
            $sameUrl = $before['url'] === $source['url'];
            // A refresh by ID has no listing context. Missing evidence is not a new category.
            if ($sameUrl) {
                $source = Source::withCategory($source, $before['category']);
            }
            $values = self::fields($source);
            $sameCategory = $before['category'] === $source['category'];
            if ($sameUrl && $sameCategory && hash_equals($old['source_hash'], $values['source_hash'])) {
                if ($before['warnings'] !== $source['warnings']) {
                    Store::save($old, ['last_seen' => time(), 'source' => $source]);
                } elseif ($wpdb->update($table, ['last_seen' => time()], ['id' => $id]) === false) {
                    throw new RuntimeException('Kunde inte spara tidpunkten för senaste källkontroll.');
                }
                return;
            }
            if (!empty($old['work']['kind_override'])) {
                $values['kind'] = $old['kind'];
            }
            if (!$old['wc_id'] && empty($old['work']['series_override'])
                && (!$sameCategory || $before['title'] !== $source['title'])) {
                $values['series'] = Settings::match($source, Settings::get()['rules']);
            }
            // A better interpretation of an unchanged vehicle title is not a supplier edit.
            // Only untouched, unlinked rows are eligible. Prepared work always needs review.
            $evidence = array_flip(['url', 'category', 'title', 'kind', 'specs', 'spec_conflicts', 'text', 'gallery', 'spec_images', 'detail_images']);
            if ($old['state'] === 'new' && !$old['wc_id'] && !$old['work']
                && array_intersect_key($before, $evidence) === array_intersect_key($source, $evidence)) {
                Store::save($old, $values);
                return;
            }
            $values['previous'] = $old['state'] === 'changed' && $old['previous'] ? $old['previous'] : $old['source'];
            $values['state'] = $old['state'] === 'ignored' ? 'ignored' : 'changed';
            $values['note'] = 'Leverantören har ändrat underlaget. Butiksprodukten är orörd.';
            Store::save($old, $values);
            Store::event('changed', 'Nytt underlag hittat. Jämför ändringarna före nästa steg.', $id);
        }, 2);
        return $id;
    }
}
