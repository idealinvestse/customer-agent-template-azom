<?php
declare(strict_types=1);

namespace Azom\Mekede;

use LogicException;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
foreach (['AI', 'Codex', 'Settings'] as $name) {
    require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/' . $name . '.php';
}

function checked(bool $ok, string $reason): void
{
    if (!$ok) {
        throw new LogicException($reason);
    }
}
function home_url($path): string { return $GLOBALS['host'] . $path; }
function site_url($path): string { return home_url($path); }
function get_current_blog_id(): int { return 1; }
function is_multisite(): bool { return false; }
function get_current_user_id(): int { return $GLOBALS['current']; }
function get_user_by($field, $id): object { return (object) ['user_login' => 'oscar']; }
function user_can($user, $perm): bool { return $GLOBALS['allowed']; }
function current_user_can($permission): bool { return $GLOBALS['allowed']; }
function wp_salt($purpose): string { return 'mock-' . $purpose; }
function wp_get_session_token(): string { return $GLOBALS['session']; }
function wp_verify_nonce($nonce, $action): bool { return $nonce === 'valid' && $action === 'azmk_codex'; }
function wp_create_nonce($action): string { return hash('sha256', $action); }
function nocache_headers(): void {}
function is_ssl(): bool { return $GLOBALS['tls']; }
function get_option($key, $default): mixed { return $GLOBALS['db'][$key] ?? $default; }
function update_option($key, $value, $autoload): void { $GLOBALS['db'][$key] = $value; }
function wp_cache_delete($key, $group): void {}
function wp_safe_remote_post($url, $args): never { throw new LogicException('No API fallback'); }

final class Store
{
    public static function json($value): string
    {
        return json_encode($value, JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    }
    public static function lock($name, $function, $wait): array { return $function(); }
}
final class Admin
{
    public static function nonce($op, $id, $rev, $hash): string { return 'nonce-' . $hash; }
}
final class ExitAjax extends \Exception
{
    public function __construct(public bool $success, public array $data) { parent::__construct(); }
}
function wp_send_json_success($body): never { throw new ExitAjax(true, $body); }
function wp_send_json_error($body, $status): never { throw new ExitAjax(false, $body); }
function ajax(array $post, bool $allowed = true): array
{
    $_POST = $post + ['nonce' => 'valid'];
    try {
        Codex::admin();
    } catch (ExitAjax $response) {
        checked($response->success === $allowed, 'Unexpected AJAX result for ' . $post['op']);
        checked(!str_contains(Store::json($response->data), 'fake-private'), 'Private value at HTTP boundary');
        return $response->data;
    }
}
// Test the real request signer and framing without making any system connections.
function stream_socket_client($uri, &$errno, &$error, $timeout, $flags)
{
    checked($uri === 'unix:///run/azom-mekede-codex.sock', 'Wrong destination');
    return fopen('php://temp', 'w+b');
}
function stream_set_timeout($socket, $timeout): bool { return true; }
function fgets($stream, $size): string
{
    rewind($stream);
    $header = trim(\fgets($stream));
    [$ts, $nonce, $count, $sig] = explode(' ', $header);
    $body = stream_get_contents($stream);
    $key = hash_hmac('sha256', 'azom-mekede/codex/v1/1/https://azom.dk/', wp_salt('secure_auth'), true);
    checked(hash_equals(hash_hmac('sha256', "$ts $nonce $count\n$body", $key), $sig), 'Signature');
    checked(strlen($body) === (int) $count && strlen($nonce) === 32 && !isset($GLOBALS['seen'][$nonce]), 'Framing');
    $GLOBALS['seen'][$nonce] = true;
    checked(!str_contains($body, 'fake-private'), 'Secret forwarded to worker');
    $data = json_decode($body, true, 16, JSON_THROW_ON_ERROR);
    checked($size === ($data['op'] === 'image_result' ? 6291458 : 100002), 'Response bound by operation');
    $GLOBALS['requests'][] = $data;
    $result = $GLOBALS['replies'][$data['op']] ?? ['ok' => false, 'error' => 'fake-private'];
    return Store::json($result + ['ok' => true, 'unknown' => 'fake-private']) . "\n";
}

$host = 'https://azom.dk';
$current = 1;
$tls = $allowed = true;
$session = 'fake-private-session';
$profile = str_repeat('b', 32);
$flow = str_repeat('e', 32);
$url = 'https://auth.openai.com/codex/device';
$account = ['state' => 'connected', 'profile' => $profile, 'label' => 'ChatGPT · t***@e***',
    'models' => ['vision-1' => 'vision-1']];
$replies = [
    'status' => $account, 'refresh' => $account,
    'start' => ['url' => $url, 'state' => 'pending', 'ttl' => 840, 'flow' => $flow, 'code' => 'TEST-ONLY'],
    'poll' => $account + ['code' => 'fake-private'],
    'cancel' => ['state' => 'disconnected'], 'disconnect' => ['state' => 'disconnected'],
];
$requests = [];
$_SERVER['REQUEST_METHOD'] = 'GET';
ajax(['op' => 'start'], false);
$_SERVER['REQUEST_METHOD'] = 'POST';
ajax(['op' => 'start', 'nonce' => 'wrong'], false);
ajax(['op' => 'arbitrary'], false);
ajax(['op' => 'disconnect', 'profile' => ''], false);
ajax(['op' => 'poll', 'flow' => ['x']], false);
$tls = false;
ajax(['op' => 'start'], false);
$tls = true;
$host = 'https://another.invalid';
checked(Codex::panel()['state'] === 'hidden', 'Other host');
ajax(['op' => 'start'], false);
$host = 'https://azom.dk';
$current = 2;
checked(Codex::panel()['state'] === 'hidden' && !Codex::ready($profile, 'vision-1', true), 'Other administrator');
ajax(['op' => 'start'], false);
$current = 1;
$allowed = false;
checked(!Codex::ready($profile, 'vision-1'), 'Revoked owner');
ajax(['op' => 'start'], false);
checked(!$requests, 'Connection before authorization');
$allowed = true;
checked(Codex::panel() == $account, 'Masked account');
$replies['status'] = ['imageBlocked' => true, 'busy' => true] + $account;
checked(Codex::busy() && !Codex::ready($profile, 'vision-1', false, true)
    && Codex::ready($profile, 'vision-1') && Codex::panel()['imageBlocked'], 'Plan without image access');
$replies['status'] = $account;
checked(Codex::ready($profile, 'vision-1', true) && !Codex::ready(str_repeat('c', 32), 'vision-1'), 'Route pin');
$replies['status']['label'] = 'fake-private@example.test';
checked(Codex::panel()['state'] === 'offline', 'Invalid private label');
$replies['status'] = $account;
$start = ajax(['op' => 'start']);
checked($start === $replies['start'] && !isset($db), 'Start only');
$first = end($requests);
checked(ajax(['op' => 'poll', 'flow' => $flow]) == $account && end($requests)['visitor'] === $first['visitor'], 'Poll');
$session .= '-new';
ajax(['op' => 'cancel', 'flow' => $flow]);
checked(end($requests)['visitor'] !== $first['visitor'], 'Session binding');
$replies['start']['url'] = $url . '?next=elsewhere';
ajax(['op' => 'start'], false);
$replies['start']['url'] = $url;
$replies['start']['ttl'] = 9999;
ajax(['op' => 'start'], false);
$replies['start'] = ['ok' => false, 'error' => 'fake-private'];
ajax(['op' => 'start'], false);
checked(!isset($db), 'Pairing may not store a password, token, code or AI enable in WP');

$source = ['kind' => 'player', 'brand' => 'Volvo', 'model' => 'V90', 'title' => 'Radio',
    'specs' => ['RAM' => '8 GB'], 'text' => 'test@example.invalid https://example.invalid'];
$image = base64_decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', true);
$replies['copy']['copy'] = [
    'title' => '{{navn}} bilradio til {{bil}}', 'short' => 'En bilradio med 8 GB RAM.',
    'description' => 'Du kan sammenligne stikkene med dem i din bil.',
    'seo_title' => '{{navn}} bilradio', 'seo_description' => 'Se bilradioen til {{bil}}.',
    'alt' => '{{navn}} bilradio', 'warnings' => ['uncertain_fit'],
    'extracted_specs' => [['label' => 'Bluetooth', 'value' => '5.2', 'source' => 1, 'evidence' => 'Bluetooth 5.2']],
];
$config = ['ai' => true, 'text_auth' => 'codex', 'codex_profile' => $profile, 'codex_model' => 'vision-1',
    'text_key' => 'fake-private-key', 'image_key' => 'fake-private-image'];
$result = AI::copy($source, '', [$image], $config);
checked($result['route'] === 'codex/vision-1' && $result['cost_micros'] === 0
    && $result['title'] === 'AZOM bilradio til Volvo V90' && $result['spec_sources']['Bluetooth'] === 1, 'Copy with image');
$wire = end($requests);
checked(count($wire) === 6 && count($wire['images']) === 1 && !str_contains($wire['text'], 'example.invalid')
    && strlen($wire['contract']) === 64 && str_starts_with($wire['images'][0], 'data:image/png;base64,'), 'Product wire');
foreach (['rate_limit', 'auth', 'config', 'unavailable', 'bad body'] as $error) {
    $replies['copy'] = ['ok' => false, 'error' => $error];
    $before = count($requests);
    try {
        AI::copy($source, '', [], $config);
        throw new LogicException('Accepted error');
    } catch (AIFailure $e) {
        checked($e->getMessage() === ($error === 'bad body' ? 'unavailable' : $error)
            && count($requests) === $before + 2, 'No API retries');
    }
}
function fixturePng(int $width, int $height): string
{
    $chunk = static fn($type, $body) => pack('N', strlen($body)) . $type . $body . pack('N', crc32($type . $body));
    return "\x89PNG\r\n\x1a\n" . $chunk('IHDR', pack('NNCCCCC', $width, $height, 8, 2, 0, 0, 0))
        . $chunk('IDAT', gzcompress(str_repeat("\x00" . str_repeat("\x55", 3 * $width), $height)))
        . $chunk('IEND', '');
}
$coverConfig = ['text_auth' => 'api', 'image_auth' => 'codex', 'generate' => true] + $config;
$png = fixturePng(1024, 1024);
$ticket = str_repeat('5', 32);
$replies['image'] = ['pending' => $ticket];
$replies['image_result'] = ['png' => base64_encode($png)];
$current = 0; // A cron job started by the linked owner.
checked(AI::image($image, $coverConfig) === ['pending' => $ticket], 'One background edit');
checked(end($requests) === ['op' => 'image', 'profile' => $profile, 'model' => 'vision-1',
    'image' => 'data:image/png;base64,' . base64_encode($image)], 'Only original and connection fields');
$cover = AI::image($image, $coverConfig, $ticket);
checked($cover === ['bytes' => $png, 'route' => 'codex/gpt-image-2', 'cost_micros' => 0], 'Only native image bytes');
checked(end($requests) === ['op' => 'image_result', 'profile' => $profile, 'model' => 'vision-1',
    'ticket' => $ticket], 'No image bytes in poll');
foreach ([['ai' => false], ['generate' => false], ['image_auth' => 'invalid'], ['codex_profile' => 'bad'],
    ['codex_model' => 'not-on-account']] as $override) {
    $before = count($requests);
    try {
        AI::image($image, $override + $coverConfig);
        throw new LogicException('Image permission bypass');
    } catch (AIFailure $e) {
        checked($e->getMessage() === 'config' && !array_filter(array_slice($requests, $before),
            static fn($r) => $r['op'] !== 'status'), 'Refuse before submitting');
    }
}
foreach ([['savedPath' => '/fake-private'], ['png' => 'https://example.invalid/x.png'],
    ['png' => base64_encode($image)], ['png' => base64_encode(fixturePng(768, 512))],
    ['png' => base64_encode(substr($png, 0, -6))], ['png' => base64_encode($png . 'x')], ['png' => []],
    ['pending' => $profile], ['pending' => $ticket, 'png' => base64_encode($png)],
    ['ok' => false, 'error' => 'stale'], ['ok' => false, 'error' => 'rate_limit'], ['ok' => false, 'error' => 'busy']] as $bad) {
    $replies['image_result'] = $bad;
    $before = count($requests);
    try {
        AI::image($image, $coverConfig, $ticket);
        throw new LogicException('Unusable image accepted');
    } catch (AIFailure $e) {
        checked($e->getMessage() === match ($bad['error'] ?? '') {
            'stale' => 'auth', 'rate_limit' => 'rate_limit', default => 'unavailable',
        } && count($requests) === $before + 2, 'One attempt, safe classification, no fallback');
    }
}
$current = 1;
$db['azmk_settings'] = $coverConfig + ['auto' => true];
$disconnect = ajax(['op' => 'disconnect', 'profile' => $profile]);
checked($disconnect['aiDisabled'] && !Settings::get()['ai'] && !Settings::get()['auto']
    && !Settings::get()['generate'] && Settings::get()['codex_profile'] === '', 'Unplug image-only Codex');
$db['azmk_settings'] = $config + ['auto' => true];
$snapshot = Settings::snapshot(Settings::get());
$disconnect = ajax(['op' => 'disconnect', 'profile' => $profile]);
checked($disconnect['aiDisabled'] && !Settings::get()['ai'] && !Settings::get()['auto']
    && $disconnect['previousSnapshot'] === $snapshot && $snapshot !== $disconnect['snapshot']
    && $disconnect['snapshot'] === Settings::snapshot(Settings::get()) && Settings::get()['draft_only'], 'Unplug safely');
echo "MEKEDE Codex connection checks passed\n";
