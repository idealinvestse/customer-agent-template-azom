<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('ABSPATH') || exit;

/** One non-replayed ChatGPT plan request. The caller verifies consent and the account's model list. */
final class ChatStream
{
    private const MAX_STREAM = 2 * 1024 * 1024;
    private const MAX_EVENT = 128 * 1024;

    public static function copy(array $source, string $series, array $references, #[\SensitiveParameter] array $config): array
    {
        $model = $config['chat_model'] ?? '';
        $token = $config['chat_token'] ?? '';
        if (($config['ai'] ?? false) !== true || ($config['text_auth'] ?? '') !== 'chatgpt'
            || (defined('AZOM_MEKEDE_KILL') && AZOM_MEKEDE_KILL)
            || !is_string($model) || !preg_match('/\A[A-Za-z][A-Za-z0-9._-]{0,79}\z/', $model)
            || !array_is_list($references) || count($references) > AI::MAX_REFERENCES) {
            throw new AIFailure('config', false);
        }
        if (!is_string($token) || strlen($token) > 32768 || str_starts_with($token, 'sk-')
            || !preg_match('#\A[A-Za-z0-9._~+/-]{8,}={0,2}\z#', $token)) {
            throw new AIFailure('auth', false);
        }
        $draft = new AICopy($source, $series, count($references));
        $payload = $draft->request() + ['model' => $model, 'stream' => true, 'store' => false];
        $body = json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if ($body === false || strlen($body) > AI::MAX_COPY_BYTES || str_contains($body, $token)) {
            throw new AIFailure('config', false);
        }
        AI::checkMemory($references);
        foreach ($references as $bytes) {
            $payload['input'][0]['content'][] = [
                'type' => 'input_image', 'detail' => 'high', 'image_url' => AI::reference($bytes),
            ];
        }
        if ($references) {
            $body = json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
            if ($body === false) {
                throw new AIFailure('config', false);
            }
        }
        unset($payload);
        $raw = self::post($body, $token);
        unset($body);
        $copy = AI::validatedCopy($draft, self::completed($raw, $model));
        $safe = json_encode($copy, JSON_UNESCAPED_SLASHES);
        if ($safe === false || str_contains($safe, $token)) {
            throw new AIFailure('unavailable');
        }
        return $copy + ['route' => 'chatgpt/' . $model, 'cost_micros' => 0];
    }

    private static function post(#[\SensitiveParameter] string $body, #[\SensitiveParameter] string $token): string
    {
        try {
            // WP buffers SSE in memory. An extra byte distinguishes a full response from truncation.
            $result = wp_safe_remote_post('https://api.openai.com/v1/responses', [
                'timeout' => 75, 'redirection' => 0, 'sslverify' => true, 'httpversion' => '1.1',
                'limit_response_size' => self::MAX_STREAM + 1, 'decompress' => false,
                'user-agent' => 'Azom-Mekede', 'body' => $body,
                'headers' => [
                    'Authorization' => 'Bearer ' . $token, 'Content-Type' => 'application/json',
                    'Accept' => 'text/event-stream', 'Accept-Encoding' => 'identity',
                ],
            ]);
            $status = (int) wp_remote_retrieve_response_code($result);
            $raw = wp_remote_retrieve_body($result);
            $type = $status === 200 ? wp_remote_retrieve_header($result, 'content-type') : '';
        } catch (\Throwable) {
            throw new AIFailure('unavailable');
        }
        if ($status !== 200) {
            $error = is_string($raw) && strlen($raw) <= self::MAX_EVENT ? json_decode($raw, true, 12) : null;
            throw self::failure($error['error']['code'] ?? null, $status);
        }
        if (!is_string($type) || strtolower(trim(explode(';', $type, 2)[0])) !== 'text/event-stream'
            || !is_string($raw) || strlen($raw) > self::MAX_STREAM) {
            throw new AIFailure('unavailable');
        }
        return $raw;
    }

    /** A rejection can arrive as HTTP JSON, an SSE error or response.failed after streaming starts. */
    private static function failure(#[\SensitiveParameter] mixed $code, int $status = 0): AIFailure
    {
        return match ($code) {
            'subscription_sharing_usage_limit_exceeded', 'rate_limit_exceeded', 'insufficient_quota'
                => new AIFailure('rate_limit', false),
            'subscription_sharing_user_not_eligible', 'subscription_sharing_invalid_user',
            'chatpass_v2_scope_not_authorized', 'chatpass_v2_invalid_authorization_context',
            'invalid_token', 'token_expired', 'insufficient_scope' => new AIFailure('auth', false),
            'subscription_sharing_unsupported_capability', 'subscription_sharing_route_not_supported',
            'unsupported_parameter', 'model_not_found', 'invalid_request_error' => new AIFailure('config', false),
            'subscription_sharing_usage_unavailable', 'subscription_sharing_user_unavailable'
                => new AIFailure('unavailable', false),
            default => match ($status) {
                401, 403 => new AIFailure('auth', false),
                429 => new AIFailure('rate_limit', false),
                400, 404, 405, 413, 415, 422 => new AIFailure('config', false),
                default => new AIFailure('unavailable'),
            },
        };
    }

    /** Split the bounded response one frame at a time, keeping multiline data in order. */
    private static function frames(#[\SensitiveParameter] string $raw): \Generator
    {
        $raw = str_replace(["\r\n", "\r"], "\n", $raw);
        $offset = 0;
        while ($offset < strlen($raw)) {
            if ($raw[$offset] === "\n") {
                ++$offset;
                continue;
            }
            $end = strpos($raw, "\n\n", $offset);
            if ($end === false || $end - $offset > self::MAX_EVENT) {
                throw new AIFailure('unavailable');
            }
            $name = $data = null;
            foreach (explode("\n", substr($raw, $offset, $end - $offset)) as $line) {
                if (str_starts_with($line, 'data:')) {
                    $data .= ($data === null ? '' : "\n") . substr($line, 5);
                } elseif ($name === null && str_starts_with($line, 'event:')) {
                    $name = trim(substr($line, 6));
                } elseif (!str_starts_with($line, ':') && !str_starts_with($line, 'id:') && !str_starts_with($line, 'retry:')) {
                    throw new AIFailure('unavailable');
                }
            }
            $offset = $end + 2;
            if ($name !== null || $data !== null) {
                yield [$name, $data];
            }
        }
    }

    /** Partial text and output_item.done never authorize a draft. Require one final response. */
    private static function completed(#[\SensitiveParameter] string $raw, string $model): array
    {
        $completed = $responseId = null;
        $done = false;
        foreach (self::frames($raw) as [$name, $data]) {
            if ($name === null && trim($data) === '[DONE]' && $completed !== null && !$done) {
                $done = true;
                continue;
            }
            if ($completed !== null) {
                throw new AIFailure('unavailable');
            }
            $event = json_decode($data ?? '', true, 24);
            $type = $event['type'] ?? null;
            if (!is_string($type) || ($name !== null && $name !== $type)) {
                throw new AIFailure('unavailable');
            }
            $response = $event['response'] ?? [];
            if (in_array($type, ['error', 'response.error', 'response.failed'], true)
                || isset($event['error']) || isset($response['error'])) {
                throw self::failure($response['error']['code'] ?? $event['error']['code'] ?? $event['code'] ?? null);
            }
            if (!is_array($response) || !str_starts_with($type, 'response.') || str_starts_with($type, 'response.refusal.')
                || in_array($type, ['response.incomplete', 'response.cancelled'], true)
                || in_array($response['status'] ?? '', ['failed', 'incomplete', 'cancelled'], true)
                || isset($response['incomplete_details']) || ($response['store'] ?? false) !== false) {
                throw new AIFailure('unavailable');
            }
            if (isset($response['id'])) {
                $responseId ??= $response['id'];
                if (!is_string($responseId) || $responseId !== $response['id']) {
                    throw new AIFailure('unavailable');
                }
            }
            if (isset($response['model']) || $type === 'response.completed') {
                $served = $response['model'] ?? null;
                if (!is_string($served) || !preg_match('~\A' . preg_quote($model, '~') . '(?:-\d{4}-\d{2}-\d{2})?\z~', $served)) {
                    throw new AIFailure('unavailable');
                }
            }
            if ($type === 'response.completed') {
                $output = $response['output'] ?? null;
                if ($responseId !== ($response['id'] ?? null) || !is_array($output) || !array_is_list($output)) {
                    throw new AIFailure('unavailable');
                }
                foreach ($output as $item) {
                    if (!is_array($item) || ($item['status'] ?? 'completed') !== 'completed') {
                        throw new AIFailure('unavailable');
                    }
                }
                $completed = $response;
            }
        }
        return $completed ?? throw new AIFailure('unavailable');
    }
}
