<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

final class FetchFailure extends RuntimeException
{
    public function __construct(string $message, public readonly int $retryAfter = 0)
    {
        parent::__construct($message);
    }
}

/** Only the fixed, public supplier origin. No cookies, credentials, referer or arbitrary redirects. */
final class Fetch
{
    private const ROBOTS = ROOT_URL . 'robots.txt';
    private const HTML_MAX = 2097152;
    private const IMAGE_MAX = 10485760;

    public static function page(string $url, ?string &$resolved = null): string
    {
        return self::read($url, false, $resolved);
    }

    public static function photo(string $url, ?float $deadline = null): string
    {
        return self::read($url, true, deadline: $deadline);
    }

    private static function read(string $url, bool $photo, ?string &$resolved = null, ?float $deadline = null): string
    {
        $limit = $photo ? self::IMAGE_MAX : self::HTML_MAX;
        $rules = self::robots($deadline);
        for ($hop = 0; $hop < 3; $hop++) {
            $safe = $photo ? Source::asset($url) : Source::canonical($url);
            if ($safe === '' || $safe !== $url || !str_starts_with($url, ROOT_URL) || $url === self::ROBOTS) {
                throw new FetchFailure('Länken ligger utanför den tillåtna katalogen.');
            }
            if (!self::allowed($rules, substr($url, strlen(ROOT_URL) - 1))) {
                throw new FetchFailure('MEKEDE tillåter inte hämtning av den här adressen i robots.txt.');
            }
            $response = self::request($url, $limit, (int) $rules['delay'], $deadline);
            $status = (int) wp_remote_retrieve_response_code($response);
            if (in_array($status, [301, 302, 303, 307, 308], true)) {
                $next = (string) wp_remote_retrieve_header($response, 'location');
                $target = $photo ? Source::asset($next, $url) : Source::canonical($next, $url);
                if (!$photo && preg_match('~/(\d+)\.html$~D', $url, $ref) && !str_ends_with($target, $ref[0])) {
                    throw new FetchFailure('Omdirigeringen bytte produktnummer. Kontrollera källan manuellt.');
                }
                $url = $target;
                continue;
            }
            if ($status !== 200) {
                throw new FetchFailure('MEKEDE svarade med HTTP ' . $status . '.');
            }
            $body = wp_remote_retrieve_body($response);
            if ($body === '' || strlen($body) > $limit) {
                throw new FetchFailure('MEKEDE skickade en tom eller för stor fil.');
            }
            if (!$photo && !preg_match('~^(text/html|application/xhtml\+xml)(?:\s*;|$)~i', (string) wp_remote_retrieve_header($response, 'content-type'))) {
                throw new FetchFailure('Produktsidan är inte HTML.');
            }
            $resolved = $url;
            return $body;
        }
        throw new FetchFailure('För många omdirigeringar hos MEKEDE.');
    }

    private static function request(string $url, int $limit, int $delay = 1, ?float $deadline = null): array
    {
        if (Settings::paused()) {
            throw new FetchFailure('Hämtningen är pausad.', 60);
        }
        $wait = (float) get_option('azmk_next_request', 0) - microtime(true);
        if ($wait > 4) {
            throw new FetchFailure('Väntar på nästa tillåtna hämtning från MEKEDE.', (int) ceil($wait));
        }
        $timeout = $deadline === null ? 22 : min(22, (int) floor($deadline - microtime(true) - max(0, $wait)));
        if ($timeout < 1) {
            throw new FetchFailure('Tidsgränsen för extra bildunderlag har nåtts.', 1);
        }
        if ($wait > 0) {
            usleep((int) ceil($wait * 1000000));
        }
        update_option('azmk_next_request', microtime(true) + max(1, $delay), false);
        $response = wp_safe_remote_get($url, [
            'timeout' => $timeout, 'redirection' => 0, 'reject_unsafe_urls' => true,
            'limit_response_size' => $limit + 1, 'sslverify' => true, 'decompress' => false,
            'user-agent' => 'AzomCatalogue/1.0 (+https://azom.dk/)',
            'headers' => ['Accept-Encoding' => 'identity', 'Accept' => 'text/html,text/plain,image/jpeg,image/png,image/webp,image/gif'],
            'cookies' => [],
        ]);
        if (is_wp_error($response)) {
            throw new FetchFailure('Det gick inte att nå MEKEDE via HTTPS.', 60);
        }
        $status = (int) wp_remote_retrieve_response_code($response);
        if ($status === 429 || $status >= 500 || $status === 408) {
            $retry = trim((string) wp_remote_retrieve_header($response, 'retry-after'));
            $seconds = ctype_digit($retry) ? (int) $retry : (int) strtotime($retry) - time();
            $seconds = min(86400, max(60, $seconds));
            update_option('azmk_next_request', time() + $seconds, false);
            throw new FetchFailure('MEKEDE ber oss vänta, HTTP ' . $status . '.', $seconds);
        }
        return $response;
    }

    private static function robots(?float $deadline = null): array
    {
        $cache = get_transient('azmk_robots_v1');
        if (is_array($cache)) {
            return $cache;
        }
        $response = self::request(self::ROBOTS, 524288, deadline: $deadline);
        $status = (int) wp_remote_retrieve_response_code($response);
        $body = wp_remote_retrieve_body($response);
        if (in_array($status, [404, 410], true)) {
            $body = '';
        } elseif ($status !== 200 || strlen($body) > 524288 || preg_match('/<html|<!doctype/i', $body)) {
            throw new FetchFailure('Reglerna i MEKEDEs robots.txt kunde inte verifieras.', 900);
        }
        $rules = self::rules($body);
        set_transient('azmk_robots_v1', $rules, 21600);
        return $rules;
    }

    public static function rules(string $body): array
    {
        $sets = ['*' => [], 'azomcatalogue' => []];
        $agents = [];
        $hasRules = false;
        foreach (preg_split('/\r\n|\r|\n/', preg_replace('/^\xEF\xBB\xBF/', '', $body)) ?: [] as $line) {
            $line = trim(explode('#', $line, 2)[0]);
            if (!str_contains($line, ':')) {
                continue;
            }
            [$name, $value] = array_map('trim', explode(':', $line, 2));
            $name = strtolower($name);
            if ($name === 'user-agent') {
                if ($hasRules) {
                    $agents = [];
                }
                $agents[strtolower($value)] = true;
                $hasRules = false;
            } elseif (in_array($name, ['allow', 'disallow', 'crawl-delay'], true)) {
                $hasRules = true;
                foreach (array_intersect_key($agents, $sets) as $agent => $_) {
                    if ($value !== '') {
                        $sets[$agent][] = [$name, $value];
                    }
                }
            }
        }
        $rules = ['delay' => 1, 'paths' => []];
        foreach ($sets['azomcatalogue'] ?: $sets['*'] as [$name, $path]) {
            if ($name === 'crawl-delay') {
                $rules['delay'] = max($rules['delay'], (int) ceil((float) $path));
            } elseif (strlen($path) > 2048 || count($rules['paths']) >= 2000 || substr_count($path, '*') > 16) {
                throw new FetchFailure('För många regler i robots.txt för en säker kontroll.');
            } else {
                $rules['paths'][] = [$name === 'allow', $path];
            }
        }
        return $rules;
    }

    public static function allowed(array $rules, string $path): bool
    {
        $length = -1;
        $allowed = true;
        foreach ($rules['paths'] as [$allow, $pattern]) {
            $suffix = str_ends_with($pattern, '$') ? '$' : '';
            $literal = $suffix ? substr($pattern, 0, -1) : $pattern;
            $match = preg_match('~^' . str_replace('\*', '.*', preg_quote($literal, '~')) . $suffix . '~D', $path);
            if ($match === false) {
                return false;
            }
            $n = strlen(str_replace('*', '', $literal));
            if ($match && ($n > $length || ($allow && $n === $length))) {
                $length = $n;
                $allowed = $allow;
            }
        }
        return $allowed;
    }
}
