<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

/**
 * The workstation receives a single-use ticket typed by its operator.
 * No OAuth redirect, provider credential or authorization code travels through the WP browser.
 * The unauthenticated, ticket-bound endpoint can only claim a public key or deposit ciphertext.
 */
final class Pairing
{
    private const TTL = 600;
    private const INVALID = 'Anslutningen har gått ut eller är redan använd. Skapa en ny engångskod.';
    private const MAX = 98304;

    public static function supported(): bool
    {
        return function_exists('sodium_crypto_box_seal_open') && function_exists('openssl_verify')
            && (home_url('/') === 'https://azom.dk/' || (wp_get_environment_type() === 'local'
                && in_array(wp_parse_url(home_url(), PHP_URL_HOST), ['localhost', '127.0.0.1'], true)
                && defined('WP_HTTP_BLOCK_EXTERNAL') && WP_HTTP_BLOCK_EXTERNAL));
    }

    /** Bind confirmation to the exact authenticated browser and administrator that started pairing. */
    private static function owner(): string
    {
        Connection::requireAdmin();
        $session = wp_get_session_token();
        if (!$session || !self::supported()) {
            throw new RuntimeException('Anslut från en inloggad administratörssession på azom.dk med OpenSSL och Sodium.');
        }
        return 'azmk_p_user_' . hash_hmac('sha256', get_current_user_id() . '|' . $session, wp_salt('nonce'));
    }

    private static function save(string $key, #[\SensitiveParameter] array $row): void
    {
        if ($row['expires'] <= time() || !set_transient($key, $row, $row['expires'] - time())) {
            throw new RuntimeException(self::INVALID);
        }
    }

    private static function ticket(#[\SensitiveParameter] string $ticket): string
    {
        if (!preg_match('/\A[a-f0-9]{32}\z/', $ticket)) {
            throw new RuntimeException(self::INVALID);
        }
        return 'azmk_p_' . hash_hmac('sha256', $ticket, wp_salt('nonce'));
    }

    private static function load(string $key): array
    {
        if (!wp_using_ext_object_cache()) {
            wp_cache_delete('_transient_' . $key, 'options');
            wp_cache_delete('_transient_timeout_' . $key, 'options');
        }
        $row = get_transient($key);
        if (!is_array($row) || ($row['expires'] ?? 0) <= time()) {
            throw new RuntimeException(self::INVALID);
        }
        return $row;
    }

    public static function begin(string $account = ''): array
    {
        $owner = self::owner();
        return Store::lock($owner, static function () use ($owner, $account): array {
            Connection::host();
            $binding = Connection::registration($account);
            $previous = get_transient($owner);
            if (is_string($previous) && get_transient($previous)) {
                throw new RuntimeException('Slutför eller avbryt den pågående inloggningen innan du skapar en ny kod.');
            }
            $attempt = bin2hex(random_bytes(16));
            $ticket = bin2hex(random_bytes(16));
            $key = self::ticket($ticket);
            $expires = time() + self::TTL;
            $nonce = bin2hex(random_bytes(32));
            $box = sodium_crypto_box_keypair();
            self::save($key, [
                'stage' => 'new', 'expires' => $expires, 'owner' => $owner, 'nonce' => $nonce, 'attempt' => $attempt,
                'account' => $account, 'binding' => $binding,
                'public_key' => base64_encode(sodium_crypto_box_publickey($box)),
                'keypair' => Connection::protect(['box' => base64_encode($box)], 'pair/' . $key),
            ]);
            if (!set_transient($owner, $key, self::TTL)) {
                delete_transient($key);
                throw new RuntimeException(self::INVALID);
            }
            return ['ticket' => $ticket, 'expires_at' => $expires, 'stage' => 'new', 'attempt' => $attempt];
        });
    }

    public static function exchange(#[\SensitiveParameter] array $request): array
    {
        $key = self::ticket($request['ticket'] ?? '');
        // Do not allocate a row or lock for guesses. A valid ticket is still rechecked inside the lock.
        if (!get_transient($key)) {
            throw new RuntimeException(self::INVALID);
        }
        return Store::lock($key, static function () use ($key, $request): array {
            $row = self::load($key);
            if (($request['step'] ?? '') === 'claim' && $row['stage'] === 'new') {
                $row['stage'] = 'claimed';
                self::save($key, $row);
                return ['public_key' => $row['public_key'], 'nonce' => $row['nonce'],
                    'client_id' => $row['binding']['client_id'], 'expires_at' => $row['expires']];
            }
            if (($request['step'] ?? '') !== 'send' || $row['stage'] !== 'claimed') {
                throw new RuntimeException(self::INVALID);
            }
            $sealed = $request['sealed'] ?? '';
            if (!is_string($sealed) || strlen($sealed) < 128 || strlen($sealed) > 92160 || !base64_decode($sealed, true)) {
                throw new RuntimeException(self::INVALID);
            }
            $row['sealed'] = $sealed;
            $row['stage'] = 'sent';
            self::save($key, $row);
            return ['received' => true];
        });
    }

    /** No logged-out endpoint can exchange a grant, trigger OpenAI traffic, or change the active account. */
    public static function receiver(): never
    {
        nocache_headers();
        try {
            if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST' || !is_ssl() || home_url('/') !== 'https://azom.dk/'
                || !self::supported() || !preg_match('~^application/json(?:\s*;|$)~i', $_SERVER['CONTENT_TYPE'] ?? '')
                || (int) ($_SERVER['CONTENT_LENGTH'] ?? 0) > self::MAX) {
                throw new RuntimeException(self::INVALID);
            }
            $body = file_get_contents('php://input', false, null, 0, self::MAX + 1);
            if (!$body || strlen($body) > self::MAX) {
                throw new RuntimeException(self::INVALID);
            }
            $result = self::exchange(Store::unpack($body));
        } catch (Throwable) {
            wp_send_json_error(['reason' => 'bad_pairing'], 403);
        }
        wp_send_json_success($result);
    }

    /** Validate and fetch models just once, in the owner's session, before displaying the masked account. */
    private static function validate(string $key, #[\SensitiveParameter] array $row): array
    {
        $keypair = Connection::open($row['keypair'], 'pair/' . $key);
        $json = sodium_crypto_box_seal_open(base64_decode($row['sealed'], true), base64_decode($keypair['box'], true));
        if (!$json || strlen($json) > 65536) {
            throw new RuntimeException('Kunde inte verifiera det krypterade svaret. Påbörja en ny anslutning.');
        }
        $session = Identity::accept(Store::unpack($json), $row['nonce'], $row['binding']['client_id'], $row['binding']['subject_hash']);
        try {
            $models = Identity::models($session);
            if (!$models) {
                throw new RuntimeException('Kontot saknar valbara modeller. Kontrollera åtkomsten i ChatGPT.');
            }
            unset($row['keypair'], $row['sealed'], $row['public_key'], $row['nonce']);
            $row['validated'] = Connection::protect($session, 'confirmed/' . $key);
            $row['label'] = $session['label'];
            $row['models'] = $models;
            $row['review'] = bin2hex(random_bytes(16));
            $row['stage'] = 'ready';
            self::save($key, $row);
        } catch (Throwable $failure) {
            if (!Identity::revoke($session)) {
                throw new RuntimeException('Anslutningen kunde inte slutföras. Kontrollera och återkalla åtkomsten i ChatGPT.');
            }
            throw $failure;
        }
        return $row;
    }

    public static function progress(string $step, string $review = '', string $attempt = ''): array
    {
        $owner = self::owner();
        return Store::lock($owner, static fn() => self::advance($owner, $step, $review, $attempt), 1);
    }

    private static function advance(string $owner, string $step, string $review, string $attempt): array
    {
        $key = get_transient($owner);
        if (!is_string($key)) {
            return ['stage' => 'empty'];
        }
        return Store::lock($key, static function () use ($owner, $key, $step, $review, $attempt): array {
            $row = self::load($key);
            if ($row['owner'] !== $owner || get_transient($owner) !== $key
                || (($step !== 'progress' || $attempt !== '') && !hash_equals($row['attempt'], $attempt))) {
                throw new RuntimeException(self::INVALID);
            }
            if ($step === 'cancel') {
                delete_transient($owner);
                delete_transient($key);
                $revoked = $row['stage'] === 'new';
                if ($row['stage'] === 'ready') {
                    try {
                        $revoked = Identity::revoke(Connection::open($row['validated'], 'confirmed/' . $key));
                    } catch (Throwable) {
                        $revoked = false;
                    }
                }
                return ['stage' => 'cancelled', 'revoked' => $revoked];
            }
            if ($step === 'confirm') {
                if ($row['stage'] !== 'ready' || !hash_equals($row['review'], $review)) {
                    throw new RuntimeException(self::INVALID);
                }
                $session = Connection::open($row['validated'], 'confirmed/' . $key);
                $profile = Connection::connect($row['account'], $row['binding']['revision'], $session, $row['models']);
                delete_transient($owner);
                delete_transient($key);
                return ['stage' => 'connected', 'profile' => $profile];
            }
            if ($row['stage'] === 'sent') {
                try {
                    $row = self::validate($key, $row);
                } catch (Throwable $e) {
                    delete_transient($owner);
                    delete_transient($key);
                    throw $e;
                }
            }
            return ['stage' => $row['stage'], 'attempt' => $row['attempt'], 'expires_at' => $row['expires'], 'label' => $row['label'] ?? '',
                'count' => count($row['models'] ?? []), 'review' => $row['review'] ?? ''];
        }, 1);
    }

    public static function admin(): never
    {
        nocache_headers();
        if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST' || !check_ajax_referer('azmk_connect', 'nonce', false)) {
            wp_send_json_error(['message' => 'Ladda om inställningarna och försök igen.'], 403);
        }
        try {
            Connection::requireAdmin();
            $op = sanitize_key((string) ($_POST['step'] ?? ''));
            $id = sanitize_key((string) ($_POST['account'] ?? ''));
            $result = match ($op) {
                'begin' => self::begin($id),
                'progress', 'confirm', 'cancel' => self::progress($op, (string) ($_POST['review'] ?? ''), (string) ($_POST['attempt'] ?? '')),
                'disconnect' => ['stage' => 'disconnected', 'revoked' => Connection::disconnect($id)],
                'reload' => self::renewModels($id),
                default => throw new RuntimeException('Okänd åtgärd för ChatGPT.'),
            };
        } catch (Throwable $e) {
            $message = $e instanceof AIFailure
                ? 'Kunde inte verifiera kontot och modellåtkomsten hos OpenAI. Kontrollera behörigheten i ChatGPT och anslut på nytt.'
                : Worker::message($e);
            wp_send_json_error(['message' => $message], 422);
        }
        wp_send_json_success($result);
    }

    private static function renewModels(string $id): array
    {
        Connection::reload($id);
        return ['stage' => 'updated'];
    }
}
