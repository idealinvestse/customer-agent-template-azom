<?php

if (!defined('ABSPATH')) {
    exit;
}

final class Azom_Ops_Bridge_Snapshots {
    private const ALLOWED_EXTENSIONS = ['php', 'css', 'scss', 'js', 'json', 'txt', 'md', 'html', 'pot', 'po'];
    private const ALLOWED_OPS = ['created', 'updated', 'deleted'];
    private const ALLOWED_COMPONENT_KINDS = ['theme', 'plugin', 'mu_plugin'];
    private const BLOCKED_SLUGS = ['woocommerce', 'azom-ops-bridge'];
    private const BLOCKED_DROPIN_FILES = [
        'advanced-cache.php',
        'db.php',
        'db-error.php',
        'install.php',
        'maintenance.php',
        'object-cache.php',
        'php-error.php',
        'fatal-error-handler.php',
        'sunrise.php',
        'blog-deleted.php',
        'blog-inactive.php',
        'blog-suspended.php',
    ];
    private const EXCLUDED_DIRS = ['vendor', 'node_modules', '.git', 'uploads'];
    private const SENSITIVE_EXTENSIONS = ['pem', 'key', 'sql', 'bak'];
    private const MAX_FILE_BYTES = 65536;
    private const MAX_APPLY_FILES = 50;
    private const MAX_APPLY_TOTAL_BYTES = 1048576;
    private const MAX_SNAPSHOT_READ_BYTES = 1048576;
    private const MAX_STORED_SNAPSHOTS = 50;
    private const MAX_SNAPSHOT_TOTAL_BYTES = 52428800;
    private const MAX_THEME_JSON_BYTES = 131072;
    private const APPLY_LOCK_TRANSIENT = 'azom_ops_apply_lock';
    private const APPLY_LOCK_OPTION = 'azom_ops_apply_lock_atomic';
    private const APPLY_LOCK_TTL_SECONDS = 120;
    /** @var resource|null */
    private static $apply_lock_fp = null;

    private static function error_response(
        string $error_code,
        string $message,
        int $status = 400,
        bool $retryable = false,
        array $extra = []
    ): WP_REST_Response {
        if (class_exists('Azom_Ops_Bridge_Auth') && method_exists('Azom_Ops_Bridge_Auth', 'error_response')) {
            return Azom_Ops_Bridge_Auth::error_response($error_code, $message, $status, $retryable, $extra);
        }
        $body = array_merge($extra, [
            'ok'         => false,
            'error_code' => $error_code,
            'error'      => $message,
            'retryable'  => $retryable,
        ]);
        return new WP_REST_Response($body, $status);
    }

    private static function blocked_slugs(): array {
        $slugs = self::BLOCKED_SLUGS;
        $dynamic = strtolower(basename(dirname(__DIR__)));
        if ($dynamic !== '' && !in_array($dynamic, $slugs, true)) {
            $slugs[] = $dynamic;
        }
        return $slugs;
    }

    private static function is_self_protected_name(string $name): bool {
        $lower = strtolower(trim($name));
        if ($lower === '') {
            return false;
        }
        $blocked = self::blocked_slugs();
        if (in_array($lower, $blocked, true)) {
            return true;
        }
        if ($lower === 'azom-ops-bridge.php') {
            return true;
        }
        $dynamic = strtolower(basename(dirname(__DIR__)));
        return $dynamic !== '' && $lower === ($dynamic . '.php');
    }

    private static function harden_vault_dir(string $dir): bool {
        $ok = true;
        if (!@chmod($dir, 0700) && (fileperms($dir) & 0777) !== 0700) {
            $ok = false;
        }
        $files = [
            '.htaccess' => "Deny from all\n<IfModule mod_authz_core.c>\nRequire all denied\n</IfModule>\n",
            'web.config' => "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<configuration><system.webServer><authorization><deny users=\"*\" /></authorization></system.webServer></configuration>\n",
            'index.php' => "<?php\n// Silence is golden.\n",
        ];
        foreach ($files as $name => $content) {
            $path = $dir . '/' . $name;
            if (!is_file($path)) {
                if (@file_put_contents($path, $content) === false) {
                    $ok = false;
                    continue;
                }
            }
            @chmod($path, 0600);
        }
        return $ok;
    }

    public static function vault_root_dir(): string {
        if (defined('AZOM_OPS_VAULT_DIR') && is_string(AZOM_OPS_VAULT_DIR) && trim((string) AZOM_OPS_VAULT_DIR) !== '') {
            $custom = rtrim(trim((string) AZOM_OPS_VAULT_DIR), '/\\');
            $parent_custom = dirname($custom);
            if ($custom !== '' && !@is_link($custom) && (is_dir($custom) || (is_dir($parent_custom) && @is_writable($parent_custom)))) {
                $ok = is_dir($custom) || (function_exists('wp_mkdir_p') ? wp_mkdir_p($custom) : @mkdir($custom, 0700, true));
                if ($ok && !@is_link($custom) && @is_writable($custom)) {
                    if (self::harden_vault_dir($custom)) {
                        return $custom;
                    }
                }
            }
        }

        // Prefer storing snapshots/backups one directory ABOVE ABSPATH (outside webroot)
        // when open_basedir and filesystem permissions allow it (prevents Nginx static reads).
        $abspath = defined('ABSPATH') ? rtrim(str_replace('\\', '/', (string) ABSPATH), '/') : '';
        if ($abspath !== '' && dirname($abspath) !== '' && dirname($abspath) !== $abspath) {
            $above_dir = dirname($abspath) . '/azom-ops-vault';
            $above_parent = dirname($above_dir);
            $can_above = !@is_link($above_parent) && !@is_link($above_dir) && (
                (@is_dir($above_dir) && @is_writable($above_dir))
                || (@is_dir($above_parent) && @is_writable($above_parent))
            );
            if ($can_above) {
                $ok = @is_dir($above_dir) || (function_exists('wp_mkdir_p') ? @wp_mkdir_p($above_dir) : @mkdir($above_dir, 0700, true));
                if ($ok && !@is_link($above_dir) && @is_writable($above_dir)) {
                    if (self::harden_vault_dir($above_dir)) {
                        return $above_dir;
                    }
                }
            }
        }

        $content_dir = defined('WP_CONTENT_DIR') ? rtrim((string) WP_CONTENT_DIR, '/\\') : '';
        if ($content_dir !== '' && !is_link($content_dir) && is_dir($content_dir)) {
            $vault_root = $content_dir . '/azom-ops-vault';
            $can_try_primary = !is_link($vault_root) && (
                (is_dir($vault_root) && is_writable($vault_root))
                || is_writable($content_dir)
            );
            if ($can_try_primary) {
                $vault_ok = is_dir($vault_root) || (function_exists('wp_mkdir_p') ? wp_mkdir_p($vault_root) : @mkdir($vault_root, 0700, true));
                if ($vault_ok && !is_link($vault_root) && is_writable($vault_root)) {
                    if (self::harden_vault_dir($vault_root)) {
                        return $vault_root;
                    }
                }
            }
        }

        return '';
    }

    public static function is_vault_outside_webroot(): bool {
        $dir = self::snapshot_dir();
        if ($dir === '') {
            return false;
        }
        $abspath = defined('ABSPATH') ? rtrim(str_replace('\\', '/', (string) ABSPATH), '/') : '';
        $content_dir = defined('WP_CONTENT_DIR') ? rtrim(str_replace('\\', '/', (string) WP_CONTENT_DIR), '/') : '';
        $real_dir = realpath($dir);
        $norm_dir = rtrim(str_replace('\\', '/', $real_dir !== false ? $real_dir : $dir), '/');
        if ($abspath !== '') {
            $real_abs = realpath($abspath);
            $norm_abs = rtrim(str_replace('\\', '/', $real_abs !== false ? $real_abs : $abspath), '/');
            if ($norm_abs !== '' && ($norm_dir === $norm_abs || strpos($norm_dir . '/', $norm_abs . '/') === 0)) {
                return false;
            }
        }
        if ($content_dir !== '') {
            $real_cnt = realpath($content_dir);
            $norm_cnt = rtrim(str_replace('\\', '/', $real_cnt !== false ? $real_cnt : $content_dir), '/');
            if ($norm_cnt !== '' && ($norm_dir === $norm_cnt || strpos($norm_dir . '/', $norm_cnt . '/') === 0)) {
                return false;
            }
        }
        return true;
    }

    public static function snapshot_dir(): string {
        $vault_root = self::vault_root_dir();
        if ($vault_root !== '' && !is_link($vault_root)) {
            $primary = $vault_root . '/snapshots';
            if (!is_link($primary)) {
                $snap_ok = is_dir($primary) || (function_exists('wp_mkdir_p') ? wp_mkdir_p($primary) : @mkdir($primary, 0700, true));
                if ($snap_ok && !is_link($primary) && is_writable($primary)) {
                    if (self::harden_vault_dir($primary)) {
                        return $primary;
                    }
                }
            }
        }

        $upload = function_exists('wp_upload_dir') ? wp_upload_dir() : [];
        if (!empty($upload['error']) || empty($upload['basedir'])) {
            return '';
        }
        $dir = rtrim((string) $upload['basedir'], '/\\') . '/azom-ops-snapshots';
        if (is_link($dir)) {
            return '';
        }
        if (!is_dir($dir) && !wp_mkdir_p($dir)) {
            return '';
        }
        if (!self::harden_vault_dir($dir)) {
            return '';
        }
        return $dir;
    }

    public static function is_vault_in_uploads(): bool {
        $dir = self::snapshot_dir();
        if ($dir === '') {
            return false;
        }
        $upload = function_exists('wp_upload_dir') ? wp_upload_dir() : [];
        $basedir = !empty($upload['basedir']) ? (string) $upload['basedir'] : '';
        if ($basedir === '') {
            return false;
        }
        $real_dir = realpath($dir);
        $real_up = realpath($basedir);
        $norm_dir = rtrim(str_replace('\\', '/', $real_dir !== false ? $real_dir : $dir), '/');
        $norm_up = rtrim(str_replace('\\', '/', $real_up !== false ? $real_up : $basedir), '/');
        if ($norm_up === '') {
            return false;
        }
        return $norm_dir === $norm_up || strpos($norm_dir . '/', $norm_up . '/') === 0;
    }

    public static function list_local_snapshots(): array {
        $dir = self::snapshot_dir();
        if ($dir === '' || !is_dir($dir)) {
            return [];
        }
        $files = glob($dir . '/snap-*.json') ?: [];
        usort($files, static function (string $a, string $b): int {
            return (int) @filemtime($b) <=> (int) @filemtime($a);
        });
        $out = [];
        foreach (array_slice($files, 0, 20) as $file) {
            if (!is_link($file) && is_file($file)) {
                $out[] = basename($file);
            }
        }
        return $out;
    }

    public static function prune_snapshots(
        int $max_count = self::MAX_STORED_SNAPSHOTS,
        int $max_bytes = self::MAX_SNAPSHOT_TOTAL_BYTES
    ): array {
        $max_count = max(0, $max_count);
        $max_bytes = max(0, $max_bytes);
        $dir = self::snapshot_dir();
        if ($dir === '' || !is_dir($dir) || is_link($dir)) {
            return [
                'ok'              => true,
                'deleted_count'   => 0,
                'freed_bytes'     => 0,
                'remaining_count' => 0,
                'remaining_bytes' => 0,
            ];
        }
        $raw_files = glob($dir . '/snap-*.json') ?: [];
        $items = [];
        foreach ($raw_files as $file) {
            if (is_link($file) || !is_file($file)) {
                continue;
            }
            $sz = @filesize($file);
            $mt = @filemtime($file);
            $items[] = [
                'path'  => $file,
                'name'  => basename($file),
                'size'  => $sz !== false ? (int) $sz : 0,
                'mtime' => $mt !== false ? (int) $mt : 0,
            ];
        }
        usort($items, static function (array $a, array $b): int {
            $cmp = $b['mtime'] <=> $a['mtime'];
            return $cmp !== 0 ? $cmp : strcmp($b['name'], $a['name']);
        });

        $kept_count = 0;
        $kept_bytes = 0;
        $deleted_count = 0;
        $freed_bytes = 0;

        foreach ($items as $item) {
            $sz = $item['size'];
            if ($kept_count >= $max_count || ($kept_bytes + $sz) > $max_bytes) {
                if (@unlink($item['path'])) {
                    $deleted_count++;
                    $freed_bytes += $sz;
                    continue;
                }
            }
            $kept_count++;
            $kept_bytes += $sz;
        }

        return [
            'ok'              => true,
            'deleted_count'   => $deleted_count,
            'freed_bytes'     => $freed_bytes,
            'remaining_count' => $kept_count,
            'remaining_bytes' => $kept_bytes,
        ];
    }

    public static function handle_get_snapshot(WP_REST_Request $request): WP_REST_Response {
        $kind = sanitize_key((string) $request->get_param('kind'));
        if ($kind === 'theme_file' || $kind === 'plugin_file' || $kind === 'mu_plugin_file' || $kind === 'mu_plugin') {
            if ($kind === 'theme_file') {
                $comp_kind = 'theme';
            } elseif ($kind === 'plugin_file') {
                $comp_kind = 'plugin';
            } else {
                $comp_kind = 'mu_plugin';
            }
            $slug = trim((string) $request->get_param('slug'));
            $rel  = (string) $request->get_param('path');
            $resolved = self::resolve_component_file($comp_kind, $slug, $rel, false);
            if (is_wp_error($resolved)) {
                if ($comp_kind === 'mu_plugin' && $resolved->get_error_code() === 'missing_mu_dir') {
                    return new WP_REST_Response([
                        'ok'      => true,
                        'kind'    => $kind,
                        'exists'  => false,
                        'sha256'  => hash('sha256', ''),
                        'bytes'   => 0,
                        'content' => '',
                    ], 200);
                }
                return self::error_response((string) $resolved->get_error_code(), $resolved->get_error_message(), 400);
            }
            $exists = is_file($resolved);
            if ($exists) {
                $sz = @filesize($resolved);
                if ($sz === false || $sz > self::MAX_SNAPSHOT_READ_BYTES) {
                    return self::error_response('file_too_large', 'Target file exceeds snapshot read limit', 413);
                }
            }
            $bytes = '';
            if ($exists) {
                $read = file_get_contents($resolved);
                if ($read === false) {
                    return self::error_response('read_failed', 'Failed to read file', 500, true);
                }
                $bytes = $read;
            }
            return new WP_REST_Response([
                'ok'      => true,
                'kind'    => $kind,
                'exists'  => $exists,
                'sha256'  => hash('sha256', $bytes),
                'bytes'   => strlen($bytes),
                'content' => base64_encode($bytes),
            ], 200);
        }

        if ($kind === 'settings') {
            $data = [
                'title'       => (string) get_option('blogname', ''),
                'description' => (string) get_option('blogdescription', ''),
            ];
            $sha = self::canonical_sha256($data);
            if ($sha === '') {
                return self::error_response('json_encode_failed', 'Snapshot JSON encoding failed', 500);
            }
            return new WP_REST_Response(['ok' => true, 'kind' => 'settings', 'data' => $data, 'sha256' => $sha], 200);
        }

        if ($kind === 'page' || $kind === 'post') {
            $id = absint($request->get_param('id'));
            $post = $id > 0 ? get_post($id) : null;
            if (!$post || $post->post_type !== $kind) {
                return self::error_response('not_found', 'Not found', 404);
            }
            $data = [
                'id'           => (int) $post->ID,
                'title'        => (string) $post->post_title,
                'content'      => (string) $post->post_content,
                'status'       => (string) $post->post_status,
                'modified_gmt' => (string) $post->post_modified_gmt,
            ];
            $sha = self::canonical_sha256($data);
            if ($sha === '') {
                return self::error_response('json_encode_failed', 'Snapshot JSON encoding failed', 500);
            }
            return new WP_REST_Response(['ok' => true, 'kind' => $kind, 'data' => $data, 'sha256' => $sha], 200);
        }

        return self::error_response('unsupported_kind', 'Unsupported snapshot kind', 400);
    }

    public static function handle_apply(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }
        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (!preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id)) {
            return self::error_response('invalid_change_id', 'Invalid change_id', 400);
        }
        $comp_kind = sanitize_key((string) ($payload['kind'] ?? ''));
        $slug      = trim((string) ($payload['slug'] ?? ''));
        $files     = $payload['files'] ?? null;
        if (!in_array($comp_kind, self::ALLOWED_COMPONENT_KINDS, true) || !is_array($files) || !$files) {
            return self::error_response('invalid_payload', 'Invalid apply payload', 400);
        }
        if (count($files) > self::MAX_APPLY_FILES) {
            return self::error_response('too_many_files', 'Too many files in apply payload (max 50).', 400);
        }

        $dry_run = !empty($payload['dry_run']);

        $canary_paths = ['/'];
        if (array_key_exists('canary_paths', $payload) && $payload['canary_paths'] !== null) {
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'sanitize_canary_paths')) {
                $sanitized = Azom_Ops_Bridge_Ops::sanitize_canary_paths($payload['canary_paths']);
                if (is_wp_error($sanitized)) {
                    return self::error_response((string) $sanitized->get_error_code(), $sanitized->get_error_message(), 400);
                }
                $canary_paths = $sanitized;
            }
        }

        $snap_dir = self::snapshot_dir();
        if ($snap_dir === '') {
            return self::error_response('snapshot_dir_unavailable', 'Snapshot storage directory unavailable', 500, true);
        }
        $snap_path = $snap_dir . '/snap-' . $change_id . '.json';
        if (is_file($snap_path)) {
            return self::error_response('duplicate_change_id', 'Snapshot already exists for change_id.', 409);
        }

        $pre_state   = [];
        $targets     = [];
        $total_bytes = 0;

        foreach ($files as $item) {
            if (!is_array($item)) {
                return self::error_response('invalid_file_entry', 'Invalid file entry', 400);
            }
            $rel = (string) ($item['path'] ?? '');
            $op  = (string) ($item['op'] ?? 'updated');
            if (!in_array($op, self::ALLOWED_OPS, true)) {
                return self::error_response('unsupported_op', 'Unsupported file operation', 400, false, ['path' => $rel]);
            }
            $expected_sha = (string) ($item['expected_before_sha256'] ?? '');
            $resolved = self::resolve_component_file($comp_kind, $slug, $rel, !$dry_run && $op !== 'deleted');
            $mu_root_missing_on_dry_run = false;
            if (is_wp_error($resolved)) {
                if ($dry_run && $comp_kind === 'mu_plugin' && $op !== 'deleted' && $resolved->get_error_code() === 'missing_mu_dir') {
                    $mu_root_missing_on_dry_run = true;
                    $resolved = self::dry_run_mu_target_path($slug, $rel);
                    if (is_wp_error($resolved)) {
                        return self::error_response((string) $resolved->get_error_code(), $resolved->get_error_message(), 400, false, ['path' => $rel]);
                    }
                } else {
                    return self::error_response((string) $resolved->get_error_code(), $resolved->get_error_message(), 400, false, ['path' => $rel]);
                }
            }

            $exists = !$mu_root_missing_on_dry_run && is_file($resolved);
            if ($op === 'created' && $exists) {
                return self::error_response('target_exists', 'Target file already exists for create', 409, false, ['path' => $rel]);
            }
            $prev_bytes = null;
            if ($exists) {
                $read = file_get_contents($resolved);
                if ($read === false) {
                    return self::error_response('unreadable_target', 'Unreadable target file', 500, true, ['path' => $rel]);
                }
                $prev_bytes = $read;
            }
            if ($expected_sha !== '') {
                $actual_sha = $prev_bytes !== null ? hash('sha256', $prev_bytes) : hash('sha256', '');
                if (!hash_equals($expected_sha, $actual_sha)) {
                    return self::error_response('stale_digest', 'Stale target digest mismatch', 409, false, ['path' => $rel]);
                }
            }

            $prev_mode = 0644;
            if ($exists) {
                $perms = @fileperms($resolved);
                if ($perms !== false) {
                    $prev_mode = $perms & 0777;
                }
            }

            $new_bytes = null;
            if ($op !== 'deleted') {
                $b64 = (string) ($item['content_b64'] ?? '');
                $decoded = base64_decode($b64, true);
                if ($decoded === false || strlen($decoded) > self::MAX_FILE_BYTES) {
                    return self::error_response('invalid_file_bytes', 'Invalid or oversized file bytes', 400, false, ['path' => $rel]);
                }
                $total_bytes += strlen($decoded);
                if ($total_bytes > self::MAX_APPLY_TOTAL_BYTES) {
                    return self::error_response('payload_too_large', 'Total apply payload exceeds 1 MiB limit.', 413);
                }
                $ext = strtolower(pathinfo($resolved, PATHINFO_EXTENSION));
                if ($ext === 'php' && !self::php_tokens_valid($decoded)) {
                    return self::error_response('invalid_php_syntax', 'PHP tokenizer check failed', 422, false, ['path' => $rel]);
                }
                if ($ext === 'json') {
                    json_decode($decoded, true);
                    if (json_last_error() !== JSON_ERROR_NONE) {
                        return self::error_response('invalid_json_file', 'JSON syntax check failed: ' . json_last_error_msg(), 422, false, ['path' => $rel]);
                    }
                }
                $new_bytes = $decoded;
            }

            $created_dirs = (!$dry_run && $op !== 'deleted')
                ? self::collect_nonexistent_parent_dirs($resolved, $comp_kind, $slug)
                : [];

            $pre_state[$rel] = [
                'resolved'     => $resolved,
                'existed'      => $exists,
                'bytes'        => $prev_bytes,
                'mode'         => $prev_mode,
                'created_dirs' => $created_dirs,
            ];
            $targets[] = [
                'rel'      => $rel,
                'op'       => $op,
                'resolved' => $resolved,
                'bytes'    => $new_bytes,
                'mode'     => $prev_mode,
            ];
        }

        if ($dry_run) {
            return new WP_REST_Response([
                'ok'              => true,
                'dry_run'         => true,
                'change_id'       => $change_id,
                'files_validated' => count($targets),
                'total_bytes'     => $total_bytes,
                'canary_paths'    => $canary_paths,
            ], 200);
        }

        if (!self::acquire_apply_lock($change_id)) {
            return self::error_response('apply_lock_busy', 'Another apply operation is currently in progress.', 409, true);
        }

        try {
            if (is_file($snap_path)) {
                return self::error_response('duplicate_change_id', 'Snapshot already exists for change_id.', 409);
            }

            // Persist local pre-change snapshot copy before touching target files.
            $encoded_snap = [];
            foreach ($pre_state as $rel => $st) {
                $encoded_snap[$rel] = [
                    'existed' => $st['existed'],
                    'mode'    => $st['mode'],
                    'b64'     => $st['bytes'] !== null ? base64_encode($st['bytes']) : '',
                ];
            }
            $snap_json = wp_json_encode(['change_id' => $change_id, 'kind' => $comp_kind, 'slug' => $slug, 'files' => $encoded_snap]);
            if ($snap_json === false || @file_put_contents($snap_path, $snap_json, LOCK_EX) === false) {
                return self::error_response('snapshot_write_failed', 'Failed to persist local snapshot', 500, true);
            }
            @chmod($snap_path, 0600);
            self::prune_snapshots();

            $written_rels = [];
            foreach ($targets as $t) {
                if ($t['op'] === 'deleted') {
                    if (is_file($t['resolved'])) {
                        if (!@unlink($t['resolved'])) {
                            $rb_errors = self::restore_pre_state(array_intersect_key($pre_state, array_flip($written_rels)));
                            return self::error_response(
                                'unlink_failed',
                                'Failed to unlink target file; reverted.',
                                500,
                                true,
                                [
                                    'path'            => $t['rel'],
                                    'auto_reverted'   => empty($rb_errors),
                                    'rollback_errors' => $rb_errors,
                                ]
                            );
                        }
                        self::invalidate_opcache($t['resolved']);
                    }
                    $written_rels[] = $t['rel'];
                    continue;
                }
                if (!self::atomic_write_target($t['resolved'], (string) $t['bytes'], (int) $t['mode'])) {
                    $rb_errors = self::restore_pre_state(array_intersect_key($pre_state, array_flip($written_rels)));
                    return self::error_response(
                        'write_failed',
                        'Failed to write target file atomically; reverted.',
                        500,
                        true,
                        [
                            'path'            => $t['rel'],
                            'auto_reverted'   => empty($rb_errors),
                            'rollback_errors' => $rb_errors,
                        ]
                    );
                }
                $written_rels[] = $t['rel'];
            }

            // Flush caches BEFORE the loopback probe so stale page cache cannot mask a PHP fatal.
            // DB-backed nonces in Azom_Ops_Bridge_Auth remain intact across wp_cache_flush().
            Azom_Ops_Bridge_Ops::flush_all_caches();

            // Loopback health probe — auto-rollback immediately on failure or fatal body markers.
            $probe = self::run_canary_probe($canary_paths);
            $code = (int) ($probe['http_status'] ?? 500);
            $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
            if (empty($probe['ok']) || $code >= 400 || $code === 0) {
                $rb_errors = self::restore_pre_state($pre_state);
                Azom_Ops_Bridge_Ops::flush_all_caches();
                return self::error_response(
                    'canary_probe_failed',
                    'Post-apply loopback health probe failed; reverted automatically.',
                    500,
                    true,
                    [
                        'http_status'     => $code,
                        'auto_reverted'   => empty($rb_errors),
                        'rollback_errors' => $rb_errors,
                        'canary_results'  => $canary_results,
                    ]
                );
            }

            $resp = [
                'ok'             => true,
                'change_id'      => $change_id,
                'files_written'  => count($targets),
                'http_status'    => $code,
                'canary_results' => $canary_results,
            ];
            if (self::is_opcache_restricted() && function_exists('opcache_invalidate')) {
                $resp['opcache_warning'] = 'opcache_invalidate blocked by opcache.restrict_api';
            }
            return new WP_REST_Response($resp, 200);
        } finally {
            self::release_apply_lock();
        }
    }

    public static function acquire_apply_lock(string $change_id): bool {
        if (function_exists('get_transient') && get_transient(self::APPLY_LOCK_TRANSIENT) !== false) {
            return false;
        }
        $now = time();
        $vault_root = self::vault_root_dir();
        if ($vault_root !== '' && is_dir($vault_root) && is_writable($vault_root)) {
            $lock_path = $vault_root . '/.apply.lock';
            $fp = @fopen($lock_path, 'c+');
            if ($fp !== false) {
                if (@flock($fp, LOCK_EX | LOCK_NB)) {
                    @ftruncate($fp, 0);
                    @fwrite($fp, json_encode(['change_id' => $change_id, 'ts' => $now]) ?: $change_id);
                    @fflush($fp);
                    self::$apply_lock_fp = $fp;
                    if (function_exists('set_transient')) {
                        set_transient(self::APPLY_LOCK_TRANSIENT, $change_id, self::APPLY_LOCK_TTL_SECONDS);
                    }
                    return true;
                }
                @fclose($fp);
                return false;
            }
        }
        // Fallback atomic option lock when vault lockfile is unavailable.
        if (function_exists('get_option') && function_exists('add_option')) {
            $existing = get_option(self::APPLY_LOCK_OPTION, null);
            if (is_array($existing) && isset($existing['ts']) && ((int) $existing['ts'] + self::APPLY_LOCK_TTL_SECONDS) < $now) {
                delete_option(self::APPLY_LOCK_OPTION);
            }
            if (!add_option(self::APPLY_LOCK_OPTION, ['change_id' => $change_id, 'ts' => $now], '', false)) {
                return false;
            }
        }
        if (function_exists('set_transient')) {
            set_transient(self::APPLY_LOCK_TRANSIENT, $change_id, self::APPLY_LOCK_TTL_SECONDS);
        }
        return true;
    }

    public static function release_apply_lock(): void {
        if (is_resource(self::$apply_lock_fp)) {
            @flock(self::$apply_lock_fp, LOCK_UN);
            @fclose(self::$apply_lock_fp);
            self::$apply_lock_fp = null;
        }
        $vault_root = self::vault_root_dir();
        if ($vault_root !== '' && is_file($vault_root . '/.apply.lock')) {
            @unlink($vault_root . '/.apply.lock');
        }
        if (function_exists('delete_option')) {
            delete_option(self::APPLY_LOCK_OPTION);
        }
        if (function_exists('delete_transient')) {
            delete_transient(self::APPLY_LOCK_TRANSIENT);
        }
    }

    public static function handle_rollback(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }

        $change_id = trim((string) ($payload['change_id'] ?? ''));
        if (array_key_exists('change_id', $payload) || empty($payload['files'])) {
            if (!preg_match('/^[A-Za-z0-9_-]{4,48}$/', $change_id)) {
                return self::error_response('invalid_change_id', 'Invalid change_id', 400);
            }
        }

        $comp_kind = sanitize_key((string) ($payload['kind'] ?? ''));
        $slug      = trim((string) ($payload['slug'] ?? ''));
        $files     = $payload['files'] ?? null;

        // Honor change_id: allow restoring directly from local snapshot when files are omitted.
        if ((!is_array($files) || empty($files)) && $change_id !== '') {
            $snap_dir = self::snapshot_dir();
            $snap_file = $snap_dir !== '' ? ($snap_dir . '/snap-' . $change_id . '.json') : '';
            if ($snap_file === '' || is_link($snap_file) || !is_file($snap_file)) {
                return self::error_response('snapshot_not_found', 'Local snapshot not found for change_id.', 404);
            }
            $snap_raw = @file_get_contents($snap_file);
            $snap_data = is_string($snap_raw) ? json_decode($snap_raw, true) : null;
            if (!is_array($snap_data)) {
                return self::error_response('snapshot_corrupt', 'Local snapshot is unreadable or corrupt.', 500);
            }
            if (($snap_data['kind'] ?? '') === 'page') {
                return self::rollback_page_snapshot($change_id, $snap_data, $payload);
            }
            if (in_array((string) ($snap_data['kind'] ?? ''), ['elementor', 'site_strings', 'i18n_catalog'], true) && class_exists('Azom_Ops_Bridge_I18n')) {
                return Azom_Ops_Bridge_I18n::rollback_snapshot($change_id, $snap_data, $payload);
            }
            if (empty($snap_data['files']) || !is_array($snap_data['files'])) {
                return self::error_response('snapshot_corrupt', 'Local snapshot is unreadable or corrupt.', 500);
            }
            if ($comp_kind === '') {
                $comp_kind = sanitize_key((string) ($snap_data['kind'] ?? ''));
            }
            if ($slug === '') {
                $slug = trim((string) ($snap_data['slug'] ?? ''));
            }
            $files = [];
            foreach ($snap_data['files'] as $snap_rel => $snap_st) {
                if (!is_array($snap_st)) {
                    continue;
                }
                $existed = !empty($snap_st['existed']);
                $files[] = [
                    'path'        => (string) $snap_rel,
                    'op'          => $existed ? 'updated' : 'deleted',
                    'content_b64' => $existed ? (string) ($snap_st['b64'] ?? '') : '',
                ];
            }
        }

        if (!in_array($comp_kind, self::ALLOWED_COMPONENT_KINDS, true) || !is_array($files) || !$files) {
            return self::error_response('invalid_payload', 'Invalid rollback payload', 400);
        }
        if (count($files) > self::MAX_APPLY_FILES) {
            return self::error_response('too_many_files', 'Too many files in rollback payload (max 50).', 400);
        }

        $probe_health = !empty($payload['probe_health']);
        $canary_paths = ['/'];
        if (array_key_exists('canary_paths', $payload) && $payload['canary_paths'] !== null) {
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'sanitize_canary_paths')) {
                $sanitized = Azom_Ops_Bridge_Ops::sanitize_canary_paths($payload['canary_paths']);
                if (is_wp_error($sanitized)) {
                    return self::error_response((string) $sanitized->get_error_code(), $sanitized->get_error_message(), 400);
                }
                $canary_paths = $sanitized;
            }
        }

        // Pre-validate every rollback entry and capture pre-state before mutating disk so mid-loop failures revert cleanly.
        $validated = [];
        $pre_state = [];
        $total_bytes = 0;

        foreach ($files as $item) {
            if (!is_array($item)) {
                return self::error_response('invalid_file_entry', 'Invalid file entry', 400);
            }
            $rel = (string) ($item['path'] ?? '');
            $op  = (string) ($item['op'] ?? 'updated');
            if (!in_array($op, self::ALLOWED_OPS, true)) {
                return self::error_response('unsupported_op', 'Unsupported rollback op', 400, false, ['path' => $rel]);
            }
            $expected_sha = (string) ($item['expected_before_sha256'] ?? '');
            $resolved = self::resolve_component_file($comp_kind, $slug, $rel, $op !== 'deleted');
            if (is_wp_error($resolved)) {
                return self::error_response((string) $resolved->get_error_code(), $resolved->get_error_message(), 400, false, ['path' => $rel]);
            }
            $decoded = null;
            if ($op !== 'deleted') {
                $decoded = base64_decode((string) ($item['content_b64'] ?? ''), true);
                if ($decoded === false || strlen($decoded) > self::MAX_FILE_BYTES) {
                    return self::error_response('invalid_file_bytes', 'Invalid rollback bytes', 400, false, ['path' => $rel]);
                }
                $total_bytes += strlen($decoded);
                if ($total_bytes > self::MAX_APPLY_TOTAL_BYTES) {
                    return self::error_response('payload_too_large', 'Total rollback payload exceeds 1 MiB limit.', 413);
                }
                $ext = strtolower(pathinfo($resolved, PATHINFO_EXTENSION));
                if ($ext === 'php' && !self::php_tokens_valid($decoded)) {
                    return self::error_response('invalid_php_syntax', 'PHP tokenizer check failed', 422, false, ['path' => $rel]);
                }
                if ($ext === 'json') {
                    json_decode($decoded, true);
                    if (json_last_error() !== JSON_ERROR_NONE) {
                        return self::error_response('invalid_json_file', 'JSON syntax check failed: ' . json_last_error_msg(), 422, false, ['path' => $rel]);
                    }
                }
            }
            $existed = is_file($resolved);
            $prev_bytes = null;
            $mode = 0644;
            if ($existed) {
                $read = file_get_contents($resolved);
                if ($read === false) {
                    return self::error_response('unreadable_target', 'Unreadable rollback target', 500, true, ['path' => $rel]);
                }
                $prev_bytes = $read;
                $perms = @fileperms($resolved);
                if ($perms !== false) {
                    $mode = $perms & 0777;
                }
            }
            if ($expected_sha !== '') {
                $actual_sha = $prev_bytes !== null ? hash('sha256', $prev_bytes) : hash('sha256', '');
                if (!hash_equals($expected_sha, $actual_sha)) {
                    return self::error_response('stale_digest', 'Stale target digest mismatch', 409, false, ['path' => $rel]);
                }
            }
            $created_dirs = $op !== 'deleted'
                ? self::collect_nonexistent_parent_dirs($resolved, $comp_kind, $slug)
                : [];
            $pre_state[$rel] = [
                'resolved'     => $resolved,
                'existed'      => $existed,
                'bytes'        => $prev_bytes,
                'mode'         => $mode,
                'created_dirs' => $created_dirs,
            ];
            $validated[] = ['rel' => $rel, 'op' => $op, 'resolved' => $resolved, 'bytes' => $decoded, 'mode' => $mode];
        }

        $applied = 0;
        $written_rels = [];
        foreach ($validated as $entry) {
            if ($entry['op'] === 'deleted') {
                if (is_file($entry['resolved'])) {
                    if (!@unlink($entry['resolved'])) {
                        $rb_errors = self::restore_pre_state(array_intersect_key($pre_state, array_flip($written_rels)));
                        return self::error_response(
                            'rollback_unlink_failed',
                            'Rollback unlink failed; reverted earlier files.',
                            500,
                            true,
                            [
                                'path'            => $entry['rel'],
                                'auto_reverted'   => empty($rb_errors),
                                'rollback_errors' => $rb_errors,
                            ]
                        );
                    }
                    self::invalidate_opcache($entry['resolved']);
                }
                $written_rels[] = $entry['rel'];
                $applied++;
                continue;
            }
            if (!self::atomic_write_target($entry['resolved'], (string) $entry['bytes'], (int) $entry['mode'])) {
                $rb_errors = self::restore_pre_state(array_intersect_key($pre_state, array_flip($written_rels)));
                return self::error_response(
                    'rollback_write_failed',
                    'Rollback write failed; reverted earlier files.',
                    500,
                    true,
                    [
                        'path'            => $entry['rel'],
                        'auto_reverted'   => empty($rb_errors),
                        'rollback_errors' => $rb_errors,
                    ]
                );
            }
            $written_rels[] = $entry['rel'];
            $applied++;
        }
        Azom_Ops_Bridge_Ops::flush_all_caches();

        $http_status = 200;
        $canary_results = [];
        if ($probe_health) {
            $probe = self::run_canary_probe($canary_paths);
            $http_status = (int) ($probe['http_status'] ?? 500);
            $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
            if (empty($probe['ok']) || $http_status >= 400 || $http_status === 0) {
                return self::error_response(
                    'canary_probe_failed',
                    'Post-rollback health probe failed.',
                    500,
                    true,
                    [
                        'change_id'      => $change_id,
                        'restored_files' => $applied,
                        'http_status'    => $http_status,
                        'canary_results' => $canary_results,
                    ]
                );
            }
        }

        $resp = [
            'ok'             => true,
            'restored_files' => $applied,
            'http_status'    => $http_status,
        ];
        if ($change_id !== '') {
            $resp['change_id'] = $change_id;
        }
        if ($probe_health) {
            $resp['canary_results'] = $canary_results;
        }
        if (self::is_opcache_restricted() && function_exists('opcache_invalidate')) {
            $resp['opcache_warning'] = 'opcache_invalidate blocked by opcache.restrict_api';
        }
        return new WP_REST_Response($resp, 200);
    }

    private static function rollback_page_snapshot(
        string $change_id,
        array $snap_data,
        array $payload
    ): WP_REST_Response {
        $probe_health = !empty($payload['probe_health']);
        $canary_paths = ['/'];
        if (array_key_exists('canary_paths', $payload) && $payload['canary_paths'] !== null) {
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'sanitize_canary_paths')) {
                $sanitized = Azom_Ops_Bridge_Ops::sanitize_canary_paths($payload['canary_paths']);
                if (is_wp_error($sanitized)) {
                    return self::error_response((string) $sanitized->get_error_code(), $sanitized->get_error_message(), 400);
                }
                $canary_paths = $sanitized;
            }
        }

        if (!self::acquire_apply_lock('rb-' . $change_id)) {
            return self::error_response('apply_lock_busy', 'Another Bridge apply or rollback operation is already in progress.', 409, true);
        }

        $existed = !empty($snap_data['existed']) && (($snap_data['action'] ?? '') !== 'create');
        $page_id = 0;
        $action_taken = 'restored';

        try {
            if (!$existed) {
                $page_id = (int) ($snap_data['created_page_id'] ?? $snap_data['page_id'] ?? ($snap_data['page']['ID'] ?? 0));
                if ($page_id <= 0) {
                    return self::error_response('snapshot_corrupt', 'Page snapshot missing created page_id.', 500);
                }
                $post = get_post($page_id);
                if ($post instanceof \WP_Post) {
                    $trashed = false;
                    if (function_exists('wp_trash_post')) {
                        $res = wp_trash_post($page_id);
                        $trashed = ($res !== false && !is_wp_error($res));
                    }
                    if (!$trashed) {
                        $upd = wp_update_post([
                            'ID'          => $page_id,
                            'post_status' => 'draft',
                        ], true);
                        if (is_wp_error($upd) || (int) $upd <= 0) {
                            $msg = is_wp_error($upd) ? $upd->get_error_message() : 'Failed to demote created page.';
                            return self::error_response('page_rollback_failed', $msg, 500, true);
                        }
                        $action_taken = 'demoted_draft';
                    } else {
                        $action_taken = 'trashed';
                    }
                } else {
                    $action_taken = 'already_absent';
                }
            } else {
                $page = $snap_data['page'] ?? null;
                if (!is_array($page) || (int) ($page['ID'] ?? 0) <= 0) {
                    return self::error_response('snapshot_corrupt', 'Page snapshot is missing prior page data.', 500);
                }
                $page_id = (int) $page['ID'];
                $postarr = [
                    'ID'           => $page_id,
                    'post_title'   => function_exists('wp_slash') ? wp_slash((string) ($page['post_title'] ?? '')) : (string) ($page['post_title'] ?? ''),
                    'post_content' => function_exists('wp_slash') ? wp_slash((string) ($page['post_content'] ?? '')) : (string) ($page['post_content'] ?? ''),
                    'post_status'  => (string) ($page['post_status'] ?? 'draft'),
                    'post_name'    => (string) ($page['post_name'] ?? ''),
                ];
                if (array_key_exists('post_parent', $page)) {
                    $postarr['post_parent'] = (int) $page['post_parent'];
                }
                $upd = wp_update_post($postarr, true);
                if (is_wp_error($upd) || (int) $upd <= 0) {
                    $msg = is_wp_error($upd) ? $upd->get_error_message() : 'Failed to restore page snapshot.';
                    return self::error_response('page_rollback_failed', $msg, 500, true);
                }

                $orig_css = (string) ($page['page_css'] ?? '');
                if ($orig_css === '') {
                    delete_post_meta($page_id, '_azom_page_css');
                } else {
                    update_post_meta(
                        $page_id,
                        '_azom_page_css',
                        function_exists('wp_slash') ? wp_slash($orig_css) : $orig_css
                    );
                }

                $orig_tpl = (string) ($page['page_template'] ?? '');
                if ($orig_tpl === '' || $orig_tpl === 'default') {
                    delete_post_meta($page_id, '_wp_page_template');
                } else {
                    update_post_meta($page_id, '_wp_page_template', $orig_tpl);
                }
            }

            if ($page_id > 0 && function_exists('clean_post_cache')) {
                clean_post_cache($page_id);
            }
            Azom_Ops_Bridge_Ops::flush_all_caches();
        } finally {
            self::release_apply_lock();
        }

        $http_status = 200;
        $canary_results = [];
        if ($probe_health) {
            $probe = self::run_canary_probe($canary_paths);
            $http_status = (int) ($probe['http_status'] ?? 500);
            $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
            if (empty($probe['ok']) || $http_status >= 400 || $http_status === 0) {
                return self::error_response(
                    'canary_probe_failed',
                    'Post-rollback health probe failed.',
                    500,
                    true,
                    [
                        'change_id'      => $change_id,
                        'kind'           => 'page',
                        'page_id'        => $page_id,
                        'restored'       => true,
                        'http_status'    => $http_status,
                        'canary_results' => $canary_results,
                    ]
                );
            }
        }

        $resp = [
            'ok'          => true,
            'change_id'   => $change_id,
            'kind'        => 'page',
            'page_id'     => $page_id,
            'restored'    => true,
            'action'      => $action_taken,
            'http_status' => $http_status,
        ];
        if ($probe_health) {
            $resp['canary_results'] = $canary_results;
        }
        return new WP_REST_Response($resp, 200);
    }

    public static function handle_files_tree(WP_REST_Request $request): WP_REST_Response {
        $comp_kind = sanitize_key((string) $request->get_param('kind'));
        $slug      = trim((string) $request->get_param('slug'));
        if (!in_array($comp_kind, self::ALLOWED_COMPONENT_KINDS, true)) {
            return self::error_response('invalid_kind', 'Unsupported component kind.', 400);
        }

        $depth_raw = $request->get_param('depth');
        $depth = $depth_raw === null ? 3 : (int) $depth_raw;
        $depth = max(1, min(4, $depth));

        $max_raw = $request->get_param('max_entries');
        $max_entries = $max_raw === null ? 250 : (int) $max_raw;
        $max_entries = max(1, min(500, $max_entries));

        $root_info = self::resolve_component_root_readonly($comp_kind, $slug);
        if (is_wp_error($root_info)) {
            return self::error_response((string) $root_info->get_error_code(), $root_info->get_error_message(), 400);
        }
        if (empty($root_info['root_exists'])) {
            return new WP_REST_Response([
                'ok'          => true,
                'kind'        => $comp_kind,
                'slug'        => $slug,
                'root_exists' => false,
                'truncated'   => false,
                'entries'     => [],
            ], 200);
        }

        if ($root_info['single_file'] !== '') {
            $full = (string) $root_info['single_file'];
            $rel = basename($full);
            $entries = [];
            if (!self::is_excluded_rel_path($rel, false) && is_file($full) && !is_link($full)) {
                $entries[] = self::build_tree_entry($rel, $full);
            }
            return new WP_REST_Response([
                'ok'          => true,
                'kind'        => $comp_kind,
                'slug'        => $slug,
                'root_exists' => true,
                'truncated'   => false,
                'entries'     => $entries,
            ], 200);
        }

        $collected = self::collect_component_files((string) $root_info['root_dir'], $depth, $max_entries + 1, false);
        $truncated = !empty($collected['truncated']) || count($collected['files']) > $max_entries;
        $files = array_slice($collected['files'], 0, $max_entries);

        $entries = [];
        foreach ($files as $item) {
            $entries[] = self::build_tree_entry($item['rel'], $item['full']);
        }

        return new WP_REST_Response([
            'ok'          => true,
            'kind'        => $comp_kind,
            'slug'        => $slug,
            'root_exists' => true,
            'truncated'   => $truncated,
            'entries'     => $entries,
        ], 200);
    }

    public static function handle_files_search(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        $params = is_array($payload) ? $payload : [];
        $comp_kind = sanitize_key((string) ($params['kind'] ?? $request->get_param('kind')));
        $slug      = trim((string) ($params['slug'] ?? $request->get_param('slug')));
        $query     = (string) ($params['query'] ?? $request->get_param('query') ?? '');
        $mode      = strtolower(trim((string) ($params['mode'] ?? $request->get_param('mode') ?? 'literal')));

        if (!in_array($comp_kind, self::ALLOWED_COMPONENT_KINDS, true)) {
            return self::error_response('invalid_kind', 'Unsupported component kind.', 400);
        }
        if ($query === '' || strlen($query) > 256) {
            return self::error_response('invalid_query', 'Query must be 1..256 bytes.', 400);
        }
        if ($mode !== 'literal' && $mode !== 'regex') {
            return self::error_response('invalid_mode', 'Mode must be literal or regex.', 400);
        }

        $regex = '';
        if ($mode === 'regex') {
            $escaped = preg_replace('/(?<!\\\\)\//', '\\/', $query);
            $regex = '/' . (is_string($escaped) ? $escaped : $query) . '/u';
            if (@preg_match($regex, '') === false) {
                return self::error_response('invalid_regex', 'Invalid regular expression.', 400);
            }
        }

        $max_raw = $params['max_matches'] ?? $request->get_param('max_matches');
        $max_matches = $max_raw === null ? 50 : (int) $max_raw;
        $max_matches = max(1, min(100, $max_matches));

        $ctx_raw = $params['context_lines'] ?? $request->get_param('context_lines');
        $context_lines = $ctx_raw === null ? 1 : (int) $ctx_raw;
        $context_lines = max(0, min(3, $context_lines));

        $root_info = self::resolve_component_root_readonly($comp_kind, $slug);
        if (is_wp_error($root_info)) {
            return self::error_response((string) $root_info->get_error_code(), $root_info->get_error_message(), 400);
        }
        if (empty($root_info['root_exists'])) {
            return new WP_REST_Response([
                'ok'        => true,
                'kind'      => $comp_kind,
                'slug'      => $slug,
                'query'     => $query,
                'mode'      => $mode,
                'truncated' => false,
                'matches'   => [],
            ], 200);
        }

        $files = [];
        if ($root_info['single_file'] !== '') {
            $full = (string) $root_info['single_file'];
            $rel = basename($full);
            $ext = strtolower(pathinfo($rel, PATHINFO_EXTENSION));
            if (!self::is_excluded_rel_path($rel, false) && in_array($ext, self::ALLOWED_EXTENSIONS, true) && is_file($full) && !is_link($full)) {
                $files[] = ['rel' => $rel, 'full' => $full];
            }
        } else {
            $collected = self::collect_component_files((string) $root_info['root_dir'], 4, 500, true);
            $files = $collected['files'];
        }

        $matches = [];
        $truncated = false;
        foreach ($files as $item) {
            $full = $item['full'];
            $sz = @filesize($full);
            if ($sz === false || $sz > self::MAX_FILE_BYTES) {
                continue;
            }
            $raw = @file_get_contents($full);
            if (!is_string($raw) || $raw === '' || strpos($raw, "\0") !== false) {
                continue;
            }
            $lines = preg_split("/\r\n|\n|\r/", $raw);
            if (!is_array($lines)) {
                continue;
            }
            $line_count = count($lines);
            for ($idx = 0; $idx < $line_count; $idx++) {
                $line_text = (string) $lines[$idx];
                $hit = $mode === 'literal'
                    ? (stripos($line_text, $query) !== false)
                    : (@preg_match($regex, $line_text) === 1);
                if (!$hit) {
                    continue;
                }
                if (count($matches) >= $max_matches) {
                    $truncated = true;
                    break 2;
                }
                $before = [];
                if ($context_lines > 0) {
                    $start = max(0, $idx - $context_lines);
                    for ($b = $start; $b < $idx; $b++) {
                        $before[] = self::scrub_excerpt((string) $lines[$b]);
                    }
                }
                $after = [];
                if ($context_lines > 0) {
                    $end = min($line_count - 1, $idx + $context_lines);
                    for ($a = $idx + 1; $a <= $end; $a++) {
                        $after[] = self::scrub_excerpt((string) $lines[$a]);
                    }
                }
                $matches[] = [
                    'path'   => $item['rel'],
                    'line'   => $idx + 1,
                    'text'   => self::scrub_excerpt($line_text),
                    'before' => $before,
                    'after'  => $after,
                ];
            }
        }

        return new WP_REST_Response([
            'ok'        => true,
            'kind'      => $comp_kind,
            'slug'      => $slug,
            'query'     => $query,
            'mode'      => $mode,
            'truncated' => $truncated,
            'matches'   => $matches,
        ], 200);
    }

    public static function handle_theme_architecture(WP_REST_Request $request): WP_REST_Response {
        unset($request);
        $theme = function_exists('wp_get_theme') ? wp_get_theme() : null;
        if (!($theme instanceof \WP_Theme)) {
            return self::error_response('theme_unavailable', 'Active theme could not be loaded.', 500);
        }
        $parent = $theme->parent();
        $is_child = $parent instanceof \WP_Theme;
        $is_block = function_exists('wp_is_block_theme') ? (bool) wp_is_block_theme() : false;

        $active_meta = [
            'stylesheet'  => (string) $theme->get_stylesheet(),
            'template'    => (string) $theme->get_template(),
            'name'        => (string) $theme->get('Name'),
            'version'     => (string) $theme->get('Version'),
            'text_domain' => (string) $theme->get('TextDomain'),
            'is_child'    => $is_child,
        ];
        $parent_meta = null;
        if ($is_child) {
            $parent_meta = [
                'stylesheet'  => (string) $parent->get_stylesheet(),
                'name'        => (string) $parent->get('Name'),
                'version'     => (string) $parent->get('Version'),
                'text_domain' => (string) $parent->get('TextDomain'),
            ];
        }

        $theme_dir = (string) $theme->get_stylesheet_directory();
        $theme_json_info = self::read_bounded_theme_json($theme_dir . '/theme.json', 'active');
        if (!$theme_json_info['exists'] && $is_child) {
            $parent_tj = self::read_bounded_theme_json(((string) $parent->get_stylesheet_directory()) . '/theme.json', 'parent');
            if ($parent_tj['exists']) {
                $theme_json_info = $parent_tj;
            }
        }

        $wp_templates = [];
        $wp_template_parts = [];
        if (function_exists('get_block_templates')) {
            foreach ((array) get_block_templates([], 'wp_template') as $tpl) {
                if (is_object($tpl)) {
                    $wp_templates[] = [
                        'slug'           => (string) ($tpl->slug ?? ''),
                        'id'             => (string) ($tpl->id ?? ''),
                        'title'          => is_string($tpl->title ?? null) ? $tpl->title : (string) ($tpl->slug ?? ''),
                        'source'         => (string) ($tpl->source ?? 'theme'),
                        'origin'         => (string) ($tpl->origin ?? ''),
                        'has_theme_file' => !empty($tpl->has_theme_file),
                        'is_custom'      => !empty($tpl->is_custom),
                    ];
                }
            }
            foreach ((array) get_block_templates([], 'wp_template_part') as $tpl) {
                if (is_object($tpl)) {
                    $wp_template_parts[] = [
                        'slug'           => (string) ($tpl->slug ?? ''),
                        'id'             => (string) ($tpl->id ?? ''),
                        'title'          => is_string($tpl->title ?? null) ? $tpl->title : (string) ($tpl->slug ?? ''),
                        'source'         => (string) ($tpl->source ?? 'theme'),
                        'origin'         => (string) ($tpl->origin ?? ''),
                        'area'           => (string) ($tpl->area ?? ''),
                        'has_theme_file' => !empty($tpl->has_theme_file),
                        'is_custom'      => !empty($tpl->is_custom),
                    ];
                }
            }
        } else {
            $wp_templates = self::scan_html_templates($theme_dir . '/templates', 'theme');
            $wp_template_parts = self::scan_html_templates($theme_dir . '/parts', 'theme');
        }

        $woo_overrides = self::scan_woo_overrides($theme_dir, $is_child ? 'child' : 'active');
        if ($is_child) {
            $seen_paths = [];
            foreach ($woo_overrides as $ov) {
                $seen_paths[$ov['path']] = true;
            }
            $parent_overrides = self::scan_woo_overrides((string) $parent->get_stylesheet_directory(), 'parent');
            foreach ($parent_overrides as $pov) {
                if (!isset($seen_paths[$pov['path']])) {
                    $woo_overrides[] = $pov;
                }
            }
        }

        return new WP_REST_Response([
            'ok'                    => true,
            'theme'                 => $active_meta,
            'parent_theme'          => $parent_meta,
            'is_block'              => $is_block,
            'theme_json'            => $theme_json_info,
            'wp_templates'          => $wp_templates,
            'wp_template_parts'     => $wp_template_parts,
            'woocommerce_overrides' => $woo_overrides,
        ], 200);
    }

    public static function handle_get_custom_styles(WP_REST_Request $request): WP_REST_Response {
        $kind = sanitize_key((string) ($request->get_param('kind') ?? 'custom_css'));
        if ($kind === '') {
            $kind = 'custom_css';
        }
        if ($kind !== 'custom_css' && $kind !== 'wp_global_styles') {
            return self::error_response('invalid_style_kind', 'kind must be custom_css or wp_global_styles.', 400);
        }
        $stylesheet = trim((string) ($request->get_param('stylesheet') ?? ''));
        if ($stylesheet === '' && function_exists('get_stylesheet')) {
            $stylesheet = (string) get_stylesheet();
        }
        if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $stylesheet)) {
            return self::error_response('invalid_stylesheet', 'Invalid stylesheet slug.', 400);
        }

        $state = self::read_custom_style_state($kind, $stylesheet);
        if (is_wp_error($state)) {
            return self::error_response((string) $state->get_error_code(), $state->get_error_message(), 400);
        }

        return new WP_REST_Response([
            'ok'         => true,
            'kind'       => $kind,
            'stylesheet' => $stylesheet,
            'exists'     => $state['exists'],
            'post_id'    => $state['post_id'],
            'bytes'      => strlen($state['content']),
            'sha256'     => hash('sha256', $state['content']),
            'content'    => $state['content'],
        ], 200);
    }

    public static function handle_apply_custom_styles(WP_REST_Request $request): WP_REST_Response {
        $payload = $request->get_json_params();
        if (!is_array($payload)) {
            return self::error_response('invalid_json', 'Invalid JSON', 400);
        }
        $kind = sanitize_key((string) ($payload['kind'] ?? 'custom_css'));
        if ($kind === '') {
            $kind = 'custom_css';
        }
        if ($kind !== 'custom_css' && $kind !== 'wp_global_styles') {
            return self::error_response('invalid_style_kind', 'kind must be custom_css or wp_global_styles.', 400);
        }
        $stylesheet = trim((string) ($payload['stylesheet'] ?? ''));
        if ($stylesheet === '' && function_exists('get_stylesheet')) {
            $stylesheet = (string) get_stylesheet();
        }
        if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $stylesheet)) {
            return self::error_response('invalid_stylesheet', 'Invalid stylesheet slug.', 400);
        }
        if (!array_key_exists('content', $payload) || !is_string($payload['content'])) {
            return self::error_response('invalid_content', 'content must be a string.', 400);
        }
        $content = $payload['content'];
        if (strlen($content) > self::MAX_FILE_BYTES) {
            return self::error_response('payload_too_large', 'Style content exceeds 64 KiB limit.', 413);
        }
        if (strpos($content, "\0") !== false) {
            return self::error_response('invalid_content', 'Null byte refused in style content.', 400);
        }

        if ($kind === 'custom_css') {
            $css_err = self::validate_css_content($content);
            if (is_wp_error($css_err)) {
                return self::error_response((string) $css_err->get_error_code(), $css_err->get_error_message(), 422);
            }
        } else {
            $decoded_obj = json_decode($content, false);
            if (json_last_error() !== JSON_ERROR_NONE || !($decoded_obj instanceof \stdClass)) {
                return self::error_response('invalid_global_styles_json', 'wp_global_styles content must be a valid JSON object.', 422);
            }
        }

        $canary_paths = ['/'];
        if (array_key_exists('canary_paths', $payload) && $payload['canary_paths'] !== null) {
            if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'sanitize_canary_paths')) {
                $sanitized = Azom_Ops_Bridge_Ops::sanitize_canary_paths($payload['canary_paths']);
                if (is_wp_error($sanitized)) {
                    return self::error_response((string) $sanitized->get_error_code(), $sanitized->get_error_message(), 400);
                }
                $canary_paths = $sanitized;
            }
        }

        $before_state = self::read_custom_style_state($kind, $stylesheet);
        if (is_wp_error($before_state)) {
            return self::error_response((string) $before_state->get_error_code(), $before_state->get_error_message(), 400);
        }
        $before_content = $before_state['content'];
        $before_sha = hash('sha256', $before_content);

        $expected_sha = trim((string) ($payload['expected_before_sha256'] ?? ''));
        if ($expected_sha !== '' && !hash_equals($expected_sha, $before_sha)) {
            return self::error_response('stale_digest', 'Stale target digest mismatch', 409);
        }

        $written = self::write_custom_style_state($kind, $stylesheet, $content, (int) $before_state['post_id']);
        if (is_wp_error($written)) {
            return self::error_response((string) $written->get_error_code(), $written->get_error_message(), 500, true);
        }

        if (class_exists('WP_Theme_JSON_Resolver') && method_exists('WP_Theme_JSON_Resolver', 'clean_cached_data')) {
            \WP_Theme_JSON_Resolver::clean_cached_data();
        }
        Azom_Ops_Bridge_Ops::flush_all_caches();

        $probe_health = !array_key_exists('probe_health', $payload) || (bool) $payload['probe_health'];
        $http_status = 200;
        $canary_results = [];
        if ($probe_health) {
            $probe = self::run_canary_probe($canary_paths);
            $http_status = (int) ($probe['http_status'] ?? 500);
            $canary_results = is_array($probe['canary_results'] ?? null) ? $probe['canary_results'] : [];
            if (empty($probe['ok']) || $http_status >= 400 || $http_status === 0) {
                $rb = self::write_custom_style_state($kind, $stylesheet, $before_content, (int) $written['post_id']);
                if (class_exists('WP_Theme_JSON_Resolver') && method_exists('WP_Theme_JSON_Resolver', 'clean_cached_data')) {
                    \WP_Theme_JSON_Resolver::clean_cached_data();
                }
                Azom_Ops_Bridge_Ops::flush_all_caches();
                return self::error_response(
                    'canary_probe_failed',
                    'Post-style-apply canary health probe failed; reverted automatically.',
                    500,
                    true,
                    [
                        'http_status'    => $http_status,
                        'auto_reverted'  => !is_wp_error($rb),
                        'canary_results' => $canary_results,
                    ]
                );
            }
        }

        $after_content = (string) $written['content'];
        return new WP_REST_Response([
            'ok'             => true,
            'kind'           => $kind,
            'stylesheet'     => $stylesheet,
            'post_id'        => (int) $written['post_id'],
            'before_sha256'  => $before_sha,
            'after_sha256'   => hash('sha256', $after_content),
            'before'         => $before_content,
            'after'          => $after_content,
            'bytes'          => strlen($after_content),
            'http_status'    => $http_status,
            'canary_results' => $canary_results,
        ], 200);
    }

    private static function run_canary_probe(array $canary_paths): array {
        if (class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'probe_canary_paths')) {
            return Azom_Ops_Bridge_Ops::probe_canary_paths($canary_paths, Azom_Ops_Bridge_Ops::build_probe_headers());
        }
        $probe_url = add_query_arg('azom_probe', (string) time(), home_url('/'));
        $probe = wp_remote_get($probe_url, [
            'timeout'   => 5,
            'sslverify' => false,
            'headers'   => Azom_Ops_Bridge_Ops::build_probe_headers(),
        ]);
        $code = is_wp_error($probe) ? 500 : (int) wp_remote_retrieve_response_code($probe);
        $body = is_wp_error($probe) ? '' : (string) wp_remote_retrieve_body($probe);
        $fatal = class_exists('Azom_Ops_Bridge_Ops') && method_exists('Azom_Ops_Bridge_Ops', 'detect_fatal_body')
            ? Azom_Ops_Bridge_Ops::detect_fatal_body($body, $code)
            : false;
        $ok = ($code > 0 && $code < 400 && !$fatal);
        return [
            'ok'             => $ok,
            'http_status'    => $code,
            'canary_results' => [
                [
                    'path'           => '/',
                    'status'         => $code,
                    'ok'             => $ok,
                    'fatal_detected' => $fatal,
                ],
            ],
        ];
    }

    private static function canonical_sha256(array $data): string {
        ksort($data, SORT_STRING);
        $json = wp_json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        if (!is_string($json)) {
            return '';
        }
        return hash('sha256', $json);
    }

    private static function atomic_write_target(string $resolved, string $bytes, int $mode): bool {
        $dir = dirname($resolved);
        if (!is_dir($dir) && !wp_mkdir_p($dir)) {
            return false;
        }
        $tmp = $resolved . '.azom-tmp-' . wp_generate_password(8, false, false);
        if (@file_put_contents($tmp, $bytes) === false) {
            @unlink($tmp);
            return false;
        }
        @chmod($tmp, $mode);
        if (!@rename($tmp, $resolved)) {
            @unlink($tmp);
            return false;
        }
        self::invalidate_opcache($resolved);
        return true;
    }

    public static function is_opcache_restricted(): bool {
        $restrict_api = trim((string) ini_get('opcache.restrict_api'));
        if ($restrict_api === '') {
            return false;
        }
        $norm_restrict = rtrim(str_replace('\\', '/', $restrict_api), '/');
        $norm_file = str_replace('\\', '/', __FILE__);
        return $norm_file !== $norm_restrict && strpos($norm_file, $norm_restrict . '/') !== 0;
    }

    public static function invalidate_opcache(string $path): bool {
        if (self::is_opcache_restricted()) {
            return false;
        }
        if (function_exists('opcache_invalidate')) {
            return (bool) @opcache_invalidate($path, true);
        }
        return true;
    }

    private static function collect_nonexistent_parent_dirs(string $resolved, string $comp_kind, string $slug): array {
        $root = '';
        if ($comp_kind === 'mu_plugin') {
            $mu_root = defined('WPMU_PLUGIN_DIR') ? (string) WPMU_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'mu-plugins');
            $real_mu = realpath($mu_root);
            $root = $real_mu !== false ? $real_mu : '';
        } else {
            $parent = $comp_kind === 'theme'
                ? (function_exists('get_theme_root') ? (string) get_theme_root($slug) : (trailingslashit(WP_CONTENT_DIR) . 'themes'))
                : (defined('WP_PLUGIN_DIR') ? (string) WP_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'plugins'));
            $real_base = realpath(trailingslashit($parent) . $slug);
            $root = $real_base !== false ? $real_base : '';
        }
        if ($root === '') {
            return [];
        }
        $norm_root = rtrim(str_replace('\\', '/', $root), '/');
        $dirs = [];
        $cur = dirname($resolved);
        while ($cur !== '' && $cur !== dirname($cur)) {
            $norm_cur = rtrim(str_replace('\\', '/', $cur), '/');
            if ($norm_cur === $norm_root || strpos($norm_cur . '/', $norm_root . '/') !== 0) {
                break;
            }
            if (!is_dir($cur)) {
                $dirs[] = $cur;
            } else {
                break;
            }
            $cur = dirname($cur);
        }
        return $dirs;
    }

    private static function restore_pre_state(array $pre_state): array {
        $errors = [];
        foreach ($pre_state as $rel => $st) {
            if (!$st['existed']) {
                if (is_file($st['resolved'])) {
                    if (!@unlink($st['resolved'])) {
                        $errors[] = (string) $rel . ': unlink failed';
                    } else {
                        self::invalidate_opcache($st['resolved']);
                    }
                }
            } elseif ($st['bytes'] !== null) {
                $mode = isset($st['mode']) ? (int) $st['mode'] : 0644;
                if (!self::atomic_write_target($st['resolved'], (string) $st['bytes'], $mode)) {
                    $errors[] = (string) $rel . ': write failed';
                }
            }
        }
        // Clean up any newly created empty subdirectories in reverse depth order.
        foreach ($pre_state as $st) {
            if (!empty($st['created_dirs']) && is_array($st['created_dirs'])) {
                foreach ($st['created_dirs'] as $created_dir) {
                    if (is_string($created_dir) && is_dir($created_dir) && !is_link($created_dir)) {
                        @rmdir($created_dir);
                    }
                }
            }
        }
        return $errors;
    }

    private static function php_tokens_valid(string $code): bool {
        if (!function_exists('token_get_all')) {
            return false;
        }
        try {
            if (defined('TOKEN_PARSE')) {
                @token_get_all($code, TOKEN_PARSE);
            } else {
                @token_get_all($code);
            }
            return true;
        } catch (\ParseError | \CompileError $e) {
            return false;
        }
    }

    private static function verify_deepest_ancestor(string $target, string $real_root, string $error_msg) {
        $ancestor = dirname($target);
        while ($ancestor !== '' && $ancestor !== dirname($ancestor) && !file_exists($ancestor)) {
            $ancestor = dirname($ancestor);
        }
        $ancestor_real = realpath($ancestor);
        $prefix = rtrim($real_root, '/\\') . DIRECTORY_SEPARATOR;
        if ($ancestor_real === false || ($ancestor_real !== $real_root && strpos($ancestor_real . DIRECTORY_SEPARATOR, $prefix) !== 0)) {
            return new WP_Error('symlink_blocked', $error_msg);
        }
        return true;
    }

    private static function dry_run_mu_target_path(string $slug, string $rel) {
        $clean = trim(str_replace('\\', '/', $rel), '/');
        $mu_root = defined('WPMU_PLUGIN_DIR') ? (string) WPMU_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'mu-plugins');
        $is_root_slug = ($slug === '' || $slug === '_root' || $slug === 'mu-plugins');
        if ($is_root_slug) {
            return rtrim($mu_root, '/\\') . '/' . $clean;
        }
        return rtrim($mu_root, '/\\') . '/' . $slug . '/' . $clean;
    }

    private static function resolve_component_file(string $kind, string $slug, string $rel, bool $create_mu_root = false) {
        $raw = str_replace('\\', '/', $rel);
        $clean = trim($raw, '/');
        if ($clean === '' || strpos($clean, '..') !== false || strpos($clean, "\0") !== false) {
            return new WP_Error('invalid_path', 'Invalid relative path.');
        }
        $raw_segments = explode('/', $clean);
        $clean_segments = [];
        foreach ($raw_segments as $seg) {
            if ($seg === '') {
                continue;
            }
            if ($seg === '.' || $seg === '..') {
                return new WP_Error('invalid_path', 'Invalid path segment.');
            }
            $clean_segments[] = $seg;
        }
        if (empty($clean_segments)) {
            return new WP_Error('invalid_path', 'Invalid relative path.');
        }
        $clean = implode('/', $clean_segments);

        $ext = strtolower(pathinfo($clean, PATHINFO_EXTENSION));
        if (!in_array($ext, self::ALLOWED_EXTENSIONS, true)) {
            return new WP_Error('invalid_ext', 'File extension not allowed.');
        }

        if ($kind === 'mu_plugin') {
            $leaf_lower = strtolower(basename($clean));
            if (in_array($leaf_lower, self::BLOCKED_DROPIN_FILES, true)) {
                return new WP_Error('dropin_blocked', 'WordPress drop-ins are read-only and cannot be modified.');
            }
            if (self::is_self_protected_name($leaf_lower)) {
                return new WP_Error('blocked_slug', 'Component is protected.');
            }
            $is_root_slug = ($slug === '' || $slug === '_root' || $slug === 'mu-plugins');
            if (!$is_root_slug) {
                if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $slug) || strpos($slug, '..') !== false) {
                    return new WP_Error('invalid_slug', 'Invalid component slug.');
                }
                if (self::is_self_protected_name($slug)) {
                    return new WP_Error('blocked_slug', 'Component is protected.');
                }
            }
            $mu_root = defined('WPMU_PLUGIN_DIR') ? (string) WPMU_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'mu-plugins');
            if (is_link($mu_root)) {
                return new WP_Error('symlink_blocked', 'MU-plugin root symlink is refused.');
            }
            if (!is_dir($mu_root)) {
                if (!$create_mu_root || !wp_mkdir_p($mu_root)) {
                    return new WP_Error('missing_mu_dir', 'MU-plugin directory not found.');
                }
            }
            $real_mu = realpath($mu_root);
            if ($real_mu === false || !is_dir($real_mu) || is_link($mu_root)) {
                return new WP_Error('missing_mu_dir', 'MU-plugin directory not found.');
            }

            if ($is_root_slug) {
                $rel_under_mu = $clean;
            } elseif (strtolower($clean) === strtolower($slug) && substr(strtolower($slug), -4) === '.php') {
                $rel_under_mu = $clean;
            } elseif (strtolower($clean) === strtolower($slug . '.php') && !is_dir($real_mu . '/' . $slug) && is_file($real_mu . '/' . $clean)) {
                $rel_under_mu = $clean;
            } else {
                $rel_under_mu = $slug . '/' . $clean;
            }

            $parts = array_values(array_filter(explode('/', $rel_under_mu), static function (string $p): bool {
                return $p !== '';
            }));
            if (empty($parts)) {
                return new WP_Error('invalid_path', 'Invalid MU-plugin relative path.');
            }
            if (self::is_self_protected_name($parts[0])) {
                return new WP_Error('blocked_slug', 'Component is protected.');
            }
            // Reject any intermediate or leaf symlinks strictly inside WPMU_PLUGIN_DIR.
            $cursor = $real_mu;
            foreach ($parts as $part) {
                if ($part === '.' || $part === '..') {
                    return new WP_Error('invalid_path', 'Path traversal refused.');
                }
                $cursor .= '/' . $part;
                if (is_link($cursor)) {
                    return new WP_Error('symlink_blocked', 'Symlinks are refused.');
                }
            }
            $target = $real_mu . '/' . implode('/', $parts);
            $ancestor_ok = self::verify_deepest_ancestor($target, $real_mu, 'Resolved parent escaped WPMU_PLUGIN_DIR boundary.');
            if (is_wp_error($ancestor_ok)) {
                return $ancestor_ok;
            }
            return $target;
        }

        if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $slug) || strpos($slug, '..') !== false) {
            return new WP_Error('invalid_slug', 'Invalid component slug.');
        }
        if (self::is_self_protected_name($slug)) {
            return new WP_Error('blocked_slug', 'Component is protected.');
        }
        if ($kind === 'theme') {
            $root_parent = function_exists('get_theme_root') ? (string) get_theme_root($slug) : (trailingslashit(WP_CONTENT_DIR) . 'themes');
        } else {
            $root_parent = defined('WP_PLUGIN_DIR') ? (string) WP_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'plugins');
        }
        $base_dir = trailingslashit($root_parent) . $slug;
        $real_base = realpath($base_dir);
        if ($real_base === false || !is_dir($real_base) || is_link($base_dir)) {
            return new WP_Error('missing_component', 'Component directory not found.');
        }
        // Reject any intermediate or leaf symlinks inside the component directory.
        $cursor = $real_base;
        foreach ($clean_segments as $part) {
            $cursor .= '/' . $part;
            if (is_link($cursor)) {
                return new WP_Error('symlink_blocked', 'Symlinks are refused.');
            }
        }
        $target = $real_base . '/' . $clean;
        $ancestor_ok = self::verify_deepest_ancestor($target, $real_base, 'Resolved parent escaped component boundary.');
        if (is_wp_error($ancestor_ok)) {
            return $ancestor_ok;
        }
        return $target;
    }

    public static function allowed_extensions(): array {
        return self::ALLOWED_EXTENSIONS;
    }

    public static function resolve_component_root_readonly(string $kind, string $slug) {
        if ($kind === 'mu_plugin') {
            $is_root_slug = ($slug === '' || $slug === '_root' || $slug === 'mu-plugins');
            if (!$is_root_slug && (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $slug) || strpos($slug, '..') !== false)) {
                return new WP_Error('invalid_slug', 'Invalid component slug.');
            }
            $mu_root = defined('WPMU_PLUGIN_DIR') ? (string) WPMU_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'mu-plugins');
            if (is_link($mu_root)) {
                return new WP_Error('symlink_blocked', 'MU-plugin root symlink is refused.');
            }
            if (!is_dir($mu_root)) {
                return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
            }
            $real_mu = realpath($mu_root);
            if ($real_mu === false || !is_dir($real_mu)) {
                return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
            }
            if ($is_root_slug) {
                return ['root_exists' => true, 'root_dir' => $real_mu, 'single_file' => ''];
            }
            $sub = $real_mu . '/' . $slug;
            if (is_link($sub)) {
                return new WP_Error('symlink_blocked', 'Component symlink is refused.');
            }
            if (is_dir($sub)) {
                $real_sub = realpath($sub);
                if ($real_sub === false) {
                    return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
                }
                return ['root_exists' => true, 'root_dir' => $real_sub, 'single_file' => ''];
            }
            $single = substr(strtolower($slug), -4) === '.php' ? $sub : ($sub . '.php');
            if (is_link($single)) {
                return new WP_Error('symlink_blocked', 'Component symlink is refused.');
            }
            if (is_file($single)) {
                $real_single = realpath($single);
                return ['root_exists' => $real_single !== false, 'root_dir' => '', 'single_file' => $real_single !== false ? $real_single : ''];
            }
            return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
        }

        if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$/', $slug) || strpos($slug, '..') !== false) {
            return new WP_Error('invalid_slug', 'Invalid component slug.');
        }
        $root_parent = $kind === 'theme'
            ? (function_exists('get_theme_root') ? (string) get_theme_root($slug) : (trailingslashit(WP_CONTENT_DIR) . 'themes'))
            : (defined('WP_PLUGIN_DIR') ? (string) WP_PLUGIN_DIR : (trailingslashit(WP_CONTENT_DIR) . 'plugins'));
        $base_dir = trailingslashit($root_parent) . $slug;
        if (is_link($base_dir)) {
            return new WP_Error('symlink_blocked', 'Component symlink is refused.');
        }
        if (!is_dir($base_dir)) {
            return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
        }
        $real_base = realpath($base_dir);
        if ($real_base === false || !is_dir($real_base)) {
            return ['root_exists' => false, 'root_dir' => '', 'single_file' => ''];
        }
        return ['root_exists' => true, 'root_dir' => $real_base, 'single_file' => ''];
    }

    public static function is_excluded_rel_path(string $rel, bool $is_dir, array $extra_excluded_dirs = []): bool {
        $norm = trim(str_replace('\\', '/', $rel), '/');
        if ($norm === '') {
            return true;
        }
        $excluded_dirs = empty($extra_excluded_dirs)
            ? self::EXCLUDED_DIRS
            : array_values(array_unique(array_merge(self::EXCLUDED_DIRS, $extra_excluded_dirs)));
        $segments = explode('/', $norm);
        foreach ($segments as $idx => $seg) {
            if ($seg === '' || $seg === '.' || $seg === '..' || $seg[0] === '.') {
                return true;
            }
            $seg_lower = strtolower($seg);
            $seg_is_dir = $is_dir || ($idx < count($segments) - 1);
            if ($seg_is_dir && in_array($seg_lower, $excluded_dirs, true)) {
                return true;
            }
        }
        if ($is_dir) {
            return false;
        }
        $base = strtolower((string) end($segments));
        if ($base === '.env' || strpos($base, '.env.') === 0 || $base === 'wp-config.php') {
            return true;
        }
        if (strpos($base, 'secret') !== false) {
            return true;
        }
        $ext = strtolower((string) pathinfo($base, PATHINFO_EXTENSION));
        return in_array($ext, self::SENSITIVE_EXTENSIONS, true);
    }

    public static function collect_component_files(
        string $real_root,
        int $depth,
        int $limit,
        bool $text_only,
        array $extra_excluded_dirs = []
    ): array {
        $norm_root = rtrim(str_replace('\\', '/', $real_root), '/');
        $files = [];
        $truncated = false;
        try {
            $dir_iter = new \RecursiveDirectoryIterator($real_root, \FilesystemIterator::SKIP_DOTS);
            $filter_iter = new \RecursiveCallbackFilterIterator(
                $dir_iter,
                static function ($current) use ($norm_root, $extra_excluded_dirs): bool {
                    $pathname = $current->getPathname();
                    if (is_link($pathname)) {
                        return false;
                    }
                    $norm_path = str_replace('\\', '/', $pathname);
                    $rel = ltrim(substr($norm_path, strlen($norm_root)), '/');
                    return !self::is_excluded_rel_path($rel, $current->isDir(), $extra_excluded_dirs);
                }
            );
            $iter = new \RecursiveIteratorIterator($filter_iter, \RecursiveIteratorIterator::LEAVES_ONLY);
            $iter->setMaxDepth(max(0, $depth - 1));
            foreach ($iter as $item) {
                if (!$item->isFile() || $item->isLink()) {
                    continue;
                }
                $pathname = $item->getPathname();
                $norm_path = str_replace('\\', '/', $pathname);
                $rel = ltrim(substr($norm_path, strlen($norm_root)), '/');
                if ($text_only) {
                    $ext = strtolower((string) pathinfo($rel, PATHINFO_EXTENSION));
                    if (!in_array($ext, self::ALLOWED_EXTENSIONS, true)) {
                        continue;
                    }
                }
                $files[] = ['rel' => $rel, 'full' => $pathname];
                if (count($files) >= 5000) {
                    $truncated = true;
                    break;
                }
            }
        } catch (\Throwable $e) {
            return ['files' => [], 'truncated' => false];
        }

        usort($files, static function (array $a, array $b): int {
            return strcmp($a['rel'], $b['rel']);
        });
        if (count($files) > $limit) {
            $truncated = true;
            $files = array_slice($files, 0, $limit);
        }
        return ['files' => $files, 'truncated' => $truncated];
    }

    private static function build_tree_entry(string $rel, string $full): array {
        $sz = @filesize($full);
        $mt = @filemtime($full);
        $sha = ($sz !== false && $sz <= 10485760) ? @hash_file('sha256', $full) : false;
        return [
            'path'   => $rel,
            'size'   => $sz !== false ? (int) $sz : 0,
            'mtime'  => $mt !== false ? (int) $mt : 0,
            'sha256' => is_string($sha) ? $sha : '',
        ];
    }

    private static function scrub_excerpt(string $line): string {
        if (strlen($line) > 500) {
            $line = substr($line, 0, 500) . '...';
        }
        if (class_exists('Azom_Ops_Bridge_Plugins') && method_exists('Azom_Ops_Bridge_Plugins', 'scrub_text')) {
            return Azom_Ops_Bridge_Plugins::scrub_text($line);
        }
        return $line;
    }

    private static function read_bounded_theme_json(string $path, string $source): array {
        if (is_link($path) || !is_file($path)) {
            return ['exists' => false, 'source' => 'none', 'truncated' => false, 'bytes' => 0, 'sha256' => '', 'data' => null];
        }
        $sz = @filesize($path);
        if ($sz === false) {
            return ['exists' => false, 'source' => 'none', 'truncated' => false, 'bytes' => 0, 'sha256' => '', 'data' => null];
        }
        if ($sz > self::MAX_THEME_JSON_BYTES) {
            $sha = @hash_file('sha256', $path);
            return [
                'exists'    => true,
                'source'    => $source,
                'truncated' => true,
                'bytes'     => (int) $sz,
                'sha256'    => is_string($sha) ? $sha : '',
                'data'      => null,
            ];
        }
        $raw = @file_get_contents($path);
        if (!is_string($raw)) {
            return ['exists' => false, 'source' => 'none', 'truncated' => false, 'bytes' => 0, 'sha256' => '', 'data' => null];
        }
        $decoded = json_decode($raw, true);
        return [
            'exists'    => true,
            'source'    => $source,
            'truncated' => false,
            'bytes'     => strlen($raw),
            'sha256'    => hash('sha256', $raw),
            'data'      => is_array($decoded) ? $decoded : null,
        ];
    }

    private static function scan_html_templates(string $dir, string $source): array {
        if (is_link($dir) || !is_dir($dir)) {
            return [];
        }
        $files = glob($dir . '/*.html') ?: [];
        sort($files, SORT_STRING);
        $out = [];
        foreach (array_slice($files, 0, 100) as $file) {
            if (is_link($file) || !is_file($file)) {
                continue;
            }
            $slug = pathinfo($file, PATHINFO_FILENAME);
            $out[] = [
                'slug'           => $slug,
                'id'             => $slug,
                'title'          => $slug,
                'source'         => $source,
                'origin'         => $source,
                'has_theme_file' => true,
                'is_custom'      => false,
            ];
        }
        return $out;
    }

    private static function scan_woo_overrides(string $theme_dir, string $scope): array {
        $woo_dir = rtrim(str_replace('\\', '/', $theme_dir), '/') . '/woocommerce';
        if (is_link($woo_dir) || !is_dir($woo_dir)) {
            return [];
        }
        $real_woo = realpath($woo_dir);
        if ($real_woo === false || !is_dir($real_woo)) {
            return [];
        }
        $collected = self::collect_component_files($real_woo, 4, 300, true);
        $overrides = [];
        foreach ($collected['files'] as $item) {
            if (strtolower((string) pathinfo($item['rel'], PATHINFO_EXTENSION)) !== 'php') {
                continue;
            }
            $head = @file_get_contents($item['full'], false, null, 0, 8192);
            $ver = '';
            if (is_string($head) && preg_match('/@version\s+([0-9][0-9A-Za-z._-]*)/i', $head, $m) === 1) {
                $ver = (string) $m[1];
            }
            $core_ver = '';
            $outdated = null;
            if (defined('WC_ABSPATH')) {
                $core_path = rtrim(str_replace('\\', '/', (string) WC_ABSPATH), '/') . '/templates/' . $item['rel'];
                if (!is_link($core_path) && is_file($core_path)) {
                    $core_head = @file_get_contents($core_path, false, null, 0, 8192);
                    if (is_string($core_head) && preg_match('/@version\s+([0-9][0-9A-Za-z._-]*)/i', $core_head, $cm) === 1) {
                        $core_ver = (string) $cm[1];
                        if ($ver !== '' && $core_ver !== '') {
                            $outdated = version_compare($ver, $core_ver, '<');
                        }
                    }
                }
            }
            $overrides[] = [
                'path'         => 'woocommerce/' . $item['rel'],
                'version'      => $ver,
                'core_version' => $core_ver,
                'outdated'     => $outdated,
                'scope'        => $scope,
            ];
        }
        return $overrides;
    }

    private static function validate_css_content(string $css) {
        if (preg_match('/<\s*\/?\s*(?:script|style)\b|<\?(?:php|=)?/i', $css) === 1) {
            return new WP_Error('unsafe_css_tag', 'HTML/PHP tags are not allowed inside custom_css.');
        }
        $len = strlen($css);
        $depth = 0;
        $in_comment = false;
        $quote = '';
        for ($i = 0; $i < $len; $i++) {
            $ch = $css[$i];
            $next = ($i + 1 < $len) ? $css[$i + 1] : '';
            if ($in_comment) {
                if ($ch === '*' && $next === '/') {
                    $in_comment = false;
                    $i++;
                }
                continue;
            }
            if ($quote !== '') {
                if ($ch === '\\') {
                    $i++;
                    continue;
                }
                if ($ch === $quote) {
                    $quote = '';
                }
                continue;
            }
            if ($ch === '/' && $next === '*') {
                $in_comment = true;
                $i++;
                continue;
            }
            if ($ch === '"' || $ch === "'") {
                $quote = $ch;
                continue;
            }
            if ($ch === '{') {
                $depth++;
            } elseif ($ch === '}') {
                $depth--;
                if ($depth < 0) {
                    return new WP_Error('invalid_css_syntax', 'Unbalanced closing brace in custom_css.');
                }
            }
        }
        if ($in_comment || $quote !== '' || $depth !== 0) {
            return new WP_Error('invalid_css_syntax', 'Unclosed comment, string, or brace in custom_css.');
        }
        return true;
    }

    private static function read_custom_style_state(string $kind, string $stylesheet) {
        if ($kind === 'custom_css') {
            if (function_exists('wp_get_custom_css_post')) {
                $post = wp_get_custom_css_post($stylesheet);
                if ($post instanceof \WP_Post) {
                    return [
                        'exists'  => true,
                        'post_id' => (int) $post->ID,
                        'content' => (string) $post->post_content,
                    ];
                }
                return ['exists' => false, 'post_id' => 0, 'content' => ''];
            }
            $posts = function_exists('get_posts') ? get_posts([
                'post_type'      => 'custom_css',
                'name'           => $stylesheet,
                'post_status'    => ['publish', 'draft', 'private'],
                'posts_per_page' => 1,
            ]) : [];
            if (!empty($posts) && $posts[0] instanceof \WP_Post) {
                return [
                    'exists'  => true,
                    'post_id' => (int) $posts[0]->ID,
                    'content' => (string) $posts[0]->post_content,
                ];
            }
            return ['exists' => false, 'post_id' => 0, 'content' => ''];
        }

        if (class_exists('WP_Theme_JSON_Resolver') && method_exists('WP_Theme_JSON_Resolver', 'get_user_data_from_wp_global_styles') && function_exists('wp_get_theme')) {
            $theme = wp_get_theme($stylesheet);
            if ($theme instanceof \WP_Theme && $theme->exists()) {
                $gs = \WP_Theme_JSON_Resolver::get_user_data_from_wp_global_styles($theme, false);
                if (is_array($gs) && !empty($gs['ID'])) {
                    return [
                        'exists'  => true,
                        'post_id' => (int) $gs['ID'],
                        'content' => (string) ($gs['post_content'] ?? ''),
                    ];
                }
                return ['exists' => false, 'post_id' => 0, 'content' => ''];
            }
        }
        if (function_exists('get_posts')) {
            $posts = get_posts([
                'post_type'      => 'wp_global_styles',
                'post_status'    => ['publish', 'draft', 'private'],
                'posts_per_page' => 1,
                'tax_query'      => [
                    [
                        'taxonomy' => 'wp_theme',
                        'field'    => 'slug',
                        'terms'    => $stylesheet,
                    ],
                ],
            ]);
            if (!empty($posts) && $posts[0] instanceof \WP_Post) {
                return [
                    'exists'  => true,
                    'post_id' => (int) $posts[0]->ID,
                    'content' => (string) $posts[0]->post_content,
                ];
            }
        }
        return ['exists' => false, 'post_id' => 0, 'content' => ''];
    }

    private static function write_custom_style_state(string $kind, string $stylesheet, string $content, int $existing_post_id) {
        if ($kind === 'custom_css') {
            if (function_exists('wp_update_custom_css_post')) {
                $res = wp_update_custom_css_post($content, ['stylesheet' => $stylesheet]);
                if (is_wp_error($res)) {
                    return $res;
                }
                if ($res instanceof \WP_Post) {
                    return ['post_id' => (int) $res->ID, 'content' => (string) $res->post_content];
                }
            }
            $postarr = [
                'post_type'    => 'custom_css',
                'post_name'    => $stylesheet,
                'post_title'   => $stylesheet,
                'post_status'  => 'publish',
                'post_content' => function_exists('wp_slash') ? wp_slash($content) : $content,
            ];
            if ($existing_post_id > 0) {
                $postarr['ID'] = $existing_post_id;
                $id = wp_update_post($postarr, true);
            } else {
                $id = wp_insert_post($postarr, true);
            }
            if (is_wp_error($id)) {
                return $id;
            }
            $saved = get_post((int) $id);
            return ['post_id' => (int) $id, 'content' => ($saved instanceof \WP_Post) ? (string) $saved->post_content : $content];
        }

        $target_id = $existing_post_id;
        if ($target_id <= 0 && class_exists('WP_Theme_JSON_Resolver') && method_exists('WP_Theme_JSON_Resolver', 'get_user_data_from_wp_global_styles') && function_exists('wp_get_theme')) {
            $theme = wp_get_theme($stylesheet);
            if ($theme instanceof \WP_Theme && $theme->exists()) {
                $gs = \WP_Theme_JSON_Resolver::get_user_data_from_wp_global_styles($theme, true);
                if (is_array($gs) && !empty($gs['ID'])) {
                    $target_id = (int) $gs['ID'];
                }
            }
        }
        $slashed = function_exists('wp_slash') ? wp_slash($content) : $content;
        if ($target_id > 0) {
            $res = wp_update_post([
                'ID'           => $target_id,
                'post_content' => $slashed,
            ], true);
            if (is_wp_error($res)) {
                return $res;
            }
        } else {
            $res = wp_insert_post([
                'post_type'    => 'wp_global_styles',
                'post_name'    => 'wp-global-styles-' . urlencode($stylesheet),
                'post_title'   => 'Custom Styles',
                'post_status'  => 'publish',
                'post_content' => $slashed,
            ], true);
            if (is_wp_error($res)) {
                return $res;
            }
            $target_id = (int) $res;
            if (function_exists('wp_set_object_terms')) {
                wp_set_object_terms($target_id, $stylesheet, 'wp_theme');
            }
        }
        $saved = get_post($target_id);
        return ['post_id' => $target_id, 'content' => ($saved instanceof \WP_Post) ? (string) $saved->post_content : $content];
    }
}
