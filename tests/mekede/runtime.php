<?php
declare(strict_types=1);

namespace Azom\Mekede;

use LogicException;
use RuntimeException;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
define('ARRAY_A', 'ARRAY_A');
const ROOT_URL = 'https://www.mekede.com/';
const FIRST = ROOT_URL . 'uploads/1/first.jpg';
const SECOND = ROOT_URL . 'uploads/1/second.jpg';
const GROUP = 'abcdef01234567abc123';
foreach (['AI', 'Budget', 'Fetch', 'Media', 'Worker', 'Studio'] as $module) {
    require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/' . $module . '.php';
}

function checkRuntime(bool $ok, string $step): void
{
    if (!$ok) {
        throw new LogicException($step);
    }
}
function get_option(string $key, mixed $default): mixed { return $GLOBALS['options'][$key] ?? $default; }
function update_option(string $key, mixed $value, bool $autoload): void { $GLOBALS['options'][$key] = $value; }
function get_transient(string $key): array { return ['paths' => [], 'delay' => 6]; }
function current_datetime(): \DateTimeImmutable { return new \DateTimeImmutable(); }
function current_user_can(string $capability): bool { return true; }
function get_post_status(int $id): string { return 'draft'; }
function sanitize_text_field(string $value): string { return $value; }
function wp_convert_hr_to_bytes(string $value): int { return -1; }
function wp_safe_remote_get(): never { throw new LogicException('Unexpected supplier request'); }
function wp_safe_remote_post(): never { throw new LogicException('Unexpected model request'); }
function wp_attachment_is_image(int $id): bool { return isset($GLOBALS['files'][$id]); }
function wp_get_upload_dir(): array { return ['basedir' => sys_get_temp_dir()]; }
function get_attached_file(int $id): string { return $GLOBALS['files'][$id] ?? ''; }
function get_post_mime_type(int $id): string { return 'image/jpeg'; }
function get_post_stati(): array { return ['draft' => 'Draft', 'publish' => 'Published']; }
function get_post_meta(int $id, string $key): string { return $GLOBALS['metadata'][$id][$key] ?? ''; }
function get_posts(array $query): array
{
    if ($query['post_type'] === 'attachment') {
        return [11, 12];
    }
    checkRuntime($query['post__not_in'] === [75], 'Exclude the target draft itself from title checks');
    return $GLOBALS['duplicates'];
}

final class Busy extends RuntimeException {}
final class Catalogue
{
    public static function token(): string { return 'bbbbbbbbbbbbbbbbbbbb'; }
    public static function fetch(array $row): never { throw new FetchFailure('Synthetic transient', 30); }
}
final class Settings
{
    public static bool $offline = false;
    public static function get(): array { return $GLOBALS['settings']; }
    public static function credentials(): array
    {
        return self::$offline ? throw new ConnectionStop('Offline fixture') : self::get();
    }
    public static function autofillAllowed(array $item, array $settings): bool
    {
        return in_array($item['brand'], $settings['auto_brands'], true);
    }
    public static function refresh(): void {}
    public static function routeId(array $settings): string { return 'fixture'; }
    public static function paused(): bool { return false; }
    public static function match(array $source, array $rules): string { return ''; }
    public static function category(string $kind): int { return 1; }
}
final class Codex
{
    public static function copy(array $source, string $series, array $references, array $config): array
    {
        checkRuntime(!$references, 'Never substitute a different gallery photo for a missing selection');
        return ['title' => 'AZOM bilradio', 'cost_micros' => 0, 'route' => 'codex/fixture'];
    }
}
final class Store
{
    public static array $item;
    public static bool $busy = false;
    public static function lock(string $name, callable $fn): mixed
    {
        if (self::$busy && str_starts_with($name, 'item:')) {
            throw new Busy();
        }
        return $fn();
    }
    public static function table(string $name): string { return $name; }
    public static function json(array $data): string { return json_encode($data, JSON_THROW_ON_ERROR); }
    public static function unpack(string $json): array { return json_decode($json, true, 32, JSON_THROW_ON_ERROR); }
    public static function event(string $op, string $message): void {}
    public static function one(int $id): array { return self::$item; }
    public static function save(array $item, array $changes): array { return self::$item = $changes + $item; }
}

$wpdb = new class {
    public int $insert_id = 0;
    public bool $fail = false;
    public array $jobs = [];
    public array $orphans = [];
    public array $args = [];
    public array $updates = [];
    public function prepare(string $sql, mixed ...$args): string
    {
        $this->args = $args;
        return $sql;
    }
    public function query(string $sql): int|false
    {
        if (str_starts_with($sql, 'UPDATE jobs')) {
            $this->jobs = [];
            return 1;
        }
        checkRuntime(str_starts_with($sql, 'INSERT INTO jobs'), 'Unexpected statement');
        if ($this->fail) {
            return false;
        }
        [, $run, $task, $item, $payload] = $this->args;
        $this->jobs[] = ['id' => count($this->jobs) + 1, 'item_id' => $item, 'run_id' => $run,
            'task' => $task, 'payload' => $payload, 'attempts' => 1];
        return 1;
    }
    public function get_row(string $sql): array
    {
        checkRuntime(str_contains($sql, 'FROM ledger'), 'Unexpected read');
        return ['spent' => 0, 'started' => 0, 'today' => 0, 'chat_calls' => 0];
    }
    public function get_results(string $sql): array
    {
        return str_contains($sql, "status='running'") ? [] : $this->jobs;
    }
    public function get_col(string $sql): array { return $this->orphans; }
    public function get_var(string $sql): string { return '0'; }
    public function insert(string $table, array $values): int { ++$this->insert_id; return 1; }
    public function update(string $table, array $values, array $where): int
    {
        if ($table === 'jobs') {
            $this->updates[] = $values;
        }
        return 1;
    }
};

$settings = ['ai' => true, 'auto' => false, 'generate' => true, 'text_auth' => 'codex', 'image_auth' => 'api',
    'codex_model' => 'fixture', 'gallery' => 3, 'per_day' => 10, 'chat_limit' => 10, 'limit' => 1000000, 'rules' => []];
$base = ['id' => 44, 'wc_id' => 75, 'kind' => 'player', 'brand' => 'BMW', 'category_id' => 5, 'series' => '',
    'state' => 'review', 'source_hash' => 'source', 'external_id' => '7788',
    'work' => ['copy' => ['title' => 'Existing draft'], 'source_hash' => 'source'],
    'source' => ['external_id' => '7788', 'brand' => 'BMW', 'model' => 'E87', 'years' => '2012 2018',
        'gallery' => [FIRST, SECOND], 'spec_images' => [], 'detail_images' => [], 'specs' => []]];
Store::$item = $base;
$wpdb->fail = true;
try {
    Studio::prepare(44, 1, 'ai', batch: GROUP);
    throw new LogicException('Queue insert should fail');
} catch (RuntimeException) {
    checkRuntime(Store::$item['work'] === $base['work'] && Store::$item['state'] === 'review', 'Restore on queue failure');
}
$wpdb->fail = false;
Studio::prepare(44, 1, 'ai', batch: GROUP);
checkRuntime(Worker::batches() === [GROUP => 1], 'Discover a waiting manual group');
$waiting = Store::$item;
$job = $wpdb->jobs[0];
$options['azmk_ai_stop'] = 'paused';
$execute = new \ReflectionMethod(Worker::class, 'execute');
$execute->invoke(null, $job);
checkRuntime(end($wpdb->updates)['status'] === 'waiting' && end($wpdb->updates)['attempts'] === 0
    && Store::$item === $waiting && !$wpdb->insert_id, 'Concurrent group pause does not consume work');
$job['payload'] = Store::unpack($job['payload']);
try {
    Budget::call($job, 'copy', static fn() => throw new LogicException('Paused group reached the model'));
    throw new LogicException('A paused group must not reserve');
} catch (BatchPaused) {}
checkRuntime(Worker::cancelBatch(GROUP) === 1 && Store::$item['work'] === $base['work'] && !$wpdb->jobs,
    'Cancelling a group restores the prior draft and retires its outstanding job');
unset($options['azmk_ai_stop']);
Store::$item = $waiting;
$wpdb->orphans = [44];
Worker::work(0);
checkRuntime(Store::$item['work'] === $base['work'] && Store::$item['state'] === 'review', 'Recover a queued orphan');
$wpdb->orphans = [];

// A pre-reservation failure must hold a grouped or automatic step, not consume the queue.
Settings::$offline = true;
$settings['auto'] = true;
$settings['auto_brands'] = ['Volvo'];
$automatic = $job;
$automatic['task'] = 'copy';
$automatic['payload']['auto'] = true;
unset($automatic['payload']['batch']);
Store::$item = $waiting;
Store::$item['work']['auto'] = true;
unset(Store::$item['work']['batch']);
try {
    Budget::call($automatic, 'copy', static fn() => throw new LogicException('Excluded brand reached model'));
    throw new LogicException('Changed automatic scope should block a new request');
} catch (BudgetStop $e) {
    checkRuntime(str_contains($e->getMessage(), 'urvalet') && !get_option('azmk_ai_stop', '') && !$wpdb->insert_id,
        'The current automatic scope is checked before authorizing a reservation');
}
$settings['auto_brands'] = ['BMW'];
$execute->invoke(null, ['payload' => Store::json($automatic['payload'])] + $automatic);
$held = end($wpdb->updates);
checkRuntime($held['status'] === 'waiting' && $held['attempts'] === 0 && Store::unpack($held['payload'])['connection_wait']
    && get_option('azmk_ai_stop', '') && !$wpdb->insert_id, 'Keep a paused automatic job until recovery');
unset($options['azmk_ai_stop']);
$settings['auto'] = false;
Store::$item = $waiting;
$execute->invoke(null, ['task' => 'copy', 'payload' => Store::json($job['payload'])] + $job);
checkRuntime(end($wpdb->updates)['status'] === 'waiting' && get_option('azmk_ai_stop', '')
    && Store::$item === $waiting && !$wpdb->insert_id, 'An offline Codex preflight suspends the entire group');
unset($options['azmk_ai_stop']);
Settings::$offline = false;

$settings['limit'] = 1;
$job['task'] = 'copy';
try {
    Budget::call($job, 'copy', static fn() => throw new LogicException('Insufficient image funds reached text'));
    throw new LogicException('Budget should include the planned image');
} catch (BudgetStop $e) {
    checkRuntime(str_contains($e->getMessage(), 'Månadsbudgeten') && !$wpdb->insert_id, 'No charge on combined limit');
}
$metadata[12] = ['_azmk_product' => '7788', '_azmk_origin' => SECOND];
Store::$item = $waiting;
Store::$item['work']['photos'] = [12];
Studio::execute($job);
checkRuntime(end($wpdb->jobs)['task'] === 'draft' && !empty(Store::$item['work']['errors']['image'])
    && Store::$item['work']['copy']['title'] === 'AZOM bilradio' && $wpdb->insert_id === 1, 'No edit with a substituted photo');

$image = imagecreatetruecolor(64, 64);
ob_start();
imagejpeg($image);
$jpeg = ob_get_clean();
$temp = [11 => tmpfile(), 12 => tmpfile()];
foreach ($temp as $id => $file) {
    fwrite($file, $id === 11 ? 'changed' : $jpeg);
    fflush($file);
    $files[$id] = stream_get_meta_data($file)['uri'];
    $metadata[$id] = ['_azmk_product' => '7788', '_azmk_origin' => FIRST,
        '_azmk_image_digest' => hash('sha256', '7788|' . FIRST . '|' . hash('sha256', $jpeg))];
}
checkRuntime(Media::attach($jpeg, '7788', FIRST, 'Alt') === 12, 'Do not reuse externally modified original');
$options['azmk_next_request'] = time() + 60;
[$images, $links, $skipped] = Media::references(['spec_images' => [SECOND]] + $base['source'], 12);
checkRuntime(count($images) === 1 && $links === [FIRST] && $skipped === 1, 'Keep the original during supplier backoff');
unset($options['azmk_next_request']);
try {
    Fetch::photo(SECOND, microtime(true) - 1);
    throw new LogicException('Expected deadline');
} catch (FetchFailure $e) {
    checkRuntime($e->retryAfter === 1, 'Expired evidence deadline must not reach network');
}

$job['task'] = 'image';
unset(Store::$item['work']['errors']['image']);
Settings::$offline = true;
$poll = ['task' => 'image_wait', 'payload' => Store::json(['ticket' => 'offline-receipt', 'auto' => true] + $job['payload'])] + $job;
$execute->invoke(null, $poll);
$held = end($wpdb->updates);
checkRuntime($held['status'] === 'waiting' && $held['attempts'] === 1 && get_option('azmk_ai_stop', '')
    && Store::unpack($held['payload'])['ticket'] === 'offline-receipt' && $wpdb->insert_id === 1,
    'Keep an existing Codex receipt when offline, regardless of changed automatic scope');
unset($options['azmk_ai_stop']);
Settings::$offline = false;
Studio::execute($job);
$ready = Store::$item;
checkRuntime(end($wpdb->jobs)['task'] === 'draft' && $ready['work']['copy']['title'] === 'AZOM bilradio'
    && str_contains($ready['work']['errors']['image'], 'Månadsbudgeten') && $wpdb->insert_id === 1,
    'A reduced image budget must preserve completed text without spending');
$wpdb->jobs = [['payload' => Store::json($job['payload'])] + $job];
checkRuntime(Worker::cancelBatch(GROUP) === 1 && end($wpdb->updates)['task'] === 'draft'
    && Store::$item['work']['copy'] === $ready['work']['copy'] && Store::$item['state'] === 'queued'
    && str_contains(Store::$item['work']['errors']['image'], 'avbröts'),
    'Stop a waiting image without discarding completed text');
$job['task'] = 'draft';
foreach ([[], [96]] as $duplicates) {
    Store::$item = $ready;
    Studio::execute($job);
    $proposal = Store::$item['work'];
    checkRuntime($proposal['proposed'] && !isset($proposal['batch'])
        && $proposal['copy']['title'] === ($duplicates ? 'AZOM bilradio (Kladde 7788)' : 'AZOM bilradio'),
        'An existing Woo draft must detect a different product with the same title');
}
$failed = ['id' => 25, 'item_id' => 0, 'task' => 'product', 'attempts' => 3, 'payload' => '{}'];
$execute->invoke(null, $failed);
checkRuntime(end($wpdb->updates)['status'] === 'error', 'Third transient error stops the job');
Store::$busy = true;
$poll = ['id' => 26, 'item_id' => 44, 'task' => 'image_wait', 'attempts' => 1,
    'payload' => Store::json(['ticket' => 'local-only', 'poll_errors' => 2]), 'run_id' => 'stale'];
$execute->invoke(null, $poll);
checkRuntime(end($wpdb->updates)['status'] === 'error' && !str_contains(end($wpdb->updates)['payload'], 'ticket'),
    'Bound consecutive failed status polls without retaining a ticket');
echo "MEKEDE runtime checks passed\n";
