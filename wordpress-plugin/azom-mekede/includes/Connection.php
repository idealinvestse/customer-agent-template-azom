<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

/** One self-hosted site. Only the server rotates the imported session. Never send tokens to wp-admin. */
final class Connection
{
    private const VAULT = 'azmk_chat_accounts';
    private const HOST = 'azmk_chat_host';
    private const MAX_ACCOUNTS = 8;

    public static function requireAdmin(): void
    {
        if (!get_current_user_id() || !current_user_can('manage_options') || !current_user_can('manage_woocommerce')) {
            throw new RuntimeException('Anslutningen kräver en administratör med rätt att hantera WooCommerce.');
        }
    }

    /** The server host is distinct from the workstation that performs the OAuth browser flow. */
    public static function host(): string
    {
        $host = get_option(self::HOST, '');
        if (!$host) {
            add_option(self::HOST, 'urn:uuid:' . wp_generate_uuid4(), '', false);
            wp_cache_delete(self::HOST, 'options');
            $host = get_option(self::HOST, '');
        }
        if (!is_string($host) || !preg_match('/^urn:uuid:[a-f0-9-]{36}$/D', $host)) {
            throw new RuntimeException('Kunde inte kontrollera serverns identitet.');
        }
        return $host;
    }

    private static function key(string $purpose): string
    {
        if (!function_exists('sodium_crypto_secretbox')) {
            throw new RuntimeException('Anslutningen kräver Sodium på servern.');
        }
        return hash_hmac('sha256', 'azmk/oauth-v1/' . get_current_blog_id() . '/' . home_url('/') . '/' . $purpose,
            wp_salt('secure_auth'), true);
    }

    public static function protect(#[\SensitiveParameter] array $data, string $purpose): string
    {
        $key = self::key($purpose);
        $nonce = random_bytes(SODIUM_CRYPTO_SECRETBOX_NONCEBYTES);
        return base64_encode($nonce . sodium_crypto_secretbox(Store::json($data), $nonce, $key));
    }

    public static function open(#[\SensitiveParameter] string $data, string $purpose): array
    {
        $key = self::key($purpose);
        $bytes = base64_decode($data, true);
        $size = SODIUM_CRYPTO_SECRETBOX_NONCEBYTES;
        $plain = $bytes && strlen($bytes) > $size
            ? sodium_crypto_secretbox_open(substr($bytes, $size), substr($bytes, 0, $size), $key) : false;
        if ($plain === false) {
            throw new RuntimeException('Kunde inte läsa den skyddade anslutningen. Anslut kontot på nytt.');
        }
        return Store::unpack($plain);
    }

    private static function read(): array
    {
        wp_cache_delete(self::VAULT, 'options');
        wp_cache_delete('notoptions', 'options');
        $rows = get_option(self::VAULT, []);
        if (!is_array($rows)) {
            throw new RuntimeException('Anslutningarna behöver kontrolleras.');
        }
        return $rows;
    }

    private static function write(#[\SensitiveParameter] array $rows): void
    {
        update_option(self::VAULT, $rows, false);
        if (self::read() !== $rows) {
            throw new RuntimeException('Anslutningen kunde inte sparas. Stäng av AI och anslut på nytt.');
        }
    }

    /** Labels, status and model names only, scoped to the logged-in owner. */
    public static function profiles(): array
    {
        self::requireAdmin();
        $result = [];
        foreach (self::read() as $id => $row) {
            if ($row['owner'] === get_current_user_id()) {
                $result[$id] = [
                    'label' => $row['label'], 'connected' => !empty($row['sealed']) && empty($row['expired']),
                    'expired' => !empty($row['expired']), 'models' => $row['models'], 'updated' => $row['updated'],
                ];
            }
        }
        return $result;
    }

    /** Used only to bind an administrator's returning sign-in, never as a public profile. */
    public static function registration(string $id): array
    {
        self::requireAdmin();
        $rows = self::read();
        $active = array_filter($rows, static fn($row) => $row['owner'] === get_current_user_id() && !empty($row['sealed']));
        if (!isset($active[$id]) && count($active) >= self::MAX_ACCOUNTS) {
            throw new RuntimeException('Du har åtta aktiva konton. Koppla från ett innan du ansluter ett till.');
        }
        if ($id === '') {
            return ['client_id' => '', 'subject_hash' => '', 'revision' => ''];
        }
        if (!isset($rows[$id]) || $rows[$id]['owner'] !== get_current_user_id()) {
            throw new RuntimeException('Välj en av dina befintliga anslutningar.');
        }
        return array_intersect_key($rows[$id], array_flip(['client_id', 'subject_hash', 'revision']));
    }

    public static function connect(string $id, string $revision, #[\SensitiveParameter] array $session, array $models): string
    {
        self::requireAdmin();
        return Store::lock('budget', static fn() => Store::lock('chatgpt', static function () use ($id, $revision, $session, $models): string {
            $rows = self::read();
            $binding = self::registration($id);
            if ($binding['revision'] !== $revision || !$models || ($id !== '' &&
                (!hash_equals($binding['client_id'], $session['client_id'])
                    || !hash_equals($binding['subject_hash'], $session['subject_hash'])))) {
                throw new RuntimeException('Registreringen har ändrats eller saknar modeller. Börja om med rätt konto.');
            }
            foreach ($rows as $ref => $row) {
                if ($ref !== $id && $row['client_id'] === $session['client_id']) {
                    throw new RuntimeException('Det här kontot är redan registrerat. Välj Återanslut på rätt rad.');
                }
            }
            $id = $id ?: bin2hex(random_bytes(12));
            Settings::refresh();
            $current = Settings::get();
            if ($current['text_auth'] === 'chatgpt' && $current['chat_profile'] === $id && $current['ai']) {
                update_option('azmk_settings', ['ai' => false, 'auto' => false] + $current, false);
                if (Settings::get()['ai']) {
                    throw new RuntimeException('Stäng av AI innan du ansluter det valda kontot på nytt.');
                }
            }
            $rows[$id] = [
                'client_id' => $session['client_id'], 'subject_hash' => $session['subject_hash'],
                'label' => $session['label'], 'owner' => get_current_user_id(), 'models' => $models,
                'updated' => time(), 'expired' => false, 'revision' => bin2hex(random_bytes(12)),
                'sealed' => self::protect($session, 'session/' . $id),
            ];
            self::write($rows);
            Store::event('chat_connected', 'ChatGPT-konto anslutet. Inga modelljobb startades.');
            return $id;
        }, 4), 4);
    }

    public static function ready(string $id, string $model, bool $owner = false): bool
    {
        $row = self::read()[$id] ?? [];
        return !empty($row['sealed']) && empty($row['expired']) && isset($row['models'][$model])
            && user_can($row['owner'], 'manage_options') && user_can($row['owner'], 'manage_woocommerce')
            && (!$owner || $row['owner'] === get_current_user_id());
    }

    /** Called under the account lock. A lost refresh response must never replay a potentially rotated token. */
    private static function session(string $id, array &$rows): array
    {
        $row = $rows[$id] ?? [];
        if (empty($row['sealed']) || !empty($row['expired'])) {
            throw new AIFailure('auth', false);
        }
        $session = self::open($row['sealed'], 'session/' . $id);
        $now = time();
        if ($session['expires_at'] > $now + 180 || ($session['expires_at'] > $now + 30 && $session['earliest_refresh_at'] > $now)) {
            return $session;
        }
        if ($session['earliest_refresh_at'] > $now) {
            throw new AIFailure('rate_limit', false);
        }
        if (($row['retry_after'] ?? 0) > $now) {
            throw new AIFailure('rate_limit', false);
        }
        // Persist uncertainty before rotating. A terminated process cannot silently repeat this grant.
        $rows[$id]['expired'] = true;
        self::write($rows);
        try {
            $renewed = Identity::refresh($session);
            $rows[$id]['sealed'] = self::protect($renewed, 'session/' . $id);
            $rows[$id]['expired'] = false;
            unset($rows[$id]['retry_after']);
            $rows[$id]['updated'] = time();
            self::write($rows);
        } catch (Throwable $e) {
            if ($e instanceof AIFailure && $e->renewal === 'deferred') {
                $rows[$id]['expired'] = false;
                $rows[$id]['retry_after'] = $now + 90;
                self::write($rows);
                Store::event('chat_deferred', 'Förnyelse av ChatGPT tillfälligt stoppad. Försök igen senare.');
                throw $e;
            }
            if ($e instanceof AIFailure && $e->renewal === 'invalid') {
                $rows[$id]['sealed'] = '';
                $rows[$id]['revision'] = bin2hex(random_bytes(12));
                self::write($rows);
            }
            Store::event('chat_renewal', 'Anslut ChatGPT på nytt. En förnyelse kunde inte verifieras.');
            throw $e instanceof AIFailure ? $e : new AIFailure('auth', false);
        }
        return $renewed;
    }

    /** Get the one selected account's grant just before text inference. No fallback to API keys. */
    public static function access(string $id, string $model): string
    {
        return Store::lock('chatgpt', static function () use ($id, $model): string {
            $rows = self::read();
            if (!isset($rows[$id]['models'][$model])) {
                throw new AIFailure('config', false);
            }
            return self::session($id, $rows)['access_token'];
        }, 3);
    }

    public static function reload(string $id): void
    {
        self::requireAdmin();
        Store::lock('chatgpt', static function () use ($id): void {
            $rows = self::read();
            if (!isset($rows[$id]) || $rows[$id]['owner'] !== get_current_user_id()) {
                throw new RuntimeException('Välj din egen ChatGPT-anslutning.');
            }
            $session = self::session($id, $rows);
            $rows[$id]['models'] = Identity::models($session);
            $rows[$id]['updated'] = time();
            self::write($rows);
        }, 3);
        Store::event('chat_models', 'Modeller hämtade från det anslutna kontot.');
    }

    public static function disconnect(string $id): bool
    {
        self::requireAdmin();
        return Store::lock('budget', static function () use ($id): bool {
            return Store::lock('chatgpt', static function () use ($id): bool {
                $rows = self::read();
                if (!isset($rows[$id]) || $rows[$id]['owner'] !== get_current_user_id()
                    || (empty($rows[$id]['sealed']) && empty($rows[$id]['expired']))) {
                    throw new RuntimeException('Kontrollera att rätt konto är anslutet.');
                }
                Settings::refresh();
                $current = Settings::get();
                if ($current['text_auth'] === 'chatgpt' && $current['chat_profile'] === $id) {
                    update_option('azmk_settings', ['ai' => false, 'auto' => false, 'generate' => false,
                        'chat_model' => '', 'chat_profile' => ''] + $current, false);
                }
                $old = $rows[$id]['sealed'];
                $rows[$id]['sealed'] = '';
                $rows[$id]['expired'] = false;
                $rows[$id]['models'] = [];
                $rows[$id]['revision'] = bin2hex(random_bytes(12));
                $rows[$id]['updated'] = time();
                self::write($rows);
                try {
                    $done = $old === '' || Identity::revoke(self::open($old, 'session/' . $id));
                } catch (Throwable) {
                    $done = false;
                }
                Store::event('chat_logout', $done ? 'ChatGPT frånkopplat.' : 'Lokalt utloggad. Kontrollera åtkomsten i ChatGPT.');
                return $done;
            }, 3);
        }, 3);
    }
}
