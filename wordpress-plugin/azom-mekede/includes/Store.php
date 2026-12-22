<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

/** A single site owns its inventory, queue, charge journal and operator history. */
final class Store
{
    public const SCHEMA = '1';
    public const STATES = [
        'new' => 'Ny', 'queued' => 'I kö', 'draft' => 'Utkast', 'changed' => 'Ändrad källa',
        'review' => 'Att granska', 'failed' => 'Behöver åtgärd', 'ignored' => 'Parkerad', 'published' => 'Publicerad',
    ];

    public static function table(string $name): string
    {
        global $wpdb;
        if (!in_array($name, ['items', 'jobs', 'ledger', 'events'], true)) {
            throw new RuntimeException('Okänd tabell.');
        }
        return $wpdb->prefix . 'azmk_' . $name;
    }

    public static function install(): void
    {
        global $wpdb;
        require_once ABSPATH . 'wp-admin/includes/upgrade.php';
        $charset = $wpdb->get_charset_collate();
        $items = self::table('items');
        $jobs = self::table('jobs');
        $ledger = self::table('ledger');
        $events = self::table('events');
        dbDelta("CREATE TABLE $items (
            id bigint(20) unsigned NOT NULL AUTO_INCREMENT,
            external_id varchar(64) NOT NULL,
            title varchar(255) NOT NULL,
            kind varchar(16) NOT NULL,
            category varchar(191) NOT NULL DEFAULT '',
            brand varchar(80) NOT NULL DEFAULT '',
            model varchar(180) NOT NULL DEFAULT '',
            years varchar(80) NOT NULL DEFAULT '',
            series varchar(80) NOT NULL DEFAULT '',
            category_id bigint(20) unsigned NOT NULL DEFAULT 0,
            state varchar(20) NOT NULL DEFAULT 'new',
            note text NOT NULL,
            source_hash char(64) NOT NULL,
            source longtext NOT NULL,
            previous longtext NOT NULL,
            work longtext NOT NULL,
            wc_id bigint(20) unsigned NOT NULL DEFAULT 0,
            first_seen bigint(20) unsigned NOT NULL,
            last_seen bigint(20) unsigned NOT NULL,
            changed_at bigint(20) unsigned NOT NULL,
            revision bigint(20) unsigned NOT NULL DEFAULT 1,
            PRIMARY KEY  (id),
            UNIQUE KEY supplier_ref (external_id),
            KEY browse (kind,state,id),
            KEY vehicle (brand,model(60)),
            KEY product (wc_id),
            KEY updates (changed_at)
        ) $charset;");
        dbDelta("CREATE TABLE $jobs (
            id bigint(20) unsigned NOT NULL AUTO_INCREMENT,
            job_key char(64) NOT NULL,
            run_id varchar(32) NOT NULL DEFAULT '',
            task varchar(16) NOT NULL,
            item_id bigint(20) unsigned NOT NULL DEFAULT 0,
            payload text NOT NULL,
            priority smallint(5) unsigned NOT NULL,
            status varchar(12) NOT NULL,
            attempts tinyint(3) unsigned NOT NULL DEFAULT 0,
            due bigint(20) unsigned NOT NULL,
            started bigint(20) unsigned NOT NULL DEFAULT 0,
            finished bigint(20) unsigned NOT NULL DEFAULT 0,
            error varchar(512) NOT NULL DEFAULT '',
            PRIMARY KEY  (id),
            UNIQUE KEY one_job (job_key),
            KEY next_job (status,priority,due,id),
            KEY scan (run_id,status,task),
            KEY jobs_for_item (item_id,status),
            KEY expiry (finished)
        ) $charset;");
        dbDelta("CREATE TABLE $ledger (
            id bigint(20) unsigned NOT NULL AUTO_INCREMENT,
            item_id bigint(20) unsigned NOT NULL,
            job_id bigint(20) unsigned NOT NULL,
            task varchar(16) NOT NULL,
            model varchar(80) NOT NULL,
            state varchar(16) NOT NULL,
            reserved bigint(20) unsigned NOT NULL,
            charged bigint(20) unsigned NOT NULL,
            created bigint(20) unsigned NOT NULL,
            PRIMARY KEY  (id),
            UNIQUE KEY one_charge (job_id),
            KEY monthly (created,state),
            KEY per_item (item_id,created)
        ) $charset;");
        dbDelta("CREATE TABLE $events (
            id bigint(20) unsigned NOT NULL AUTO_INCREMENT,
            item_id bigint(20) unsigned NOT NULL DEFAULT 0,
            actor bigint(20) unsigned NOT NULL DEFAULT 0,
            event varchar(32) NOT NULL,
            detail varchar(512) NOT NULL DEFAULT '',
            created bigint(20) unsigned NOT NULL,
            PRIMARY KEY  (id),
            KEY history (item_id,created),
            KEY expiry (created)
        ) $charset;");
        foreach ([$items, $jobs, $ledger, $events] as $table) {
            if ($wpdb->get_var($wpdb->prepare('SHOW TABLES LIKE %s', $wpdb->esc_like($table))) !== $table) {
                throw new RuntimeException('Kunde inte skapa katalogtabellerna. Kontrollera databasbehörigheten.');
            }
        }
        update_option('azmk_schema', self::SCHEMA, false);
    }

    /** Nonblocking advisory locks survive PHP timeouts only until the connection closes. */
    public static function lock(string $name, callable $operation, int $wait = 0): mixed
    {
        global $wpdb;
        $key = 'azmk:' . substr(hash('sha256', DB_NAME . ':' . $wpdb->prefix . ':' . $name), 0, 52);
        if ('1' !== (string) $wpdb->get_var($wpdb->prepare('SELECT GET_LOCK(%s,%d)', $key, $wait))) {
            throw new Busy('Ett annat jobb arbetar just nu. Försök igen om en stund.');
        }
        try {
            return $operation();
        } finally {
            $wpdb->get_var($wpdb->prepare('SELECT RELEASE_LOCK(%s)', $key));
        }
    }

    public static function json(array $data): string
    {
        $json = wp_json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($json)) {
            throw new RuntimeException('Kunde inte läsa produktens underlag.');
        }
        return $json;
    }

    public static function unpack(string $json): array
    {
        $value = json_decode($json, true, 32);
        if (!is_array($value)) {
            throw new RuntimeException('Sparade katalogdata behöver kontrolleras.');
        }
        return $value;
    }

    public static function event(string $event, string $detail = '', int $itemId = 0): void
    {
        global $wpdb;
        $wpdb->insert(self::table('events'), [
            'item_id' => $itemId, 'actor' => get_current_user_id(), 'event' => sanitize_key($event),
            'detail' => mb_substr(sanitize_text_field($detail), 0, 510), 'created' => time(),
        ]);
    }

    public static function one(int $id, ?int $revision = null): array
    {
        global $wpdb;
        $table = self::table('items');
        $row = $wpdb->get_row($wpdb->prepare("SELECT * FROM $table WHERE id=%d", $id), ARRAY_A);
        if (!$row) {
            throw new RuntimeException('Produkten saknas i katalogen.');
        }
        if ($revision !== null && $revision !== (int) $row['revision']) {
            throw new RuntimeException('Underlaget ändrades medan du granskade det. Läs igenom den aktuella versionen.');
        }
        foreach (['source', 'previous', 'work'] as $field) {
            $row[$field] = self::unpack($row[$field]);
        }
        return $row;
    }

    public static function save(array $item, array $changes): array
    {
        global $wpdb;
        $changes['revision'] = (int) $item['revision'] + 1;
        $changes['changed_at'] = time();
        $values = $changes;
        foreach (['work', 'source', 'previous'] as $field) {
            if (isset($values[$field])) {
                $values[$field] = self::json($values[$field]);
            }
        }
        if (1 !== $wpdb->update(self::table('items'), $values, [
            'id' => (int) $item['id'], 'revision' => (int) $item['revision'],
        ])) {
            throw new RuntimeException('Kunde inte spara versionen. Läs om produkten och kontrollera ändringarna.');
        }
        return array_replace($item, $changes);
    }

    public static function brands(): array
    {
        global $wpdb;
        $t = self::table('items');
        return $wpdb->get_col("SELECT DISTINCT brand FROM $t WHERE brand<>'' ORDER BY brand") ?: [];
    }

    /** A year is a search hint, never a compatibility decision. Reject ambiguous/reversed ranges. */
    public static function yearSpan(string $raw): ?array
    {
        if (!preg_match('/\A((?:19|20)\d{2})(?:(\+)|-((?:19|20)?\d{2}))?\z/', Source::normalizeYears($raw), $parts)) {
            return null;
        }
        $start = (int) $parts[1];
        $end = !empty($parts[2]) ? 2099 : (int) ($parts[3] ?? $start);
        if (isset($parts[3]) && strlen($parts[3]) === 2) {
            $end += intdiv($start, 100) * 100;
            if ($end < $start && $start < 2000 && $end + 100 - $start <= 30) {
                $end += 100;
            }
        }
        return $end >= $start ? [$start, $end] : null;
    }

    /** Use distinct stored values, including older spelling, without a migration or a date guess. */
    private static function years(int $year, bool $missing = false): string
    {
        global $wpdb;
        $table = self::table('items');
        $values = [];
        foreach ($wpdb->get_col("SELECT DISTINCT years FROM $table") ?: [] as $raw) {
            // wpdb::get_col returns null for empty strings, including unknown years.
            $raw = (string) $raw;
            $span = self::yearSpan($raw);
            if ($missing ? $span === null : ($span && $span[0] <= $year && $year <= $span[1])) {
                $values[] = $raw;
            }
        }
        return $values ? $wpdb->prepare('years IN (' . implode(',', array_fill(0, count($values), '%s')) . ')', ...$values) : '0=1';
    }

    public static function automatic(int $limit): array
    {
        global $wpdb;
        $settings = Settings::get();
        $table = self::table('items');
        $found = [];
        $offset = 0;
        do {
            $rows = $wpdb->get_results($wpdb->prepare(
                "SELECT id,kind,wc_id,brand,model,years,series,first_seen,title,category,work FROM $table
                 WHERE kind='player' AND state='new' AND wc_id=0 AND first_seen>%d
                 ORDER BY first_seen DESC,id DESC LIMIT 200 OFFSET %d", (int) $settings['auto_after'], $offset
            ), ARRAY_A) ?: [];
            foreach ($rows as $item) {
                $item['work'] = self::unpack($item['work']);
                $item['source'] = ['title' => $item['title'], 'category' => $item['category']];
                if (Settings::autofillAllowed($item, $settings)) {
                    $found[] = ['id' => (int) $item['id']];
                    if (count($found) >= $limit) {
                        return $found;
                    }
                }
            }
            $offset += count($rows);
        } while (count($rows) === 200);
        return $found;
    }

    /** Compile an expensive needs filter once per page or export, never in URLs or saved settings. */
    public static function selection(array $filters): array
    {
        if (!empty($filters['wc']) && !empty($filters['need'])) {
            $filters['_need_ids'] = Workbench::pending($filters['need']);
        }
        if (in_array($filters['focus'] ?? '', ['variants', 'mixed'], true)) {
            $filters['_titles'] = self::groupedTitles($filters['focus']);
        }
        if (($filters['focus'] ?? '') === 'refine') {
            $filters['_updates'] = Workbench::fitUpdates();
        }
        return $filters;
    }

    /** MariaDB can re-run a binary GROUP BY subquery per row. Materialize the distinct titles once. */
    private static function groupedTitles(string $focus): array
    {
        global $wpdb;
        $table = self::table('items');
        $where = $focus === 'variants' ? "WHERE kind='player'" : '';
        $having = $focus === 'variants' ? 'COUNT(*)>1' : "SUM(kind='player')>0 AND SUM(kind='accessory')>0";
        $titles = $wpdb->get_col("SELECT CAST(LOWER(title) AS BINARY) AS title_key FROM $table $where
            GROUP BY title_key HAVING $having");
        if ($wpdb->last_error) {
            throw new RuntimeException('Kunde inte jämföra produktnamnen. Prova sökningen igen.');
        }
        return $titles ?: [];
    }

    private static function titleFilter(array $filters): string
    {
        global $wpdb;
        $titles = $filters['_titles'] ?? self::groupedTitles($filters['focus']);
        if (!$titles) {
            return '0=1';
        }
        $slots = implode(',', array_fill(0, count($titles), '%s'));
        return ($filters['focus'] === 'variants' ? "kind='player' AND " : '')
            . $wpdb->prepare("CAST(LOWER(title) AS BINARY) IN ($slots)", ...$titles);
    }

    private static function criteria(array $filters): array
    {
        global $wpdb;
        $t = self::table('items');
        $parts = ['1=1'];
        $query = trim((string) ($filters['q'] ?? ''));
        if (preg_match('/^#(\d+)\z/', $query, $exact)) {
            $parts[] = $wpdb->prepare('external_id=%s', $exact[1]);
        } elseif ($query !== '') {
            $terms = preg_split('/\s+/u', $query, 10, PREG_SPLIT_NO_EMPTY) ?: [];
            foreach ($terms as $index => $term) {
                $like = '%' . $wpdb->esc_like($term) . '%';
                if ($term === '2008' && strcasecmp($terms[$index - 1] ?? '', 'peugeot') === 0) {
                    $parts[] = $wpdb->prepare('(model LIKE %s OR title LIKE %s)', $like, '%Peugeot 2008%');
                    continue;
                }
                $termParts = [$wpdb->prepare('(title LIKE %s OR brand LIKE %s OR model LIKE %s OR years LIKE %s OR series LIKE %s OR external_id=%s)',
                    $like, $like, $like, $like, $like, $term)];
                if (strcasecmp($term, 'vw') === 0) {
                    $termParts[] = "brand='Volkswagen'";
                }
                if (preg_match('/^(?:19|20)\d{2}\z/', $term) && count($terms) > 1 && empty($filters['year'])) {
                    $termParts[] = self::years((int) $term);
                }
                if (!empty($filters['wc'])) {
                    $termParts[] = $wpdb->prepare("wc_id IN (SELECT ID FROM {$wpdb->posts} WHERE post_type='product' AND post_title LIKE %s)", $like);
                    $termParts[] = $wpdb->prepare("wc_id IN (SELECT post_id FROM {$wpdb->postmeta} WHERE meta_key='_sku' AND meta_value LIKE %s)", $like);
                    if (ctype_digit($term)) {
                        $termParts[] = $wpdb->prepare('wc_id=%d', (int) $term);
                    }
                }
                $parts[] = '(' . implode(' OR ', $termParts) . ')';
            }
        }
        if (($filters['year'] ?? '') !== '') {
            $parts[] = self::years((int) $filters['year']);
        }
        foreach (['kind', 'state', 'brand', 'category'] as $field) {
            if (($filters[$field] ?? '') !== '') {
                $parts[] = $wpdb->prepare("$field=%s", $filters[$field]);
            }
        }
        if (!empty($filters['wc'])) {
            $parts[] = 'wc_id>0';
        }
        if (!empty($filters['mine'])) {
            $ids = Workbench::saved();
            $parts[] = $ids ? 'id IN (' . implode(',', $ids) . ')' : '0=1';
        }
        if (($filters['focus'] ?? '') === 'refine') {
            $ids = array_map('intval', array_keys($filters['_updates'] ?? Workbench::fitUpdates()));
            $parts[] = $ids ? 'id IN (' . implode(',', $ids) . ')' : '0=1';
        }
        $parts[] = match ($filters['focus'] ?? '') {
            'unmapped' => "series=''",
            'mapped' => "series<>''",
            'fit' => "(brand='' OR model='' OR " . self::years(0, true) . ')',
            'variants', 'mixed' => self::titleFilter($filters),
            'recent' => $wpdb->prepare('first_seen>=%d', time() - 7 * DAY_IN_SECONDS),
            default => '1=1',
        };
        if (!empty($filters['wc']) && !empty($filters['need'])) {
            $ids = array_map('intval', $filters['_need_ids'] ?? Workbench::pending($filters['need']));
            $parts[] = $ids ? 'id IN (' . implode(',', $ids) . ')' : '0=1';
        }
        $order = match ($filters['sort'] ?? '') {
            'title' => 'title ASC,id ASC',
            'vehicle' => 'brand ASC,model ASC,years ASC,id ASC',
            'changed' => 'changed_at DESC,id DESC',
            'oldest' => 'id ASC',
            default => 'id DESC',
        };
        return [implode(' AND ', $parts), $order];
    }

    public static function neighbours(int $current, array $filters): array
    {
        global $wpdb;
        $t = self::table('items');
        [$where, $order] = self::criteria($filters);
        $ids = array_map('intval', $wpdb->get_col("SELECT id FROM $t WHERE $where ORDER BY $order") ?: []);
        $index = array_search($current, $ids, true);
        if ($index === false) {
            return [];
        }
        return ['previous' => $ids[$index - 1] ?? null, 'next' => $ids[$index + 1] ?? null, 'position' => $index + 1, 'total' => count($ids)];
    }

    /** Multiple independent filters work together, including on the CSV export. */
    public static function browse(array $filters, int $limit = 24, int $offset = 0, bool $count = false): array|int
    {
        global $wpdb;
        $t = self::table('items');
        [$where, $order] = self::criteria($filters);
        if ($count) {
            return (int) $wpdb->get_var("SELECT COUNT(*) FROM $t WHERE $where");
        }
        $extra = !empty($filters['photos']) && $limit <= 24 ? ',source' : '';
        $rows = $wpdb->get_results("SELECT id,external_id,title,kind,category,brand,model,years,series,state,note,wc_id,revision,first_seen,last_seen,changed_at $extra
            FROM $t WHERE $where ORDER BY $order " . $wpdb->prepare('LIMIT %d OFFSET %d', $limit, $offset), ARRAY_A) ?: [];
        if ($extra) {
            foreach ($rows as $i => $row) {
                $gallery = self::unpack($row['source'])['gallery'] ?? [];
                unset($rows[$i]['source']);
                $url = $gallery[Studio::preferred($gallery)] ?? '';
                $rows[$i]['preview'] = $url && Source::asset($url) === $url ? $url : '';
            }
        }
        return $rows;
    }

    /** A radio and its frame can have identical supplier titles. Keep the IDs independent. */
    public static function sharedTitles(array $rows): array
    {
        global $wpdb;
        if (!$rows) {
            return [];
        }
        $table = self::table('items');
        $titles = array_values(array_unique(array_map(static fn($v) => mb_strtolower($v['title']), $rows)));
        $slots = implode(',', array_fill(0, count($titles), '%s'));
        // One grouped query for the visible page. Include other categories and parked rows.
        $groups = $wpdb->get_results($wpdb->prepare(
            "SELECT CAST(LOWER(title) AS BINARY) AS title_key, COUNT(*) AS pages,
                    SUM(kind='player') AS players, SUM(kind='accessory') AS accessories
             FROM $table WHERE CAST(LOWER(title) AS BINARY) IN ($slots)
             GROUP BY CAST(LOWER(title) AS BINARY) HAVING COUNT(*)>1",
            ...$titles
        ), ARRAY_A);
        return array_column($groups ?: [], null, 'title_key');
    }

    /** Fetch evidence for this title only. Never return another draft's working copy or images. */
    public static function sameTitle(array $item): array
    {
        global $wpdb;
        $table = self::table('items');
        $others = $wpdb->get_results($wpdb->prepare(
            "SELECT id,external_id,kind,category,series,state,source_hash,source FROM $table
             WHERE CAST(LOWER(title) AS BINARY)=%s AND id<>%d
             ORDER BY (wc_id>0) DESC, (kind=%s) DESC, id DESC LIMIT 12",
            mb_strtolower($item['title']), $item['id'], $item['kind']
        ), ARRAY_A) ?: [];
        foreach ($others as &$other) {
            $source = json_decode($other['source'], true, 32);
            $url = $source['url'] ?? '';
            $other['url'] = is_string($url) && Source::canonical($url) === $url
                && str_ends_with($url, '/' . $other['external_id'] . '.html') ? $url : '';
            unset($other['source']);
        }
        return $others;
    }

    public static function counts(): array
    {
        global $wpdb;
        $table = self::table('items');
        $result = ['total' => 0, 'linked' => 0, 'player' => 0, 'accessory' => 0, 'unknown' => 0] + array_fill_keys(array_keys(self::STATES), 0);
        foreach ($wpdb->get_results("SELECT kind,state,COUNT(*) AS n,SUM(wc_id>0) AS linked FROM $table GROUP BY kind,state", ARRAY_A) as $row) {
            $result['total'] += (int) $row['n'];
            $result['linked'] += (int) $row['linked'];
            $result[$row['state']] += (int) $row['n'];
            $result[$row['kind']] += (int) $row['n'];
        }
        return $result;
    }

    public static function events(int $itemId = 0, int $count = 50): array
    {
        global $wpdb;
        $table = self::table('events');
        $where = $itemId ? $wpdb->prepare('WHERE item_id=%d', $itemId) : '';
        return $wpdb->get_results("SELECT * FROM $table $where ORDER BY id DESC " . $wpdb->prepare('LIMIT %d', $count), ARRAY_A) ?: [];
    }
}

final class Busy extends RuntimeException {}
