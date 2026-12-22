<?php
declare(strict_types=1);

namespace Azom\Mekede;

use Throwable;

defined('ABSPATH') || exit;

/**
 * Only the dedicated local Codex service handles ChatGPT login and renewal.
 * The application never imports its client, reads a credential file or opens a listener.
 */
final class Codex
{
    private const SOCKET = 'unix:///run/azom-mekede-codex.sock';
    private const URL = 'https://auth.openai.com/codex/device';
    private const OWNER = 1;
    private const ID = '/\A[a-f0-9]{32}\z/';
    private const MODEL = '/\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z/';
    private const EMPTY_PANEL = ['profile' => '', 'label' => '', 'models' => []];

    /** A single personal installation. Do not silently enable this client on a shop clone. */
    private static function allowed(bool $owner): bool
    {
        if (home_url('/') !== 'https://azom.dk/' || site_url('/') !== 'https://azom.dk/'
            || get_current_blog_id() !== 1 || is_multisite()
            || ($owner && (get_current_user_id() !== self::OWNER
                || !current_user_can('manage_options') || !current_user_can('manage_woocommerce')))) {
            return false;
        }
        $user = get_user_by('id', self::OWNER);
        return $user && $user->user_login === 'oscar' && user_can($user, 'manage_options')
            && user_can($user, 'manage_woocommerce');
    }

    private static function request(#[\SensitiveParameter] array $payload): array
    {
        $op = $payload['op'];
        $job = in_array($op, ['copy', 'image', 'image_result'], true);
        if (!self::allowed($op !== 'status' && !$job)) {
            throw new AIFailure('auth', false);
        }
        $timeout = match ($op) { 'status' => 3, 'copy' => 120, 'image', 'image_result' => 12, default => 22 };
        $body = Store::json($payload);
        if (strlen($body) > 24 * 1024 * 1024) {
            throw new AIFailure('config', false);
        }
        $prefix = time() . ' ' . bin2hex(random_bytes(16)) . ' ' . strlen($body);
        $key = hash_hmac('sha256', 'azom-mekede/codex/v1/1/https://azom.dk/', wp_salt('secure_auth'), true);
        $ctx = hash_init('sha256', HASH_HMAC, $key);
        hash_update($ctx, $prefix . "\n");
        hash_update($ctx, $body);
        $header = $prefix . ' ' . hash_final($ctx) . "\n";
        $handle = @stream_socket_client(self::SOCKET, $errno, $error, 1, STREAM_CLIENT_CONNECT);
        if (!$handle) {
            throw new AIFailure('unavailable', false);
        }
        try {
            stream_set_timeout($handle, 5);
            foreach ([$header, $body] as $part) {
                for ($pos = 0, $end = strlen($part); $pos < $end; $pos += $written) {
                    $written = @fwrite($handle, substr($part, $pos, 65536));
                    if (!$written) {
                        throw new AIFailure('unavailable', false);
                    }
                }
            }
            stream_set_timeout($handle, $timeout);
            $raw = @fgets($handle, $op === 'image_result' ? 6 * 1024 * 1024 + 2 : 100002);
        } finally {
            fclose($handle);
        }
        $reply = is_string($raw) && str_ends_with($raw, "\n") ? json_decode($raw, true, 16) : null;
        if (!is_array($reply) || ($reply['ok'] ?? null) !== true) {
            $reason = $reply['error'] ?? null;
            if (in_array($reason, ['stale', 'busy'], true) && !$job) {
                throw new \RuntimeException($reason);
            }
            $reason = $reason === 'stale' ? 'auth' : $reason;
            $reason = in_array($reason, ['auth', 'config', 'rate_limit'], true) ? $reason : 'unavailable';
            throw new AIFailure($reason, $reason === 'unavailable');
        }
        unset($reply['ok']);
        return $reply;
    }

    /** Explicit allowlist for the fields that can leave the authenticated AJAX handler. */
    private static function status(#[\SensitiveParameter] array $reply): array
    {
        $state = $reply['state'] ?? '';
        if (in_array($state, ['pending', 'disconnected', 'reauth'], true)) {
            return ['state' => $state] + self::EMPTY_PANEL;
        }
        if ($state !== 'connected' || !is_string($reply['profile'] ?? null)
            || !preg_match(self::ID, $reply['profile']) || !is_string($reply['label'] ?? null)
            || !preg_match('/\AChatGPT(?: · [A-Za-z0-9]\*{3}@[A-Za-z0-9]\*{3})?\z/u', $reply['label'])
            || !is_array($reply['models'] ?? null) || !$reply['models'] || count($reply['models']) > 100) {
            throw new AIFailure('unavailable', false);
        }
        foreach ($reply['models'] as $model => $label) {
            if (!is_string($model) || !preg_match(self::MODEL, $model) || $model !== $label) {
                throw new AIFailure('config', false);
            }
        }
        $status = array_intersect_key($reply, ['state' => ''] + self::EMPTY_PANEL);
        if (($reply['imageBlocked'] ?? false) === true) {
            $status['imageBlocked'] = true;
        }
        return $status;
    }

    public static function panel(): array
    {
        if (!self::allowed(true)) {
            return ['state' => 'hidden'] + self::EMPTY_PANEL;
        }
        try {
            return self::status(self::request(['op' => 'status']));
        } catch (Throwable) {
            return ['state' => 'offline'] + self::EMPTY_PANEL;
        }
    }

    public static function busy(): bool
    {
        try {
            return (self::request(['op' => 'status'])['busy'] ?? false) === true;
        } catch (Throwable) {
            // The normal authorization check will refuse an unreachable connection.
            return false;
        }
    }

    public static function ready(string $profile, string $model, bool $owner = false, bool $images = false): bool
    {
        if (!preg_match(self::ID, $profile) || !preg_match(self::MODEL, $model) || !self::allowed($owner)) {
            return false;
        }
        try {
            $account = self::status(self::request(['op' => 'status']));
            return $account['state'] === 'connected' && hash_equals($profile, $account['profile'])
                && (!$images || empty($account['imageBlocked']))
                && isset($account['models'][$model]);
        } catch (Throwable) {
            return false;
        }
    }

    public static function admin(): never
    {
        nocache_headers();
        if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST' || !is_ssl() || !self::allowed(true)
            || !is_string($_POST['nonce'] ?? null) || !wp_verify_nonce($_POST['nonce'], 'azmk_codex')
            || !($session = wp_get_session_token())) {
            wp_send_json_error(['message' => 'Logga in som kontoägare och ladda om inställningarna.'], 403);
        }
        try {
            $op = $_POST['op'] ?? '';
            $visitor = substr(hash_hmac('sha256', 'azmk-codex/' . $session, wp_salt('nonce')), 0, 32);
            $result = match ($op) {
                'start' => self::begin($visitor),
                'poll', 'cancel' => self::progress($op, $visitor, $_POST['flow'] ?? ''),
                'disconnect', 'refresh' => self::account($op, $_POST['profile'] ?? ''),
                default => throw new AIFailure('config', false),
            };
        } catch (Throwable $e) {
            $message = match ($e->getMessage()) {
                'stale' => 'Anslutningen har ändrats eller gått ut. Ladda om sidan för att kontrollera kontot.',
                'busy' => 'Ett jobb eller en annan inloggning pågår. Försök igen lite senare.',
                'rate_limit' => 'För många försök. Vänta en stund innan du försöker igen.',
                'auth' => 'Kontrollera att enhetsinloggning är tillåten i ChatGPT och logga in igen.',
                'config' => 'Kontrollera att ditt konto har tillgång till Codex och modeller med bildstöd.',
                default => 'Kunde inte bekräfta anslutningen. Ladda om sidan och kontrollera status innan du försöker igen.',
            };
            wp_send_json_error(['message' => $message], 422);
        }
        wp_send_json_success($result);
    }

    private static function begin(string $visitor): array
    {
        if (defined('AZOM_MEKEDE_KILL') && AZOM_MEKEDE_KILL) {
            throw new AIFailure('config', false);
        }
        $reply = self::request(['op' => 'start', 'visitor' => $visitor]);
        if (($reply['state'] ?? '') !== 'pending' || ($reply['url'] ?? '') !== self::URL
            || !preg_match(self::ID, $reply['flow'] ?? '')
            || !preg_match('/\A[A-Z0-9]{3,8}-[A-Z0-9]{3,8}\z/', $reply['code'] ?? '')
            || !is_int($reply['ttl'] ?? null) || $reply['ttl'] < 1 || $reply['ttl'] > 900) {
            throw new AIFailure('unavailable', false);
        }
        return array_intersect_key($reply, array_flip(['state', 'url', 'flow', 'code', 'ttl']));
    }

    private static function progress(string $op, string $visitor, string $flow): array
    {
        if (!preg_match(self::ID, $flow)) {
            throw new \RuntimeException('stale');
        }
        return self::status(self::request(compact('op', 'visitor', 'flow')));
    }

    private static function account(string $op, string $profile): array
    {
        if (!preg_match(self::ID, $profile)) {
            throw new \RuntimeException('stale');
        }
        $result = self::status(self::request(compact('op', 'profile')));
        if ($result['state'] !== 'connected') {
            $result += Store::lock('budget', static function () use ($profile): array {
                Settings::refresh();
                $before = Settings::get();
                if (($before['text_auth'] !== 'codex' && $before['image_auth'] !== 'codex')
                    || $before['codex_profile'] !== $profile) {
                    return [];
                }
                $previous = Settings::snapshot($before);
                $next = ['ai' => false, 'auto' => false, 'codex_profile' => '', 'codex_model' => ''] + $before;
                if ($before['image_auth'] === 'codex') {
                    $next['generate'] = false;
                }
                update_option('azmk_settings', $next, false);
                Settings::refresh();
                if (Settings::get() !== $next) {
                    throw new AIFailure('unavailable', false);
                }
                $snapshot = Settings::snapshot(Settings::get());
                return ['aiDisabled' => true, 'previousSnapshot' => $previous, 'snapshot' => $snapshot,
                    'nonce' => wp_create_nonce(Admin::nonce('settings', 0, 0, $snapshot))];
            }, 2);
        }
        return $result;
    }

    /** The matching server contract is generated from this exact prompt and schema at installation. */
    public static function contract(array $draft): array
    {
        $body = ['instructions' => $draft['instructions'], 'schema' => $draft['text']['format']['schema']];
        return $body + ['digest' => hash('sha256', json_encode($body,
            JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR))];
    }

    /** One original only. The broker owns the fixed instruction and accepts no paths or prompts. */
    public static function image(#[\SensitiveParameter] string $original, #[\SensitiveParameter] array $config,
        ?string $ticket = null): array
    {
        $profile = $config['codex_profile'] ?? '';
        $model = $config['codex_model'] ?? '';
        if (($config['ai'] ?? false) !== true || !AI::usesCodexImage($config) || Settings::paused()
            || ($ticket !== null && !preg_match(self::ID, $ticket))
            || !is_string($profile) || !is_string($model) || !self::ready($profile, $model, false, true)) {
            throw new AIFailure('config', false);
        }
        AI::checkMemory([$original]);
        try {
            $result = self::request($ticket === null ? [
                'op' => 'image', 'profile' => $profile, 'model' => $model,
                'image' => AI::reference($original),
            ] : [
                'op' => 'image_result', 'profile' => $profile, 'model' => $model, 'ticket' => $ticket,
            ]);
            if (is_string($result['pending'] ?? null) && preg_match(self::ID, $result['pending'])
                && ($ticket === null || hash_equals($ticket, $result['pending'])) && !isset($result['png'])) {
                return ['pending' => $result['pending']];
            }
            if ($ticket === null || isset($result['pending']) || !is_string($result['png'] ?? null)) {
                throw new AIFailure('unavailable');
            }
            return ['bytes' => AI::squarePng($result['png'], 512, 2048),
                'route' => 'codex/' . AI::CODEX_IMAGE_MODEL, 'cost_micros' => 0];
        } catch (AIFailure $e) {
            throw $e;
        } catch (Throwable) {
            throw new AIFailure('unavailable');
        }
    }

    public static function copy(array $source, string $series, array $references, #[\SensitiveParameter] array $config): array
    {
        $profile = $config['codex_profile'] ?? '';
        $model = $config['codex_model'] ?? '';
        if (($config['ai'] ?? false) !== true || ($config['text_auth'] ?? '') !== 'codex' || Settings::paused()
            || count($references) > AI::MAX_REFERENCES || !array_is_list($references)
            || !is_string($profile) || !is_string($model) || !self::ready($profile, $model)) {
            throw new AIFailure('config', false);
        }
        $draft = new AICopy($source, $series, count($references));
        $input = $draft->request();
        if (strlen(Store::json($input)) > AI::MAX_COPY_BYTES) {
            throw new AIFailure('config', false);
        }
        AI::checkMemory($references);
        try {
            $result = self::request([
                'op' => 'copy', 'profile' => $profile, 'model' => $model,
                'contract' => self::contract($input)['digest'], 'text' => $input['input'][0]['content'][0]['text'],
                'images' => array_map([AI::class, 'reference'], $references),
            ]);
            if (!is_array($result['copy'] ?? null)) {
                throw new AIFailure('unavailable');
            }
            return $draft->validate($result['copy']) + ['route' => 'codex/' . $model, 'cost_micros' => 0];
        } catch (AIFailure $e) {
            throw $e;
        } catch (Throwable) {
            throw new AIFailure('unavailable');
        }
    }
}
