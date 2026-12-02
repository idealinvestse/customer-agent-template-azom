<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Jobs {
    private const JOBS_OPTION = 'azom_ops_jobs';
    private const MAX_JOBS = 30;
    private const JOB_TTL_SECONDS = 86400; // 24 hours
    private const ALLOWED_KINDS = [
        'plugin_update',
        'security_audit',
        'seo_batch_meta',
        'seo_batch_media',
    ];

    private static function error_response(
        string $error_code,
        string $message,
        int $status = 400,
        bool $retryable = false,
        array $extra = []
    ): WP_REST_Response {
        if (class_exists('Azom_Ops_Bridge_Auth') && method_exists(Azom_Ops_Bridge_Auth::class, 'error_response')) {
            return Azom_Ops_Bridge_Auth::error_response($error_code, $message, $status, $retryable, $extra);
        }
        return new WP_REST_Response(array_merge([
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ], $extra), $status);
    }

    public static function handle_create_job(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $kind = strtolower(trim((string) ($payload['kind'] ?? '')));
        if (!in_array($kind, self::ALLOWED_KINDS, true)) {
            return self::error_response('invalid_job_kind', 'Unsupported job kind; allowed: ' . implode(', ', self::ALLOWED_KINDS), 400);
        }

        $params = $payload['params'] ?? ($payload['payload'] ?? []);
        if (!is_array($params)) {
            return self::error_response('invalid_job_params', 'Job params must be an object/array', 400);
        }

        $validation = self::validate_job_params($kind, $params);
        if (is_wp_error($validation)) {
            return self::error_response((string) $validation->get_error_code(), $validation->get_error_message(), 400);
        }

        $sync_fallback_raw = $payload['sync_fallback'] ?? false;
        $sync_fallback = $sync_fallback_raw === true
            || in_array(strtolower(trim((string) $sync_fallback_raw)), ['1', 'true', 'yes'], true);

        $job_id = self::generate_job_id();
        $now = time();
        $job = [
            'job_id'      => $job_id,
            'kind'        => $kind,
            'status'      => 'queued',
            'params'      => $params,
            'created_at'  => $now,
            'updated_at'  => $now,
            'started_at'  => null,
            'finished_at' => null,
            'http_status' => null,
            'result'      => null,
            'error'       => null,
        ];

        $jobs = self::load_jobs();
        $jobs[$job_id] = $job;
        self::save_jobs($jobs);

        if ($sync_fallback) {
            self::execute_scheduled_job($job_id);
            $reloaded = self::load_jobs();
            $final_job = $reloaded[$job_id] ?? $job;
            return new WP_REST_Response([
                'ok'            => ($final_job['status'] ?? '') === 'completed',
                'sync_fallback' => true,
                'job'           => self::format_job_public($final_job),
            ], 200);
        }

        $scheduled = function_exists('wp_schedule_single_event')
            ? (bool) wp_schedule_single_event($now, 'azom_ops_run_job', [$job_id])
            : false;
        if ($scheduled && function_exists('spawn_cron')) {
            @spawn_cron();
        }

        return new WP_REST_Response([
            'ok'              => true,
            'sync_fallback'   => false,
            'cron_scheduled'  => $scheduled,
            'disable_wp_cron' => defined('DISABLE_WP_CRON') && (bool) DISABLE_WP_CRON,
            'job'             => self::format_job_public($job),
        ], 202);
    }

    public static function handle_get_job(WP_REST_Request $request): WP_REST_Response {
        $job_id = trim((string) ($request->get_param('job_id') ?? ''));
        if ($job_id === '' || preg_match('/^[a-zA-Z0-9_-]{4,64}$/', $job_id) !== 1) {
            return self::error_response('invalid_job_id', 'Invalid job_id', 400);
        }

        $jobs = self::load_jobs();
        if (!isset($jobs[$job_id]) || !is_array($jobs[$job_id])) {
            return self::error_response('job_not_found', 'Job not found or expired', 404);
        }

        return new WP_REST_Response([
            'ok'  => true,
            'job' => self::format_job_public($jobs[$job_id]),
        ], 200);
    }

    public static function handle_list_jobs(WP_REST_Request $request): WP_REST_Response {
        $status_filter = strtolower(trim((string) ($request->get_param('status') ?? '')));
        $kind_filter = strtolower(trim((string) ($request->get_param('kind') ?? '')));

        $jobs = self::load_jobs();
        $list = [];
        foreach ($jobs as $job) {
            if (!is_array($job)) {
                continue;
            }
            if ($status_filter !== '' && strtolower((string) ($job['status'] ?? '')) !== $status_filter) {
                continue;
            }
            if ($kind_filter !== '' && strtolower((string) ($job['kind'] ?? '')) !== $kind_filter) {
                continue;
            }
            $list[] = self::format_job_public($job);
        }

        usort($list, static function (array $a, array $b): int {
            return (int) ($b['created_at'] ?? 0) <=> (int) ($a['created_at'] ?? 0);
        });

        return new WP_REST_Response([
            'ok'    => true,
            'jobs'  => $list,
            'total' => count($list),
        ], 200);
    }

    public static function execute_scheduled_job(string $job_id): void {
        $clean_id = trim($job_id);
        if ($clean_id === '') {
            return;
        }
        $jobs = self::load_jobs();
        if (!isset($jobs[$clean_id]) || !is_array($jobs[$clean_id])) {
            return;
        }
        $job = $jobs[$clean_id];
        if (($job['status'] ?? '') !== 'queued') {
            return;
        }

        $now = time();
        $job['status'] = 'running';
        $job['started_at'] = $now;
        $job['updated_at'] = $now;
        $jobs[$clean_id] = $job;
        self::save_jobs($jobs);

        $kind = (string) ($job['kind'] ?? '');
        $params = is_array($job['params'] ?? null) ? $job['params'] : [];
        $http_status = 500;
        $result_data = null;
        $error_msg = null;

        try {
            $response = self::dispatch_job_handler($kind, $params);
            if ($response instanceof WP_REST_Response) {
                $http_status = (int) $response->get_status();
                $data = $response->get_data();
                $result_data = is_array($data) ? $data : ['value' => $data];
                if ($http_status >= 200 && $http_status < 400 && !empty($result_data['ok'])) {
                    $status = 'completed';
                } else {
                    $status = 'failed';
                    $error_msg = self::scrub_error((string) ($result_data['error'] ?? ('Handler returned HTTP ' . $http_status)));
                }
            } else {
                $status = 'failed';
                $error_msg = 'Unexpected non-response from job handler';
            }
        } catch (\Throwable $e) {
            $status = 'failed';
            $error_msg = self::scrub_error($e->getMessage());
        }

        $done_at = time();
        $jobs = self::load_jobs();
        if (isset($jobs[$clean_id]) && is_array($jobs[$clean_id])) {
            $jobs[$clean_id]['status'] = $status;
            $jobs[$clean_id]['updated_at'] = $done_at;
            $jobs[$clean_id]['finished_at'] = $done_at;
            $jobs[$clean_id]['http_status'] = $http_status;
            $jobs[$clean_id]['result'] = $result_data;
            $jobs[$clean_id]['error'] = $error_msg;
            self::save_jobs($jobs);
        }
    }

    private static function dispatch_job_handler(string $kind, array $params): WP_REST_Response {
        if ($kind === 'plugin_update') {
            if (!class_exists('Azom_Ops_Bridge_Plugins') || !method_exists(Azom_Ops_Bridge_Plugins::class, 'handle_update')) {
                return self::error_response('handler_unavailable', 'Plugin update handler unavailable', 500);
            }
            $req = self::build_json_rest_request('/azom-ops/v1/plugins/update', $params);
            return Azom_Ops_Bridge_Plugins::handle_update($req);
        }

        if ($kind === 'security_audit') {
            if (!class_exists('Azom_Ops_Bridge_Diagnostics') || !method_exists(Azom_Ops_Bridge_Diagnostics::class, 'handle_security_audit')) {
                return self::error_response('handler_unavailable', 'Security audit handler unavailable', 500);
            }
            $req = new WP_REST_Request('GET', '/azom-ops/v1/security/audit');
            $query = [];
            if (!empty($params['include_checksums'])) {
                $query['include_checksums'] = '1';
            }
            $req->set_query_params($query);
            return Azom_Ops_Bridge_Diagnostics::handle_security_audit($req);
        }

        if ($kind === 'seo_batch_meta') {
            if (!class_exists('Azom_Ops_Bridge_Seo') || !method_exists(Azom_Ops_Bridge_Seo::class, 'handle_batch_update_meta')) {
                return self::error_response('handler_unavailable', 'SEO batch meta handler unavailable', 500);
            }
            $req = self::build_json_rest_request('/azom-ops/v1/seo/meta/batch', $params);
            return Azom_Ops_Bridge_Seo::handle_batch_update_meta($req);
        }

        if ($kind === 'seo_batch_media') {
            if (!class_exists('Azom_Ops_Bridge_Seo') || !method_exists(Azom_Ops_Bridge_Seo::class, 'handle_batch_update_media')) {
                return self::error_response('handler_unavailable', 'SEO batch media handler unavailable', 500);
            }
            $req = self::build_json_rest_request('/azom-ops/v1/seo/media/batch', $params);
            return Azom_Ops_Bridge_Seo::handle_batch_update_media($req);
        }

        return self::error_response('invalid_job_kind', 'Unsupported job kind', 400);
    }

    private static function build_json_rest_request(string $route, array $params): WP_REST_Request {
        $req = new WP_REST_Request('POST', $route);
        $req->set_header('Content-Type', 'application/json');
        $encoded = wp_json_encode($params, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $req->set_body(is_string($encoded) ? $encoded : '{}');
        return $req;
    }

    private static function validate_job_params(string $kind, array $params) {
        if ($kind === 'plugin_update') {
            $change_id = trim((string) ($params['change_id'] ?? ''));
            $plugin_file = trim((string) ($params['plugin_file'] ?? ($params['plugin'] ?? '')));
            if ($change_id === '' || $plugin_file === '') {
                return new WP_Error('invalid_job_params', 'plugin_update requires change_id and plugin_file.');
            }
            return true;
        }
        if ($kind === 'seo_batch_meta' || $kind === 'seo_batch_media') {
            $change_id = trim((string) ($params['change_id'] ?? ''));
            $items = $params['items'] ?? null;
            if ($change_id === '' || !is_array($items) || empty($items)) {
                return new WP_Error('invalid_job_params', $kind . ' requires change_id and non-empty items array.');
            }
            if (count($items) > 50) {
                return new WP_Error('batch_limit_exceeded', $kind . ' supports at most 50 items.');
            }
            return true;
        }
        return true;
    }

    private static function load_jobs(): array {
        $raw = get_option(self::JOBS_OPTION, []);
        if (!is_array($raw)) {
            return [];
        }
        $pruned = self::prune_jobs($raw);
        if (count($pruned) !== count($raw)) {
            update_option(self::JOBS_OPTION, $pruned, false);
        }
        return $pruned;
    }

    private static function save_jobs(array $jobs): void {
        $pruned = self::prune_jobs($jobs);
        update_option(self::JOBS_OPTION, $pruned, false);
    }

    private static function prune_jobs(array $jobs): array {
        $cutoff = time() - self::JOB_TTL_SECONDS;
        $valid = [];
        foreach ($jobs as $id => $job) {
            if (!is_array($job)) {
                continue;
            }
            $created = (int) ($job['created_at'] ?? 0);
            if ($created > 0 && $created < $cutoff) {
                continue;
            }
            $valid[(string) $id] = $job;
        }
        if (count($valid) > self::MAX_JOBS) {
            uasort($valid, static function (array $a, array $b): int {
                return (int) ($b['created_at'] ?? 0) <=> (int) ($a['created_at'] ?? 0);
            });
            $valid = array_slice($valid, 0, self::MAX_JOBS, true);
        }
        return $valid;
    }

    private static function format_job_public(array $job): array {
        return [
            'job_id'       => (string) ($job['job_id'] ?? ''),
            'kind'         => (string) ($job['kind'] ?? ''),
            'status'       => (string) ($job['status'] ?? 'queued'),
            'created_at'   => (int) ($job['created_at'] ?? 0),
            'updated_at'   => (int) ($job['updated_at'] ?? 0),
            'started_at'   => isset($job['started_at']) ? (int) $job['started_at'] : null,
            'finished_at'  => isset($job['finished_at']) ? (int) $job['finished_at'] : null,
            'created_gmt'  => !empty($job['created_at']) ? gmdate('Y-m-d\TH:i:s\Z', (int) $job['created_at']) : '',
            'finished_gmt' => !empty($job['finished_at']) ? gmdate('Y-m-d\TH:i:s\Z', (int) $job['finished_at']) : null,
            'http_status'  => isset($job['http_status']) ? (int) $job['http_status'] : null,
            'result'       => $job['result'] ?? null,
            'error'        => $job['error'] ?? null,
        ];
    }

    private static function generate_job_id(): string {
        try {
            return 'job-' . bin2hex(random_bytes(8));
        } catch (\Throwable $e) {
            $token = function_exists('wp_generate_password') ? wp_generate_password(16, false, false) : uniqid('', true);
            return 'job-' . preg_replace('/[^A-Za-z0-9]/', '', (string) $token);
        }
    }

    private static function scrub_error(string $text): string {
        if (class_exists('Azom_Ops_Bridge_Plugins') && is_callable([Azom_Ops_Bridge_Plugins::class, 'scrub_text'])) {
            return (string) Azom_Ops_Bridge_Plugins::scrub_text($text);
        }
        if (defined('ABSPATH') && ABSPATH !== '') {
            $text = str_replace(rtrim((string) ABSPATH, '/\\'), '<ABSPATH>', $text);
        }
        return $text;
    }
}
