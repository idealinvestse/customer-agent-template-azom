<?php
declare(strict_types=1);

namespace Azom\Mekede;

use LogicException;
use RuntimeException;

// Offline only. Exercise the real settings, router and ledger with a synthetic service and WP store.
if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
define('ARRAY_A', 'ARRAY_A');
foreach (['AI', 'Settings', 'Budget', 'Studio'] as $module) {
    require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/' . $module . '.php';
}

function ensure(bool $condition, string $reason): void
{
    if (!$condition) {
        throw new LogicException($reason);
    }
}
function refused(callable $fn, string $reason): void
{
    try {
        $fn();
    } catch (RuntimeException $error) {
        ensure(str_contains($error->getMessage(), $reason), 'Unexpected error ' . $error->getMessage());
        return;
    }
    throw new LogicException('Expected refusal ' . $reason);
}
function get_option(string $key, mixed $default): mixed { return $GLOBALS['options'][$key] ?? $default; }
function update_option(string $key, mixed $value, bool $autoload): void { $GLOBALS['options'][$key] = $value; }
function wp_cache_delete(string $key, string $group): void {}
function current_datetime(): \DateTimeImmutable { return new \DateTimeImmutable(); }
function wp_safe_remote_post(string $url, array $request): never { throw new LogicException('Unexpected API request'); }

final class Worker
{
    public static function schedule(): void {}
}
final class Connection
{
    public static function ready(string $profile, string $model, bool $owner = false): bool
    {
        return $profile === 'test-account' && $model === 'test-chat';
    }
}
final class Store
{
    public static function json(array $data): string { return json_encode($data, JSON_THROW_ON_ERROR); }
    public static function lock(string $name, callable $fn, int $wait = 0): mixed { return $fn(); }
    public static function table(string $name): string { return $name; }
    public static function event(string $op, string $message): void {}
    public static function one(int $id, ?int $revision): array
    {
        return ['wc_id' => 0, 'work' => [], 'state' => 'new', 'kind' => 'player'];
    }
}
final class Codex
{
    public static bool $owner = true;
    public static bool $offline = false;
    public static bool $fail = false;
    public static int $attempts = 0;
    public static int $images = 0;
    public static string $profile = '0123456789abcdef0123456789abcdef';

    public static function panel(): array
    {
        return ['state' => self::$offline ? 'offline' : 'connected', 'profile' => self::$profile,
            'models' => ['test-vision' => 'Vision', 'other-model' => 'Other']];
    }
    public static function ready(string $profile, string $model, bool $owner = false): bool
    {
        return !self::$offline && (!$owner || self::$owner) && self::$profile === $profile
            && isset(self::panel()['models'][$model]);
    }
    public static function copy(array $source, string $series, array $references, array $config): array
    {
        ++self::$attempts;
        ensure(!array_intersect_key($config, array_flip(['text_key', 'image_key', 'chat_token'])), 'Secret passed to Codex');
        ensure($references === ['photo'] && $source['brand'] === 'BMW' && $series === 'Test', 'Wrong source or image');
        ensure($config['text_auth'] === 'codex' && $config['ai'] && self::ready($config['codex_profile'], $config['codex_model']), 'Wrong route');
        if (self::$fail) {
            throw new AIFailure('rate_limit', false);
        }
        return ['route' => 'codex/' . $config['codex_model'], 'cost_micros' => 0];
    }
    public static function image(string $originalBytes, array $config): array
    {
        ++self::$images;
        ensure(!array_intersect_key($config, array_flip(['text_key', 'image_key', 'chat_token'])), 'Secret passed to Codex image');
        ensure($originalBytes === $GLOBALS['photo'] && $config['ai'] && AI::usesCodexImage($config)
            && self::ready($config['codex_profile'], $config['codex_model']), 'Wrong Codex image input');
        $line = end($GLOBALS['wpdb']->ledger);
        ensure($line['state'] === 'reserved' && $line['task'] === 'codex_image'
            && $line['reserved'] === 0 && $line['charged'] === 0, 'Image must have its own prior reservation');
        if (self::$fail) {
            throw new AIFailure('rate_limit', false);
        }
        return ['bytes' => 'new-cover', 'route' => 'codex/gpt-image-2', 'cost_micros' => 0];
    }
}

$wpdb = new class {
    public int $insert_id = 0;
    public array $ledger = [];
    public function prepare(string $sql, mixed ...$args): string
    {
        ensure(substr_count($sql, '%d') === count($args) && $args[0] === $args[1]
            && $args[1] === $args[2], 'Ledger SQL uses the same local midnight');
        return $sql;
    }
    public function get_row(string $sql, string $format): array
    {
        ensure(str_contains($sql, "task IN ('chatgpt','codex')"), 'Shared ledger query');
        ensure(str_contains($sql, "SUM(task='codex_image')") && str_contains($sql, "SUM(task='codex_image' AND created>=%d)"),
            'Image attempts include reserved, rejected and uncertain results');
        $images = array_filter($this->ledger, static fn(array $line): bool => $line['task'] === 'codex_image');
        $today = current_datetime()->setTime(0, 0)->getTimestamp();
        return ['codex_images' => count($images), 'codex_images_today' => count(array_filter($images,
            static fn(array $line): bool => $line['created'] >= $today)),
            'spent' => 0, 'started' => 0, 'today' => 0, 'chat_calls' => count(array_filter(
            $this->ledger, static fn(array $line): bool => in_array($line['task'], ['chatgpt', 'codex'], true)
        ))];
    }
    public function insert(string $table, array $entry): int
    {
        $this->ledger[++$this->insert_id] = $entry;
        return 1;
    }
    public function update(string $table, array $data, array $where): int
    {
        $this->ledger[$where['id']] = $data + $this->ledger[$where['id']];
        return 1;
    }
};

$defaults = Settings::get();
ensure($defaults['image_auth'] === 'api' && !$defaults['codex_image_day'] && !$defaults['codex_image_limit'],
    'No subscription image jobs enabled on upgrade');
$legacy = hash('sha256', Store::json(['api', $defaults['text_model'], $defaults['image_model']]));
ensure(Settings::routeId($defaults) === $legacy, 'Existing API queue keeps its original route pin');
$post = [
    'text_auth' => 'codex', 'codex_profile' => Codex::$profile, 'codex_model' => 'test-vision',
    'text_model' => $defaults['text_model'], 'image_model' => $defaults['image_model'],
    'ai' => '1', 'chat_limit' => '2', 'per_day' => '4', 'limit' => '0',
    'gallery' => '1', 'player_cat' => '0', 'accessory_cat' => '0',
];
foreach ([
    [['codex_profile' => str_repeat('f', 32)], 'Codex'],
    [['codex_profile' => []], 'Codex'],
    [['codex_model' => 'unknown'], 'Codex'],
    [['codex_model' => []], 'Codex'],
    [['chat_limit' => '0'], 'per månad'],
    [['per_day' => '0'], 'per dag'],
    [['generate' => '1', 'limit' => '3'], 'bildnyckel'],
    [['image_auth' => 'unknown'], 'bildtjänst'],
    [['image_auth' => []], 'bildtjänst'],
    [['codex_image_limit' => '50001'], 'bildjobb'],
    [['codex_image_limit' => '0.5'], 'bildjobb'],
    [['codex_image_day' => '251'], 'bildjobb'],
    [['codex_image_day' => '-1'], 'bildjobb'],
    [['codex_image_day' => []], 'bildjobb'],
    [['codex_image_day' => true], 'bildjobb'],
    [['generate' => '1', 'image_auth' => 'codex', 'codex_image_day' => '1'], 'bildjobb'],
    [['generate' => '1', 'image_auth' => 'codex', 'codex_image_limit' => '1'], 'bildjobb'],
] as [$invalid, $reason]) {
    refused(fn() => Settings::save($invalid + $post), $reason);
    ensure(Settings::get() === $defaults, 'Invalid save changed the active settings');
}
Codex::$owner = false;
refused(fn() => Settings::save($post), 'Codex');
Codex::$owner = true;
Settings::save($post);
$config = Settings::credentials();
ensure(!isset($config['text_key']) && !isset($config['image_key']) && !isset($config['chat_token'])
    && Budget::quote($config) === 0 && !Settings::publishing(), 'Codex-only mode requires no API key or USD');

Codex::$owner = false;
foreach (['ai', 'image'] as $mode) {
    refused(fn() => Studio::prepare(10, 1, $mode), 'Bara den som anslöt');
}
ensure(Settings::credentials() === $config, 'Cron may complete previously authorized work');
Codex::$owner = true;

$route = Settings::routeId($config);
$job = ['id' => 7, 'item_id' => 10, 'payload' => ['route' => $route]];
$copy = static fn(array $cfg): array => AI::copy(['brand' => 'BMW'], 'Test', ['photo'], $cfg + [
    'text_key' => 'unused', 'image_key' => 'unused', 'chat_token' => 'unused',
]);
foreach ([null, [], Settings::routeId($defaults), Settings::routeId(['codex_model' => 'other-model'] + $config),
    Settings::routeId(['codex_profile' => str_repeat('b', 32)] + $config)] as $stale) {
    refused(fn() => Budget::call(['payload' => ['route' => $stale]] + $job, 'copy', $copy), 'ändrades');
}
refused(fn() => $copy(['text_auth' => 'unsupported'] + $config), 'config');
ensure(!$wpdb->ledger && !Codex::$attempts, 'Stale jobs must not reserve or invoke a provider');
ensure(Budget::call($job, 'copy', $copy)['route'] === 'codex/test-vision', 'Codex result');
$row = $wpdb->ledger[1];
ensure($row['task'] === 'codex' && $row['model'] === 'test-vision' && $row['charged'] === 0
    && $row['reserved'] === 0 && $row['state'] === 'complete', 'Wrong Codex reservation');
Codex::$fail = true;
refused(fn() => Budget::call(['id' => 8] + $job, 'copy', $copy), 'rate_limit');
ensure($wpdb->ledger[2]['state'] === 'rejected' && Codex::$attempts === 2, 'Never retry failed Codex via API');
refused(fn() => Budget::available(['text_auth' => 'chatgpt'] + $config, 10, 0), 'gräns');
refused(fn() => Budget::call(['id' => 9] + $job, 'copy', $copy), 'gräns');
ensure(Codex::$attempts === 2, 'Quota breach');
Budget::available($config, 10, 0, false);

// No keys exist. A separate cover attempt may still run when the text quota is exhausted.
$photo = base64_decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', true);
$image = static function (array $cfg) use ($photo): array {
    ensure(!isset($cfg['text_key']) && !isset($cfg['image_key']), 'Unused API credentials on image job');
    return AI::image($photo, $cfg + ['text_key' => 'unused', 'image_key' => 'unused', 'chat_token' => 'unused']);
};
$keyless = ['generate' => '1', 'image_auth' => 'codex', 'codex_image_day' => '1', 'codex_image_limit' => '2'] + $post;
Settings::save($keyless);
$both = Settings::credentials(true);
ensure(Budget::quote($both) === 0 && Budget::imageQuote($both) === 0
    && !isset($both['image_key']) && !isset($both['text_key']), 'Both routes work without API keys or USD');
foreach ([['codex_image_day' => -1], ['codex_image_limit' => 50001], ['codex_image_limit' => 'invalid']] as $corrupt) {
    $options['azmk_settings'] = $corrupt + $both;
    refused(fn() => Settings::credentials(), 'bildjobb');
}
$options['azmk_settings'] = $both;
$imageJob = ['id' => 10, 'item_id' => 10, 'payload' => ['route' => Settings::routeId($both)]];
refused(fn() => Budget::call($job, 'image', $image), 'ändrades');
refused(fn() => Budget::call($imageJob, 'copy', $copy), 'gemensamma');
Codex::$fail = false;
ensure(Budget::call($imageJob, 'image', $image)['route'] === 'codex/gpt-image-2', 'Codex cover generated');
ensure($wpdb->ledger[3]['model'] === 'gpt-image-2' && $wpdb->ledger[3]['state'] === 'complete'
    && Budget::usage()['chat_calls'] === 2 && Budget::usage()['codex_images_today'] === 1,
    'Successful image used one independent image slot');
refused(fn() => Budget::call($imageJob, 'image', $image), 'Dagens gräns för bildjobb');
refused(fn() => Studio::prepare(10, 1, 'image'), 'Dagens gräns för bildjobb');
Settings::save(['chat_limit' => '8'] + $keyless);
refused(fn() => Studio::prepare(10, 1, 'ai', true), 'Dagens gräns för bildjobb');
refused(fn() => Budget::call($imageJob, 'copy', $copy), 'Dagens gräns för bildjobb');
ensure(Codex::$images === 1 && count($wpdb->ledger) === 3, 'Daily image cap enforced before any model job');
// Simulate an earlier day of this ledger month, then a rejected attempt with no fallback.
$wpdb->ledger[3]['created'] = current_datetime()->setTime(0, 0)->getTimestamp() - 1;
Codex::$fail = true;
refused(fn() => Budget::call(['id' => 11] + $imageJob, 'image', $image), 'rate_limit');
ensure($wpdb->ledger[4]['state'] === 'rejected' && Budget::usage()['codex_images'] === 2
    && Budget::usage()['codex_images_today'] === 1 && Codex::$images === 2, 'Rejected image still counts once');
refused(fn() => Budget::call($imageJob, 'image', $image), 'Månadens gräns för bildjobb');
// Disabled generation ignores exhausted image caps and leaves the original text-only signature intact.
Settings::save(['generate' => '0', 'chat_limit' => '8'] + $keyless);
ensure(Settings::routeId(Settings::credentials()) === $route && Budget::imageQuote(Settings::get()) === 0, 'Image off');
Budget::available(Settings::credentials(), 10, 0);
refused(fn() => Budget::call($imageJob, 'image', $image), 'ändrades');

// Existing installations may retain the separate paid image route.
define('AZOM_MEKEDE_IMAGE_KEY', 'synthetic-image-only');
$apiImage = ['generate' => '1', 'image_auth' => 'api'] + $post;
refused(fn() => Settings::save($apiImage), 'bildnyckel');
Settings::save(['limit' => '3'] + $apiImage);
$withImage = Settings::credentials();
ensure($withImage['image_key'] === AZOM_MEKEDE_IMAGE_KEY && !isset($withImage['text_key'])
    && Budget::quote($withImage) === AI::estimate('image', $withImage), 'Only the image needs USD');
refused(fn() => Budget::call($job, 'image', $copy), 'ändrades');
refused(fn() => Budget::call($imageJob, 'image', $image), 'ändrades');
define('AZOM_MEKEDE_TEXT_KEY', 'synthetic-paid-text');
Settings::save(['text_auth' => 'api', 'limit' => '3'] + $post);
refused(fn() => Budget::call($job, 'copy', $copy), 'ändrades');
ensure(Codex::$attempts === 2 && count($wpdb->ledger) === 4, 'Queued Codex work cannot become a paid API job');

// Codex as image provider with either API or Windows helper for text.
$mixed = ['text_auth' => 'api', 'limit' => '3', 'chat_limit' => '0', 'codex_image_day' => '2',
    'codex_image_limit' => '3'] + $keyless;
refused(fn() => Settings::save(['codex_profile' => str_repeat('b', 32)] + $mixed), 'Codex');
refused(fn() => Settings::save(['limit' => '0'] + $mixed), 'månadsbudget');
Codex::$owner = false;
refused(fn() => Settings::save($mixed), 'Codex');
Codex::$owner = true;
Settings::save($mixed);
$mixedConfig = Settings::credentials();
ensure($mixedConfig['text_key'] === AZOM_MEKEDE_TEXT_KEY && !isset($mixedConfig['image_key'])
    && Budget::quote($mixedConfig) === AI::estimate('copy', $mixedConfig), 'API text only incurs copy charge');
Codex::$owner = false;
foreach (['ai', 'image'] as $mode) {
    refused(fn() => Studio::prepare(10, 1, $mode), 'Bara den som anslöt');
}
Codex::$owner = true;
$mixedJob = ['id' => 12, 'item_id' => 10, 'payload' => ['route' => Settings::routeId($mixedConfig)]];
foreach ([['codex_profile' => str_repeat('f', 32)], ['codex_model' => 'other-model'], ['image_auth' => 'api']] as $choice) {
    $stale = Settings::routeId($choice + $mixedConfig);
    refused(fn() => Budget::call(['payload' => ['route' => $stale]] + $mixedJob, 'image', $image), 'ändrades');
}
Codex::$fail = false;
ensure(Budget::call($mixedJob, 'image', $image)['route'] === 'codex/gpt-image-2', 'API text and Codex image');
Settings::save(['text_auth' => 'chatgpt', 'chat_profile' => 'test-account', 'chat_models' => ['test-account' => 'test-chat'],
    'chat_limit' => '5', 'limit' => '0'] + $mixed);
$direct = Settings::credentials(true);
ensure(Budget::quote($direct) === 0 && !isset($direct['image_key']) && !isset($direct['text_key']),
    'Direct ChatGPT text and Codex image need no API credentials');
Codex::$offline = true;
Settings::save(['ai' => '0', 'text_auth' => 'chatgpt', 'chat_profile' => 'removed',
    'chat_models' => ['removed' => 'old-model']] + $mixed);
ensure(!Settings::get()['ai'] && !Settings::get()['auto'] && Settings::get()['chat_profile'] === ''
    && Settings::get()['codex_profile'] === '', 'AI can be disabled when both selected accounts are stale');
Codex::$offline = false;
Settings::save(['text_auth' => 'api', 'limit' => '3'] + $post);
ensure(Settings::get()['image_auth'] === 'codex' && Settings::get()['codex_image_day'] === 2
    && Settings::get()['codex_image_limit'] === 3, 'Absent fields preserve saved image settings');
Settings::save($post);
Codex::$offline = true;
refused(fn() => Settings::credentials(), 'Codex');
Settings::save(['ai' => '0'] + $post);
ensure(!Settings::get()['ai'] && !Settings::get()['auto'] && Settings::get()['codex_profile'] === '', 'Offline off switch');
echo "MEKEDE Codex route checks passed\n";
