<?php
declare(strict_types=1);

// Offline SIWC checks. Generate a fresh test signing key in memory and stub all WordPress HTTP.
use Azom\Mekede\AIFailure;
use Azom\Mekede\Identity;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/AI.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Identity.php';
set_error_handler(static function (int $severity, string $message, string $file, int $line): bool {
    if (error_reporting() & $severity) {
        throw new ErrorException($message, 0, $severity, $file, $line);
    }
    return true;
});

const ISSUER = 'https://auth.openai.com';
const DISCOVERY = ISSUER . '/.well-known/openid-configuration';
const KEYS = ISSUER . '/.well-known/jwks.json';
const TOKEN = ISSUER . '/api/accounts/oauth/token';
const REVOKE = ISSUER . '/api/accounts/oauth/revoke';
const MODELS = 'https://api.openai.com/v1/models';

function expectIdentity(bool $ok, string $reason): void
{
    if (!$ok) {
        throw new RuntimeException($reason);
    }
}

function refusedIdentity(callable $fn, string $classification = 'auth', ?int $calls = null): void
{
    $start = count($GLOBALS['requests']);
    try {
        $fn();
        throw new RuntimeException('Unexpected identity success');
    } catch (AIFailure $e) {
        expectIdentity(!$e->billable && !$e->getPrevious() && $e->getMessage() === $classification,
            'Only a non-billable classification may escape the identity boundary');
        expectIdentity($calls === null || count($GLOBALS['requests']) === $start + $calls, 'Unexpected HTTP attempts');
    }
}

function identityHttp(string $method, string $url, array $args): mixed
{
    $GLOBALS['requests'][] = [$method, $url, $args];
    $response = array_shift($GLOBALS['responses'][$url]);
    if ($response instanceof Throwable) {
        throw $response;
    }
    return $response;
}

function wp_safe_remote_get(string $url, array $args): mixed
{
    return identityHttp('GET', $url, $args);
}

function wp_safe_remote_post(string $url, array $args): mixed
{
    return identityHttp('POST', $url, $args);
}

function wp_remote_retrieve_response_code(mixed $response): mixed
{
    return $response['status'] ?? '';
}

function wp_remote_retrieve_body(array $response): string
{
    return $response['body'];
}

function jsonResponse(array $value): array
{
    return ['status' => 200, 'body' => json_encode($value, JSON_THROW_ON_ERROR)];
}

function url64(string $bytes): string
{
    return rtrim(strtr(base64_encode($bytes), '+/', '-_'), '=');
}

function signedToken(array $claims, array $header = []): string
{
    $header += ['alg' => 'RS256', 'kid' => 'offline-1'];
    $message = url64(json_encode($header, JSON_THROW_ON_ERROR)) . '.' . url64(json_encode($claims, JSON_THROW_ON_ERROR));
    expectIdentity(openssl_sign($message, $signature, $GLOBALS['signingKey'], OPENSSL_ALGO_SHA256), 'Sign synthetic ID');
    return $message . '.' . url64($signature);
}

$metadata = ['issuer' => ISSUER, 'jwks_uri' => KEYS, 'revocation_endpoint' => REVOKE, 'token_endpoint' => TOKEN];
if (($argv[1] ?? '') === '--helper-contract') {
    // Send only a public challenge over the test pipe. The synthetic grant is sealed by PyNaCl.
    $keys = sodium_crypto_box_keypair();
    $nonce = bin2hex(random_bytes(32));
    echo json_encode(['nonce' => $nonce, 'client_id' => '', 'expires_at' => time() + 120,
        'public_key' => base64_encode(sodium_crypto_box_publickey($keys))], JSON_THROW_ON_ERROR) . "\n";
    fflush(STDOUT);
    $data = json_decode(stream_get_contents(STDIN, 100000), true, 8, JSON_THROW_ON_ERROR);
    $sealed = base64_decode($data['sealed'], true);
    $clear = sodium_crypto_box_seal_open($sealed, $keys);
    expectIdentity($clear !== false, 'Windows helper packet must be readable by the PHP receiver');
    $packet = json_decode($clear, true, 8, JSON_THROW_ON_ERROR);
    $requests = [];
    $responses = [
        DISCOVERY => [jsonResponse($metadata)],
        KEYS => [jsonResponse(['keys' => [$data['jwk']]])],
    ];
    $session = Identity::accept($packet, $nonce, '');
    expectIdentity($session['subject_hash'] === hash('sha256', 'synthetic')
        && $session['client_id'] === 'oaiapp_offline_registration'
        && $session['access_token'] === 'fixture.access' && $session['refresh_token'] === 'fixture.refresh'
        && array_column($requests, 1) === [DISCOVERY, KEYS], 'Verify the signed synthetic identity and scope');
    $sealed[-1] = chr(ord($sealed[-1]) ^ 1);
    expectIdentity(sodium_crypto_box_seal_open($sealed, $keys) === false, 'Reject tampered helper ciphertext');
    echo "Verified helper contract\n";
    exit(0);
}

$options = ['private_key_bits' => 2048, 'private_key_type' => OPENSSL_KEYTYPE_RSA];
$windowsConfig = dirname(PHP_BINARY) . '/extras/ssl/openssl.cnf';
if (PHP_OS_FAMILY === 'Windows' && is_file($windowsConfig)) {
    $options['config'] = $windowsConfig;
}
$signingKey = openssl_pkey_new($options);
expectIdentity($signingKey !== false, 'An OpenSSL installation with RSA key generation is required');
$public = openssl_pkey_get_details($signingKey)['rsa'];
$key = [
    'kid' => 'offline-1', 'alg' => 'RS256', 'kty' => 'RSA', 'use' => 'sig',
    'n' => url64($public['n']), 'e' => url64($public['e']), 'key_ops' => ['verify'],
];
$requests = [];
$responses = [
    DISCOVERY => array_fill(0, 100, jsonResponse($metadata)),
    KEYS => array_fill(0, 100, jsonResponse(['keys' => [$key]])),
    TOKEN => [], MODELS => [], REVOKE => [],
];
$client = 'oaiapp_synthetic';
$nonce = bin2hex(random_bytes(32));
$now = time();
$claims = [
    'iss' => ISSUER, 'aud' => $client, 'nonce' => $nonce, 'sub' => 'synthetic-person',
    'email' => 'anna@example.invalid', 'iat' => $now - 2, 'exp' => $now + 3600,
    'at_hash' => url64(substr(hash('sha256', 'synthetic-access', true), 0, 16)),
];
$packet = [
    'client_id' => $client, 'nonce' => $nonce, 'id_token' => signedToken($claims),
    'access_token' => 'synthetic-access', 'refresh_token' => 'synthetic-refresh+/=',
    'token_type' => 'Bearer', 'expires_in' => 3600, 'earliest_refresh_at' => $now - 1,
    'scope' => 'chatgpt.tokens.use.direct email offline_access openid profile resource.invoke',
    'extra' => 'provider-only',
];
$session = Identity::accept($packet, $nonce, '');
$hash = hash('sha256', $claims['sub']);
expectIdentity($session['client_id'] === $client && $session['subject_hash'] === $hash
    && $session['id_token'] === $packet['id_token'] && $session['access_token'] === $packet['access_token']
    && $session['refresh_token'] === $packet['refresh_token'] && $session['scope'] === $packet['scope']
    && $session['expires_at'] === $claims['iat'] + 3600
    && $session['earliest_refresh_at'] === $now - 1 && count($session) === 9, 'Validated session only');
expectIdentity(str_starts_with($session['label'], 'a•••@e•••') && !str_contains($session['label'], 'anna'),
    'Mask email in account label');
expectIdentity(array_column($requests, 1) === [DISCOVERY, KEYS], 'Verify using only fresh, published keys');
$reconnected = Identity::accept(['earliest_refresh_at' => 1800] + $packet, $nonce, $client, $hash);
expectIdentity($reconnected['label'] === $session['label'] && $reconnected['earliest_refresh_at'] >= $now + 1800,
    'Same account and relative refresh delay');
$other = 'oaiapp_other';
$otherToken = signedToken(['aud' => [$other, $client], 'azp' => $other] + $claims);
$second = Identity::accept(['client_id' => $other, 'id_token' => $otherToken] + $packet, $nonce, '');
expectIdentity($second['label'] !== $session['label'], 'Distinct registrations with a common identity remain distinguishable');
refusedIdentity(fn() => Identity::accept($packet, $nonce, $other), 'auth', 0);
refusedIdentity(fn() => Identity::accept($packet, $nonce, $client, hash('sha256', 'different')));
refusedIdentity(fn() => Identity::accept($packet, str_repeat('0', 64), ''), 'auth', 0);
refusedIdentity(fn() => Identity::accept(['nonce' => 'short'] + $packet, 'short', ''), 'auth', 0);
foreach ([
    ['client_id' => 'dynamic_agent_client'], ['client_id' => ''], ['client_id' => ['a']],
    ['nonce' => []], ['scope' => 'openid offline_access resource.invoke chatgpt.tokens.use.directly'],
    ['scope' => 'offline_access resource.invoke chatgpt.tokens.use.direct'], ['scope' => []],
    ['scope' => 'openid resource.invoke chatgpt.tokens.use.direct'],
    ['scope' => 'openid offline_access chatgpt.tokens.use.direct'], ['token_type' => 'Basic'],
    ['access_token' => "token\r\nX: value"], ['access_token' => str_repeat('a', 32769)],
    ['access_token' => 'sk-not-oauth'], ['access_token' => 'seven77'], ['access_token' => 'illegal:separator'],
    ['access_token' => 'invalid=padding'], ['refresh_token' => 'sk-not-oauth'],
    ['refresh_token' => ''], ['id_token' => 'a.b.c'], ['expires_in' => 0],
    ['earliest_refresh_at' => -5], ['earliest_refresh_at' => $now + 8000],
] as $replace) {
    refusedIdentity(fn() => Identity::accept($replace + $packet, $nonce, ''), 'auth', 0);
}
foreach ([
    ['iss' => 'https://example.invalid'], ['iss' => ISSUER . '/'], ['aud' => $other], ['aud' => [$client, $other]],
    ['azp' => $other], ['azp' => null], ['aud' => [$client, []], 'azp' => $client],
    ['sub' => ''], ['sub' => ' '], ['sub' => []], ['exp' => $now], ['exp' => (string) ($now + 100)],
    ['iat' => $now + 360], ['iat' => null], ['iat' => 0], ['iat' => $now - 3700],
    ['nbf' => $now + 500], ['nbf' => null],
    ['nonce' => str_repeat('b', 64)], ['nonce' => null], ['at_hash' => 'wrong-hash'],
] as $replace) {
    $invalid = signedToken($replace + $claims);
    refusedIdentity(fn() => Identity::accept(['id_token' => $invalid] + $packet, $nonce, ''));
}
foreach ([['alg' => 'HS256'], ['alg' => 'none'], ['kid' => 'unknown'], ['jku' => 'https://example.invalid'],
    ['jwk' => $key], ['crit' => ['b64']], ['b64' => false]] as $header) {
    $invalid = signedToken($claims, $header);
    refusedIdentity(fn() => Identity::accept(['id_token' => $invalid] + $packet, $nonce, ''));
}
$parts = explode('.', $packet['id_token']);
$parts[1] = url64(json_encode(['sub' => 'forged'] + $claims, JSON_THROW_ON_ERROR));
refusedIdentity(fn() => Identity::accept(['id_token' => implode('.', $parts)] + $packet, $nonce, ''));
foreach ([['issuer' => 'https://example.invalid'], ['jwks_uri' => KEYS . '?leak'],
    ['id_token_signing_alg_values_supported' => ['HS256']]] as $replace) {
    array_unshift($responses[DISCOVERY], jsonResponse($replace + $metadata));
    refusedIdentity(fn() => Identity::accept($packet, $nonce, ''), 'config', 1);
}
foreach ([[], [$key, $key], [['kty' => 'oct'] + $key], [['use' => 'enc'] + $key],
    [['key_ops' => ['encrypt']] + $key], [['alg' => 'RS512'] + $key], [['n' => url64('short')] + $key],
    [['e' => 'AQ'] + $key], [['kid' => 'replacement'] + $key]] as $keys) {
    array_unshift($responses[KEYS], jsonResponse(['keys' => $keys]));
    refusedIdentity(fn() => Identity::accept($packet, $nonce, ''), 'auth', 2);
}

$replacement = [
    'access_token' => 'replacement-token', 'refresh_token' => 'replacement-refresh',
    'expires_in' => 3600, 'token_type' => 'bearer', 'private' => 'provider-only',
];
refusedIdentity(fn() => Identity::refresh($reconnected), 'rate_limit', 0);
$responses[TOKEN][] = jsonResponse($replacement);
$rotated = Identity::refresh($session);
expectIdentity($rotated['access_token'] === 'replacement-token' && $rotated['refresh_token'] === 'replacement-refresh'
    && $rotated['id_token'] === $session['id_token'] && $rotated['scope'] === $session['scope']
    && $rotated['label'] === $session['label'] && count($rotated) === 9, 'Rotate one account atomically');
[$method, $url, $args] = end($requests);
parse_str($args['body'], $form);
expectIdentity($method === 'POST' && $url === TOKEN && $form === [
    'grant_type' => 'refresh_token', 'client_id' => $client, 'refresh_token' => $session['refresh_token'],
    'resource' => 'https://api.openai.com/v1',
], 'No scope, client secret, or other account data on refresh');
$renewedClaims = $claims;
unset($renewedClaims['nonce'], $renewedClaims['at_hash']);
$renewedId = signedToken($renewedClaims);
$responses[TOKEN][] = jsonResponse(['id_token' => $renewedId] + $replacement);
expectIdentity(Identity::refresh($session)['id_token'] === $renewedId, 'Verify renewed ID tokens without a fresh nonce');
foreach ([['refresh_token' => null], ['refresh_token' => $session['refresh_token']], ['client_id' => $other],
    ['scope' => 'openid'], ['id_token' => 'invalid'], ['id_token' => signedToken(['sub' => 'other'] + $renewedClaims)],
    ['id_token' => signedToken(['nonce' => 'wrong'] + $renewedClaims)], ['id_token' => $otherToken]] as $replace) {
    $responses[TOKEN][] = jsonResponse($replace + $replacement);
    refusedIdentity(fn() => Identity::refresh($session));
}
foreach ([400 => 'auth', 401 => 'auth', 403 => 'auth', 429 => 'rate_limit', 503 => 'unavailable', 302 => 'config'] as $status => $failure) {
    $responses[TOKEN][] = ['status' => $status, 'body' => 'synthetic provider body'];
    refusedIdentity(fn() => Identity::refresh($session), $failure, 1);
}
$responses[TOKEN][] = new RuntimeException('synthetic provider error');
refusedIdentity(fn() => Identity::refresh($session), 'unavailable', 1);

$listed = ['visibility' => 'list', 'slug' => 'gpt-test', 'display_name' => 'GPT Test'];
$responses[MODELS][] = jsonResponse(['models' => [
    ['visibility' => 'hide'] + $listed, ['slug' => 'gpt-z.1', 'display_name' => 'GPT Z (Test)'] + $listed,
    ['display_name' => '<input>'] + $listed, ['slug' => 'bad/path'] + $listed,
    ['slug' => str_repeat('a', 81)] + $listed, ['display_name' => "GPT\nFake"] + $listed,
    ['slug' => 'replacement-token'] + $listed, ['display_name' => 'Echo replacement-refresh'] + $listed,
    ['slug' => 'sk-not-safe'] + $listed, ['display_name' => 'Echo ' . $client] + $listed,
    ['private' => 'provider-only'] + $listed, ['display_name' => 'Duplicate'] + $listed,
]]);
expectIdentity(Identity::models($rotated) === ['gpt-z.1' => 'GPT Z (Test)', 'gpt-test' => 'GPT Test'],
    'Preserve account model order and expose only safe listed slugs and names');
[$method, $url, $args] = end($requests);
expectIdentity($method === 'GET' && $url === MODELS && $args['headers']['Authorization'] === 'Bearer replacement-token',
    'Use only the selected account for models');
refusedIdentity(fn() => Identity::models(['expires_at' => $now] + $rotated), 'auth', 0);
refusedIdentity(fn() => Identity::models(['access_token' => "x\r\ny"] + $rotated), 'auth', 0);
refusedIdentity(fn() => Identity::models(['access_token' => 'sk-non-oauth'] + $rotated), 'auth', 0);
$longSlug = str_repeat('a', 80);
$responses[MODELS][] = jsonResponse(['models' => [['slug' => $longSlug] + $listed]]);
expectIdentity(Identity::models(['access_token' => 'aA1/~+_-=='] + $rotated) === [$longSlug => 'GPT Test'],
    'Accept the full model column width and RFC bearer punctuation');
foreach ([jsonResponse(['data' => []]), ['status' => 200, 'body' => str_repeat(' ', 1048577) . '{"models":[]}'],
    ['status' => 200, 'body' => 'invalid'], null] as $bad) {
    $responses[MODELS][] = $bad;
    refusedIdentity(fn() => Identity::models($session), 'unavailable', 1);
}

$ok = ['status' => 200, 'body' => ''];
$responses[REVOKE] = [['status' => 503], $ok];
expectIdentity(Identity::revoke($rotated) && !$responses[REVOKE], 'Retry a transient revocation failure once');
[$method, $url, $args] = end($requests);
parse_str($args['body'], $form);
expectIdentity($method === 'POST' && $url === REVOKE && $form === [
    'token' => 'replacement-refresh', 'token_type_hint' => 'refresh_token', 'client_id' => $client,
], 'Revoke the current renewable session');
$responses[REVOKE] = [new RuntimeException('network'), ['status' => 502], $ok];
expectIdentity(!Identity::revoke($session) && count($responses[REVOKE]) === 1, 'Bound transient retries');
foreach ([['status' => 401], ['status' => 302], jsonResponse(['private' => 'provider-only'])] as $bad) {
    $responses[REVOKE] = [$bad, $ok];
    expectIdentity(!Identity::revoke($session) && count($responses[REVOKE]) === 1, 'Require an empty 200');
}
array_unshift($responses[DISCOVERY], jsonResponse(['revocation_endpoint' => 'https://example.invalid'] + $metadata));
expectIdentity(!Identity::revoke($session) && count($responses[REVOKE]) === 1, 'Never post to redirected revocation endpoints');
foreach ($requests as [$method, $url, $args]) {
    expectIdentity(in_array($url, [DISCOVERY, KEYS, TOKEN, REVOKE, MODELS], true)
        && $args['sslverify'] === true && $args['redirection'] === 0 && $args['reject_unsafe_urls'] === true
        && $args['timeout'] > 0 && $args['timeout'] <= 10 && $args['decompress'] === false
        && $args['limit_response_size'] > 0 && $args['limit_response_size'] <= 1048577
        && $args['headers']['Accept-Encoding'] === 'identity', 'Fixed TLS endpoints with bounded responses');
    expectIdentity(isset($args['headers']['Authorization']) === ($url === MODELS)
        && isset($args['body']) === ($method === 'POST')
        && ($method === 'POST') === in_array($url, [TOKEN, REVOKE], true)
        && ($method !== 'POST' || $args['headers']['Content-Type'] === 'application/x-www-form-urlencoded'),
        'Credentials limited to their intended endpoints');
}
define('AZOM_MEKEDE_KILL', true);
refusedIdentity(fn() => Identity::accept($packet, $nonce, ''), 'config', 0);
refusedIdentity(fn() => Identity::refresh($session), 'config', 0);
refusedIdentity(fn() => Identity::models($session), 'config', 0);
expectIdentity(!Identity::revoke($session), 'Kill switch denies outbound revocation');
echo "MEKEDE synthetic identity checks passed\n";
