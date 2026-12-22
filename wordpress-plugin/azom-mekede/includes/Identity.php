<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

/** Stateless SIWC boundary. The account store owns pairing attempts, locking and atomic replacement. */
final class Identity
{
    private const ISSUER = 'https://auth.openai.com';
    private const DISCOVERY = self::ISSUER . '/.well-known/openid-configuration';
    private const KEYS = self::ISSUER . '/.well-known/jwks.json';
    private const TOKEN = self::ISSUER . '/api/accounts/oauth/token';
    private const REVOKE = self::ISSUER . '/api/accounts/oauth/revoke';
    private const RESOURCE = 'https://api.openai.com/v1';
    private const MODELS = self::RESOURCE . '/models';
    private const SCOPES = ['openid', 'offline_access', 'resource.invoke', 'chatgpt.tokens.use.direct'];

    public static function accept(
        #[\SensitiveParameter] array $packet,
        #[\SensitiveParameter] string $nonce,
        #[\SensitiveParameter] string $issued,
        #[\SensitiveParameter] string $subjectHash = ''
    ): array {
        $client = self::client($packet);
        if (!preg_match('/\A[0-9a-f]{64}\z/i', $nonce) || !is_string($packet['nonce'] ?? null)
            || !hash_equals($nonce, $packet['nonce']) || ($issued !== '' && !hash_equals($issued, $client))) {
            throw new AIFailure('auth', false);
        }
        $tokens = self::tokens($packet);
        $id = self::token($packet['id_token'] ?? null);
        $claims = self::verify($id, $client, $tokens['access_token'], $nonce, $subjectHash);
        // The helper may have completed the exchange minutes before the administrator checks the handoff.
        $tokens['expires_at'] = min($tokens['expires_at'], $claims['iat'] + $packet['expires_in']);
        if ($tokens['expires_at'] <= time()) {
            throw new AIFailure('auth', false);
        }
        return [
            'client_id' => $client,
            'subject_hash' => hash('sha256', $claims['sub']),
            'label' => self::label($claims, $client),
            'id_token' => $id,
        ] + $tokens;
    }

    /** A refresh token is single use. Never retry this POST, even on transport failure. */
    public static function refresh(#[\SensitiveParameter] array $session): array
    {
        $client = self::client($session);
        $old = self::token($session['refresh_token'] ?? null);
        $id = self::token($session['id_token'] ?? null);
        $subject = $session['subject_hash'] ?? null;
        $label = $session['label'] ?? null;
        $earliest = $session['earliest_refresh_at'] ?? 0;
        if (!is_string($subject) || !preg_match('/\A[a-f0-9]{64}\z/', $subject) || !is_string($label)
            || !is_int($earliest) || $earliest < 0) {
            throw new AIFailure('auth', false);
        }
        if ($earliest > time()) {
            throw new AIFailure('rate_limit', false);
        }
        $scope = self::scope($session['scope'] ?? null);
        $response = self::request(self::TOKEN, [
            'grant_type' => 'refresh_token', 'client_id' => $client,
            'refresh_token' => $old, 'resource' => self::RESOURCE,
        ]);
        $tokens = self::tokens($response + ['scope' => $scope]);
        if (hash_equals($old, $tokens['refresh_token'])
            || (array_key_exists('client_id', $response) && $response['client_id'] !== $client)) {
            throw new AIFailure('auth', false);
        }
        if (array_key_exists('id_token', $response)) {
            // OIDC refresh can omit nonce. If repeated it belongs to the original authorization.
            $nonce = self::claims(explode('.', $id, 3)[1] ?? '')['nonce'] ?? '';
            if (!is_string($nonce)) {
                throw new AIFailure('auth', false);
            }
            $id = self::token($response['id_token']);
            self::verify($id, $client, $tokens['access_token'], $nonce, $subject, true);
        }
        return [
            'client_id' => $client, 'subject_hash' => $subject, 'label' => $label, 'id_token' => $id,
        ] + $tokens;
    }

    /** False means remote revocation was unconfirmed. Always clear the local session on sign-out. */
    public static function revoke(#[\SensitiveParameter] array $session): bool
    {
        for ($attempt = 0; $attempt < 2; ++$attempt) {
            try {
                $form = [
                    'token' => self::token($session['refresh_token'] ?? null),
                    'token_type_hint' => 'refresh_token', 'client_id' => self::client($session),
                ];
                $metadata = self::discovery();
                if (($metadata['revocation_endpoint'] ?? null) !== self::REVOKE) {
                    return false;
                }
                self::request(self::REVOKE, $form);
                return true;
            } catch (AIFailure $failure) {
                if ($attempt || $failure->getMessage() !== 'unavailable') {
                    return false;
                }
                usleep(150000);
            }
        }
        return false;
    }

    /** The account's picker uses the service's order. Ignore hidden, duplicated or unsafe entries. */
    public static function models(#[\SensitiveParameter] array $session): array
    {
        self::client($session);
        self::scope($session['scope'] ?? null);
        $access = self::bearer($session['access_token'] ?? null);
        if (!is_int($session['expires_at'] ?? null) || $session['expires_at'] <= time()) {
            throw new AIFailure('auth', false);
        }
        $rows = self::request(self::MODELS, [], $access)['models'] ?? null;
        if (!is_array($rows) || !array_is_list($rows)) {
            throw new AIFailure('unavailable', false);
        }
        $models = [];
        foreach ($rows as $row) {
            $slug = $row['slug'] ?? null;
            $name = $row['display_name'] ?? null;
            if (($row['visibility'] ?? '') === 'list' && is_string($slug) && is_string($name)
                && preg_match('/\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z/', $slug)
                && preg_match('~\A[\p{L}\p{N}][\p{L}\p{N} ._()+/-]{0,95}\z~u', $name)
                && !self::reflectsCredential($slug . ' ' . $name, $session)) {
                $models[$slug] ??= $name;
                if (count($models) >= 100) {
                    break;
                }
            }
        }
        return $models;
    }

    private static function reflectsCredential(#[\SensitiveParameter] string $text, #[\SensitiveParameter] array $session): bool
    {
        foreach (['access_token', 'refresh_token', 'id_token', 'client_id', 'subject_hash'] as $field) {
            $secret = $session[$field] ?? '';
            if (is_string($secret) && $secret !== '' && str_contains($text, $secret)) {
                return true;
            }
        }
        return (bool) preg_match('/\bsk-/i', $text);
    }

    private static function client(#[\SensitiveParameter] array $packet): string
    {
        $id = $packet['client_id'] ?? null;
        if (!is_string($id) || !preg_match('/\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\z/', $id)
            || $id === 'dynamic_agent_client') {
            throw new AIFailure('auth', false);
        }
        return $id;
    }

    private static function token(#[\SensitiveParameter] mixed $value): string
    {
        if (!is_string($value) || strlen($value) > 32768 || !preg_match('/\A[!-~]+\z/', $value)
            || strncasecmp($value, 'sk-', 3) === 0) {
            throw new AIFailure('auth', false);
        }
        return $value;
    }

    private static function bearer(#[\SensitiveParameter] mixed $value): string
    {
        $access = self::token($value);
        if (!preg_match('#\A[A-Za-z0-9._~+/-]{8,}={0,2}\z#', $access)) {
            throw new AIFailure('auth', false);
        }
        return $access;
    }

    private static function scope(#[\SensitiveParameter] mixed $value): string
    {
        if (!is_string($value) || strlen($value) > 2048 || !preg_match('/\A[A-Za-z0-9_.: -]+\z/', $value)
            || array_diff(self::SCOPES, explode(' ', $value))) {
            throw new AIFailure('auth', false);
        }
        return trim($value);
    }

    private static function tokens(#[\SensitiveParameter] array $response): array
    {
        $now = time();
        $lifetime = $response['expires_in'] ?? null;
        $earliest = $response['earliest_refresh_at'] ?? 0;
        if (!is_string($response['token_type'] ?? null) || strcasecmp($response['token_type'], 'Bearer') !== 0
            || !is_int($lifetime) || $lifetime < 1 || $lifetime > 86400 || !is_int($earliest) || $earliest < 0) {
            throw new AIFailure('auth', false);
        }
        // SIWC uses Unix seconds. Also accept a short relative delay from a pairing helper.
        if ($earliest > 0 && $earliest <= 86400) {
            $earliest += $now;
        }
        if ($earliest > $now + $lifetime) {
            throw new AIFailure('auth', false);
        }
        return [
            'access_token' => self::bearer($response['access_token'] ?? null),
            'refresh_token' => self::token($response['refresh_token'] ?? null),
            'scope' => self::scope($response['scope'] ?? null),
            'expires_at' => $now + $lifetime, 'earliest_refresh_at' => $earliest,
        ];
    }

    private static function label(#[\SensitiveParameter] array $claims, #[\SensitiveParameter] string $client): string
    {
        $email = $claims['email'] ?? null;
        $label = 'ChatGPT';
        if (is_string($email) && ($claims['email_verified'] ?? true) === true
            && filter_var($email, FILTER_VALIDATE_EMAIL) && preg_match('/^([a-z0-9])[^@]*@([a-z0-9])/i', $email, $m)) {
            $label = $m[1] . '•••@' . $m[2] . '•••';
        }
        return $label . ' · ' . substr(hash('sha256', $client), 0, 8);
    }

    private static function verify(
        #[\SensitiveParameter] string $id,
        #[\SensitiveParameter] string $client,
        #[\SensitiveParameter] string $access,
        #[\SensitiveParameter] string $nonce,
        #[\SensitiveParameter] string $subject,
        bool $refresh = false
    ): array {
        if (!function_exists('openssl_verify') || !function_exists('openssl_pkey_get_public')) {
            throw new AIFailure('config', false);
        }
        $parts = explode('.', $id, 4);
        if (count($parts) !== 3) {
            throw new AIFailure('auth', false);
        }
        $header = self::claims($parts[0]);
        $claims = self::claims($parts[1]);
        $signature = self::decode($parts[2]);
        $kid = $header['kid'] ?? null;
        if (($header['alg'] ?? null) !== 'RS256' || !is_string($kid) || !preg_match('/\A[!-~]{1,256}\z/', $kid)
            || array_intersect(['jku', 'jwk', 'x5u', 'crit', 'b64'], array_keys($header))) {
            throw new AIFailure('auth', false);
        }
        $key = self::publicKey($kid);
        if (@openssl_verify($parts[0] . '.' . $parts[1], $signature, $key, OPENSSL_ALGO_SHA256) !== 1) {
            throw new AIFailure('auth', false);
        }
        $now = time();
        $aud = $claims['aud'] ?? null;
        $aud = is_string($aud) ? [$aud] : $aud;
        $sub = $claims['sub'] ?? null;
        $iat = $claims['iat'] ?? null;
        $exp = $claims['exp'] ?? null;
        $nbf = array_key_exists('nbf', $claims) ? $claims['nbf'] : 0;
        if (($claims['iss'] ?? null) !== self::ISSUER
            || !is_array($aud) || !array_is_list($aud) || !in_array($client, $aud, true)
            || count(array_filter($aud, 'is_string')) !== count($aud)
            || ((count($aud) > 1 || array_key_exists('azp', $claims)) && ($claims['azp'] ?? null) !== $client)
            || !is_int($exp) || $exp <= $now || !is_int($iat) || $iat <= 0 || $iat > $now + 60 || $iat >= $exp
            || !is_int($nbf) || $nbf < 0 || $nbf > $now + 60 || $nbf >= $exp
            || !is_string($sub) || !preg_match('/\A[!-~]{1,255}\z/', $sub)
            || ($subject !== '' && !hash_equals($subject, hash('sha256', $sub)))) {
            throw new AIFailure('auth', false);
        }
        if ((!$refresh || array_key_exists('nonce', $claims)) && ($nonce === '' || !is_string($claims['nonce'] ?? null)
            || !hash_equals($nonce, $claims['nonce']))) {
            throw new AIFailure('auth', false);
        }
        if (array_key_exists('at_hash', $claims) && (!is_string($claims['at_hash'])
            || !hash_equals(self::encode(substr(hash('sha256', $access, true), 0, 16)), $claims['at_hash']))) {
            throw new AIFailure('auth', false);
        }
        return $claims;
    }

    private static function discovery(): array
    {
        $metadata = self::request(self::DISCOVERY);
        $algorithms = $metadata['id_token_signing_alg_values_supported'] ?? ['RS256'];
        if (($metadata['issuer'] ?? null) !== self::ISSUER || ($metadata['jwks_uri'] ?? null) !== self::KEYS
            || !is_array($algorithms) || !in_array('RS256', $algorithms, true)) {
            throw new AIFailure('config', false);
        }
        return $metadata;
    }

    /** Accept exactly one matching RSA signing key from fresh OpenAI metadata, never a JWT-supplied URL. */
    private static function publicKey(#[\SensitiveParameter] string $kid): \OpenSSLAsymmetricKey
    {
        self::discovery();
        $keys = self::request(self::KEYS)['keys'] ?? null;
        if (!is_array($keys) || !array_is_list($keys)) {
            throw new AIFailure('unavailable', false);
        }
        $matches = array_values(array_filter($keys, static fn($key) => ($key['kid'] ?? null) === $kid));
        $key = $matches[0] ?? [];
        if (count($matches) !== 1 || ($key['kty'] ?? null) !== 'RSA' || ($key['use'] ?? 'sig') !== 'sig'
            || ($key['alg'] ?? 'RS256') !== 'RS256' || !is_string($key['n'] ?? null) || !is_string($key['e'] ?? null)
            || (isset($key['key_ops']) && (!is_array($key['key_ops']) || !in_array('verify', $key['key_ops'], true)))) {
            throw new AIFailure('auth', false);
        }
        $n = self::decode($key['n']);
        $e = self::decode($key['e']);
        if (strlen($n) < 256 || strlen($n) > 1024 || $n[0] === "\0" || (strlen($n) === 256 && ord($n[0]) < 128)
            || strlen($e) > 4 || $e[0] === "\0" || $e === "\1" || !(ord($e[-1]) & 1)) {
            throw new AIFailure('auth', false);
        }
        // Encode the JWK's two unsigned integers as an RSA SubjectPublicKeyInfo for OpenSSL.
        $rsa = self::der(0x30, self::der(2, $n) . self::der(2, $e));
        $spki = self::der(0x30, hex2bin('300d06092a864886f70d0101010500') . self::der(3, "\0" . $rsa));
        $public = @openssl_pkey_get_public("-----BEGIN PUBLIC KEY-----\n"
            . chunk_split(base64_encode($spki), 64, "\n") . "-----END PUBLIC KEY-----\n");
        return $public ?: throw new AIFailure('auth', false);
    }

    private static function der(int $tag, string $value): string
    {
        if ($tag === 2 && ord($value[0]) >= 128) {
            $value = "\0" . $value;
        }
        $size = strlen($value);
        $length = $size < 128 ? chr($size) : ($size < 256 ? "\x81" . chr($size) : "\x82" . pack('n', $size));
        return chr($tag) . $length . $value;
    }

    private static function claims(#[\SensitiveParameter] string $encoded): array
    {
        $claims = json_decode(self::decode($encoded), true, 16);
        return is_array($claims) && !array_is_list($claims) ? $claims : throw new AIFailure('auth', false);
    }

    private static function encode(#[\SensitiveParameter] string $bytes): string
    {
        return rtrim(strtr(base64_encode($bytes), '+/', '-_'), '=');
    }

    private static function decode(#[\SensitiveParameter] string $encoded): string
    {
        $bytes = base64_decode(strtr($encoded, '-_', '+/'), true);
        if ($bytes === false || $bytes === '' || self::encode($bytes) !== $encoded) {
            throw new AIFailure('auth', false);
        }
        return $bytes;
    }

    private static function request(
        string $url,
        #[\SensitiveParameter] array $form = [],
        #[\SensitiveParameter] string $access = ''
    ): array {
        if ((defined('AZOM_MEKEDE_KILL') && AZOM_MEKEDE_KILL)
            || !in_array($url, [self::DISCOVERY, self::KEYS, self::TOKEN, self::REVOKE, self::MODELS], true)
            || (bool) $form !== in_array($url, [self::TOKEN, self::REVOKE], true)
            || ($access !== '') !== ($url === self::MODELS)) {
            throw new AIFailure('config', false, $url === self::TOKEN ? 'deferred' : '');
        }
        $max = $url === self::MODELS ? 1048576 : 131072;
        $args = [
            'timeout' => in_array($url, [self::DISCOVERY, self::REVOKE], true) ? 3 : 8,
            'redirection' => 0, 'sslverify' => true, 'reject_unsafe_urls' => true,
            'limit_response_size' => $max + 1, 'decompress' => false, 'user-agent' => 'Azom-Mekede',
            'headers' => ['Accept' => 'application/json', 'Accept-Encoding' => 'identity'],
        ];
        if ($form) {
            $args['headers']['Content-Type'] = 'application/x-www-form-urlencoded';
            $args['body'] = http_build_query($form, '', '&', PHP_QUERY_RFC3986);
        }
        if ($access !== '') {
            $args['headers']['Authorization'] = 'Bearer ' . $access;
        }
        try {
            $result = $form ? wp_safe_remote_post($url, $args) : wp_safe_remote_get($url, $args);
            $status = (int) wp_remote_retrieve_response_code($result);
            $raw = $status === 200 ? wp_remote_retrieve_body($result) : '';
        } catch (\Throwable) {
            throw new AIFailure('unavailable', false);
        }
        if ($status !== 200) {
            $renewal = '';
            // Only a definitive refusal from the token endpoint permits reusing the old grant.
            // A 429 from a later signature check can arrive after the refresh token has rotated.
            if ($url === self::TOKEN && $status === 429) {
                $renewal = 'deferred';
            } elseif ($url === self::TOKEN && in_array($status, [400, 401, 403], true)) {
                $error = json_decode((string) wp_remote_retrieve_body($result), true, 8)['error'] ?? null;
                $code = is_array($error) ? ($error['code'] ?? null) : $error;
                if (in_array($code, ['invalid_grant', 'invalid_refresh_token', 'token_expired',
                    'refresh_token_expired', 'refresh_token_invalidated', 'refresh_token_reused'], true)) {
                    $renewal = 'invalid';
                }
            }
            throw new AIFailure(match ($status) {
                401, 403 => 'auth',
                400 => $url === self::TOKEN ? 'auth' : 'config',
                429 => 'rate_limit',
                default => $status === 0 || $status >= 500 ? 'unavailable' : 'config',
            }, false, $renewal);
        }
        if ($url === self::REVOKE) {
            return $raw === '' ? [] : throw new AIFailure('config', false);
        }
        $value = is_string($raw) && strlen($raw) <= $max ? json_decode($raw, true, 24) : null;
        if (!is_array($value) || array_is_list($value) || isset($value['error'])) {
            throw new AIFailure('unavailable', false);
        }
        return $value;
    }
}
