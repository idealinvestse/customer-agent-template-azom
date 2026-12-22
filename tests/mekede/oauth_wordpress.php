<?php
declare(strict_types=1);

use Azom\Mekede\AIFailure;
use Azom\Mekede\Budget;
use Azom\Mekede\BudgetStop;
use Azom\Mekede\Catalogue;
use Azom\Mekede\Connection;
use Azom\Mekede\Pairing;
use Azom\Mekede\Settings;
use Azom\Mekede\Store;
use Azom\Mekede\Studio;
use Azom\Mekede\Woo;
use Azom\Mekede\Worker;

// Only reachable through the disposable WordPress integration harness after all its isolation checks.
if (PHP_SAPI !== 'cli' || !defined('ABSPATH') || $wpdb->prefix !== 'mkit_' || !WP_HTTP_BLOCK_EXTERNAL) {
    exit(1);
}

final class MkPlanFixture
{
    private OpenSSLAsymmetricKey $key;
    private array $jwk;
    public array $calls = [];
    public array $unexpected = [];
    public int $rotateStatus = 200;
    public MekedeFixtures $supplier;
    public const MODEL = 'gpt-test-plan';
    private const ACCESS = 'fixture-local-plan-access';
    private const ROTATED = 'fixture-renewed-access';
    private const REFRESH = 'fixture-local-plan-refresh';
    private const NEXT = 'fixture-renewed-refresh';
    private const ISSUER = 'https://auth.openai.com';
    private const RESOURCE = 'https://api.openai.com/v1';
    private const CLIENT = 'oaiapp_offlinepair';

    public function __construct()
    {
        $this->supplier = new MekedeFixtures();
        $options = ['private_key_bits' => 2048, 'private_key_type' => OPENSSL_KEYTYPE_RSA];
        $config = dirname(PHP_BINARY) . '/extras/ssl/openssl.cnf';
        if (PHP_OS_FAMILY === 'Windows' && is_file($config)) {
            $options['config'] = $config;
        }
        $this->key = openssl_pkey_new($options);
        $public = openssl_pkey_get_details($this->key)['rsa'];
        $this->jwk = ['kid' => 'offline', 'alg' => 'RS256', 'kty' => 'RSA', 'use' => 'sig',
            'n' => self::encode($public['n']), 'e' => self::encode($public['e'])];
    }

    private static function encode(string $value): string
    {
        return rtrim(strtr(base64_encode($value), '+/', '-_'), '=');
    }

    public function seal(array $claim): string
    {
        $claims = ['iss' => self::ISSUER, 'sub' => 'offline-account', 'aud' => self::CLIENT, 'nonce' => $claim['nonce'],
            'iat' => time() - 1, 'exp' => time() + 1800, 'email' => 'offline-subscriber@example.invalid',
            'at_hash' => self::encode(substr(hash('sha256', self::ACCESS, true), 0, 16))];
        $message = self::encode('{"alg":"RS256","kid":"offline"}') . '.' . self::encode(Store::json($claims));
        mekedeCheck(openssl_sign($message, $signature, $this->key, OPENSSL_ALGO_SHA256), 'Sign mock ID');
        $packet = ['client_id' => self::CLIENT, 'nonce' => $claim['nonce'], 'id_token' => $message . '.' . self::encode($signature),
            'access_token' => self::ACCESS, 'refresh_token' => self::REFRESH, 'token_type' => 'Bearer',
            'scope' => 'openid email profile offline_access resource.invoke chatgpt.tokens.use.direct', 'expires_in' => 125];
        return base64_encode(sodium_crypto_box_seal(Store::json($packet), base64_decode($claim['public_key'], true)));
    }

    public static function noSecrets(string $value): bool
    {
        foreach ([self::ACCESS, self::REFRESH, self::ROTATED, self::NEXT, 'offline-subscriber', 'private-provider-error'] as $s) {
            if (str_contains($value, $s)) {
                return false;
            }
        }
        return true;
    }

    private function json(array $data, int $status = 200): array
    {
        return ['headers' => ['content-type' => 'application/json'], 'response' => ['code' => $status],
            'body' => Store::json($data), 'cookies' => []];
    }

    /** This handler and the permanent fail-closed filter prevent every external HTTP request. */
    public function http(mixed $previous, array $args, string $url): array|WP_Error
    {
        if (str_starts_with($url, 'https://www.mekede.com/')) {
            return $this->supplier->intercept($previous, $args, $url);
        }
        $path = parse_url($url, PHP_URL_PATH);
        $this->calls[] = $path;
        if (!$args['sslverify'] || !$args['reject_unsafe_urls'] || $args['redirection'] !== 0) {
            $this->unexpected[] = 'Unsafe transport';
        }
        $auth = $args['headers']['Authorization'] ?? '';
        if ($url === self::ISSUER . '/.well-known/openid-configuration') {
            return $this->json(['issuer' => self::ISSUER, 'jwks_uri' => self::ISSUER . '/.well-known/jwks.json',
                'token_endpoint' => self::ISSUER . '/api/accounts/oauth/token',
                'revocation_endpoint' => self::ISSUER . '/api/accounts/oauth/revoke']);
        }
        if ($url === self::ISSUER . '/.well-known/jwks.json') {
            return $this->json(['keys' => [$this->jwk]]);
        }
        if ($url === self::RESOURCE . '/models' && in_array($auth, ['Bearer ' . self::ACCESS, 'Bearer ' . self::ROTATED], true)) {
            return $this->json(['models' => [
                ['slug' => self::MODEL, 'visibility' => 'list', 'display_name' => 'Local fixture'],
                ['slug' => 'internal-model', 'visibility' => 'hide', 'display_name' => 'Hidden fixture'],
            ]]);
        }
        if ($url === self::ISSUER . '/api/accounts/oauth/token') {
            parse_str($args['body'], $form);
            if ($form !== ['grant_type' => 'refresh_token', 'client_id' => self::CLIENT, 'refresh_token' => self::REFRESH,
                'resource' => self::RESOURCE]) {
                $this->unexpected[] = 'Replayed or mismatched refresh';
            }
            if ($this->rotateStatus !== 200) {
                return $this->json(['error' => $this->rotateStatus === 400 ? 'invalid_grant' : 'private-provider-error'], $this->rotateStatus);
            }
            return $this->json(['access_token' => self::ROTATED, 'refresh_token' => self::NEXT, 'expires_in' => 3600, 'token_type' => 'Bearer']);
        }
        if ($url === self::ISSUER . '/api/accounts/oauth/revoke') {
            parse_str($args['body'], $form);
            if (!in_array($form['token'], [self::NEXT, self::REFRESH], true) || $form['client_id'] !== self::CLIENT) {
                $this->unexpected[] = 'Revoking the wrong account';
            }
            return ['response' => ['code' => 200], 'body' => '', 'headers' => []];
        }
        if ($url === self::RESOURCE . '/responses' && $auth === 'Bearer ' . self::ROTATED) {
            $input = Store::unpack($args['body']);
            $parts = $input['input'][0]['content'];
            if ($input['store'] !== false || $input['stream'] !== true || $input['model'] !== self::MODEL
                || count($parts) !== 3 || !str_starts_with($parts[1]['image_url'], 'data:image/jpeg;base64,')
                || !str_starts_with($parts[2]['image_url'], 'data:image/jpeg;base64,')
                || Budget::usage()['chat_calls'] !== 1 || Budget::usage()['spent'] !== 0) {
                $this->unexpected[] = 'Missing plan reservation, photos or privacy controls';
            }
            $copy = ['title' => '{{navn}} bilradio til {{bil}}', 'short' => 'En bilradio med Android 14.',
                'description' => 'Sammenlign stikkene med dem i din bil.', 'seo_title' => '{{navn}} bilradio til {{bil}}',
                'seo_description' => 'Se bilradioen til {{bil}}.', 'alt' => '{{navn}} bilradio med skærm',
                'extracted_specs' => [], 'warnings' => []];
            $response = ['id' => 'resp_fixture', 'status' => 'completed', 'model' => self::MODEL, 'store' => false,
                'output' => [['type' => 'message', 'role' => 'assistant', 'status' => 'completed',
                    'content' => [['type' => 'output_text', 'text' => Store::json($copy)]]]]];
            $data = Store::json(['type' => 'response.completed', 'response' => $response]);
            return ['headers' => ['content-type' => 'text/event-stream'], 'response' => ['code' => 200], 'cookies' => [],
                'body' => "event: response.completed\ndata: $data\n\ndata: [DONE]\n\n"];
        }
        $this->unexpected[] = 'Unexpected destination, credentials or paid API fallback';
        return new WP_Error('offline');
    }
}

function mekedeOAuth(MkPlanFixture $fixture): void
{
    global $wpdb;
    $session = 'offline|2000000000|local-synthetic-session|test';
    $_COOKIE[LOGGED_IN_COOKIE] = $session;
    $manager = static fn(array $caps) => ['manage_options' => false] + $caps;
    add_filter('user_has_cap', $manager);
    mekedeRefused(static fn() => Pairing::begin(), 'administratör');
    remove_filter('user_has_cap', $manager);
    $first = Pairing::begin();
    $claim = ['step' => 'claim', 'ticket' => $first['ticket']];
    Pairing::exchange($claim);
    mekedeRefused(static fn() => Pairing::exchange($claim), 'engångskod');
    mekedeCheck(!Pairing::progress('cancel', '', $first['attempt'])['revoked'], 'Claimed ticket has no verified remote revocation');
    $begin = Pairing::begin();
    mekedeRefused(static fn() => Pairing::progress('cancel', '', $first['attempt']), 'engångskod');
    mekedeRefused(static fn() => Pairing::begin(), 'pågående');
    $claim = Pairing::exchange(['step' => 'claim', 'ticket' => $begin['ticket']]);
    $send = ['step' => 'send', 'ticket' => $begin['ticket'], 'sealed' => $fixture->seal($claim)];
    mekedeCheck(Pairing::exchange($send) === ['received' => true] && !$fixture->calls, 'Public endpoint must not contact a provider');
    mekedeRefused(static fn() => Pairing::exchange($send), 'engångskod');
    $_COOKIE[LOGGED_IN_COOKIE] = 'offline|2000000000|another-session|test';
    mekedeCheck(Pairing::progress('progress') === ['stage' => 'empty'] && !$fixture->calls, 'Browser session binding');
    $_COOKIE[LOGGED_IN_COOKIE] = $session;
    $ready = Pairing::progress('progress', '', $begin['attempt']);
    mekedeCheck($ready['stage'] === 'ready' && $ready['count'] === 1 && MkPlanFixture::noSecrets(Store::json($ready))
        && !Connection::profiles() && !Settings::get()['ai'], 'Only a masked identity is visible before deliberate consent');
    mekedeRefused(static fn() => Pairing::progress('confirm', 'wrong', $begin['attempt']), 'engångskod');
    mekedeRefused(static fn() => Pairing::progress('confirm', $ready['review'], $first['attempt']), 'engångskod');
    $profile = Pairing::progress('confirm', $ready['review'], $begin['attempt'])['profile'];
    $model = MkPlanFixture::MODEL;
    mekedeCheck(Pairing::progress('progress') === ['stage' => 'empty'] && Connection::ready($profile, $model, true)
        && !Connection::ready($profile, 'internal-model') && !Settings::get()['ai'], 'Successful one-use handoff cannot enable AI');
    $settings = Settings::get();
    $post = ['text_auth' => 'chatgpt', 'chat_profile' => $profile, 'chat_models' => [$profile => $model], 'chat_limit' => '1',
        'text_model' => $settings['text_model'], 'image_model' => $settings['image_model'], 'limit' => '0.00',
        'ai' => '1', 'per_day' => '1', 'gallery' => '2', 'accessory_cat' => '0', 'player_cat' => '0'];
    mekedeCheck(mekedePost('settings', ['generate' => '1'] + $post)[0] === 'error', 'Image generation needs a separate key and USD budget');
    mekedeCheck(mekedePost('settings', $post)[0] === 'success', 'ChatGPT can be explicitly enabled without an API charge');
    $enabled = Settings::credentials();
    mekedeCheck(!isset($enabled['text_key']) && !isset($enabled['image_key']) && Budget::quote($enabled) === 0,
        'No implicit switch to a separately configured API key');
    $snapshot = Settings::snapshot($enabled);
    $job = ['item_id' => 80, 'id' => 80, 'payload' => ['route' => Settings::routeId($settings)]];
    mekedeRefused(static fn() => Budget::call($job, 'copy', static fn() => []), 'ändrades', BudgetStop::class);

    $fixture->rotateStatus = 429;
    mekedeRefused(static fn() => Connection::access($profile, $model), 'rate_limit', AIFailure::class);
    $requests = count($fixture->calls);
    mekedeRefused(static fn() => Connection::access($profile, $model), 'rate_limit', AIFailure::class);
    mekedeCheck(Connection::ready($profile, $model) && count($fixture->calls) === $requests, 'Definitive 429 retains the grant with cooldown');
    $vault = get_option('azmk_chat_accounts');
    $vault[$profile]['retry_after'] = time() - 1;
    update_option('azmk_chat_accounts', $vault, false);
    $fixture->rotateStatus = 200;

    Catalogue::start(false, $fixture->supplier->paths['one']);
    Worker::work(10);
    $item = Store::browse([])[0];
    Studio::prepare((int) $item['id'], (int) $item['revision'], 'ai');
    Worker::work(12);
    $item = Store::one((int) $item['id']);
    mekedeCheck((int) $item['wc_id'] > 0 && ($item['work']['copy']['route'] ?? '') === 'chatgpt/' . $model
        && Budget::usage()['chat_calls'] === 1 && Budget::usage()['completed'] === 1 && Budget::usage()['spent'] === 0
        && !$fixture->unexpected && !$fixture->supplier->unexpected, 'Rotated ChatGPT session must produce exactly one draft from text and photos');
    $wc = Woo::inspect((int) $item['wc_id'], $item['external_id']);
    mekedeCheck($wc['status'] === 'draft' && $wc['price'] === '' && $wc['stock'] === null && str_contains($wc['title'], 'Volvo'),
        'Plan inference must preserve commercial review');
    mekedeRefused(static fn() => Budget::available($enabled, 80, 0), 'ChatGPT-anrop', BudgetStop::class);
    mekedeRefused(static fn() => Budget::available($enabled, 80, 0, false), 'Dagens gräns', BudgetStop::class);
    $screen = mekedeScreen(['tab' => 'settings', 'connected' => $profile], ['settings']);
    mekedeCheck(MkPlanFixture::noSecrets($screen->document->saveHTML()) && $screen->query('//option[@selected and @value="' . $profile . '"]')->length === 1,
        'Settings use the confirmed profile and never return credentials');
    $stored = $wpdb->get_col("SELECT option_value FROM {$wpdb->options} WHERE option_name LIKE '%azmk%'");
    mekedeCheck(MkPlanFixture::noSecrets(implode(' ', $stored) . Store::json([$item, Store::events()])),
        'Credentials must be encrypted at rest and absent from job records');

    $current = get_option('azmk_chat_accounts');
    $other = $current;
    $other['different'] = $other[$profile];
    $other[$profile]['owner'] = 99999;
    update_option('azmk_chat_accounts', $other, false);
    $screen = mekedeScreen(['tab' => 'settings'], ['settings']);
    mekedeCheck(!$screen->query('//select[@name="chat_profile"]//option[@selected] | //input[@name="ai" and @checked]')->length
        && mekedePost('settings', $post)[0] === 'error', 'Another administrator cannot replace or activate a missing owner implicitly');
    update_option('azmk_chat_accounts', $current, false);
    mekedeCheck(Connection::disconnect($profile) && !Settings::get()['ai'] && !Connection::ready($profile, $model)
        && end($fixture->calls) === '/api/accounts/oauth/revoke' && !get_option('azmk_chat_accounts')[$profile]['sealed'],
        'Sign-out stops AI, revokes the grant and clears protected tokens');
    mekedeCheck(mekedePost('settings', $post, [], $snapshot)[0] === 'error', 'Stale settings cannot undo sign-out');
    mekedeRefused(static fn() => Settings::credentials(), 'avstängd', BudgetStop::class);
    $next = Pairing::begin($profile);
    $claim = Pairing::exchange(['step' => 'claim', 'ticket' => $next['ticket']]);
    mekedeCheck($claim['client_id'] === 'oaiapp_offlinepair', 'Reuse the issued registration for the same owner');
    Pairing::exchange(['step' => 'send', 'ticket' => $next['ticket'], 'sealed' => $fixture->seal($claim)]);
    $ready = Pairing::progress('progress');
    mekedeCheck(Pairing::progress('cancel', '', $ready['attempt'])['revoked'] && !Connection::ready($profile, $model),
        'Cancelling a verified handoff revokes only the new grant');
    $vault[$profile]['retry_after'] = 0;
    update_option('azmk_chat_accounts', $vault, false);
    $fixture->rotateStatus = 400;
    mekedeRefused(static fn() => Connection::access($profile, $model), 'auth', AIFailure::class);
    mekedeCheck(!get_option('azmk_chat_accounts')[$profile]['sealed'] && !Connection::ready($profile, $model) && !$fixture->unexpected,
        'Terminal refresh rejection clears unusable credentials');
    $count = count($fixture->calls);
    mekedeCheck(Connection::disconnect($profile) && !Connection::profiles()[$profile]['expired'] && $count === count($fixture->calls),
        'An expired, already invalidated session can still be disconnected without another provider call');
    // The operator often adds mappings only after discovery. Preserve previous work and distinct manual choices.
    Catalogue::start(false, $fixture->supplier->paths['two']);
    Worker::work(10);
    $fresh = Store::one((int) Store::browse(['q' => 'XC60'])[0]['id']);
    $rules = Settings::parseRules('M700S = Min serie');
    Catalogue::remap($rules);
    $remapped = Store::one((int) $fresh['id']);
    mekedeCheck($remapped['series'] === 'Min serie' && count(Store::browse(['q' => 'Min serie'])) === 1
        && Store::one((int) $item['id']) === $item, 'Only untouched catalogue records can follow new mapping rules');
    Studio::mapping($remapped, 'accessory', 'Manuell', 0);
    Catalogue::remap([]);
    $changed = $fresh['source'];
    $changed['title'] .= ' 2';
    Catalogue::record($changed);
    $manual = Store::one((int) $fresh['id']);
    mekedeCheck($manual['series'] === 'Manuell' && $manual['kind'] === 'accessory' && $manual['state'] === 'changed',
        'A changed source and removed rules must not erase manual choices');
    unset($_COOKIE[LOGGED_IN_COOKIE]);
}
