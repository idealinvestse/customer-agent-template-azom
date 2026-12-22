<?php
declare(strict_types=1);

namespace {

use Azom\Mekede\Admin;
use Azom\Mekede\Store;
use Azom\Mekede\Views;

if (PHP_SAPI !== 'cli' || !defined('ABSPATH')) {
    exit(1);
}

/** Inspect server-rendered forms and verify real action-specific nonces. */
function mekedeScreen(array $params, array $expected): DOMXPath
{
    $_GET = wp_slash($params);
    ob_start();
    try {
        Views::render();
        $html = ob_get_contents();
    } finally {
        ob_end_clean();
        $_GET = [];
    }
    mekedeCheck(str_contains($html, 'lang="sv"') && str_contains($html, 'Endast utkast')
        && !str_contains($html, AZOM_MEKEDE_TEXT_KEY) && !str_contains($html, 'private-provider-error')
        && !str_contains($html, 'Jobbet kunde inte slutföras.'), 'Localized, draft-only screen without secrets or rendering errors');
    $document = new DOMDocument();
    $document->loadHTML('<?xml encoding="UTF-8">' . $html, LIBXML_NONET | LIBXML_NOERROR | LIBXML_NOWARNING);
    $xpath = new DOMXPath($document);
    $actions = [];
    foreach ($xpath->query('//form[@method="post"]') as $form) {
        $fields = [];
        foreach ($xpath->query('.//input[@type="hidden"]', $form) as $field) {
            $fields[$field->getAttribute('name')] = $field->getAttribute('value');
        }
        $scope = Admin::nonce($fields['op'], (int) $fields['item'], (int) $fields['revision'], $fields['snapshot']);
        mekedeCheck($fields['action'] === 'azmk' && $form->getAttribute('action') === admin_url('admin-post.php')
            && wp_verify_nonce($fields['azmk_nonce'], $scope), 'Unsigned admin form');
        $actions[] = $fields['op'];
    }
    mekedeCheck(!array_diff($expected, $actions) && !in_array('publish', $actions, true),
        'Unexpected draft-only controls for ' . ($params['tab'] ?? 'catalogue'));
    return $xpath;
}

/** Collect the actual posted values, including the snapshot, nonce and nested Danish specs. */
function mekedeForm(DOMXPath $screen, string $op): array
{
    $forms = $screen->query('//form[.//input[@name="op" and @value="' . $op . '"]]');
    mekedeCheck($forms->length === 1, 'Expected one form for ' . $op);
    $parts = [];
    foreach ($screen->query('.//input[@name] | .//textarea[@name]', $forms->item(0)) as $field) {
        if ($field->hasAttribute('disabled') || (in_array($field->getAttribute('type'), ['checkbox', 'radio'], true)
            && !$field->hasAttribute('checked'))) {
            continue;
        }
        $value = $field->tagName === 'textarea' ? $field->textContent : $field->getAttribute('value');
        $parts[] = urlencode($field->getAttribute('name')) . '=' . urlencode($value);
    }
    parse_str(implode('&', $parts), $post);
    return $post;
}

/** The only supplier and model responses available to the disposable test site. */
final class MekedeFixtures
{
    public static ?self $codex = null;
    public WP_User $owner;
    public array $codexImages = [];
    public int $codexPolls = 0;
    public bool $codexBusy = false;
    public array $requests = [];
    public array $unexpected = [];
    public string $fault = '';
    public string $lastImageInput = '';
    public string $ram = '8 GB';
    public array $titles;
    public array $paths;

    public function __construct()
    {
        $base = random_int(100000000, 999999990);
        $this->titles = [
            'one' => 'M700S For Volvo V90 2017-2019', 'two' => 'M700S For Volvo XC60 2010-2015',
            'frame' => 'Volvo V90 2017-2019', 'other' => 'Unclassified module',
        ];
        $this->paths = [
            'one' => '/Volvo02/' . $base . '.html', 'two' => '/Volvo02/' . ($base + 1) . '.html',
            'frame' => '/Volvo04/' . ($base + 2) . '.html', 'other' => '/Novel/' . ($base + 3) . '.html',
        ];
    }

    public function count(string $path): int
    {
        return $this->requests[$path] ?? 0;
    }

    private function response(string $body, string $mime, int $code = 200, array $headers = []): array
    {
        return [
            'headers' => $headers + ['content-type' => $mime], 'body' => $body,
            'response' => ['code' => $code, 'message' => 'Offline fixture'], 'cookies' => [],
        ];
    }

    private function image(int $edge, int $color): string
    {
        $image = imagecreatetruecolor($edge, $edge);
        imagefill($image, 0, 0, $color);
        ob_start();
        imagepng($image);
        return ob_get_clean();
    }

    /** Respond to the actual signed broker frame, without opening a socket or using a real account. */
    public function broker($stream): string
    {
        global $wpdb;
        rewind($stream);
        [$ts, $nonce, $length, $signature] = explode(' ', trim(fgets($stream)));
        $body = stream_get_contents($stream);
        $key = hash_hmac('sha256', 'azom-mekede/codex/v1/1/https://azom.dk/', wp_salt('secure_auth'), true);
        mekedeCheck((int) $length === strlen($body)
            && hash_equals(hash_hmac('sha256', "$ts $nonce $length\n$body", $key), $signature), 'Invalid broker frame');
        $request = json_decode($body, true, 16, JSON_THROW_ON_ERROR);
        if ($request === ['op' => 'status']) {
            return Store::json(['ok' => true, 'state' => 'connected', 'busy' => $this->codexBusy, 'profile' => str_repeat('b', 32),
                'label' => 'ChatGPT', 'models' => ['vision-1' => 'vision-1']]) . "\n";
        }
        $ledger = Store::table('ledger');
        $jobs = Store::table('jobs');
        $reserved = $wpdb->get_var("SELECT COUNT(*) FROM $ledger l JOIN $jobs j ON j.id=l.job_id
            WHERE l.state='reserved' AND l.task='codex_image' AND l.model='gpt-image-2'
            AND l.charged=0 AND l.reserved=0 AND j.status='running'");
        $ticket = str_repeat('d', 32);
        if ($reserved === '1' && $request === ['op' => 'image_result', 'profile' => str_repeat('b', 32),
            'model' => 'vision-1', 'ticket' => $ticket]) {
            if (++$this->codexPolls % 2 === 1) {
                return Store::json(['ok' => true, 'pending' => $ticket]) . "\n";
            }
            return Store::json($this->fault === 'codex' ? ['ok' => false, 'error' => 'rate_limit']
                : ['ok' => true, 'png' => base64_encode($this->image(1024, 0x346799))]) . "\n";
        }
        if ($reserved !== '1' || ($request['op'] ?? '') !== 'image') {
            $this->unexpected[] = 'Unreserved or unexpected Codex operation';
            return Store::json(['ok' => false, 'error' => 'config']) . "\n";
        }
        $this->codexImages[] = $request;
        return Store::json(['ok' => true, 'pending' => $ticket]) . "\n";
    }

    private function supplier(string $path): ?array
    {
        if ($path === '/robots.txt') {
            return $this->response("User-agent: *\nDisallow: /Private/\n", 'text/plain');
        }
        if ($path === '/') {
            if ($this->fault === 'retry') {
                return $this->response('', 'text/plain', 429, ['retry-after' => '120']);
            }
            return $this->response('<div class="list_type"><a href="/Volvo02/">For Volvo</a></div>', 'text/html');
        }
        if (in_array($path, ['/Volvo02/', '/Volvo02/?page=2'], true)) {
            $first = $path === '/Volvo02/';
            $html = '<ul class="list_pro">';
            foreach ($first ? ['one', 'frame'] : ['one', 'two', 'other'] as $name) {
                $html .= '<li><a href="' . $this->paths[$name] . '">' . $this->titles[$name] . '</a></li>';
            }
            $html .= '</ul>' . ($first ? '<a rel="next" href="?page=2">2</a>' : '');
            return $this->response($html, 'text/html');
        }
        $name = array_search($path, $this->paths, true);
        if ($name !== false) {
            $html = '<div id="detailed"><h1>' . $this->titles[$name] . '</h1>'
                . '<div data-title="Picture Gallery"><img src="/uploads/test/front.png">'
                . '<img src="/uploads/test/back.png"></div>'
                . '<div data-title="Main Parameter"><p>RAM: ' . $this->ram . '</p><p>Android 14</p>'
                . '<img src="/uploads/test/specs.png"></div></div>';
            return $this->response($html, 'text/html');
        }
        $colors = ['/uploads/test/front.png' => 0x325671, '/uploads/test/back.png' => 0x1098a9,
            '/uploads/test/specs.png' => 0x123450];
        if (isset($colors[$path])) {
            return $this->response($this->image(96, $colors[$path]) . 'trailing-fixture', 'image/png');
        }
        return null;
    }

    private function provider(string $path, array $args): array|WP_Error
    {
        global $wpdb;
        $payload = json_decode($args['body'], true, 24, JSON_THROW_ON_ERROR);
        $text = $path === '/v1/responses';
        $input = $text ? $payload['input'][0]['content'][1] : $payload['images'][0];
        if (!$text) {
            $this->lastImageInput = hash('sha256', base64_decode(explode(',', $input['image_url'], 2)[1], true));
        }
        $ledger = Store::table('ledger');
        $jobs = Store::table('jobs');
        $reserved = $wpdb->get_var("SELECT l.task FROM $ledger l JOIN $jobs j ON j.id=l.job_id
            WHERE l.state='reserved' AND l.charged>0 AND j.status='running' ORDER BY l.id DESC LIMIT 1");
        if (!str_starts_with($input['image_url'] ?? '', 'data:image/jpeg;base64,')
            || ($text && (($payload['store'] ?? true) || count($payload['input'][0]['content']) !== 3))
            || $reserved !== ($text ? 'copy' : 'image')) {
            $this->unexpected[] = 'Missing local photos, privacy flag or durable budget reservation';
        }
        if ($this->fault === 'auth' && $text) {
            return $this->response('private-provider-error', 'application/json', 401);
        }
        if ($this->fault === 'image' && !$text) {
            return new WP_Error('timeout', 'private-provider-error');
        }
        $copy = [
            'title' => '{{navn}} bilradio til {{bil}}', 'short' => 'En bilradio med Android 14.',
            'description' => 'Sammenlign stikkene med dem i din bil.',
            'seo_title' => '{{navn}} bilradio til {{bil}}', 'seo_description' => 'Se bilradioen til {{bil}}.',
            'alt' => '{{navn}} bilradio med skærm', 'extracted_specs' => [], 'warnings' => [],
        ];
        $result = $text ? [
            'status' => 'completed',
            'output' => [['type' => 'message', 'role' => 'assistant', 'content' => [
                ['type' => 'output_text', 'text' => Store::json($copy)],
            ]]],
        ] : ['data' => [['b64_json' => base64_encode($this->image(1024, 0xefefef))]]];
        $result['usage'] = ['input_tokens' => $this->fault === 'overrun' ? 500000 : 1000, 'output_tokens' => 500];
        return $this->response(Store::json($result), 'application/json');
    }

    /** Never return false, even on a malformed request. WordPress must not open a socket. */
    public function intercept(mixed $previous, array $args, string $url): array|WP_Error
    {
        $supplier = str_starts_with($url, 'https://www.mekede.com/');
        $origin = $supplier ? 'https://www.mekede.com' : 'https://api.openai.com';
        $path = substr($url, strlen($origin));
        $this->requests[$path] = $this->count($path) + 1;
        if ($args['redirection'] === 0 && $args['sslverify'] && $args['reject_unsafe_urls']) {
            if ($supplier && $args['method'] === 'GET' && !isset($args['headers']['Authorization'])) {
                $response = $this->supplier($path);
                if ($response !== null) {
                    return $response;
                }
            }
            if ($args['method'] === 'POST' && str_starts_with($url, $origin . '/')
                && !$supplier && in_array($path, ['/v1/responses', '/v1/images/edits'], true)
                && ($args['headers']['Authorization'] ?? '') === 'Bearer ' . AZOM_MEKEDE_TEXT_KEY) {
                return $this->provider($path, $args);
            }
        }
        $this->unexpected[] = 'Unexpected destination, method or transport options';
        return new WP_Error('offline');
    }
}
}

namespace Azom\Mekede {

use MekedeFixtures;

// Scope the synthetic personal installation to the plugin, leaving the global WP site on loopback.
function home_url(...$args): string
{
    return MekedeFixtures::$codex && $args === ['/'] ? 'https://azom.dk/' : \home_url(...$args);
}
function site_url(...$args): string
{
    return MekedeFixtures::$codex && $args === ['/'] ? 'https://azom.dk/' : \site_url(...$args);
}
function get_current_user_id(): int
{
    $current = \get_current_user_id();
    return MekedeFixtures::$codex && $current === MekedeFixtures::$codex->owner->ID ? 1 : $current;
}
function get_user_by(...$args)
{
    if (!MekedeFixtures::$codex || $args !== ['id', 1]) {
        return \get_user_by(...$args);
    }
    $owner = clone MekedeFixtures::$codex->owner;
    $owner->data = clone $owner->data;
    $owner->data->user_login = 'oscar';
    return $owner;
}
function stream_socket_client($uri, &$errno, &$error, $timeout, $flags)
{
    \mekedeCheck(MekedeFixtures::$codex && $uri === 'unix:///run/azom-mekede-codex.sock', 'Unexpected socket request');
    return fopen('php://memory', 'w+b');
}
function stream_set_timeout($stream, $seconds): bool { return true; }
function fgets($stream, $size): string
{
    return MekedeFixtures::$codex->broker($stream);
}
}
