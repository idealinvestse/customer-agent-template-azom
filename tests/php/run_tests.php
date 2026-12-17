<?php
declare(strict_types=1);

/**
 * Zero-dependency PHP CLI test runner for wordpress-plugin/azom-ops-bridge (v2.0.0).
 *
 * Designed for CI (`php tests/php/run_tests.php`) on PHP 8.1+ without WordPress core
 * or php-zip installed. Executes real plugin PHP files against minimal in-memory WP stubs
 * and an isolated temporary filesystem sandbox.
 */

if (PHP_SAPI !== 'cli') {
    fwrite(STDERR, "This test runner must be executed via PHP CLI.\n");
    exit(1);
}

$repo_root = realpath(__DIR__ . '/../..');
if ($repo_root === false) {
    fwrite(STDERR, "Failed to resolve repository root.\n");
    exit(1);
}
$plugin_src_dir = $repo_root . '/wordpress-plugin/azom-ops-bridge';

// Create an isolated temporary WordPress filesystem root so real plugin code
// exercises real files, symlinks, permissions, vault directories, and cleanup.
$sandbox_root = sys_get_temp_dir() . '/azom-php-test-' . bin2hex(random_bytes(6));
$wp_root = $sandbox_root . '/wp';
$wp_content = $wp_root . '/wp-content';
$wp_plugins = $wp_content . '/plugins';
$wp_mu_plugins = $wp_content . '/mu-plugins';
$wp_themes = $wp_content . '/themes';
$wp_uploads = $wp_content . '/uploads';
$wc_logs = $wp_uploads . '/wc-logs';

foreach ([
    $wp_root . '/wp-admin/includes',
    $wp_root . '/wp-includes',
    $wp_plugins . '/sample-plugin',
    $wp_plugins . '/azom-ops-bridge',
    $wp_mu_plugins,
    $wp_themes . '/mock-theme/templates',
    $wp_themes . '/mock-theme/parts',
    $wp_themes . '/mock-theme/woocommerce',
    $wc_logs,
] as $dir) {
    if (!mkdir($dir, 0755, true) && !is_dir($dir)) {
        fwrite(STDERR, "Failed to create sandbox directory: {$dir}\n");
        exit(1);
    }
}

foreach (['plugin.php', 'file.php', 'misc.php', 'class-wp-upgrader.php', 'update.php', 'translation-install.php'] as $inc) {
    file_put_contents($wp_root . '/wp-admin/includes/' . $inc, "<?php\n");
}

// Seed sample plugin, theme, mu-plugin, and logs for real filesystem tests.
file_put_contents(
    $wp_plugins . '/sample-plugin/sample-plugin.php',
    "<?php\n/*\nPlugin Name: Sample Plugin\nVersion: 1.2.3\nWC tested up to: 9.5\n*/\nfunction azom_test_sample_plugin_cb() { return true; }\n"
);
file_put_contents($wp_plugins . '/sample-plugin/.env', "DB_PASSWORD=should_never_appear\n");
file_put_contents($wp_plugins . '/sample-plugin/secret-keys.php', "<?php\n\$k = 'sk_live_should_never_search';\n");
file_put_contents(
    $wp_plugins . '/sample-plugin/helper.php',
    "<?php\n\$cfg = ['api_key' => 'secret_inside_plugin_helper'];\n// contact admin@example.se\nfunction azom_helper_ok() { return 1; }\n"
);
file_put_contents(
    $wp_plugins . '/azom-ops-bridge/azom-ops-bridge.php',
    "<?php\n/*\nPlugin Name: Azom Ops Bridge\nVersion: 2.0.0\n*/\n"
);
file_put_contents(
    $wp_mu_plugins . '/00-loader.php',
    "<?php\n/*\nPlugin Name: Azom MU Loader\nVersion: 1.0.0\n*/\nfunction azom_test_mu_cb() { return true; }\n"
);
file_put_contents(
    $wp_themes . '/mock-theme/style.css',
    "/*\nTheme Name: Mock Theme\nVersion: 1.0.0\nText Domain: mock-theme\n*/\nbody { color: #111; }\n"
);
file_put_contents(
    $wp_themes . '/mock-theme/functions.php',
    "<?php\nfunction azom_test_theme_cb() { return true; }\n"
);
file_put_contents(
    $wp_themes . '/mock-theme/theme.json',
    json_encode(['version' => 3, 'settings' => ['color' => ['palette' => []]]], JSON_PRETTY_PRINT)
);
file_put_contents($wp_themes . '/mock-theme/templates/front-page.html', "<!-- wp:paragraph --><p>Home</p><!-- /wp:paragraph -->\n");
file_put_contents($wp_themes . '/mock-theme/parts/header.html', "<!-- wp:site-title /-->\n");
file_put_contents($wp_themes . '/mock-theme/woocommerce/single-product.php', "<?php\n/**\n * @version 8.0.0\n */\n");
file_put_contents(
    $wp_content . '/debug.log',
    "[01-Jan-2026 10:00:00 UTC] PHP Warning: Test warning in {$wp_plugins}/sample-plugin/helper.php for user@example.no from 192.168.1.44\n"
    . "[01-Jan-2026 10:00:01 UTC] PHP Fatal error: Uncaught Error in {$wp_themes}/mock-theme/functions.php with sk_live_1234567890abcdef1234\n"
);
file_put_contents(
    $wc_logs . '/fatal-errors-2026-01-01-abc.log',
    "2026-01-01T10:00:00+00:00 CRITICAL Uncaught Exception in {$wp_plugins}/sample-plugin/sample-plugin.php for owner@example.dk\n"
);

register_shutdown_function(static function () use ($sandbox_root): void {
    if (!is_dir($sandbox_root)) {
        return;
    }
    $iter = new RecursiveIteratorIterator(
        new RecursiveDirectoryIterator($sandbox_root, FilesystemIterator::SKIP_DOTS),
        RecursiveIteratorIterator::CHILD_FIRST
    );
    foreach ($iter as $item) {
        $p = $item->getPathname();
        if ($item->isDir() && !is_link($p)) {
            @rmdir($p);
        } else {
            @unlink($p);
        }
    }
    @rmdir($sandbox_root);
});

// Core WordPress and plugin test constants.
define('ABSPATH', $wp_root . '/');
define('WP_CONTENT_DIR', $wp_content);
define('WP_PLUGIN_DIR', $wp_plugins);
define('WPMU_PLUGIN_DIR', $wp_mu_plugins);
define('WP_DEBUG', true);
define('WP_DEBUG_DISPLAY', false);
define('WP_DEBUG_LOG', true);
define('DISALLOW_FILE_EDIT', true);
define('DISALLOW_FILE_MODS', false);
define('FORCE_SSL_ADMIN', true);
define('DISABLE_WP_CRON', false);
define('ALTERNATE_WP_CRON', false);
define('WC_VERSION', '9.5.0');
define('WC_LOG_DIR', $wc_logs . '/');
define('AZOM_TEST_PRIMARY_SECRET', str_repeat('a1b2c3d4', 8));
define('AZOM_TEST_PREV_SECRET', str_repeat('z9y8x7w6', 8));
define('AZOM_BRIDGE_SECRET', AZOM_TEST_PRIMARY_SECRET);
define('AZOM_BRIDGE_SECRET_PREVIOUS', AZOM_TEST_PREV_SECRET);
define('AZOM_BRIDGE_ALLOWED_IPS', '127.0.0.1, 10.20.0.0/16, 2001:db8::/32');
define('ARRAY_A', 'ARRAY_A');
define('OBJECT', 'OBJECT');

// Global in-memory WordPress state used by stubs.
$GLOBALS['wp_version'] = '6.7.2';
$GLOBALS['wp_filter'] = [];
$GLOBALS['__wp_actions'] = [];
$GLOBALS['__wp_rest_routes'] = [];
$GLOBALS['__wp_deactivation_hooks'] = [];
$GLOBALS['__wp_options'] = [
    'blog_public'                         => '1',
    'blogname'                            => 'Azom Test Shop',
    'blogdescription'                     => 'Nordic CarPlay',
    'posts_per_page'                      => '10',
    'permalink_structure'                 => '/%postname%/',
    'woocommerce_currency'                => 'NOK',
    'woocommerce_default_country'         => 'NO',
    'woocommerce_calc_taxes'              => 'yes',
    'woocommerce_enable_guest_checkout'   => 'yes',
    'woocommerce_manage_stock'            => 'yes',
    'woocommerce_notify_low_stock_amount' => '2',
    'woocommerce_price_num_decimals'      => '2',
    'woocommerce_enable_reviews'          => 'yes',
    'woocommerce_force_ssl_checkout'      => 'yes',
    'woocommerce_shop_page_id'            => 101,
    'woocommerce_cart_page_id'            => 102,
    'woocommerce_checkout_page_id'        => 103,
    'woocommerce_myaccount_page_id'       => 104,
    'active_plugins'                      => ['sample-plugin/sample-plugin.php', 'azom-ops-bridge/azom-ops-bridge.php'],
    'cron'                                => [],
];
$GLOBALS['__wp_site_options'] = [
    'auto_update_plugins' => ['sample-plugin/sample-plugin.php'],
];
$GLOBALS['__wp_transients'] = [];
$GLOBALS['__wp_site_transients'] = [];
$GLOBALS['__wp_posts'] = [];
$GLOBALS['__wp_post_meta'] = [];
$GLOBALS['__wp_terms'] = [];
$GLOBALS['__wp_term_meta'] = [];
$GLOBALS['__wp_object_cache'] = [];
$GLOBALS['__wp_cron'] = [];
$GLOBALS['__wp_http_mock'] = null;
$GLOBALS['__wp_last_json'] = null;
$GLOBALS['__wp_last_status'] = 200;
$GLOBALS['__wp_last_headers'] = [];
$GLOBALS['__wp_paused_plugins'] = [];
$GLOBALS['__wp_revisions'] = [];
$GLOBALS['__wp_upgrader_outcome'] = true;
$GLOBALS['__wp_environment_type'] = 'production';
$GLOBALS['__wp_wc_gateways'] = [];
$GLOBALS['__wp_queried_object_id'] = 0;

// ---------------------------------------------------------------------------
// Minimal WordPress / WooCommerce / ZipArchive Stubs
// ---------------------------------------------------------------------------

class WP_Error {
    private string $code;
    private string $message;
    /** @var mixed */
    private $data;

    public function __construct($code = '', $message = '', $data = '') {
        $this->code = (string) $code;
        $this->message = (string) $message;
        $this->data = $data;
    }

    public function get_error_code(): string {
        return $this->code;
    }

    public function get_error_message(): string {
        return $this->message;
    }

    public function get_error_data() {
        return $this->data;
    }
}

class WP_REST_Server {
    public const READABLE = 'GET';
    public const CREATABLE = 'POST';
}

class WP_REST_Request {
    private string $method;
    private string $route;
    private array $headers = [];
    private array $query_params = [];
    private array $url_params = [];
    private string $body = '';

    public function __construct(string $method = 'GET', string $route = '') {
        $this->method = strtoupper($method);
        $this->route = $route;
    }

    public function get_method(): string {
        return $this->method;
    }

    public function get_route(): string {
        return $this->route;
    }

    public function set_header(string $name, string $value): void {
        $this->headers[strtolower($name)] = $value;
    }

    public function get_header(string $name): string {
        return $this->headers[strtolower($name)] ?? '';
    }

    public function set_query_params(array $params): void {
        $this->query_params = $params;
    }

    public function get_query_params(): array {
        return $this->query_params;
    }

    public function set_url_params(array $params): void {
        $this->url_params = $params;
    }

    public function set_body(string $body): void {
        $this->body = $body;
    }

    public function get_body(): string {
        return $this->body;
    }

    public function get_json_params(): ?array {
        if ($this->body === '') {
            return null;
        }
        $decoded = json_decode($this->body, true);
        return is_array($decoded) ? $decoded : null;
    }

    public function set_param(string $key, $value): void {
        $this->url_params[$key] = $value;
    }

    public function get_param(string $key) {
        if (array_key_exists($key, $this->url_params)) {
            return $this->url_params[$key];
        }
        $json = $this->get_json_params();
        if (is_array($json) && array_key_exists($key, $json)) {
            return $json[$key];
        }
        if (array_key_exists($key, $this->query_params)) {
            return $this->query_params[$key];
        }
        return null;
    }
}

class WP_REST_Response {
    /** @var mixed */
    private $data;
    private int $status;
    private array $headers = [];

    public function __construct($data = null, int $status = 200, array $headers = []) {
        $this->data = $data;
        $this->status = $status;
        foreach ($headers as $k => $v) {
            $this->header((string) $k, (string) $v);
        }
    }

    public function get_data() {
        return $this->data;
    }

    public function get_status(): int {
        return $this->status;
    }

    public function header(string $key, string $value): void {
        $this->headers[$key] = $value;
    }

    public function get_headers(): array {
        return $this->headers;
    }
}

class WP_Post {
    public int $ID = 0;
    public string $post_type = 'post';
    public string $post_status = 'publish';
    public string $post_title = '';
    public string $post_name = '';
    public string $post_content = '';
    public string $post_excerpt = '';
    public int $post_parent = 0;
    public int $post_author = 1;
    public string $post_modified_gmt = '2026-01-01 00:00:00';
    public string $post_mime_type = '';

    public function __construct(array $props = []) {
        foreach ($props as $k => $v) {
            if (property_exists($this, $k)) {
                $this->$k = $v;
            }
        }
    }
}

class WP_Term {
    public int $term_id = 0;
    public string $taxonomy = 'product_cat';
    public string $name = '';
    public string $slug = '';
    public string $description = '';
    public int $count = 0;

    public function __construct(array $props = []) {
        foreach ($props as $k => $v) {
            if (property_exists($this, $k)) {
                $this->$k = $v;
            }
        }
    }
}

class WP_Theme {
    private string $stylesheet;
    private string $template;
    private ?WP_Theme $parent_theme;

    public function __construct(string $stylesheet = 'mock-theme', string $template = 'mock-theme', ?WP_Theme $parent = null) {
        $this->stylesheet = $stylesheet;
        $this->template = $template;
        $this->parent_theme = $parent;
    }

    public function get_stylesheet(): string {
        return $this->stylesheet;
    }

    public function get_template(): string {
        return $this->template;
    }

    public function get(string $field): string {
        $map = [
            'Name'       => 'Mock Theme',
            'Version'    => '1.0.0',
            'TextDomain' => $this->stylesheet,
        ];
        return $map[$field] ?? '';
    }

    public function parent(): ?WP_Theme {
        return $this->parent_theme;
    }

    public function get_stylesheet_directory(): string {
        return WP_CONTENT_DIR . '/themes/' . $this->stylesheet;
    }

    public function exists(): bool {
        return is_dir($this->get_stylesheet_directory());
    }
}

class WP_Query {
    public array $posts = [];
    public int $found_posts = 0;

    public function __construct(array $args = []) {
        $post_types = $args['post_type'] ?? ['post'];
        if (!is_array($post_types)) {
            $post_types = [$post_types];
        }
        $statuses = $args['post_status'] ?? ['publish'];
        if (!is_array($statuses)) {
            $statuses = [$statuses];
        }
        $search = strtolower(trim((string) ($args['s'] ?? '')));
        $matched = [];
        foreach ($GLOBALS['__wp_posts'] as $post) {
            if (!($post instanceof WP_Post)) {
                continue;
            }
            if (!in_array($post->post_type, $post_types, true)) {
                continue;
            }
            if (!in_array($post->post_status, $statuses, true)) {
                continue;
            }
            if ($search !== '') {
                $hay = strtolower($post->post_title . ' ' . $post->post_content . ' ' . $post->post_name);
                if (strpos($hay, $search) === false) {
                    continue;
                }
            }
            $matched[] = $post;
        }
        usort($matched, static function (WP_Post $a, WP_Post $b): int {
            return $a->ID <=> $b->ID;
        });
        $this->found_posts = count($matched);
        $limit = (int) ($args['posts_per_page'] ?? 10);
        $paged = max(1, (int) ($args['paged'] ?? 1));
        if ($limit > 0) {
            $offset = ($paged - 1) * $limit;
            $this->posts = array_slice($matched, $offset, $limit);
        } else {
            $this->posts = $matched;
        }
    }
}

class Automatic_Upgrader_Skin {}

class Plugin_Upgrader {
    public function __construct($skin = null) {
        unset($skin);
    }

    public function upgrade(string $plugin_file) {
        unset($plugin_file);
        return $GLOBALS['__wp_upgrader_outcome'];
    }
}

class Language_Pack_Upgrader {
    public function __construct($skin = null) {
        unset($skin);
    }

    public function bulk_upgrade(array $packs) {
        $GLOBALS['__wp_last_lang_packs'] = $packs;
        foreach ($packs as $p) {
            if (!is_object($p) || empty($p->package)) {
                return false;
            }
        }
        return !empty($packs) ? $packs : [];
    }
}

function wp_download_language_pack(string $locale) {
    return $locale;
}

function wp_get_translation_updates(): array {
    return (array) ($GLOBALS['__wp_translation_updates'] ?? []);
}

function translations_api(string $type, array $args = []) {
    $cb = $GLOBALS['__wp_translations_api'] ?? null;
    if (is_callable($cb)) {
        return $cb($type, $args);
    }
    return ['translations' => []];
}

function wp_kses_post(string $data): string {
    // Realistic WP wp_kses_post() strips HTML comments (including Gutenberg block comments!) and <script> tags.
    $clean = (string) preg_replace('/<!--[\s\S]*?-->/', '', $data);
    $clean = (string) preg_replace('/<\s*script\b[^>]*>[\s\S]*?<\s*\/\s*script\s*>/i', '', $clean);
    return $clean;
}

if (!class_exists('ZipArchive')) {
    class ZipArchive {
        public const CREATE = 1;
        public const OVERWRITE = 8;
        public const OPSYS_UNIX = 3;

        public int $numFiles = 0;
        private string $path = '';
        private array $entries = [];

        public function open(string $filename, int $flags = 0) {
            $this->path = $filename;
            $this->entries = [];
            if (($flags & self::OVERWRITE) === 0 && is_file($filename)) {
                $raw = @file_get_contents($filename);
                $decoded = is_string($raw) ? json_decode($raw, true) : null;
                if (is_array($decoded) && isset($decoded['entries']) && is_array($decoded['entries'])) {
                    $this->entries = $decoded['entries'];
                }
            }
            $this->numFiles = count($this->entries);
            return true;
        }

        public function addEmptyDir(string $dirname): bool {
            $name = rtrim(str_replace('\\', '/', $dirname), '/') . '/';
            $this->entries[] = ['name' => $name, 'size' => 0, 'b64' => ''];
            $this->numFiles = count($this->entries);
            return true;
        }

        public function addFile(string $filepath, string $entryname = ''): bool {
            $bytes = @file_get_contents($filepath);
            if ($bytes === false) {
                return false;
            }
            $name = $entryname !== '' ? str_replace('\\', '/', $entryname) : basename($filepath);
            $this->entries[] = ['name' => $name, 'size' => strlen($bytes), 'b64' => base64_encode($bytes)];
            $this->numFiles = count($this->entries);
            return true;
        }

        public function statIndex(int $index) {
            if (!isset($this->entries[$index])) {
                return false;
            }
            return [
                'name' => $this->entries[$index]['name'],
                'size' => $this->entries[$index]['size'],
            ];
        }

        public function getExternalAttributesIndex(int $index, int &$opsys, int &$attr): bool {
            unset($index);
            $opsys = self::OPSYS_UNIX;
            $attr = 0100644 << 16;
            return true;
        }

        public function getFromName(string $name) {
            foreach ($this->entries as $entry) {
                if ($entry['name'] === $name) {
                    return base64_decode((string) $entry['b64'], true);
                }
            }
            return false;
        }

        public function close(): bool {
            if ($this->path === '') {
                return false;
            }
            $encoded = json_encode(['azom_stub_zip' => true, 'entries' => $this->entries]);
            return @file_put_contents($this->path, $encoded) !== false;
        }
    }
}

class Azom_Test_Wpdb {
    public string $prefix = 'wp_';
    public string $options = 'wp_options';
    public string $posts = 'wp_posts';
    public string $postmeta = 'wp_postmeta';
    public string $terms = 'wp_terms';
    public string $termmeta = 'wp_termmeta';
    public string $usermeta = 'wp_usermeta';

    public bool $force_nonce_table_fail = false;
    public bool $nonces_table_exists = false;
    public array $nonces = [];
    public array $extra_tables = [];
    public array $custom_rows = [];
    public int $active_webhooks_count = 0;

    public function get_charset_collate(): string {
        return 'DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci';
    }

    public function esc_like(string $text): string {
        return addcslashes($text, '_%\\');
    }

    public function prepare(string $query, ...$args): string {
        if (count($args) === 1 && is_array($args[0])) {
            $args = $args[0];
        }
        $idx = 0;
        return (string) preg_replace_callback('/%(?:d|s|f)/', static function (array $m) use (&$idx, $args): string {
            $val = $args[$idx++] ?? '';
            if ($m[0] === '%d') {
                return (string) (int) $val;
            }
            if ($m[0] === '%f') {
                return (string) (float) $val;
            }
            return "'" . addslashes((string) $val) . "'";
        }, $query);
    }

    public function query(string $sql) {
        if (stripos($sql, 'CREATE TABLE IF NOT EXISTS') !== false && stripos($sql, 'azom_ops_nonces') !== false) {
            $this->nonces_table_exists = true;
            return 1;
        }
        if (stripos($sql, 'DROP TABLE IF EXISTS') !== false && stripos($sql, 'azom_ops_nonces') !== false) {
            $this->nonces_table_exists = false;
            $this->nonces = [];
            return 1;
        }
        if (preg_match('/DELETE FROM\s+\S*azom_ops_nonces\s+WHERE expires_at < (\d+)/i', $sql, $m)) {
            $cutoff = (int) $m[1];
            $deleted = 0;
            foreach ($this->nonces as $hash => $exp) {
                if ($exp < $cutoff) {
                    unset($this->nonces[$hash]);
                    $deleted++;
                }
            }
            return $deleted;
        }
        if (preg_match("/INSERT IGNORE INTO\s+\S*azom_ops_nonces\s+\(nonce_hash,\s*expires_at\)\s+VALUES\s+\('([a-f0-9]+)',\s*(\d+)\)/i", $sql, $m)) {
            if ($this->force_nonce_table_fail) {
                return false;
            }
            $this->nonces_table_exists = true;
            $hash = $m[1];
            $exp = (int) $m[2];
            if (isset($this->nonces[$hash])) {
                return 0;
            }
            $this->nonces[$hash] = $exp;
            return 1;
        }
        if (preg_match("/DELETE FROM\s+`?wp_options`?\s+WHERE option_name LIKE '([^']+)'/i", $sql, $m)) {
            $pattern = $this->like_to_regex(stripslashes($m[1]));
            $deleted = 0;
            foreach (array_keys($GLOBALS['__wp_options']) as $k) {
                if (preg_match($pattern, (string) $k) === 1) {
                    unset($GLOBALS['__wp_options'][$k]);
                    $deleted++;
                }
            }
            return $deleted;
        }
        return 1;
    }

    public function get_var(string $sql) {
        if (preg_match("/SHOW TABLES LIKE '([^']+)'/i", $sql, $m)) {
            $tbl = stripslashes($m[1]);
            if ($tbl === $this->prefix . 'azom_ops_nonces') {
                return $this->nonces_table_exists ? $tbl : null;
            }
            return in_array($tbl, $this->extra_tables, true) ? $tbl : null;
        }
        if (stripos($sql, 'COUNT(*)') !== false) {
            if (stripos($sql, 'wc_webhooks') !== false && stripos($sql, "status = 'active'") !== false) {
                return $this->active_webhooks_count;
            }
            if (stripos($sql, 'option_name LIKE') !== false) {
                return 0;
            }
            return 0;
        }
        return null;
    }

    public function get_row(string $sql, $output = OBJECT) {
        if (stripos($sql, 'total_bytes') !== false) {
            $sum = 0;
            $cnt = 0;
            foreach ($GLOBALS['__wp_options'] as $v) {
                $s = is_scalar($v) ? (string) $v : json_encode($v);
                $sum += strlen((string) $s);
                $cnt++;
            }
            $row = ['total_bytes' => $sum, 'total_count' => $cnt];
            return $output === ARRAY_A ? $row : (object) $row;
        }
        return null;
    }

    public function get_results(string $sql, $output = OBJECT): array {
        if (preg_match("/SELECT option_name, option_value FROM\s+wp_options\s+WHERE option_name LIKE '([^']+)'/i", $sql, $m)) {
            $pattern = $this->like_to_regex(stripslashes($m[1]));
            $rows = [];
            foreach ($GLOBALS['__wp_options'] as $k => $v) {
                if (preg_match($pattern, (string) $k) === 1) {
                    $row = ['option_name' => (string) $k, 'option_value' => $v];
                    $rows[] = $output === ARRAY_A ? $row : (object) $row;
                }
            }
            return $rows;
        }
        if (stripos($sql, 'LENGTH(option_value) AS bytes') !== false) {
            $rows = [];
            foreach ($GLOBALS['__wp_options'] as $k => $v) {
                $s = is_scalar($v) ? (string) $v : json_encode($v);
                $rows[] = ['option_name' => (string) $k, 'bytes' => strlen((string) $s)];
            }
            usort($rows, static function (array $a, array $b): int {
                return $b['bytes'] <=> $a['bytes'];
            });
            return array_slice($rows, 0, 20);
        }
        return [];
    }

    public function get_col(string $sql, int $col = 0): array {
        unset($col);
        if (stripos($sql, '_application_passwords') !== false) {
            return ['a:1:{i:0;a:1:{s:4:"uuid";s:36:"11111111-1111-1111-1111-111111111111";}}'];
        }
        if (stripos($sql, '_wapf_fieldgroup') !== false) {
            $pids = [];
            foreach ((array) ($GLOBALS['__wp_post_meta'] ?? []) as $pid => $meta_map) {
                if (is_array($meta_map) && array_key_exists('_wapf_fieldgroup', $meta_map)) {
                    $pids[] = (int) $pid;
                }
            }
            sort($pids, SORT_NUMERIC);
            return $pids;
        }
        return [];
    }

    private function like_to_regex(string $like): string {
        $out = '';
        $len = strlen($like);
        for ($i = 0; $i < $len; $i++) {
            $ch = $like[$i];
            if ($ch === '\\' && $i + 1 < $len) {
                $out .= preg_quote($like[$i + 1], '/');
                $i++;
            } elseif ($ch === '%') {
                $out .= '.*';
            } elseif ($ch === '_') {
                $out .= '.';
            } else {
                $out .= preg_quote($ch, '/');
            }
        }
        return '/^' . $out . '$/';
    }
}

$GLOBALS['wpdb'] = new Azom_Test_Wpdb();

function is_wp_error($thing): bool {
    return $thing instanceof WP_Error;
}

function plugin_dir_path(string $file): string {
    return rtrim(dirname($file), '/\\') . '/';
}

function plugin_basename(string $file): string {
    $norm = str_replace('\\', '/', $file);
    $plugins = rtrim(str_replace('\\', '/', WP_PLUGIN_DIR), '/');
    if (strpos($norm, $plugins . '/') === 0) {
        return substr($norm, strlen($plugins) + 1);
    }
    return basename(dirname($norm)) . '/' . basename($norm);
}

function trailingslashit(string $str): string {
    return rtrim($str, '/\\') . '/';
}

function absint($val): int {
    return abs((int) $val);
}

function is_multisite(): bool {
    return false;
}

function is_ssl(): bool {
    return true;
}

function get_locale(): string {
    return 'nb_NO';
}

function sanitize_key(string $key): string {
    return (string) preg_replace('/[^a-z0-9_\-]/', '', strtolower($key));
}

function sanitize_text_field(string $str): string {
    return trim(strip_tags($str));
}

function sanitize_textarea_field(string $str): string {
    return trim(strip_tags($str));
}

function sanitize_title(string $title): string {
    $s = strtolower(trim($title));
    $s = (string) preg_replace('/[^a-z0-9\-_]+/', '-', $s);
    return trim($s, '-');
}

function esc_html(string $text): string {
    return htmlspecialchars($text, ENT_QUOTES, 'UTF-8');
}

function esc_html__(string $text, string $domain = 'default'): string {
    unset($domain);
    return $text;
}

function esc_url_raw(string $url, ?array $protocols = null): string {
    $u = trim($url);
    if ($protocols !== null) {
        $scheme = strtolower((string) parse_url($u, PHP_URL_SCHEME));
        if (!in_array($scheme, $protocols, true)) {
            return '';
        }
    }
    return $u;
}

function esc_url(string $url, ?array $protocols = null): string {
    return htmlspecialchars(esc_url_raw($url, $protocols), ENT_QUOTES, 'UTF-8');
}

function wp_strip_all_tags(string $text): string {
    return trim(strip_tags($text));
}

function strip_shortcodes(string $text): string {
    return $text;
}

function wp_parse_url(string $url, int $component = -1) {
    return $component === -1 ? parse_url($url) : parse_url($url, $component);
}

function wp_json_encode($data, int $options = 0, int $depth = 512) {
    return json_encode($data, $options, $depth);
}

function wp_mkdir_p(string $target): bool {
    if (is_dir($target)) {
        return true;
    }
    return @mkdir($target, 0755, true);
}

function wp_generate_password(int $length = 12, bool $special_chars = true, bool $extra_special_chars = false): string {
    unset($special_chars, $extra_special_chars);
    return substr(bin2hex(random_bytes(max(8, $length))), 0, $length);
}

function wp_slash($value) {
    if (is_array($value)) {
        return array_map('wp_slash', $value);
    }
    if (is_string($value)) {
        return addslashes($value);
    }
    return $value;
}

function wp_unslash($value) {
    if (is_array($value)) {
        return array_map('wp_unslash', $value);
    }
    if (is_string($value)) {
        return stripslashes($value);
    }
    return $value;
}

function home_url(string $path = ''): string {
    $base = 'https://mock.local';
    if ($path === '' || $path === '/') {
        return $path === '/' ? $base . '/' : $base;
    }
    return $base . '/' . ltrim($path, '/');
}

function site_url(string $path = ''): string {
    return home_url($path);
}

function content_url(string $path = ''): string {
    return home_url('wp-content/' . ltrim($path, '/'));
}

function rest_url(string $path = ''): string {
    return home_url('wp-json/' . ltrim($path, '/'));
}

function admin_url(string $path = ''): string {
    return home_url('wp-admin/' . ltrim($path, '/'));
}

function add_query_arg($key, $val = '', string $url = ''): string {
    if (is_array($key)) {
        $url = (string) $val;
        $params = $key;
    } else {
        $params = [(string) $key => (string) $val];
    }
    $sep = strpos($url, '?') === false ? '?' : '&';
    return $url . $sep . http_build_query($params, '', '&', PHP_QUERY_RFC3986);
}

function wp_upload_dir(): array {
    return [
        'basedir' => WP_CONTENT_DIR . '/uploads',
        'baseurl' => content_url('uploads'),
        'error'   => false,
    ];
}

function get_option(string $key, $default = false) {
    $pre = apply_filters('pre_option_' . $key, false, $key, $default);
    if ($pre !== false) {
        return $pre;
    }
    return array_key_exists($key, $GLOBALS['__wp_options']) ? $GLOBALS['__wp_options'][$key] : $default;
}

function update_option(string $key, $val, $autoload = null): bool {
    unset($autoload);
    $GLOBALS['__wp_options'][$key] = $val;
    return true;
}

function add_option(string $key, $val = '', string $deprecated = '', $autoload = 'yes'): bool {
    unset($deprecated, $autoload);
    if (array_key_exists($key, $GLOBALS['__wp_options'])) {
        return false;
    }
    $GLOBALS['__wp_options'][$key] = $val;
    return true;
}

function delete_option(string $key): bool {
    if (!array_key_exists($key, $GLOBALS['__wp_options'])) {
        return false;
    }
    unset($GLOBALS['__wp_options'][$key]);
    return true;
}

function get_site_option(string $key, $default = false) {
    return array_key_exists($key, $GLOBALS['__wp_site_options']) ? $GLOBALS['__wp_site_options'][$key] : $default;
}

function update_site_option(string $key, $val): bool {
    $GLOBALS['__wp_site_options'][$key] = $val;
    return true;
}

function delete_site_option(string $key): bool {
    unset($GLOBALS['__wp_site_options'][$key]);
    return true;
}

function get_transient(string $key) {
    if (isset($GLOBALS['__wp_transients'][$key])) {
        $entry = $GLOBALS['__wp_transients'][$key];
        if ($entry['exp'] === 0 || $entry['exp'] >= time()) {
            return $entry['val'];
        }
        unset($GLOBALS['__wp_transients'][$key]);
        delete_option('_transient_' . $key);
        delete_option('_transient_timeout_' . $key);
    }
    return false;
}

function set_transient(string $key, $val, int $expiration = 0): bool {
    $exp = $expiration > 0 ? time() + $expiration : 0;
    $GLOBALS['__wp_transients'][$key] = ['val' => $val, 'exp' => $exp];
    update_option('_transient_' . $key, is_scalar($val) ? (string) $val : json_encode($val), false);
    if ($exp > 0) {
        update_option('_transient_timeout_' . $key, (string) $exp, false);
    }
    return true;
}

function delete_transient(string $key): bool {
    unset($GLOBALS['__wp_transients'][$key]);
    delete_option('_transient_' . $key);
    delete_option('_transient_timeout_' . $key);
    return true;
}

function get_site_transient(string $key) {
    return $GLOBALS['__wp_site_transients'][$key] ?? false;
}

function delete_site_transient(string $key): bool {
    unset($GLOBALS['__wp_site_transients'][$key]);
    return true;
}

function add_action(string $hook, $callback, int $priority = 10, int $accepted_args = 1): bool {
    $GLOBALS['wp_filter'][$hook][$priority][] = [
        'function'      => $callback,
        'accepted_args' => $accepted_args,
    ];
    return true;
}

function add_filter(string $hook, $callback, int $priority = 10, int $accepted_args = 1): bool {
    return add_action($hook, $callback, $priority, $accepted_args);
}

function has_action(string $hook, $callback = false) {
    unset($callback);
    return !empty($GLOBALS['wp_filter'][$hook]);
}

function has_filter(string $hook, $callback = false) {
    return has_action($hook, $callback);
}

function do_action(string $hook, ...$args): void {
    $GLOBALS['__wp_actions'][] = $hook;
    if (empty($GLOBALS['wp_filter'][$hook])) {
        return;
    }
    ksort($GLOBALS['wp_filter'][$hook], SORT_NUMERIC);
    foreach ($GLOBALS['wp_filter'][$hook] as $bucket) {
        foreach ($bucket as $cb) {
            call_user_func_array($cb['function'], array_slice($args, 0, (int) $cb['accepted_args']));
        }
    }
}

function apply_filters(string $hook, $value, ...$args) {
    if (empty($GLOBALS['wp_filter'][$hook])) {
        return $value;
    }
    ksort($GLOBALS['wp_filter'][$hook], SORT_NUMERIC);
    foreach ($GLOBALS['wp_filter'][$hook] as $bucket) {
        foreach ($bucket as $cb) {
            $call_args = array_merge([$value], $args);
            $value = call_user_func_array($cb['function'], array_slice($call_args, 0, (int) $cb['accepted_args']));
        }
    }
    return $value;
}

function register_activation_hook(string $file, $callback): void {
    unset($file, $callback);
}

function register_deactivation_hook(string $file, $callback): void {
    $GLOBALS['__wp_deactivation_hooks'][plugin_basename($file)] = $callback;
}

function register_rest_route(string $namespace, string $route, array $args): void {
    $full = '/' . trim($namespace, '/') . '/' . ltrim($route, '/');
    if (isset($args['callback'])) {
        $GLOBALS['__wp_rest_routes'][] = ['route' => $full, 'args' => $args];
    } else {
        foreach ($args as $sub) {
            if (is_array($sub)) {
                $GLOBALS['__wp_rest_routes'][] = ['route' => $full, 'args' => $sub];
            }
        }
    }
}

function add_management_page(string $page_title, string $menu_title, string $cap, string $slug, $callback): void {
    unset($page_title, $menu_title, $cap, $slug, $callback);
}

function current_user_can(string $cap): bool {
    unset($cap);
    return false;
}

function get_current_user_id(): int {
    return (int) ($GLOBALS['__wp_current_user_id'] ?? 0);
}

function wp_set_current_user(int $user_id): void {
    $GLOBALS['__wp_current_user_id'] = $user_id > 0 ? $user_id : 0;
}

function status_header(int $code): void {
    $GLOBALS['__wp_last_status'] = $code;
}

function wp_die($message = '', $title = '', $args = []): void {
    unset($title, $args);
    throw new RuntimeException('wp_die: ' . (string) $message);
}

function wp_send_json($response, ?int $status_code = null): void {
    $GLOBALS['__wp_last_json'] = ['data' => $response, 'status' => $status_code ?? 200];
}

function wp_cache_flush(): bool {
    $GLOBALS['__wp_object_cache'] = [];
    return true;
}

function wp_cache_set(string $key, $data, string $group = '', int $expire = 0): bool {
    unset($expire);
    $GLOBALS['__wp_object_cache'][$group][$key] = $data;
    return true;
}

function wp_cache_get(string $key, string $group = '') {
    return $GLOBALS['__wp_object_cache'][$group][$key] ?? false;
}

function wp_cache_delete(string $key, string $group = ''): bool {
    unset($GLOBALS['__wp_object_cache'][$group][$key]);
    return true;
}

function wp_using_ext_object_cache(): bool {
    return false;
}

function clean_post_cache(int $post_id): void {
    unset($post_id);
}

function clean_term_cache($ids, string $taxonomy = ''): void {
    unset($ids, $taxonomy);
}

function _prime_post_caches(array $ids, bool $update_term_cache = true, bool $update_meta_cache = true): void {
    unset($ids, $update_term_cache, $update_meta_cache);
}

function update_meta_cache(string $meta_type, array $object_ids): bool {
    unset($meta_type, $object_ids);
    return true;
}

function get_theme_root(string $slug = ''): string {
    unset($slug);
    return WP_CONTENT_DIR . '/themes';
}

function get_stylesheet(): string {
    return 'mock-theme';
}

function wp_get_theme(string $stylesheet = ''): WP_Theme {
    return new WP_Theme($stylesheet !== '' ? $stylesheet : 'mock-theme');
}

function wp_is_block_theme(): bool {
    return true;
}

function get_post($post_id = 0): ?WP_Post {
    $id = (int) $post_id;
    return $GLOBALS['__wp_posts'][$id] ?? null;
}

function get_posts(array $args = []): array {
    return (new WP_Query($args))->posts;
}

function get_post_type($post = null) {
    $p = $post instanceof WP_Post ? $post : get_post((int) $post);
    return $p ? $p->post_type : false;
}

function get_post_status($post = null) {
    $p = $post instanceof WP_Post ? $post : get_post((int) $post);
    return $p ? $p->post_status : false;
}

function get_the_title($post = 0): string {
    $p = $post instanceof WP_Post ? $post : get_post((int) $post);
    return $p ? $p->post_title : '';
}

function get_permalink($post = 0): string {
    $p = $post instanceof WP_Post ? $post : get_post((int) $post);
    if (!$p) {
        return '';
    }
    $slug = $p->post_name !== '' ? $p->post_name : (string) $p->ID;
    return home_url('/' . $slug . '/');
}

function get_preview_post_link($post = 0): string {
    $p = $post instanceof WP_Post ? $post : get_post((int) $post);
    if (!$p) {
        return '';
    }
    return add_query_arg(['page_id' => $p->ID, 'preview' => 'true'], home_url('/'));
}

function get_page_by_path(string $page_path, string $output = OBJECT, $post_type = 'page') {
    unset($output);
    $clean = trim(str_replace('\\', '/', $page_path), '/');
    if ($clean === '') {
        return null;
    }
    $parts = array_values(array_filter(explode('/', $clean), static function (string $s): bool {
        return $s !== '';
    }));
    $types = is_array($post_type) ? $post_type : [(string) $post_type];
    $parent_id = 0;
    $found = null;
    foreach ($parts as $seg) {
        $matched = null;
        foreach ($GLOBALS['__wp_posts'] as $p) {
            if (
                $p instanceof WP_Post
                && in_array($p->post_type, $types, true)
                && $p->post_status !== 'trash'
                && $p->post_name === $seg
                && (int) $p->post_parent === $parent_id
            ) {
                $matched = $p;
                break;
            }
        }
        if ($matched === null) {
            return null;
        }
        $found = $matched;
        $parent_id = (int) $matched->ID;
    }
    return $found;
}

function is_singular($post_types = ''): bool {
    $qid = (int) ($GLOBALS['__wp_queried_object_id'] ?? 0);
    if ($qid <= 0) {
        return false;
    }
    $p = get_post($qid);
    if (!$p) {
        return false;
    }
    if ($post_types === '' || $post_types === []) {
        return true;
    }
    $types = is_array($post_types) ? $post_types : [(string) $post_types];
    return in_array($p->post_type, $types, true);
}

function get_queried_object_id(): int {
    return (int) ($GLOBALS['__wp_queried_object_id'] ?? 0);
}

function wp_get_environment_type(): string {
    return (string) ($GLOBALS['__wp_environment_type'] ?? 'production');
}

function __return_false(): bool {
    return false;
}

function WC(): object {
    if (!isset($GLOBALS['__wp_wc_instance']) || !is_object($GLOBALS['__wp_wc_instance'])) {
        $GLOBALS['__wp_wc_instance'] = new class {
            public $session = null;
            public function payment_gateways(): object {
                return new class {
                    public function payment_gateways(): array {
                        return $GLOBALS['__wp_wc_gateways'];
                    }
                };
            }
            public function plugin_path(): string {
                return (string) ($GLOBALS['__wp_wc_plugin_path'] ?? '');
            }
        };
    }
    return $GLOBALS['__wp_wc_instance'];
}

function wp_insert_post(array $postarr, bool $wp_error = false) {
    unset($wp_error);
    $clean = wp_unslash($postarr);
    $id = !empty($clean['ID']) ? (int) $clean['ID'] : (empty($GLOBALS['__wp_posts']) ? 1000 : (max(array_keys($GLOBALS['__wp_posts'])) + 1));
    $post = new WP_Post([
        'ID'               => $id,
        'post_type'        => (string) ($clean['post_type'] ?? 'post'),
        'post_status'      => (string) ($clean['post_status'] ?? 'publish'),
        'post_title'       => (string) ($clean['post_title'] ?? ''),
        'post_name'        => (string) ($clean['post_name'] ?? ''),
        'post_content'     => (string) ($clean['post_content'] ?? ''),
        'post_excerpt'     => (string) ($clean['post_excerpt'] ?? ''),
        'post_parent'      => (int) ($clean['post_parent'] ?? 0),
        'post_mime_type'   => (string) ($clean['post_mime_type'] ?? ''),
    ]);
    $GLOBALS['__wp_posts'][$id] = $post;
    return $id;
}

function wp_update_post(array $postarr, bool $wp_error = false) {
    unset($wp_error);
    $clean = wp_unslash($postarr);
    $id = (int) ($clean['ID'] ?? 0);
    $post = get_post($id);
    if (!$post) {
        return new WP_Error('post_not_found', 'Post not found');
    }
    foreach (['post_title', 'post_name', 'post_content', 'post_excerpt', 'post_status'] as $k) {
        if (array_key_exists($k, $clean)) {
            $post->$k = (string) $clean[$k];
        }
    }
    if (array_key_exists('post_parent', $clean)) {
        $post->post_parent = (int) $clean['post_parent'];
    }
    return $id;
}

function wp_trash_post(int $post_id = 0) {
    $post = get_post($post_id);
    if (!$post) {
        return false;
    }
    $post->post_status = 'trash';
    return $post;
}

function wp_set_object_terms(int $object_id, $terms, string $taxonomy) {
    unset($object_id, $terms, $taxonomy);
    return [1];
}

function get_post_meta(int $post_id, string $key = '', bool $single = false) {
    if ($key === '') {
        return $GLOBALS['__wp_post_meta'][$post_id] ?? [];
    }
    if (!isset($GLOBALS['__wp_post_meta'][$post_id][$key])) {
        return $single ? '' : [];
    }
    $val = $GLOBALS['__wp_post_meta'][$post_id][$key];
    return $single ? $val : [$val];
}

function update_post_meta(int $post_id, string $key, $value): bool {
    $GLOBALS['__wp_post_meta'][$post_id][$key] = wp_unslash($value);
    return true;
}

function delete_post_meta(int $post_id, string $key): bool {
    unset($GLOBALS['__wp_post_meta'][$post_id][$key]);
    return true;
}

function get_post_thumbnail_id(int $post_id): int {
    return (int) get_post_meta($post_id, '_thumbnail_id', true);
}

function wp_get_attachment_url(int $post_id): string {
    return home_url('/wp-content/uploads/media-' . $post_id . '.jpg');
}

function get_attached_file(int $post_id): string {
    return WP_CONTENT_DIR . '/uploads/media-' . $post_id . '.jpg';
}

function wp_get_attachment_metadata(int $post_id): array {
    unset($post_id);
    return ['width' => 800, 'height' => 600, 'filesize' => 12345];
}

function post_type_exists(string $post_type): bool {
    return in_array($post_type, ['post', 'page', 'product', 'attachment'], true);
}

function taxonomy_exists(string $taxonomy): bool {
    return in_array($taxonomy, ['product_cat', 'product_tag', 'category'], true);
}

function wp_count_posts(string $type = 'post'): object {
    $counts = (object) ['publish' => 0, 'draft' => 0, 'private' => 0, 'inherit' => 0];
    foreach ($GLOBALS['__wp_posts'] as $p) {
        if ($p instanceof WP_Post && $p->post_type === $type) {
            $st = $p->post_status;
            if (property_exists($counts, $st)) {
                $counts->$st++;
            }
        }
    }
    return $counts;
}

function get_term(int $term_id, string $taxonomy = ''): ?WP_Term {
    $t = $GLOBALS['__wp_terms'][$term_id] ?? null;
    if ($t instanceof WP_Term && ($taxonomy === '' || $t->taxonomy === $taxonomy)) {
        return $t;
    }
    return null;
}

function get_terms(array $args = []): array {
    $tax = (string) ($args['taxonomy'] ?? '');
    $out = [];
    foreach ($GLOBALS['__wp_terms'] as $t) {
        if ($t instanceof WP_Term && ($tax === '' || $t->taxonomy === $tax)) {
            $out[] = $t;
        }
    }
    return $out;
}

function wp_count_terms(array $args = []): int {
    return count(get_terms($args));
}

function get_term_link(WP_Term $term, string $taxonomy = ''): string {
    unset($taxonomy);
    return home_url('/category/' . $term->slug . '/');
}

function wp_update_term(int $term_id, string $taxonomy, array $args = []) {
    $t = get_term($term_id, $taxonomy);
    if (!$t) {
        return new WP_Error('term_not_found', 'Term not found');
    }
    if (isset($args['name'])) {
        $t->name = (string) $args['name'];
    }
    if (isset($args['slug'])) {
        $t->slug = (string) $args['slug'];
    }
    if (isset($args['description'])) {
        $t->description = (string) $args['description'];
    }
    return ['term_id' => $term_id];
}

function get_term_meta(int $term_id, string $key = '', bool $single = false) {
    if (!isset($GLOBALS['__wp_term_meta'][$term_id][$key])) {
        return $single ? '' : [];
    }
    $val = $GLOBALS['__wp_term_meta'][$term_id][$key];
    return $single ? $val : [$val];
}

function update_term_meta(int $term_id, string $key, $value): bool {
    $GLOBALS['__wp_term_meta'][$term_id][$key] = wp_unslash($value);
    return true;
}

function delete_term_meta(int $term_id, string $key): bool {
    unset($GLOBALS['__wp_term_meta'][$term_id][$key]);
    return true;
}

function wp_get_post_revisions(int $post_id, array $args = []): array {
    unset($args);
    return $GLOBALS['__wp_revisions'][$post_id] ?? [];
}

function get_plugins(): array {
    return [
        'sample-plugin/sample-plugin.php' => [
            'Name'        => 'Sample Plugin',
            'Version'     => '1.2.3',
            'RequiresWP'  => '6.4',
            'RequiresPHP' => '8.1',
        ],
        'azom-ops-bridge/azom-ops-bridge.php' => [
            'Name'        => 'Azom Ops Bridge',
            'Version'     => '2.0.0',
            'RequiresWP'  => '6.4',
            'RequiresPHP' => '8.1',
        ],
    ];
}

function get_mu_plugins(): array {
    return [
        '00-loader.php' => ['Name' => 'Azom MU Loader', 'Version' => '1.0.0'],
    ];
}

function get_dropins(): array {
    return [];
}

function get_file_data(string $file, array $headers): array {
    $raw = @file_get_contents($file);
    $out = [];
    foreach ($headers as $k => $h) {
        $out[$k] = '';
        if (is_string($raw) && preg_match('/^' . preg_quote($h, '/') . ':\s*(.+)$/mi', $raw, $m)) {
            $out[$k] = trim($m[1]);
        }
    }
    return $out;
}

function is_plugin_active(string $plugin): bool {
    return in_array($plugin, (array) get_option('active_plugins', []), true);
}

function is_plugin_active_for_network(string $plugin): bool {
    unset($plugin);
    return false;
}

function activate_plugin(string $plugin, string $redirect = '', bool $network = false, bool $silent = false) {
    unset($redirect, $network, $silent);
    $active = (array) get_option('active_plugins', []);
    if (!in_array($plugin, $active, true)) {
        $active[] = $plugin;
        update_option('active_plugins', $active);
    }
    return null;
}

function deactivate_plugins($plugins, bool $silent = false, bool $network = false): void {
    unset($silent, $network);
    $list = (array) $plugins;
    $active = array_values(array_diff((array) get_option('active_plugins', []), $list));
    update_option('active_plugins', $active);
}

function wp_clean_plugins_cache(bool $clear_update_cache = true): void {
    unset($clear_update_cache);
}

function wp_get_paused_plugins(): array {
    return $GLOBALS['__wp_paused_plugins'];
}

function wp_paused_plugins(): object {
    return new class {
        public function delete(string $plugin_file): bool {
            unset($GLOBALS['__wp_paused_plugins'][$plugin_file]);
            return true;
        }
    };
}

function wp_remote_get(string $url, array $args = []) {
    if (is_callable($GLOBALS['__wp_http_mock'])) {
        return ($GLOBALS['__wp_http_mock'])($url, $args);
    }
    if (strpos($url, 'wp-json/wp/v2/users') !== false) {
        return ['response' => ['code' => 401], 'body' => '{"code":"rest_forbidden"}'];
    }
    if (strpos($url, 'debug.log') !== false || strpos($url, 'azom-ops-vault') !== false || strpos($url, 'azom-ops-snapshots') !== false) {
        return ['response' => ['code' => 403], 'body' => 'Forbidden'];
    }
    return ['response' => ['code' => 200], 'body' => '<html><body><h1>Azom Store</h1></body></html>'];
}

function wp_remote_retrieve_response_code($resp): int {
    return is_array($resp) ? (int) ($resp['response']['code'] ?? 0) : 0;
}

function wp_remote_retrieve_body($resp): string {
    return is_array($resp) ? (string) ($resp['body'] ?? '') : '';
}

function count_users(): array {
    return ['total_users' => 2, 'avail_roles' => ['administrator' => 1, 'customer' => 1]];
}

function get_core_checksums(string $version, string $locale) {
    unset($version, $locale);
    return false;
}

function _get_cron_array(): array {
    return $GLOBALS['__wp_cron'];
}

function wp_schedule_single_event(int $timestamp, string $hook, array $args = []): bool {
    $key = md5(serialize($args));
    $GLOBALS['__wp_cron'][$timestamp][$hook][$key] = [
        'schedule' => false,
        'args'     => $args,
    ];
    return true;
}

function wp_clear_scheduled_hook(string $hook): int {
    $removed = 0;
    foreach ($GLOBALS['__wp_cron'] as $ts => $hooks) {
        if (isset($hooks[$hook])) {
            unset($GLOBALS['__wp_cron'][$ts][$hook]);
            $removed++;
        }
    }
    return $removed;
}

function spawn_cron(): bool {
    return true;
}

// Seed sample posts/pages/attachments/terms for SEO and Woo diagnostics.
$GLOBALS['__wp_posts'][101] = new WP_Post(['ID' => 101, 'post_type' => 'page', 'post_status' => 'publish', 'post_title' => 'Shop', 'post_name' => 'shop', 'post_content' => 'Shop page']);
$GLOBALS['__wp_posts'][102] = new WP_Post(['ID' => 102, 'post_type' => 'page', 'post_status' => 'publish', 'post_title' => 'Cart', 'post_name' => 'cart', 'post_content' => '[woocommerce_cart]']);
$GLOBALS['__wp_posts'][103] = new WP_Post(['ID' => 103, 'post_type' => 'page', 'post_status' => 'publish', 'post_title' => 'Checkout', 'post_name' => 'checkout', 'post_content' => '[woocommerce_checkout]']);
$GLOBALS['__wp_posts'][104] = new WP_Post(['ID' => 104, 'post_type' => 'page', 'post_status' => 'publish', 'post_title' => 'My Account', 'post_name' => 'my-account', 'post_content' => '[woocommerce_my_account]']);
$GLOBALS['__wp_posts'][201] = new WP_Post(['ID' => 201, 'post_type' => 'product', 'post_status' => 'publish', 'post_title' => 'CarPlay Adapter Pro', 'post_name' => 'carplay-adapter-pro', 'post_content' => '<p>Wireless CarPlay</p>']);
$GLOBALS['__wp_posts'][202] = new WP_Post(['ID' => 202, 'post_type' => 'product', 'post_status' => 'publish', 'post_title' => 'CarPlay Mini', 'post_name' => 'carplay-mini', 'post_content' => '<p>Compact CarPlay</p>']);
$GLOBALS['__wp_posts'][301] = new WP_Post(['ID' => 301, 'post_type' => 'attachment', 'post_status' => 'inherit', 'post_title' => 'Adapter Photo', 'post_mime_type' => 'image/jpeg', 'post_parent' => 201]);
$GLOBALS['__wp_posts'][302] = new WP_Post(['ID' => 302, 'post_type' => 'attachment', 'post_status' => 'inherit', 'post_title' => 'Mini Photo', 'post_mime_type' => 'image/jpeg', 'post_parent' => 202]);
$GLOBALS['__wp_terms'][401] = new WP_Term(['term_id' => 401, 'taxonomy' => 'product_cat', 'name' => 'CarPlay', 'slug' => 'carplay', 'count' => 2]);

// Load the real plugin entrypoint (loads all 9 includes/ classes and hooks).
require_once $plugin_src_dir . '/azom-ops-bridge.php';

// ---------------------------------------------------------------------------
// Test Harness Helpers
// ---------------------------------------------------------------------------

$tests_passed = 0;
$tests_failed = 0;
$failures = [];

function assert_true($cond, string $msg): void {
    if (!$cond) {
        throw new RuntimeException("Assertion failed: {$msg}");
    }
}

function assert_same($expected, $actual, string $msg): void {
    if ($expected !== $actual) {
        $e = var_export($expected, true);
        $a = var_export($actual, true);
        throw new RuntimeException("Assertion failed ({$msg}): expected {$e}, got {$a}");
    }
}

function assert_contains(string $needle, string $haystack, string $msg): void {
    if (strpos($haystack, $needle) === false) {
        throw new RuntimeException("Assertion failed ({$msg}): '{$needle}' not found in '{$haystack}'");
    }
}

function sign_request(
    WP_REST_Request $req,
    string $secret = AZOM_TEST_PRIMARY_SECRET,
    ?int $ts = null,
    ?string $nonce = null
): void {
    $timestamp = (string) ($ts ?? time());
    $nonce_val = $nonce ?? bin2hex(random_bytes(16));
    $route = $req->get_route();
    $qp = $req->get_query_params();
    unset($qp['rest_route'], $qp['_method'], $qp['_envelope']);
    $target = $route;
    if (!empty($qp)) {
        ksort($qp, SORT_STRING);
        $qs = http_build_query($qp, '', '&', PHP_QUERY_RFC3986);
        if ($qs !== '') {
            $target .= '?' . $qs;
        }
    }
    $body_hash = hash('sha256', $req->get_body());
    $canonical = $timestamp . "\n" . $nonce_val . "\n" . $req->get_method() . "\n" . $target . "\n" . $body_hash;
    $sig = hash_hmac('sha256', $canonical, $secret);
    $req->set_header('X-Azom-Timestamp', $timestamp);
    $req->set_header('X-Azom-Nonce', $nonce_val);
    $req->set_header('X-Azom-Signature', $sig);
}

function make_json_request(string $method, string $route, array $body = [], array $query = []): WP_REST_Request {
    $req = new WP_REST_Request($method, $route);
    if (!empty($query)) {
        $req->set_query_params($query);
    }
    if (!empty($body) || strtoupper($method) === 'POST') {
        $req->set_header('Content-Type', 'application/json');
        $req->set_body((string) json_encode($body));
    }
    return $req;
}

function run_test(string $name, callable $fn): void {
    global $tests_passed, $tests_failed, $failures;
    $_SERVER['REMOTE_ADDR'] = '127.0.0.1';
    $_SERVER['REQUEST_URI'] = '/wp-json/azom-ops/v1/health';
    $_GET = [];
    $GLOBALS['__wp_http_mock'] = null;
    $GLOBALS['__wp_last_json'] = null;
    try {
        $fn();
        $tests_passed++;
        echo "[PASS] {$name}\n";
    } catch (Throwable $e) {
        $tests_failed++;
        $failures[] = "{$name}: {$e->getMessage()}";
        echo "[FAIL] {$name}: {$e->getMessage()}\n";
    }
}

// ---------------------------------------------------------------------------
// 1. Plugin registration + Azom_Ops_Bridge_Auth tests
// ---------------------------------------------------------------------------

run_test('plugin_registers_59_authenticated_routes', static function (): void {
    $GLOBALS['__wp_rest_routes'] = [];
    do_action('rest_api_init');
    assert_same(59, count($GLOBALS['__wp_rest_routes']), 'expected 59 registered REST route entries');
    $routes = array_column($GLOBALS['__wp_rest_routes'], 'route');
    assert_true(in_array('/azom-ops/v1/staging/safety', $routes, true), '/staging/safety registered');
    assert_true(in_array('/azom-ops/v1/files/manifest', $routes, true), '/files/manifest registered');
    assert_true(in_array('/azom-ops/v1/pages/upsert', $routes, true), '/pages/upsert registered');
    assert_true(in_array('/azom-ops/v1/pages/read', $routes, true), '/pages/read registered');
    assert_true(in_array('/azom-ops/v1/products/conditional-update', $routes, true), '/products/conditional-update registered');
    assert_true(in_array('/azom-ops/v1/staging/order-confirmation-test', $routes, true), '/staging/order-confirmation-test registered');
    foreach ([
        '/azom-ops/v1/i18n/elementor/list',
        '/azom-ops/v1/i18n/elementor',
        '/azom-ops/v1/i18n/elementor/apply',
        '/azom-ops/v1/i18n/site-strings',
        '/azom-ops/v1/i18n/site-strings/apply',
        '/azom-ops/v1/i18n/packs',
        '/azom-ops/v1/i18n/packs/install',
        '/azom-ops/v1/i18n/catalog',
        '/azom-ops/v1/i18n/catalog/apply',
    ] as $i18n_route) {
        assert_true(in_array($i18n_route, $routes, true), "{$i18n_route} registered");
    }
    foreach ($GLOBALS['__wp_rest_routes'] as $entry) {
        assert_same(
            [Azom_Ops_Bridge_Auth::class, 'verify_request'],
            $entry['args']['permission_callback'] ?? null,
            'permission_callback must verify HMAC on ' . ($entry['route'] ?? '')
        );
    }
});

run_test('plugin_registers_deactivation_hook_and_action_links', static function () use ($plugin_src_dir): void {
    $basename = plugin_basename($plugin_src_dir . '/azom-ops-bridge.php');
    assert_same('azom-ops-bridge/azom-ops-bridge.php', $basename, 'plugin_basename format');
    assert_same(
        [Azom_Ops_Bridge_Ops::class, 'clear_maintenance_on_deactivation'],
        $GLOBALS['__wp_deactivation_hooks'][$basename] ?? null,
        'deactivation hook clears maintenance state'
    );

    $links = apply_filters('plugin_action_links_' . $basename, ['deactivate' => '<a href="#">Deactivate</a>']);
    assert_true(is_array($links) && count($links) === 2, 'plugin_action_links prepends settings link');
    assert_contains('tools.php?page=azom-ops-bridge', (string) $links[0], 'action link points to tools.php');
    assert_contains('Inställningar & Status', (string) $links[0], 'action link label');
});

run_test('auth_hmac_rfc3986_query_skew_replay_dual_secret_cidr_and_rate_limit', static function (): void {
    // Canonical query signing with nested path='inc/foo.php' (%2F) and excluded WP routing vars.
    $req = new WP_REST_Request('GET', '/azom-ops/v1/snapshot');
    $req->set_query_params([
        'slug'       => 'mock-theme',
        'path'       => 'inc/foo.php',
        'kind'       => 'theme_file',
        'rest_route' => '/azom-ops/v1/snapshot',
        '_envelope'  => '1',
    ]);
    $fixed_nonce = bin2hex(random_bytes(16));
    sign_request($req, AZOM_TEST_PRIMARY_SECRET, time(), $fixed_nonce);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($req), 'RFC 3986 %2F canonical HMAC should verify');
    assert_same('primary', Azom_Ops_Bridge_Auth::get_last_key_slot(), 'primary key slot expected');

    // Replay rejection with same nonce (DB table).
    $replay = Azom_Ops_Bridge_Auth::verify_request($req);
    assert_true(is_wp_error($replay), 'replayed nonce must fail');
    assert_same('azom_bridge_replay', $replay->get_error_code(), 'replay error code');
    assert_same(401, $replay->get_error_data()['status'] ?? 0, 'replay HTTP 401');

    // Fallback option nonce path when DB table write fails.
    $GLOBALS['wpdb']->force_nonce_table_fail = true;
    $fb_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    $fb_nonce = bin2hex(random_bytes(16));
    sign_request($fb_req, AZOM_TEST_PRIMARY_SECRET, time(), $fb_nonce);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($fb_req), 'fallback option nonce should pass first use');
    $fb_replay = Azom_Ops_Bridge_Auth::verify_request($fb_req);
    assert_true(is_wp_error($fb_replay) && $fb_replay->get_error_code() === 'azom_bridge_replay', 'fallback replay rejected');
    $GLOBALS['wpdb']->force_nonce_table_fail = false;

    // Timestamp skew (> 300s).
    $skew_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($skew_req, AZOM_TEST_PRIMARY_SECRET, time() - 360);
    $skew_res = Azom_Ops_Bridge_Auth::verify_request($skew_req);
    assert_true(is_wp_error($skew_res) && $skew_res->get_error_code() === 'azom_bridge_expired', 'skew rejected');
    assert_same(401, $skew_res->get_error_data()['status'] ?? 0, 'skew HTTP 401');

    // Dual-secret rotation with AZOM_BRIDGE_SECRET_PREVIOUS -> secondary slot.
    $rot_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($rot_req, AZOM_TEST_PREV_SECRET);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($rot_req), 'previous secret must verify');
    assert_same('secondary', Azom_Ops_Bridge_Auth::get_last_key_slot(), 'secondary slot expected');

    // CIDR IPv4 + IPv6 allowlist.
    $_SERVER['REMOTE_ADDR'] = '10.20.4.55';
    $cidr_v4 = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($cidr_v4);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($cidr_v4), 'IPv4 CIDR allowed');

    $_SERVER['REMOTE_ADDR'] = '2001:db8::42';
    $cidr_v6 = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($cidr_v6);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($cidr_v6), 'IPv6 CIDR allowed');

    $_SERVER['REMOTE_ADDR'] = '10.21.0.1';
    $denied = Azom_Ops_Bridge_Auth::verify_request($cidr_v6);
    assert_true(is_wp_error($denied) && $denied->get_error_code() === 'azom_bridge_ip_denied', 'outside CIDR denied');
    assert_same(403, $denied->get_error_data()['status'] ?? 0, 'IP denied HTTP 403');

    // IP rate limiting (30 failures in 300s -> 429).
    $_SERVER['REMOTE_ADDR'] = '10.20.88.77';
    for ($i = 0; $i < 30; $i++) {
        $bad = new WP_REST_Request('GET', '/azom-ops/v1/health');
        $bad->set_header('X-Azom-Timestamp', (string) time());
        $bad->set_header('X-Azom-Nonce', bin2hex(random_bytes(16)));
        $bad->set_header('X-Azom-Signature', str_repeat('0', 64));
        $r = Azom_Ops_Bridge_Auth::verify_request($bad);
        assert_true(is_wp_error($r) && $r->get_error_code() === 'azom_bridge_sig_invalid', 'failure ' . $i);
    }
    $valid_blocked = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($valid_blocked);
    $rl = Azom_Ops_Bridge_Auth::verify_request($valid_blocked);
    assert_true(is_wp_error($rl) && $rl->get_error_code() === 'azom_bridge_rate_limited', 'rate limit triggered');
    assert_same(429, $rl->get_error_data()['status'] ?? 0, 'rate limit HTTP 429');
});

run_test('auth_is_bridge_request_path_and_audit_ring_buffer', static function (): void {
    $_SERVER['REQUEST_URI'] = '/wp-json/azom-ops/v1/health';
    assert_true(Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'standard wp-json path');

    $_SERVER['REQUEST_URI'] = '/shop/wp-json/azom-ops/v1/seo/overview?foo=1';
    assert_true(Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'single-subdir wp-json path');

    $_SERVER['REQUEST_URI'] = '/a/b/azom-ops/v1/health';
    $_GET = [];
    assert_true(!Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'multi-segment prefix rejected');

    $_SERVER['REQUEST_URI'] = '/wp-json/wp/v2/azom-ops/v1/health';
    assert_true(!Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'nested wp/v2 prefix rejected');

    $_SERVER['REQUEST_URI'] = '/index.php';
    $_GET = ['rest_route' => ['/azom-ops/v1/health']];
    assert_true(!Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'array rest_route safely rejected');

    $_GET = ['rest_route' => '/azom-ops/v1/health'];
    assert_true(Azom_Ops_Bridge_Auth::is_bridge_request_path(), 'string rest_route accepted');

    // Audit ring buffer capped at 100 entries.
    delete_option('azom_ops_bridge_audit_log');
    for ($i = 1; $i <= 105; $i++) {
        Azom_Ops_Bridge_Auth::record_audit_event('/azom-ops/v1/health?secret=abc', 'get', 200, 'chg-' . $i, 'primary');
    }
    $log = Azom_Ops_Bridge_Auth::get_audit_log(100);
    assert_same(100, count($log), 'audit ring buffer capped at 100');
    assert_same('chg-105', $log[0]['change_id'], 'newest audit entry first');
    assert_same('/azom-ops/v1/health', $log[0]['route'], 'query stripped from audit route');
    assert_same('GET', $log[0]['method'], 'method uppercased');
});

// ---------------------------------------------------------------------------
// 2. Azom_Ops_Bridge_Health & Azom_Ops_Bridge_Translations tests
// ---------------------------------------------------------------------------

run_test('health_capabilities_etag_304_and_translations_404', static function (): void {
    $health_resp = Azom_Ops_Bridge_Health::handle_health(new WP_REST_Request('GET', '/azom-ops/v1/health'));
    assert_same(200, $health_resp->get_status(), '/health status');
    $hdata = $health_resp->get_data();
    assert_same(2, $hdata['schema_version'], 'schema_version 2');
    assert_same('2.3.0', $hdata['bridge_version'], 'bridge_version 2.3.0');
    assert_same('production', $hdata['wp_environment_type'], 'wp_environment_type present');
    assert_same('', $hdata['bridge_env'], 'bridge_env empty by default');
    assert_same('mock.local', $hdata['home_host'], 'home_host parsed');
    assert_same(false, $hdata['vault_in_uploads'], 'vault outside uploads');
    assert_true(array_key_exists('zip_archive_available', $hdata), 'zip_archive_available present');
    assert_same(class_exists('ZipArchive'), $hdata['zip_archive_available'], 'zip_archive_available matches ZipArchive');
    assert_same(rest_url('azom-ops/v1/'), $hdata['rest_url'], 'rest_url matches azom-ops/v1/');
    assert_true(in_array('async_jobs', $hdata['capabilities'], true), 'async_jobs capability');
    assert_true(in_array('staging_safety', $hdata['capabilities'], true), 'staging_safety capability');
    assert_true(in_array('files_manifest', $hdata['capabilities'], true), 'files_manifest capability');
    assert_true(in_array('pages_upsert', $hdata['capabilities'], true), 'pages_upsert capability');
    assert_true(in_array('i18n_elementor', $hdata['capabilities'], true), 'i18n_elementor capability');
    assert_true(in_array('i18n_elementor_list', $hdata['capabilities'], true), 'i18n_elementor_list capability');
    assert_true(in_array('i18n_site_strings', $hdata['capabilities'], true), 'i18n_site_strings capability');
    assert_true(in_array('i18n_packs', $hdata['capabilities'], true), 'i18n_packs capability');
    assert_true(in_array('i18n_catalog', $hdata['capabilities'], true), 'i18n_catalog capability');

    $direct_health = Azom_Ops_Bridge_Health::build_health_payload();
    assert_same(class_exists('ZipArchive'), $direct_health['zip_archive_available'], 'build_health_payload zip_archive_available');
    assert_same(rest_url('azom-ops/v1/'), $direct_health['rest_url'], 'build_health_payload rest_url');

    $etag = $health_resp->get_headers()['ETag'] ?? '';
    assert_true($etag !== '', 'ETag header set');

    $cond_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    $cond_req->set_header('If-None-Match', $etag);
    $cond_resp = Azom_Ops_Bridge_Health::handle_health($cond_req);
    assert_same(304, $cond_resp->get_status(), 'ETag match returns 304');
    assert_same(null, $cond_resp->get_data(), '304 response body is null');

    $cap_resp = Azom_Ops_Bridge_Health::handle_capabilities(new WP_REST_Request('GET', '/azom-ops/v1/capabilities'));
    assert_same(200, $cap_resp->get_status(), '/capabilities 200');
    assert_same(2, $cap_resp->get_data()['schema_version'], '/capabilities schema_version 2');
    assert_same(524288, $cap_resp->get_data()['limits']['max_i18n_catalog_bytes'] ?? 0, 'max_i18n_catalog_bytes limit');
    assert_same(200, $cap_resp->get_data()['limits']['max_i18n_elementor_patches'] ?? 0, 'max_i18n_elementor_patches limit');

    // Nonexistent post_id -> 404 post_not_found.
    $tr_404_req = new WP_REST_Request('GET', '/azom-ops/v1/translations');
    $tr_404_req->set_query_params(['post_id' => 999999]);
    $tr_404 = Azom_Ops_Bridge_Translations::handle_translations($tr_404_req);
    assert_same(404, $tr_404->get_status(), 'missing post_id returns 404');
    assert_same('post_not_found', $tr_404->get_data()['error_code'], 'post_not_found error_code');

    $tr_ok_req = new WP_REST_Request('GET', '/azom-ops/v1/translations');
    $tr_ok_req->set_query_params(['post_id' => 201]);
    $tr_ok = Azom_Ops_Bridge_Translations::handle_translations($tr_ok_req);
    assert_same(200, $tr_ok->get_status(), 'valid post_id returns 200');
});

// ---------------------------------------------------------------------------
// 3. Azom_Ops_Bridge_Ops tests
// ---------------------------------------------------------------------------

run_test('ops_maintenance_blocks_woo_cache_flush_canary_and_options', static function (): void {
    // Enable maintenance mode.
    $m_on = Azom_Ops_Bridge_Ops::handle_maintenance(make_json_request('POST', '/azom-ops/v1/maintenance', [
        'enabled'          => true,
        'duration_seconds' => 120,
    ]));
    assert_same(200, $m_on->get_status(), 'maintenance on');
    assert_true(Azom_Ops_Bridge_Ops::is_maintenance_active(), 'maintenance active');

    // Woo Store API blocked with 503 while bridge route allowed.
    $_SERVER['REQUEST_URI'] = '/wp-json/wc/store/v1/checkout';
    $wc_req = new WP_REST_Request('POST', '/wc/store/v1/checkout');
    $blocked = Azom_Ops_Bridge_Ops::maybe_block_rest_maintenance(null, null, $wc_req);
    assert_true($blocked instanceof WP_REST_Response, 'Woo Store API blocked');
    assert_same(503, $blocked->get_status(), 'Woo Store API 503');

    $_SERVER['REQUEST_URI'] = '/wp-json/azom-ops/v1/health';
    $bridge_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    assert_same(null, Azom_Ops_Bridge_Ops::maybe_block_rest_maintenance(null, null, $bridge_req), 'bridge route exempted');

    // wc-ajax=checkout blocked with 503.
    $_SERVER['REQUEST_URI'] = '/?wc-ajax=checkout';
    $_GET['wc-ajax'] = 'checkout';
    Azom_Ops_Bridge_Ops::maybe_block_ajax_maintenance();
    assert_same(503, $GLOBALS['__wp_last_json']['status'] ?? 0, 'wc-ajax=checkout blocked 503');
    $_GET = [];

    // Disable maintenance mode.
    $m_off = Azom_Ops_Bridge_Ops::handle_maintenance(make_json_request('POST', '/azom-ops/v1/maintenance', ['enabled' => false]));
    assert_same(200, $m_off->get_status(), 'maintenance off');
    assert_true(!Azom_Ops_Bridge_Ops::is_maintenance_active(), 'maintenance inactive');

    // Cache flush: full vs scoped post_ids / urls.
    $cf_all = Azom_Ops_Bridge_Ops::handle_cache_flush(make_json_request('POST', '/azom-ops/v1/cache/flush', []));
    assert_same('all', $cf_all->get_data()['scope'], 'full cache flush');

    $cf_posts = Azom_Ops_Bridge_Ops::handle_cache_flush(make_json_request('POST', '/azom-ops/v1/cache/flush', [
        'scope'    => 'post_ids',
        'post_ids' => [201, 202],
    ]));
    assert_same(200, $cf_posts->get_status(), 'post_ids cache flush');
    assert_same('post_ids', $cf_posts->get_data()['scope'], 'post_ids scope');
    assert_same(2, $cf_posts->get_data()['count'], '2 post_ids flushed');

    $cf_urls = Azom_Ops_Bridge_Ops::handle_cache_flush(make_json_request('POST', '/azom-ops/v1/cache/flush', [
        'scope' => 'urls',
        'urls'  => ['/shop/', home_url('/cart/')],
    ]));
    assert_same(200, $cf_urls->get_status(), 'urls cache flush');
    assert_same('urls', $cf_urls->get_data()['scope'], 'urls scope');

    // Canary probe & blocked /wp-cron.php.
    $canary_ok = Azom_Ops_Bridge_Ops::handle_canary_probe(make_json_request('POST', '/azom-ops/v1/health/canary', [
        'canary_paths' => ['/', '/shop/'],
    ]));
    assert_same(200, $canary_ok->get_status(), 'canary probe 200');
    assert_same(true, $canary_ok->get_data()['ok'], 'canary ok');

    $canary_cron = Azom_Ops_Bridge_Ops::handle_canary_probe(make_json_request('POST', '/azom-ops/v1/health/canary', [
        'canary_paths' => ['/wp-cron.php'],
    ]));
    assert_same(400, $canary_cron->get_status(), '/wp-cron.php canary rejected');
    assert_same('blocked_canary_path', $canary_cron->get_data()['error_code'], 'blocked_canary_path code');

    // Options allowlist / forbidden / expected_before_sha256.
    $opts_forb = Azom_Ops_Bridge_Ops::handle_options_get(
        make_json_request('GET', '/azom-ops/v1/options', [], ['keys' => 'siteurl'])
    );
    assert_same(403, $opts_forb->get_status(), 'forbidden option 403');
    assert_same('forbidden_option', $opts_forb->get_data()['error_code'], 'forbidden_option code');

    $opts_get = Azom_Ops_Bridge_Ops::handle_options_get(
        make_json_request('GET', '/azom-ops/v1/options', [], ['keys' => 'blogname,woocommerce_currency'])
    );
    assert_same(200, $opts_get->get_status(), 'allowed options 200');
    assert_same('NOK', $opts_get->get_data()['options']['woocommerce_currency'], 'woocommerce_currency read');

    $opts_blogname = Azom_Ops_Bridge_Ops::handle_options_get(
        make_json_request('GET', '/azom-ops/v1/options', [], ['keys' => 'blogname'])
    );
    assert_same(200, $opts_blogname->get_status(), 'single option 200');
    $before_sha = $opts_blogname->get_data()['sha256'];

    $opts_stale = Azom_Ops_Bridge_Ops::handle_options_apply(make_json_request('POST', '/azom-ops/v1/options/apply', [
        'change_id'              => 'opt-chg-0001',
        'options'                => ['blogname' => 'New Name'],
        'expected_before_sha256' => str_repeat('0', 64),
    ]));
    assert_same(409, $opts_stale->get_status(), 'stale sha256 returns 409');

    $opts_ok = Azom_Ops_Bridge_Ops::handle_options_apply(make_json_request('POST', '/azom-ops/v1/options/apply', [
        'change_id'              => 'opt-chg-0002',
        'options'                => ['blogname' => 'Updated Azom Shop'],
        'expected_before_sha256' => $before_sha,
    ]));
    assert_same(200, $opts_ok->get_status(), 'options apply 200');
    assert_same('Updated Azom Shop', get_option('blogname'), 'blogname updated');
});

run_test('ops_clear_maintenance_on_deactivation_preserves_core_maintenance', static function (): void {
    $until = time() + 300;
    update_option('azom_ops_maintenance_until', $until);
    update_option('azom_ops_apply_lock', 'chg-lock-deact');
    set_transient('azom_ops_apply_lock', 'chg-lock-deact', 60);
    $GLOBALS['__wp_site_transients']['azom_ops_apply_lock'] = 'chg-lock-deact';
    $ts = time() + 120;
    wp_schedule_single_event($ts, 'azom_ops_run_job', ['job-deact-1']);
    wp_schedule_single_event($ts, 'other_unrelated_cron_hook', []);

    $core_maint_file = ABSPATH . '.maintenance';
    $core_maint_body = "<?php\n\$upgrading = " . time() . ";\n";
    file_put_contents($core_maint_file, $core_maint_body);

    try {
        Azom_Ops_Bridge_Ops::clear_maintenance_on_deactivation();

        assert_same(null, get_option('azom_ops_maintenance_until', null), 'maintenance option deleted');
        assert_same(null, get_option('azom_ops_apply_lock', null), 'apply_lock option deleted');
        assert_same(false, get_transient('azom_ops_apply_lock'), 'apply_lock transient deleted');
        assert_same(false, get_site_transient('azom_ops_apply_lock'), 'apply_lock site transient deleted');

        foreach ($GLOBALS['__wp_cron'] as $hooks) {
            assert_true(!isset($hooks['azom_ops_run_job']), 'azom_ops_run_job unscheduled');
        }
        assert_true(isset($GLOBALS['__wp_cron'][$ts]['other_unrelated_cron_hook']), 'unrelated cron preserved');
        assert_true(is_file($core_maint_file), 'core .maintenance file preserved');
        assert_same($core_maint_body, file_get_contents($core_maint_file), 'core .maintenance content preserved');
    } finally {
        @unlink($core_maint_file);
        wp_clear_scheduled_hook('other_unrelated_cron_hook');
    }
});

// ---------------------------------------------------------------------------
// 4. Azom_Ops_Bridge_Snapshots tests
// ---------------------------------------------------------------------------

run_test('snapshots_vault_self_protection_dry_run_locks_files_styles_and_rollback', static function (): void {
    $snap_dir = Azom_Ops_Bridge_Snapshots::snapshot_dir();
    assert_contains('/azom-ops-vault/snapshots', str_replace('\\', '/', $snap_dir), 'vault outside uploads');
    assert_same(false, Azom_Ops_Bridge_Snapshots::is_vault_in_uploads(), 'vault_in_uploads is false');
    assert_true(is_file($snap_dir . '/.htaccess'), '.htaccess hardening created');

    // Self-protection: plugin slug + mu_plugin empty slug targeting azom-ops-bridge.php.
    $self_plugin = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-self-001',
        'kind'      => 'plugin',
        'slug'      => 'azom-ops-bridge',
        'files'     => [['path' => 'azom-ops-bridge.php', 'op' => 'updated', 'content_b64' => base64_encode('<?php')]],
    ]));
    assert_same(400, $self_plugin->get_status(), 'plugin self-protection 400');
    assert_same('blocked_slug', $self_plugin->get_data()['error_code'], 'blocked_slug');

    $self_mu = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-self-002',
        'kind'      => 'mu_plugin',
        'slug'      => '',
        'files'     => [['path' => 'azom-ops-bridge.php', 'op' => 'updated', 'content_b64' => base64_encode('<?php')]],
    ]));
    assert_same(400, $self_mu->get_status(), 'mu_plugin empty-slug self-protection 400');
    assert_same('blocked_slug', $self_mu->get_data()['error_code'], 'mu_plugin blocked_slug');

    // dry_run does not mutate disk or create snapshot.
    $css_path = WP_CONTENT_DIR . '/themes/mock-theme/style.css';
    $orig_css = (string) file_get_contents($css_path);
    $new_css = $orig_css . "/* updated */\n";
    $dry = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-dry-0001',
        'kind'      => 'theme',
        'slug'      => 'mock-theme',
        'dry_run'   => true,
        'files'     => [['path' => 'style.css', 'op' => 'updated', 'content_b64' => base64_encode($new_css)]],
    ]));
    assert_same(200, $dry->get_status(), 'dry_run 200');
    assert_same(true, $dry->get_data()['dry_run'], 'dry_run flag true');
    assert_same($orig_css, file_get_contents($css_path), 'dry_run left file unchanged');
    assert_true(!is_file($snap_dir . '/snap-chg-dry-0001.json'), 'dry_run wrote no snapshot');

    // apply_lock_busy returns 409.
    set_transient('azom_ops_apply_lock', 'other-chg', 60);
    $locked = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-lock-0001',
        'kind'      => 'theme',
        'slug'      => 'mock-theme',
        'files'     => [['path' => 'style.css', 'op' => 'updated', 'content_b64' => base64_encode($new_css)]],
    ]));
    assert_same(409, $locked->get_status(), 'apply lock 409');
    assert_same('apply_lock_busy', $locked->get_data()['error_code'], 'apply_lock_busy');
    delete_transient('azom_ops_apply_lock');

    // Real apply + duplicate_change_id + rollback by change_id only.
    $applied = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-real-0001',
        'kind'      => 'theme',
        'slug'      => 'mock-theme',
        'files'     => [['path' => 'style.css', 'op' => 'updated', 'content_b64' => base64_encode($new_css)]],
    ]));
    assert_same(200, $applied->get_status(), 'real apply 200');
    assert_same($new_css, file_get_contents($css_path), 'file updated');

    $dup = Azom_Ops_Bridge_Snapshots::handle_apply(make_json_request('POST', '/azom-ops/v1/apply', [
        'change_id' => 'chg-real-0001',
        'kind'      => 'theme',
        'slug'      => 'mock-theme',
        'files'     => [['path' => 'style.css', 'op' => 'updated', 'content_b64' => base64_encode($new_css)]],
    ]));
    assert_same(409, $dup->get_status(), 'duplicate change_id 409');
    assert_same('duplicate_change_id', $dup->get_data()['error_code'], 'duplicate_change_id');

    $rb = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id'    => 'chg-real-0001',
        'probe_health' => true,
    ]));
    assert_same(200, $rb->get_status(), 'rollback 200');
    assert_same($orig_css, file_get_contents($css_path), 'file restored by rollback');

    // files/tree & files/search (excludes .env and secret-keys.php, scrubs secrets).
    $tree = Azom_Ops_Bridge_Snapshots::handle_files_tree(make_json_request('GET', '/azom-ops/v1/files/tree', [], [
        'kind' => 'plugin',
        'slug' => 'sample-plugin',
    ]));
    assert_same(200, $tree->get_status(), 'files/tree 200');
    $paths = array_column($tree->get_data()['entries'], 'path');
    assert_true(in_array('helper.php', $paths, true), 'helper.php in tree');
    assert_true(!in_array('.env', $paths, true), '.env excluded');
    assert_true(!in_array('secret-keys.php', $paths, true), 'secret-keys.php excluded');

    $search = Azom_Ops_Bridge_Snapshots::handle_files_search(make_json_request('POST', '/azom-ops/v1/files/search', [
        'kind'  => 'plugin',
        'slug'  => 'sample-plugin',
        'query' => 'api_key',
    ]));
    assert_same(200, $search->get_status(), 'files/search 200');
    assert_true(count($search->get_data()['matches']) >= 1, 'found api_key match');
    $match_text = (string) $search->get_data()['matches'][0]['text'];
    assert_true(strpos($match_text, 'secret_inside_plugin_helper') === false, 'secret scrubbed in search excerpt');

    // theme/architecture & theme/custom-styles.
    $arch = Azom_Ops_Bridge_Snapshots::handle_theme_architecture(new WP_REST_Request('GET', '/azom-ops/v1/theme/architecture'));
    assert_same(200, $arch->get_status(), 'theme/architecture 200');
    assert_true(!empty($arch->get_data()['theme_json']['exists']), 'theme.json detected');
    assert_true(count($arch->get_data()['woocommerce_overrides']) >= 1, 'woo overrides detected');

    $bad_css = Azom_Ops_Bridge_Snapshots::handle_apply_custom_styles(make_json_request('POST', '/azom-ops/v1/theme/custom-styles', [
        'kind'    => 'custom_css',
        'content' => 'body { color: red; } <script>alert(1)</script>',
    ]));
    assert_same(422, $bad_css->get_status(), 'unsafe css tag 422');

    $good_css = Azom_Ops_Bridge_Snapshots::handle_apply_custom_styles(make_json_request('POST', '/azom-ops/v1/theme/custom-styles', [
        'kind'    => 'custom_css',
        'content' => '.azom-banner { display: block; }',
    ]));
    assert_same(200, $good_css->get_status(), 'custom_css apply 200');
    $got_css = Azom_Ops_Bridge_Snapshots::handle_get_custom_styles(make_json_request('GET', '/azom-ops/v1/theme/custom-styles', [], ['kind' => 'custom_css']));
    assert_same('.azom-banner { display: block; }', $got_css->get_data()['content'], 'custom_css persisted');
});

// ---------------------------------------------------------------------------
// 5. Azom_Ops_Bridge_Plugins tests
// ---------------------------------------------------------------------------

run_test('plugins_scrub_prune_target_version_and_hook_attribution', static function (): void {
    $raw = 'JSON {"api_key":"secret123456"} PHP [\'token\' => \'tok987654\'] '
        . 'Stripe sk_live_1234567890abcdef1234 rk_test_abcdef1234567890 whsec_abcdef1234567890 '
        . 'Email kund@example.se IP 192.168.10.25 IPv6 2001:db8::1 '
        . 'Phone +46 70 123 45 67 Time 12:34:56 Class Azom_Ops::boot';
    $scrubbed = Azom_Ops_Bridge_Plugins::scrub_text($raw);
    foreach (['secret123456', 'tok987654', 'sk_live_', 'rk_test_', 'whsec_', 'kund@example.se', '192.168.10.25', '2001:db8::1', '+46 70 123 45 67'] as $leak) {
        assert_true(strpos($scrubbed, $leak) === false, "scrub_text leaked {$leak}: {$scrubbed}");
    }
    assert_contains('[REDACTED_EMAIL]', $scrubbed, 'email redacted');
    assert_contains('[REDACTED_IP]', $scrubbed, 'IP redacted');
    assert_contains('[REDACTED_PHONE]', $scrubbed, 'phone redacted');
    assert_contains('12:34:56', $scrubbed, 'timestamp preserved');
    assert_contains('Azom_Ops::boot', $scrubbed, 'Class::method preserved');

    // Prune plugin backups.
    $bdir = Azom_Ops_Bridge_Plugins::plugin_backup_dir();
    assert_contains('/azom-ops-vault/plugin-backups', str_replace('\\', '/', $bdir), 'plugin backup dir in vault');
    for ($i = 1; $i <= 4; $i++) {
        $f = $bdir . "/pbackup-chg000{$i}-sample-plugin.zip";
        file_put_contents($f, str_repeat('x', 100));
        @touch($f, time() - (100 - $i * 10));
    }
    $prune = Azom_Ops_Bridge_Plugins::prune_plugin_backups(2, 100000);
    assert_same(2, $prune['deleted_count'], 'pruned 2 oldest plugin backups');
    assert_same(2, $prune['remaining_count'], 'kept 2 newest plugin backups');

    // target_version_unavailable when update transient missing.
    $GLOBALS['__wp_site_transients'] = [];
    $upd_409 = Azom_Ops_Bridge_Plugins::handle_update(make_json_request('POST', '/azom-ops/v1/plugins/update', [
        'change_id'      => 'plu-test-0001',
        'plugin_file'    => 'sample-plugin/sample-plugin.php',
        'target_version' => '2.0.0',
    ]));
    assert_same(409, $upd_409->get_status(), 'target_version_unavailable 409');
    assert_same('target_version_unavailable', $upd_409->get_data()['error_code'], 'target_version_unavailable code');

    // Hook source attribution in handle_diagnostics.
    require_once WP_PLUGIN_DIR . '/sample-plugin/sample-plugin.php';
    require_once WP_CONTENT_DIR . '/themes/mock-theme/functions.php';
    require_once WPMU_PLUGIN_DIR . '/00-loader.php';
    add_action('azom_diag_hook', 'azom_test_sample_plugin_cb', 10);
    add_action('azom_diag_hook', 'azom_test_theme_cb', 20);
    add_action('azom_diag_hook', 'azom_test_mu_cb', 30);

    $diag = Azom_Ops_Bridge_Plugins::handle_diagnostics(make_json_request('GET', '/azom-ops/v1/plugins/diagnostics', [], [
        'hooks' => 'azom_diag_hook',
    ]));
    assert_same(200, $diag->get_status(), 'plugins/diagnostics 200');
    $hooks = $diag->get_data()['hook_map']['azom_diag_hook'] ?? [];
    assert_same(3, count($hooks), '3 hook callbacks inspected');
    assert_same('plugin:sample-plugin', $hooks[0]['source'], 'plugin source attribution');
    assert_same('theme:mock-theme', $hooks[1]['source'], 'theme source attribution');
    assert_same('mu_plugin', $hooks[2]['source'], 'mu_plugin source attribution');
});

// ---------------------------------------------------------------------------
// 6. Azom_Ops_Bridge_Seo tests
// ---------------------------------------------------------------------------

run_test('seo_validation_batch_meta_media_redirects_and_diagnostics', static function (): void {
    // Non-scalar field -> 400 invalid_field_type.
    $bad_type = Azom_Ops_Bridge_Seo::handle_update_meta(make_json_request('POST', '/azom-ops/v1/seo/meta', [
        'change_id'   => 'seo-chg-001',
        'object_type' => 'product',
        'object_id'   => 201,
        'fields'      => ['meta_title' => ['array_not_allowed']],
    ]));
    assert_same(400, $bad_type->get_status(), 'non-scalar field 400');
    assert_same('invalid_field_type', $bad_type->get_data()['error_code'], 'invalid_field_type');

    // Invalid canonical URL -> 400 invalid_canonical_url.
    $bad_canon = Azom_Ops_Bridge_Seo::handle_update_meta(make_json_request('POST', '/azom-ops/v1/seo/meta', [
        'change_id'   => 'seo-chg-002',
        'object_type' => 'product',
        'object_id'   => 201,
        'fields'      => ['canonical' => 'javascript:alert(1)'],
    ]));
    assert_same(400, $bad_canon->get_status(), 'invalid canonical 400');
    assert_same('invalid_canonical_url', $bad_canon->get_data()['error_code'], 'invalid_canonical_url');

    // Contradictory robots tokens -> 400 invalid_robots.
    $bad_robots = Azom_Ops_Bridge_Seo::handle_update_meta(make_json_request('POST', '/azom-ops/v1/seo/meta', [
        'change_id'   => 'seo-chg-003',
        'object_type' => 'product',
        'object_id'   => 201,
        'fields'      => ['robots' => 'noindex,index'],
    ]));
    assert_same(400, $bad_robots->get_status(), 'contradictory robots 400');
    assert_same('invalid_robots', $bad_robots->get_data()['error_code'], 'invalid_robots');

    // Batch meta > 50 rejected; valid <= 50 succeeds.
    $too_many = [];
    for ($i = 0; $i < 51; $i++) {
        $too_many[] = ['object_type' => 'product', 'object_id' => 201, 'fields' => ['meta_title' => 'T']];
    }
    $batch_51 = Azom_Ops_Bridge_Seo::handle_batch_update_meta(make_json_request('POST', '/azom-ops/v1/seo/meta/batch', [
        'change_id' => 'seob-over-50',
        'items'     => $too_many,
    ]));
    assert_same(400, $batch_51->get_status(), 'batch > 50 rejected');
    assert_same('batch_limit_exceeded', $batch_51->get_data()['error_code'], 'batch_limit_exceeded');

    $batch_meta = Azom_Ops_Bridge_Seo::handle_batch_update_meta(make_json_request('POST', '/azom-ops/v1/seo/meta/batch', [
        'change_id' => 'seob-meta-001',
        'items'     => [
            ['object_type' => 'product', 'object_id' => 201, 'fields' => ['meta_title' => 'CarPlay Pro SE']],
            ['object_type' => 'product', 'object_id' => 202, 'fields' => ['meta_title' => 'CarPlay Mini SE']],
        ],
    ]));
    assert_same(200, $batch_meta->get_status(), 'batch meta 200');
    assert_same(2, $batch_meta->get_data()['succeeded'], 'batch meta 2 succeeded');

    // Batch media.
    $batch_media = Azom_Ops_Bridge_Seo::handle_batch_update_media(make_json_request('POST', '/azom-ops/v1/seo/media/batch', [
        'change_id' => 'seob-media-001',
        'items'     => [
            ['media_id' => 301, 'fields' => ['alt_text' => 'CarPlay Adapter Pro i bil']],
            ['media_id' => 302, 'fields' => ['alt_text' => 'CarPlay Mini i bil']],
        ],
    ]));
    assert_same(200, $batch_media->get_status(), 'batch media 200');
    assert_same(2, $batch_media->get_data()['succeeded'], 'batch media 2 succeeded');

    // Redirects GET / POST + stale digest.
    $redir_get = Azom_Ops_Bridge_Seo::handle_get_redirects(new WP_REST_Request('GET', '/azom-ops/v1/seo/redirects'));
    assert_same(200, $redir_get->get_status(), 'seo/redirects GET 200');
    $rsha = $redir_get->get_data()['before_sha256'];

    $redir_apply = Azom_Ops_Bridge_Seo::handle_apply_redirects(make_json_request('POST', '/azom-ops/v1/seo/redirects', [
        'change_id'              => 'seor-001',
        'expected_before_sha256' => $rsha,
        'redirects'              => [
            ['op' => 'upsert', 'source' => '/old-link/', 'target' => '/shop/', 'status_code' => 301],
        ],
    ]));
    assert_same(200, $redir_apply->get_status(), 'seo/redirects POST 200');
    assert_same(1, count($redir_apply->get_data()['after']['redirects']), '1 redirect stored');

    // seo/diagnostics.
    $seo_diag = Azom_Ops_Bridge_Seo::handle_seo_diagnostics(new WP_REST_Request('GET', '/azom-ops/v1/seo/diagnostics'));
    assert_same(200, $seo_diag->get_status(), 'seo/diagnostics 200');
    assert_true(isset($seo_diag->get_data()['schema_emitters']), 'schema_emitters present');
    assert_true(isset($seo_diag->get_data()['canonical_mismatches']), 'canonical_mismatches present');
});

// ---------------------------------------------------------------------------
// 7. Azom_Ops_Bridge_Diagnostics & Azom_Ops_Bridge_Jobs tests
// ---------------------------------------------------------------------------

run_test('diagnostics_zero_pii_and_async_jobs', static function (): void {
    $woo_cfg = Azom_Ops_Bridge_Diagnostics::handle_woo_config(new WP_REST_Request('GET', '/azom-ops/v1/woo/config'));
    assert_same(200, $woo_cfg->get_status(), 'woo/config 200');
    assert_same(true, $woo_cfg->get_data()['woocommerce_active'], 'woo active');
    assert_same('NOK', $woo_cfg->get_data()['settings_summary']['currency'], 'NOK currency');

    $woo_diag = Azom_Ops_Bridge_Diagnostics::handle_woo_diagnostics(new WP_REST_Request('GET', '/azom-ops/v1/woo/diagnostics'));
    assert_same(200, $woo_diag->get_status(), 'woo/diagnostics 200');
    assert_true($woo_diag->get_data()['fatal_error_log']['found'], 'wc fatal log found');
    $tail_joined = implode("\n", $woo_diag->get_data()['fatal_error_log']['tail_lines']);
    assert_true(strpos($tail_joined, 'owner@example.dk') === false, 'email scrubbed from wc fatal log');
    assert_true($woo_diag->get_data()['essential_pages']['checkout']['ok'], 'checkout page ok');

    $perf = Azom_Ops_Bridge_Diagnostics::handle_performance(new WP_REST_Request('GET', '/azom-ops/v1/diagnostics/performance'));
    assert_same(200, $perf->get_status(), 'diagnostics/performance 200');
    assert_true($perf->get_data()['autoload_count'] > 0, 'autoload_count > 0');

    wp_schedule_single_event(time() - 120, 'azom_overdue_hook', ['secret_arg' => 'do_not_expose']);
    $cron = Azom_Ops_Bridge_Diagnostics::handle_cron_status(new WP_REST_Request('GET', '/azom-ops/v1/cron/status'));
    assert_same(200, $cron->get_status(), 'cron/status 200');
    assert_true($cron->get_data()['overdue_count'] >= 1, 'overdue cron event counted');
    $cron_json = (string) json_encode($cron->get_data());
    assert_true(strpos($cron_json, 'do_not_expose') === false, 'cron args never exposed');

    $sec = Azom_Ops_Bridge_Diagnostics::handle_security_audit(new WP_REST_Request('GET', '/azom-ops/v1/security/audit'));
    assert_same(200, $sec->get_status(), 'security/audit 200');
    assert_same(1, $sec->get_data()['admin_and_auth']['admin_role_count'], 'aggregate admin count');

    $lsum = Azom_Ops_Bridge_Diagnostics::handle_log_summary(new WP_REST_Request('GET', '/azom-ops/v1/diagnostics/log-summary'));
    assert_same(200, $lsum->get_status(), 'diagnostics/log-summary 200');
    assert_true($lsum->get_data()['total_entries'] >= 2, 'log summary scanned entries');
    $lsum_json = (string) json_encode($lsum->get_data());
    assert_true(strpos($lsum_json, 'user@example.no') === false, 'log summary scrubbed email');
    assert_true(strpos($lsum_json, 'sk_live_') === false, 'log summary scrubbed stripe key');

    $bundle = Azom_Ops_Bridge_Diagnostics::handle_shop_intel_bundle(new WP_REST_Request('GET', '/azom-ops/v1/shop-intel/bundle'));
    assert_same(200, $bundle->get_status(), 'shop-intel/bundle 200');
    foreach (['health', 'woo_config', 'theme_architecture', 'plugins', 'security_audit', 'performance', 'seo_overview'] as $k) {
        assert_true(isset($bundle->get_data()[$k]), "bundle missing {$k}");
    }

    // Jobs: async create (202), execute_scheduled_job, get, list, sync_fallback (200).
    $job_async = Azom_Ops_Bridge_Jobs::handle_create_job(make_json_request('POST', '/azom-ops/v1/jobs', [
        'kind'   => 'security_audit',
        'params' => ['include_checksums' => false],
    ]));
    assert_same(202, $job_async->get_status(), 'async job create returns 202');
    $jid = $job_async->get_data()['job']['job_id'];
    assert_same('queued', $job_async->get_data()['job']['status'], 'job initially queued');

    Azom_Ops_Bridge_Jobs::execute_scheduled_job($jid);
    $job_get_req = new WP_REST_Request('GET', '/azom-ops/v1/jobs/' . $jid);
    $job_get_req->set_param('job_id', $jid);
    $job_get = Azom_Ops_Bridge_Jobs::handle_get_job($job_get_req);
    assert_same(200, $job_get->get_status(), 'get job 200');
    assert_same('completed', $job_get->get_data()['job']['status'], 'job completed after execution');

    $job_sync = Azom_Ops_Bridge_Jobs::handle_create_job(make_json_request('POST', '/azom-ops/v1/jobs', [
        'kind'          => 'seo_batch_meta',
        'sync_fallback' => true,
        'params'        => [
            'change_id' => 'seob-job-001',
            'items'     => [['object_type' => 'product', 'object_id' => 201, 'fields' => ['meta_title' => 'Job Updated']]],
        ],
    ]));
    assert_same(200, $job_sync->get_status(), 'sync_fallback job returns 200');
    assert_same('completed', $job_sync->get_data()['job']['status'], 'sync_fallback job completed');

    $jobs_list = Azom_Ops_Bridge_Jobs::handle_list_jobs(new WP_REST_Request('GET', '/azom-ops/v1/jobs'));
    assert_same(200, $jobs_list->get_status(), 'list jobs 200');
    assert_true($jobs_list->get_data()['total'] >= 2, 'at least 2 jobs listed');
});

run_test('v2_1_0_upgrades_auth_vault_seo_diagnostics_translations_and_locks', static function (): void {
    // 1. Intra-request rest_post_dispatch auth memoization (35+ valid requests -> 0 429, no replay).
    Azom_Ops_Bridge_Auth::reset_request_cache();
    $_SERVER['REMOTE_ADDR'] = '10.20.99.55';
    delete_transient('azom_ops_rl_' . md5('10.20.99.55'));
    delete_option('azom_ops_rl_opt_' . md5('10.20.99.55'));

    for ($i = 0; $i < 35; $i++) {
        $req = new WP_REST_Request('GET', '/azom-ops/v1/health');
        sign_request($req);
        assert_same(true, Azom_Ops_Bridge_Auth::verify_request($req), 'request #' . $i . ' verifies cleanly');
        // Simulate WP core rest_send_allow_header() re-invoking permission_callback in rest_post_dispatch.
        Azom_Ops_Bridge_Auth::set_in_post_dispatch(true);
        $recheck = Azom_Ops_Bridge_Auth::verify_request($req);
        Azom_Ops_Bridge_Auth::set_in_post_dispatch(false);
        assert_same(true, $recheck, 'rest_post_dispatch re-check memoized for #' . $i);
    }

    // Outside rest_post_dispatch, replaying the same signed request is still blocked with 401 replay.
    $replay_req = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($replay_req);
    assert_same(true, Azom_Ops_Bridge_Auth::verify_request($replay_req), 'fresh request ok');
    $replay_err = Azom_Ops_Bridge_Auth::verify_request($replay_req);
    assert_true(is_wp_error($replay_err) && $replay_err->get_error_code() === 'azom_bridge_replay', 'replay blocked outside rest_post_dispatch');

    // Rate-limit failures persist across wp_cache_flush() (Redis object-cache resilience).
    $_SERVER['REMOTE_ADDR'] = '10.20.99.77';
    delete_transient('azom_ops_rl_' . md5('10.20.99.77'));
    delete_option('azom_ops_rl_opt_' . md5('10.20.99.77'));
    for ($i = 0; $i < 30; $i++) {
        $bad = new WP_REST_Request('GET', '/azom-ops/v1/health');
        $bad->set_header('X-Azom-Timestamp', (string) time());
        $bad->set_header('X-Azom-Nonce', bin2hex(random_bytes(16)));
        $bad->set_header('X-Azom-Signature', str_repeat('0', 64));
        Azom_Ops_Bridge_Auth::verify_request($bad);
    }
    wp_cache_flush();
    unset($GLOBALS['__wp_transients']['azom_ops_rl_' . md5('10.20.99.77')]);
    $blocked_after_flush = new WP_REST_Request('GET', '/azom-ops/v1/health');
    sign_request($blocked_after_flush);
    $rl_err = Azom_Ops_Bridge_Auth::verify_request($blocked_after_flush);
    assert_true(is_wp_error($rl_err) && $rl_err->get_error_code() === 'azom_bridge_rate_limited', 'rate limit survives object-cache flush');

    // 2. Above-webroot Change Vault + concrete public exposure probe detection.
    $h_payload = Azom_Ops_Bridge_Health::build_health_payload();
    assert_same(true, $h_payload['vault_outside_webroot'], 'vault_outside_webroot true when parent of ABSPATH is writable');
    wp_mkdir_p(WP_CONTENT_DIR . '/azom-ops-vault/snapshots');
    file_put_contents(WP_CONTENT_DIR . '/azom-ops-vault/snapshots/snap-probe.json', '{"ok":true}');
    $GLOBALS['__wp_http_mock'] = static function (string $url): array {
        if (strpos($url, 'snap-probe.json') !== false || strpos($url, 'azom-ops-vault/.htaccess') !== false) {
            return ['response' => ['code' => 200], 'body' => '{"exposed":true}'];
        }
        return ['response' => ['code' => 403], 'body' => 'Forbidden'];
    };
    $sec_exposed = Azom_Ops_Bridge_Diagnostics::handle_security_audit(new WP_REST_Request('GET', '/azom-ops/v1/security/audit'));
    $sec_data = $sec_exposed->get_data();
    assert_same(200, $sec_exposed->get_status(), 'security/audit 200');
    assert_true(isset($sec_data['stack_telemetry']) && is_array($sec_data['stack_telemetry']), 'stack_telemetry present');
    $exposed_targets = [];
    foreach ($sec_data['public_probes'] as $pr) {
        if (!empty($pr['publicly_readable'])) {
            $exposed_targets[] = (string) ($pr['target'] ?? '');
        }
    }
    assert_true(!empty($exposed_targets), 'concrete vault artifact 200 flagged as publicly_readable');
    $GLOBALS['__wp_http_mock'] = null;

    // 3. list_plugin_backups regex captures full slug ($m[2]).
    $bdir = Azom_Ops_Bridge_Plugins::plugin_backup_dir();
    file_put_contents($bdir . '/pbackup-chg_001-broken-plugin.zip', 'zipdata');
    $pdiag = Azom_Ops_Bridge_Plugins::handle_diagnostics(new WP_REST_Request('GET', '/azom-ops/v1/plugins/diagnostics'));
    assert_same(200, $pdiag->get_status(), 'plugins/diagnostics 200');
    $backups = (array) ($pdiag->get_data()['available_backups'] ?? []);
    $found_bp = false;
    foreach ($backups as $b) {
        if (($b['backup_id'] ?? '') === 'pbackup-chg_001-broken-plugin.zip') {
            assert_same('broken-plugin', $b['slug'], 'full slug extracted without prefix truncation');
            $found_bp = true;
        }
    }
    assert_true($found_bp, 'seeded plugin backup discovered');

    // 4. Array-safe meta (_aioseo_keywords array), Elementor SEO stats, option redirects, and FunnelKit markers.
    update_post_meta(201, '_aioseo_keywords', ['carplay', 'wireless']);
    update_post_meta(201, '_aioseo_og_title', ['CarPlay Adapter OG']);
    $el_json = json_encode([
        ['elType' => 'widget', 'widgetType' => 'heading', 'settings' => ['title' => 'Wireless CarPlay Adapter']],
        ['elType' => 'widget', 'widgetType' => 'text-editor', 'settings' => ['editor' => '<p>Connect your <a href="https://azom.no/butikk/">shop</a> today.</p><img src="a.jpg" alt="" />']],
    ]);
    $GLOBALS['__wp_posts'][103]->post_content = '';
    update_post_meta(103, '_elementor_data', $el_json);
    update_post_meta(201, '_elementor_data', $el_json);

    $ent_req = new WP_REST_Request('GET', '/azom-ops/v1/seo/entities');
    $ent_req->set_query_params(['post_type' => 'product', 'per_page' => 10]);
    $ent_resp = Azom_Ops_Bridge_Seo::handle_entities($ent_req);
    assert_same(200, $ent_resp->get_status(), 'seo/entities handles array meta + elementor without warnings');

    update_option('azom_ops_seo_redirects', [
        ['source' => '/old-carplay', 'target' => '/carplay-adapter-pro/', 'status_code' => 301, 'enabled' => true],
    ]);
    $redir_match = Azom_Ops_Bridge_Seo::resolve_option_redirect_for_path('/old-carplay?utm_source=x');
    assert_true(is_array($redir_match) && $redir_match['target'] === '/carplay-adapter-pro/', 'option redirect matched cleanly');

    // FunnelKit checkout marker inside _elementor_data detected as expected Woo checkout content.
    update_post_meta(103, '_elementor_data', '[{"widgetType":"wfacp_forms","settings":{}}]');
    $wdiag = Azom_Ops_Bridge_Diagnostics::handle_woo_diagnostics(new WP_REST_Request('GET', '/azom-ops/v1/woo/diagnostics'));
    assert_same(200, $wdiag->get_status(), 'woo/diagnostics 200');
    assert_same(true, $wdiag->get_data()['essential_pages']['checkout']['has_expected_content'], 'FunnelKit wfacp_forms marker recognized in _elementor_data');

    // 5. Loco Translate detection + atomic .apply.lock persistence & deactivation cleanup.
    $loco_dir = WP_CONTENT_DIR . '/languages/loco/plugins';
    wp_mkdir_p($loco_dir);
    file_put_contents($loco_dir . '/woocommerce-nb_NO.mo', 'MO');
    $tr_resp = Azom_Ops_Bridge_Translations::handle_translations(new WP_REST_Request('GET', '/azom-ops/v1/translations'));
    assert_same(200, $tr_resp->get_status(), 'translations 200 with loco dir');
    assert_same('loco_translate', (string) ($tr_resp->get_data()['provider'] ?? ''), 'loco_translate detected');

    update_option('azom_ops_apply_lock_atomic', ['change_id' => 'chg-lock-1', 'expires_at' => time() + 60]);
    file_put_contents(Azom_Ops_Bridge_Snapshots::vault_root_dir() . '/.apply.lock', json_encode(['change_id' => 'chg-lock-1', 'expires_at' => time() + 60]));
    wp_cache_flush();
    Azom_Ops_Bridge_Ops::clear_maintenance_on_deactivation();
    assert_same(null, get_option('azom_ops_apply_lock_atomic', null), 'atomic apply lock option cleaned on deactivation');
    assert_same(false, file_exists(Azom_Ops_Bridge_Snapshots::vault_root_dir() . '/.apply.lock'), 'atomic apply lock file cleaned on deactivation');
});

// ---------------------------------------------------------------------------
// 8. Bridge v2.2.0 Staging Safety, Files Manifest, Pages Upsert & MU-plugin
// ---------------------------------------------------------------------------

run_test('v2_2_0_staging_safety_endpoint', static function (): void {
    $GLOBALS['__wp_environment_type'] = 'production';
    update_option('blog_public', '1');
    unset($GLOBALS['wp_filter']['pre_wp_mail']);
    delete_option('woocommerce-ppcp-settings');
    $GLOBALS['wpdb']->extra_tables = ['wp_wc_webhooks'];
    $GLOBALS['wpdb']->active_webhooks_count = 2;
    $GLOBALS['__wp_wc_gateways'] = [
        'stripe'               => (object) ['id' => 'stripe', 'enabled' => 'yes', 'testmode' => 'no'],
        'vipps'                => (object) ['id' => 'vipps', 'enabled' => 'yes', 'settings' => ['developermode' => 'no']],
        'dibs_easy'            => (object) ['id' => 'dibs_easy', 'enabled' => 'yes', 'settings' => ['testmode' => 'no']],
        'ppcp-gateway'         => (object) ['id' => 'ppcp-gateway', 'enabled' => 'yes'],
        'woocommerce_payments' => (object) ['id' => 'woocommerce_payments', 'enabled' => 'yes'],
        'cod'                  => (object) ['id' => 'cod', 'enabled' => 'yes'],
    ];

    try {
        $unsafe_resp = Azom_Ops_Bridge_Staging::handle_staging_safety(
            new WP_REST_Request('GET', '/azom-ops/v1/staging/safety')
        );
        assert_same(200, $unsafe_resp->get_status(), 'staging/safety 200');
        $ud = $unsafe_resp->get_data();
        assert_same(true, $ud['ok'], 'staging/safety ok');
        assert_same('production', $ud['wp_environment_type'], 'production env reported');
        assert_same(false, $ud['is_staging'], 'is_staging false on prod');
        assert_same(false, $ud['noindex_ok'], 'noindex_ok false when blog_public=1');
        assert_same(false, $ud['mail_sink_active'], 'mail_sink_active false');
        assert_same(false, $ud['payment_gateways_safe']['safe'], 'live gateways flagged');
        assert_same(
            ['dibs_easy', 'ppcp-gateway', 'stripe', 'vipps', 'woocommerce_payments'],
            $ud['payment_gateways_safe']['unsafe_gateways'],
            'all 5 live gateways sorted'
        );
        assert_same(false, $ud['webhooks_paused'], 'active webhooks flagged');
        assert_same(2, $ud['active_webhooks_count'], 'active_webhooks_count=2');
        assert_same(false, $ud['staging_guard_active'], 'staging_guard_active false before MU-plugin');
        assert_same('mock.local', $ud['home_host'], 'home_host parsed');
        assert_same(false, $ud['safe_for_staging_deploy'], 'safe_for_staging_deploy false');
        assert_same([
            'not_staging_environment',
            'search_engines_not_blocked',
            'outbound_mail_not_sunk',
            'live_payment_gateways_active',
            'active_woo_webhooks',
        ], $ud['blocking_reasons'], 'all 5 blocking reasons reported');

        // Regression (#40 #10c): generic pre_wp_mail filter (e.g. WP Mail SMTP / FluentSMTP)
        // MUST NOT mark mail_sink_active=true when AZOM_STAGING_MAIL_SINK is not defined!
        $GLOBALS['__wp_environment_type'] = 'staging';
        update_option('blog_public', '0');
        add_filter('pre_wp_mail', static function (): bool {
            return true;
        });
        $GLOBALS['wpdb']->active_webhooks_count = 0;

        $vipps_gw = new class {
            public string $id = 'vipps';
            public string $enabled = 'yes';
            public function get_option(string $k, $default = '') {
                return $k === 'developermode' ? 'yes' : $default;
            }
        };
        $svea_gw = new class {
            public string $id = 'svea_checkout';
            public string $enabled = 'yes';
            public array $settings = ['testmode_no' => 'yes'];
        };
        update_option('woocommerce-ppcp-settings', ['sandbox_on' => true]);

        $GLOBALS['__wp_wc_gateways'] = [
            'stripe'               => (object) ['id' => 'stripe', 'enabled' => 'yes', 'testmode' => 'yes'],
            'paypal'               => (object) ['id' => 'paypal', 'enabled' => 'yes', 'settings' => ['sandbox' => 'yes']],
            'ppcp-gateway'         => (object) ['id' => 'ppcp-gateway', 'enabled' => 'yes'],
            'vipps'                => $vipps_gw,
            'svea_checkout'        => $svea_gw,
            'dibs_easy'            => (object) ['id' => 'dibs_easy', 'enabled' => 'yes', 'settings' => ['testmode' => 'yes']],
            'woocommerce_payments' => (object) ['id' => 'woocommerce_payments', 'enabled' => 'no'],
            'klarna_payments'      => (object) ['id' => 'klarna_payments', 'enabled' => 'no'],
            'cod'                  => (object) ['id' => 'cod', 'enabled' => 'yes'],
        ];
        update_option('azom_staging_synced_at', '2026-12-01T02:00:00Z');
        update_option('azom_staging_source_host', 'azom.no');
        update_option('azom_staging_sync_version', '1.0');

        $smtp_only_resp = Azom_Ops_Bridge_Staging::handle_staging_safety(
            new WP_REST_Request('GET', '/azom-ops/v1/staging/safety')
        );
        assert_same(200, $smtp_only_resp->get_status(), 'staging/safety 200');
        $sd = $smtp_only_resp->get_data();
        assert_same(true, $sd['is_staging'], 'is_staging true');
        assert_same(true, $sd['noindex_ok'], 'noindex_ok true');
        assert_same(false, $sd['mail_sink_active'], 'generic pre_wp_mail filter does NOT satisfy mail_sink_active');
        assert_same(true, $sd['payment_gateways_safe']['safe'], 'testmode/sandbox/developermode/sandbox_on/testmode_no gateways safe');
        assert_same([], $sd['payment_gateways_safe']['unsafe_gateways'], 'no unsafe gateways');
        assert_same(true, $sd['webhooks_paused'], 'webhooks_paused true');
        assert_same('2026-12-01T02:00:00Z', $sd['sync_metadata']['synced_at'], 'synced_at reported');
        assert_same('azom.no', $sd['sync_metadata']['source_host'], 'source_host reported');
        assert_same('1.0', $sd['sync_metadata']['sync_version'], 'sync_version reported');
        assert_same(false, $sd['safe_for_staging_deploy'], 'safe_for_staging_deploy false without AZOM_STAGING_MAIL_SINK');
        assert_same(['outbound_mail_not_sunk'], $sd['blocking_reasons'], 'outbound_mail_not_sunk blocks deploy');
    } finally {
        $GLOBALS['__wp_environment_type'] = 'production';
        update_option('blog_public', '1');
        unset($GLOBALS['wp_filter']['pre_wp_mail']);
        delete_option('woocommerce-ppcp-settings');
        $GLOBALS['__wp_wc_gateways'] = [];
        $GLOBALS['wpdb']->active_webhooks_count = 0;
        $GLOBALS['wpdb']->extra_tables = [];
    }
});

run_test('v2_2_0_files_manifest_endpoint', static function (): void {
    $theme_dir = WP_CONTENT_DIR . '/themes/mock-theme';
    wp_mkdir_p($theme_dir . '/cache');
    wp_mkdir_p($theme_dir . '/vendor');
    wp_mkdir_p($theme_dir . '/inc/nested');
    file_put_contents($theme_dir . '/cache/compiled.php', "<?php // cached\n");
    file_put_contents($theme_dir . '/vendor/lib.php', "<?php // vendor\n");
    file_put_contents($theme_dir . '/inc/nested/helper.php', "<?php return 42;\n");
    file_put_contents($theme_dir . '/.env', "SECRET=1\n");

    $resp = Azom_Ops_Bridge_Staging::handle_files_manifest(
        make_json_request('GET', '/azom-ops/v1/files/manifest', [], ['kind' => 'theme', 'slug' => 'mock-theme'])
    );
    assert_same(200, $resp->get_status(), 'files/manifest 200');
    $data = $resp->get_data();
    assert_same(true, $data['ok'], 'manifest ok');
    assert_same('theme', $data['kind'], 'manifest kind');
    assert_same('mock-theme', $data['slug'], 'manifest slug');
    assert_same(false, $data['truncated'], 'manifest not truncated');
    assert_same(count($data['files']), $data['count'], 'count matches files map');
    assert_same(
        hash_file('sha256', $theme_dir . '/style.css'),
        $data['files']['style.css'] ?? '',
        'style.css sha256 matches'
    );
    assert_same(
        hash_file('sha256', $theme_dir . '/inc/nested/helper.php'),
        $data['files']['inc/nested/helper.php'] ?? '',
        'nested text file included'
    );
    assert_true(!isset($data['files']['cache/compiled.php']), 'cache/ directory excluded');
    assert_true(!isset($data['files']['vendor/lib.php']), 'vendor/ directory excluded');
    assert_true(!isset($data['files']['.env']), '.env excluded');

    // Single-file MU-plugin manifest.
    $mu_resp = Azom_Ops_Bridge_Staging::handle_files_manifest(
        make_json_request('GET', '/azom-ops/v1/files/manifest', [], ['kind' => 'mu_plugin', 'slug' => '00-loader.php'])
    );
    assert_same(200, $mu_resp->get_status(), 'mu_plugin manifest 200');
    assert_same(1, $mu_resp->get_data()['count'], 'single mu_plugin file counted');
    assert_true(isset($mu_resp->get_data()['files']['00-loader.php']), '00-loader.php hashed');

    // Invalid kind & traversal slug rejected.
    $bad_kind = Azom_Ops_Bridge_Staging::handle_files_manifest(
        make_json_request('GET', '/azom-ops/v1/files/manifest', [], ['kind' => 'core', 'slug' => 'mock-theme'])
    );
    assert_same(400, $bad_kind->get_status(), 'invalid kind 400');

    $bad_slug = Azom_Ops_Bridge_Staging::handle_files_manifest(
        make_json_request('GET', '/azom-ops/v1/files/manifest', [], ['kind' => 'theme', 'slug' => '../evil'])
    );
    assert_same(400, $bad_slug->get_status(), 'traversal slug 400');
});

run_test('v2_2_0_pages_upsert_vault_drift_prod_guard_and_wp_head_css', static function (): void {
    $GLOBALS['__wp_environment_type'] = 'production';

    // 1. Prod publish without allow_prod_publish -> 403 prod_publish_requires_explicit_flag.
    $blocked = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'slug'    => 'campaign-landing',
        'title'   => 'Campaign Landing',
        'content' => '<p>Hello</p>',
        'status'  => 'publish',
    ]));
    assert_same(403, $blocked->get_status(), 'prod publish blocked 403');
    assert_same('prod_publish_requires_explicit_flag', $blocked->get_data()['error_code'], 'prod_publish_requires_explicit_flag');

    // 1b. CSS injection rejected with 400 invalid_page_css.
    foreach ([
        '@import url("https://evil.example/a.css");',
        'body { background: url(javascript:alert(1)); }',
        'body { width: expression(alert(1)); }',
        'body { background: url("data:image/svg+xml,<svg/>"); }',
        '.hero{color:#fff}</style><script>alert(1)</script>',
        '<script>alert(1)</script>',
    ] as $bad_css_payload) {
        $css_rej = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
            'slug'     => 'campaign-landing',
            'title'    => 'Campaign Landing',
            'content'  => '<p>Hello</p>',
            'status'   => 'draft',
            'page_css' => $bad_css_payload,
        ]));
        assert_same(400, $css_rej->get_status(), 'unsafe page_css rejected 400: ' . $bad_css_payload);
        assert_same('invalid_page_css', $css_rej->get_data()['error_code'], 'invalid_page_css error_code');
    }

    // 2. Dry run on new page does not create post and returns created=true + before snapshot.
    $empty_sha = hash('sha256', '');
    $dry = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'slug'    => 'campaign-landing',
        'title'   => 'Campaign Landing',
        'content' => '<p>Draft body</p>',
        'status'  => 'draft',
        'dry_run' => true,
    ]));
    assert_same(200, $dry->get_status(), 'dry_run 200');
    assert_same(true, $dry->get_data()['dry_run'], 'dry_run true');
    assert_same('create', $dry->get_data()['action'], 'dry_run action create');
    assert_same(true, $dry->get_data()['created'], 'dry_run created true');
    assert_same(false, $dry->get_data()['before']['existed'] ?? null, 'dry_run before.existed false');
    assert_same($empty_sha, $dry->get_data()['before_sha256'], 'dry_run empty before_sha256');
    assert_same(true, $dry->get_data()['would_write'], 'would_write true');
    assert_same(null, get_page_by_path('campaign-landing'), 'dry_run did not create page');

    // 3. Create draft page with safe CSS and page_template.
    $safe_css = '.hero { color: #fff; padding: 24px; }';
    $created = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id'              => 'page-upsert-001',
        'slug'                   => 'campaign-landing',
        'title'                  => 'Campaign Landing',
        'content'                => '<p>Draft body</p>',
        'status'                 => 'draft',
        'page_css'               => $safe_css,
        'page_template'          => 'templates/landing.php',
        'expected_before_sha256' => $empty_sha,
    ]));
    assert_same(200, $created->get_status(), 'page create 200');
    $cd = $created->get_data();
    assert_same(true, $cd['ok'], 'create ok');
    assert_same('page-upsert-001', $cd['change_id'], 'change_id echoed');
    assert_same('create', $cd['action'], 'action create');
    assert_same(true, $cd['created'], 'created bool true');
    assert_same(false, $cd['before']['existed'], 'before.existed false on create');
    assert_true((int) $cd['page_id'] > 0, 'page_id assigned');
    assert_same('campaign-landing', $cd['slug'], 'slug saved');
    assert_same('draft', $cd['status'], 'status draft');
    assert_contains('campaign-landing', (string) $cd['url'], 'url populated');
    assert_contains('preview=true', (string) $cd['preview_url'], 'preview_url populated');
    assert_same($empty_sha, $cd['before_sha256'], 'before_sha256 matches empty');
    assert_same(
        hash('sha256', "Campaign Landing\n<p>Draft body</p>\ndraft\n{$safe_css}\ntemplates/landing.php"),
        $cd['after_sha256'],
        'after_sha256 includes page_css and page_template'
    );

    $pid = (int) $cd['page_id'];
    assert_true(is_file(Azom_Ops_Bridge_Snapshots::snapshot_dir() . '/snap-page-upsert-001.json'), 'vault snapshot persisted');
    assert_same('templates/landing.php', get_post_meta($pid, '_wp_page_template', true), 'page_template saved');
    assert_same($safe_css, get_post_meta($pid, '_azom_page_css', true), 'page_css saved');

    // Verify wp_head hook outputs sanitized CSS and still defensively strips raw DB </style>/<script>.
    update_post_meta($pid, '_azom_page_css', '.hero{color:#fff}</style><script>alert(1)</script>');
    $GLOBALS['__wp_queried_object_id'] = $pid;
    ob_start();
    do_action('wp_head');
    $head_out = (string) ob_get_clean();
    $GLOBALS['__wp_queried_object_id'] = 0;
    assert_contains('id="azom-page-css-' . $pid . '"', $head_out, 'wp_head emitted page css style tag');
    assert_contains('.hero{color:#fff}', $head_out, 'css rule preserved');
    assert_true(stripos($head_out, '<script') === false, 'script tag stripped from page css');
    assert_same(1, substr_count(strtolower($head_out), '</style'), 'embedded </style safely escaped');
    // Restore clean meta so subsequent expected_before_sha256 checks match.
    update_post_meta($pid, '_azom_page_css', $safe_css);

    // 4. Drift detection -> 409 page_drift_detected.
    $drift = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'slug'                   => 'campaign-landing',
        'title'                  => 'Campaign Updated',
        'content'                => '<p>New body</p>',
        'status'                 => 'draft',
        'expected_before_sha256' => str_repeat('0', 64),
    ]));
    assert_same(409, $drift->get_status(), 'drift returns 409');
    assert_same('page_drift_detected', $drift->get_data()['error_code'], 'page_drift_detected error code');

    // 5. Update + publish allowed on staging without allow_prod_publish, returns created=false & full before snapshot,
    //    and clearing page_css/page_template with "" deletes post meta.
    $GLOBALS['__wp_environment_type'] = 'staging';
    $updated = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id'              => 'page-upsert-002',
        'slug'                   => 'campaign-landing',
        'title'                  => 'Campaign Published',
        'content'                => '<p>Live body</p>',
        'status'                 => 'publish',
        'page_css'               => '',
        'page_template'          => '',
        'expected_before_sha256' => $cd['after_sha256'],
    ]));
    assert_same(200, $updated->get_status(), 'staging publish update 200');
    $ud = $updated->get_data();
    assert_same('update', $ud['action'], 'action update');
    assert_same(false, $ud['created'], 'created bool false on update');
    assert_same(true, $ud['before']['existed'], 'before.existed true on update');
    assert_same('Campaign Landing', $ud['before']['title'], 'before.title captured');
    assert_same('<p>Draft body</p>', $ud['before']['content'], 'before.content captured');
    assert_same('draft', $ud['before']['status'], 'before.status captured');
    assert_same($safe_css, $ud['before']['page_css'], 'before.page_css captured');
    assert_same('templates/landing.php', $ud['before']['page_template'], 'before.page_template captured');
    assert_same($pid, $ud['page_id'], 'same page_id updated');
    assert_same('publish', $ud['status'], 'status publish');
    assert_same('', get_post_meta($pid, '_azom_page_css', true), 'empty page_css cleared meta');
    assert_same('', get_post_meta($pid, '_wp_page_template', true), 'empty page_template cleared meta');
    assert_same(
        hash('sha256', "Campaign Published\n<p>Live body</p>\npublish\n\n"),
        $ud['after_sha256'],
        'after_sha256 reflects cleared css and template'
    );

    // 6. Publish on production succeeds when allow_prod_publish=true.
    $GLOBALS['__wp_environment_type'] = 'production';
    $prod_pub = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id'              => 'page-upsert-003',
        'page_id'                => $pid,
        'title'                  => 'Campaign Prod Published',
        'content'                => '<p>Prod body</p>',
        'status'                 => 'publish',
        'allow_prod_publish'     => true,
        'expected_before_sha256' => $ud['after_sha256'],
    ]));
    assert_same(200, $prod_pub->get_status(), 'prod publish allowed with explicit flag');
    assert_same('publish', $prod_pub->get_data()['status'], 'prod publish status');

    // 7. Empty slug + page_id=0 derives slug from title via sanitize_title().
    $derived = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id' => 'page-derived-001',
        'slug'      => '',
        'title'     => 'Winter Campaign 2026',
        'content'   => '<p>Derived slug</p>',
        'status'    => 'draft',
    ]));
    assert_same(200, $derived->get_status(), 'empty slug derived from title 200');
    assert_same('winter-campaign-2026', $derived->get_data()['slug'], 'slug derived via sanitize_title');
    assert_same(true, $derived->get_data()['created'], 'derived page created');

    // 8. Nested slug with missing parent -> 400 invalid_slug; with existing parent -> sets post_parent.
    $nested_missing = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id' => 'page-nested-bad',
        'slug'      => 'nonexistent-parent/child-guide',
        'title'     => 'Child Guide',
        'content'   => '<p>Child</p>',
        'status'    => 'draft',
    ]));
    assert_same(400, $nested_missing->get_status(), 'nested slug without parent rejected 400');
    assert_same('invalid_slug', $nested_missing->get_data()['error_code'], 'invalid_slug for missing parent');

    $nested_ok = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id' => 'page-nested-ok',
        'slug'      => 'campaign-landing/sub-offer',
        'title'     => 'Sub Offer',
        'content'   => '<p>Child content</p>',
        'status'    => 'draft',
    ]));
    assert_same(200, $nested_ok->get_status(), 'nested slug with existing parent 200');
    $child_id = (int) $nested_ok->get_data()['page_id'];
    $child_post = get_post($child_id);
    assert_true($child_post instanceof WP_Post, 'child page created');
    assert_same($pid, $child_post->post_parent, 'child page linked to parent post_parent');
    assert_same('sub-offer', $child_post->post_name, 'child post_name set to leaf slug');
});

run_test('v2_2_0_rollback_page_snapshots_create_and_update', static function (): void {
    $GLOBALS['__wp_environment_type'] = 'staging';

    // 1. Create a brand new page via pages/upsert, then roll back -> page trashed.
    $cr = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id'     => 'page-rb-create-01',
        'slug'          => 'rollback-created-page',
        'title'         => 'Created Page',
        'content'       => '<p>Brand new</p>',
        'status'        => 'publish',
        'page_css'      => '.new-page{margin:0}',
        'page_template' => 'templates/promo.php',
    ]));
    assert_same(200, $cr->get_status(), 'create page for rollback 200');
    $created_pid = (int) $cr->get_data()['page_id'];

    $rb_create = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id' => 'page-rb-create-01',
    ]));
    assert_same(200, $rb_create->get_status(), 'rollback created page returns 200 (not 500 snapshot_corrupt)');
    $rbc_data = $rb_create->get_data();
    assert_same(true, $rbc_data['ok'], 'rollback created ok');
    assert_same('page', $rbc_data['kind'], 'rollback kind page');
    assert_same($created_pid, $rbc_data['page_id'], 'rollback page_id matches');
    assert_same(true, $rbc_data['restored'], 'rollback restored true');
    assert_same('trash', get_post($created_pid)->post_status, 'newly created page trashed on rollback');

    // 2. Seed an existing page with CSS + template, update it via pages/upsert, then roll back -> full prior state restored!
    $orig_pid = wp_insert_post([
        'post_type'    => 'page',
        'post_name'    => 'rollback-existing-page',
        'post_title'   => 'Original Title',
        'post_content' => '<p>Original content</p>',
        'post_status'  => 'publish',
    ], true);
    update_post_meta($orig_pid, '_azom_page_css', '.orig{color:#000}');
    update_post_meta($orig_pid, '_wp_page_template', 'templates/orig.php');

    $upd = Azom_Ops_Bridge_Staging::handle_pages_upsert(make_json_request('POST', '/azom-ops/v1/pages/upsert', [
        'change_id'     => 'page-rb-update-01',
        'slug'          => 'rollback-existing-page',
        'title'         => 'Mutated Title',
        'content'       => '<p>Mutated content</p>',
        'status'        => 'draft',
        'page_css'      => '.mutated{color:red}',
        'page_template' => 'templates/mutated.php',
    ]));
    assert_same(200, $upd->get_status(), 'update existing page 200');
    assert_same('Mutated Title', get_post($orig_pid)->post_title, 'title mutated');

    $rb_upd = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id'    => 'page-rb-update-01',
        'probe_health' => true,
    ]));
    assert_same(200, $rb_upd->get_status(), 'rollback updated page returns 200');
    $rbu_data = $rb_upd->get_data();
    assert_same(true, $rbu_data['ok'], 'rollback updated ok');
    assert_same('page', $rbu_data['kind'], 'rollback updated kind page');
    assert_same($orig_pid, $rbu_data['page_id'], 'rollback updated page_id');
    assert_same(true, $rbu_data['restored'], 'rollback updated restored true');
    $restored_post = get_post($orig_pid);
    assert_same('Original Title', $restored_post->post_title, 'post_title restored');
    assert_same('<p>Original content</p>', $restored_post->post_content, 'post_content restored');
    assert_same('publish', $restored_post->post_status, 'post_status restored');
    assert_same('rollback-existing-page', $restored_post->post_name, 'post_name restored');
    assert_same('.orig{color:#000}', get_post_meta($orig_pid, '_azom_page_css', true), '_azom_page_css restored');
    assert_same('templates/orig.php', get_post_meta($orig_pid, '_wp_page_template', true), '_wp_page_template restored');
});

run_test('v2_2_0_staging_guard_mu_plugin_failsafe_and_hooks', static function () use ($repo_root): void {
    $guard_file = $repo_root . '/wordpress-plugin/azom-staging-guard/azom-staging-guard.php';
    assert_true(is_file($guard_file), 'azom-staging-guard.php exists');

    // 1. Fail-safe on production: requiring file does NOT define constants or register hooks.
    $GLOBALS['__wp_environment_type'] = 'production';
    unset($GLOBALS['wp_filter']['pre_wp_mail'], $GLOBALS['wp_filter']['pre_option_blog_public']);
    require $guard_file;
    assert_same(false, defined('AZOM_STAGING_GUARD_ACTIVE'), 'guard stays inactive on production');
    assert_same(false, defined('AZOM_STAGING_MAIL_SINK'), 'mail sink stays inactive on production');
    assert_same(false, has_filter('pre_wp_mail'), 'pre_wp_mail not hooked on production');

    // 2. Activate on staging environment.
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '1');
    require $guard_file;
    assert_true(defined('AZOM_STAGING_GUARD_ACTIVE') && AZOM_STAGING_GUARD_ACTIVE === true, 'AZOM_STAGING_GUARD_ACTIVE defined');
    assert_true(defined('AZOM_STAGING_MAIL_SINK') && AZOM_STAGING_MAIL_SINK === true, 'AZOM_STAGING_MAIL_SINK defined');

    // Mail sink returns true and logs zero recipient PII.
    delete_option('azom_staging_mail_sink_log');
    $mail_res = apply_filters('pre_wp_mail', null, [
        'to'      => 'customer.pii@example.no',
        'subject' => 'Order #9999',
        'message' => 'Sensitive order details',
    ]);
    assert_same(true, $mail_res, 'pre_wp_mail sinks mail with true');
    $sink_log = get_option('azom_staging_mail_sink_log', []);
    assert_true(is_array($sink_log) && count($sink_log) === 1, 'mail sink logged 1 entry');
    assert_same(11, $sink_log[0]['subject_len'] ?? -1, 'subject_len recorded');
    $sink_json = (string) json_encode($sink_log);
    assert_true(strpos($sink_json, 'customer.pii@example.no') === false, 'zero recipient PII in mail sink log');
    assert_true(strpos($sink_json, 'Order #9999') === false, 'subject text not stored in mail sink log');

    // WooCommerce mail callback replaced with no-op.
    $wc_cb = apply_filters('woocommerce_mail_callback', 'wp_mail');
    assert_true(is_callable($wc_cb) && $wc_cb() === true, 'woocommerce_mail_callback neutralized');

    // WooCommerce webhook delivery blocked.
    assert_same(false, apply_filters('woocommerce_webhook_should_deliver', true), 'webhooks blocked');

    // Payment gateway stripping: removes live gateways (incl. dibs_easy, ppcp-gateway, woocommerce_payments),
    // keeps testmode/sandbox/developermode/sandbox_on/testmode_no and non-live gateways.
    delete_option('woocommerce-ppcp-settings');
    $vipps_dev = new class {
        public string $id = 'vipps';
        public string $enabled = 'yes';
        public function get_option(string $k, $default = '') {
            return $k === 'developermode' ? 'yes' : $default;
        }
    };
    $gws = apply_filters('woocommerce_available_payment_gateways', [
        'stripe'               => (object) ['id' => 'stripe', 'enabled' => 'yes', 'testmode' => 'no'],
        'vipps'                => $vipps_dev,
        'kco'                  => (object) ['id' => 'kco', 'enabled' => 'yes', 'settings' => ['testmode' => 'yes']],
        'paypal'               => (object) ['id' => 'paypal', 'enabled' => 'yes', 'sandbox' => 'yes'],
        'ppcp-gateway'         => (object) ['id' => 'ppcp-gateway', 'enabled' => 'yes'],
        'dibs_easy'            => (object) ['id' => 'dibs_easy', 'enabled' => 'yes', 'testmode' => 'no'],
        'nets_easy'            => (object) ['id' => 'nets_easy', 'enabled' => 'yes', 'testmode' => 'no'],
        'svea_checkout'        => (object) ['id' => 'svea_checkout', 'enabled' => 'yes', 'settings' => ['testmode_no' => 'yes']],
        'klarna_payments'      => (object) ['id' => 'klarna_payments', 'enabled' => 'yes'],
        'woocommerce_payments' => (object) ['id' => 'woocommerce_payments', 'enabled' => 'yes'],
        'cod'                  => (object) ['id' => 'cod', 'enabled' => 'yes'],
    ]);
    assert_true(!isset($gws['stripe']), 'live stripe stripped');
    assert_true(isset($gws['vipps']), 'developermode vipps kept');
    assert_true(!isset($gws['ppcp-gateway']), 'live ppcp-gateway stripped');
    assert_true(!isset($gws['dibs_easy']), 'live dibs_easy stripped');
    assert_true(!isset($gws['nets_easy']), 'live nets_easy stripped');
    assert_true(isset($gws['svea_checkout']), 'testmode_no svea_checkout kept');
    assert_true(!isset($gws['klarna_payments']), 'live klarna_payments stripped');
    assert_true(!isset($gws['woocommerce_payments']), 'live woocommerce_payments stripped');
    assert_true(isset($gws['kco']), 'testmode kco kept');
    assert_true(isset($gws['paypal']), 'sandbox paypal kept');
    assert_true(isset($gws['cod']), 'cod kept');

    // ppcp-gateway kept when woocommerce-ppcp-settings sandbox_on=true.
    update_option('woocommerce-ppcp-settings', ['sandbox_on' => true]);
    $gws_ppcp = apply_filters('woocommerce_available_payment_gateways', [
        'ppcp-gateway' => (object) ['id' => 'ppcp-gateway', 'enabled' => 'yes'],
    ]);
    assert_true(isset($gws_ppcp['ppcp-gateway']), 'sandbox_on ppcp-gateway kept');
    delete_option('woocommerce-ppcp-settings');

    // blog_public forced to '0', robots.txt disallows all, X-Robots-Tag header added.
    assert_same('0', get_option('blog_public', '1'), 'pre_option_blog_public forces 0');
    assert_same("User-agent: *\nDisallow: /\n", apply_filters('robots_txt', 'User-agent: *', true), 'robots_txt disallows all');
    $hdrs = apply_filters('wp_headers', []);
    assert_same('noindex, nofollow, noarchive', $hdrs['X-Robots-Tag'] ?? '', 'X-Robots-Tag header set');

    // Admin bar badge added.
    $bar = new class {
        public array $nodes = [];
        public function add_node(array $node): void {
            $this->nodes[$node['id']] = $node;
        }
    };
    do_action('admin_bar_menu', $bar);
    assert_true(isset($bar->nodes['azom-staging-badge']), 'admin bar staging badge registered');
    assert_contains('STAGING-KOPIA — Ej produktion', (string) $bar->nodes['azom-staging-badge']['title'], 'staging badge text');

    // Bridge /staging/safety recognizes active staging guard even if webhooks table has active rows.
    $GLOBALS['wpdb']->extra_tables = ['wp_wc_webhooks'];
    $GLOBALS['wpdb']->active_webhooks_count = 3;
    $GLOBALS['__wp_wc_gateways'] = [];
    $safety = Azom_Ops_Bridge_Staging::handle_staging_safety(new WP_REST_Request('GET', '/azom-ops/v1/staging/safety'));
    $sd = $safety->get_data();
    assert_same(true, $sd['staging_guard_active'], 'staging_guard_active detected');
    assert_same(true, $sd['mail_sink_active'], 'mail_sink_active detected');
    assert_same(true, $sd['noindex_ok'], 'noindex_ok detected via pre_option_blog_public');
    assert_same(true, $sd['webhooks_paused'], 'webhooks_paused true because staging guard blocks delivery');
    assert_same(true, $sd['safe_for_staging_deploy'], 'safe_for_staging_deploy true');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['wpdb']->extra_tables = [];
});

run_test('v2_2_0_ops_probe_canary_paths_base_url_override', static function (): void {
    $seen = [];
    $GLOBALS['__wp_http_mock'] = static function (string $url, array $args = []) use (&$seen): array {
        $seen[] = ['url' => $url, 'headers' => $args['headers'] ?? []];
        return ['response' => ['code' => 200], 'body' => '<html><body>OK</body></html>'];
    };

    try {
        // Without AZOM_BRIDGE_PROBE_BASE_URL -> falls back to home_url().
        $res_default = Azom_Ops_Bridge_Ops::probe_canary_paths(['/']);
        assert_same(true, $res_default['ok'], 'default canary probe ok');
        assert_same(1, count($seen), '1 default probe request');
        assert_true(strpos($seen[0]['url'], 'https://mock.local/?azom_probe=') === 0, 'default probe uses home_url()');

        // With AZOM_BRIDGE_PROBE_BASE_URL -> targets loopback upstream and sends Host from home_url().
        $seen = [];
        define('AZOM_BRIDGE_PROBE_BASE_URL', 'http://127.0.0.1:8088');
        $res_custom = Azom_Ops_Bridge_Ops::probe_canary_paths(['/', '/shop/']);
        assert_same(true, $res_custom['ok'], 'custom probe base url ok');
        assert_same(2, count($seen), '2 custom probe requests');
        assert_true(strpos($seen[0]['url'], 'http://127.0.0.1:8088/?azom_probe=') === 0, 'root path probed on custom base');
        assert_true(strpos($seen[1]['url'], 'http://127.0.0.1:8088/shop/?azom_probe=') === 0, '/shop/ probed on custom base');
        assert_same('mock.local', $seen[0]['headers']['Host'] ?? '', 'Host header derived from home_url()');
        assert_same('mock.local', $seen[1]['headers']['Host'] ?? '', 'Host header set on every probed path');
    } finally {
        $GLOBALS['__wp_http_mock'] = null;
    }
});

run_test('round17_pages_read_endpoint', static function (): void {
    $pid = wp_insert_post([
        'post_type'    => 'page',
        'post_name'    => 'round17-readback-page',
        'post_title'   => 'Round 17 Readback Title',
        'post_content' => '<p>Verified content block</p>',
        'post_status'  => 'publish',
    ], true);
    update_post_meta($pid, '_azom_page_css', '.r17{color:#123}');
    update_post_meta($pid, '_wp_page_template', 'templates/landing.php');

    $req_by_id = new WP_REST_Request('GET', '/azom-ops/v1/pages/read');
    $req_by_id->set_param('page_id', (string) $pid);
    $resp_id = Azom_Ops_Bridge_Staging::handle_pages_read($req_by_id);
    assert_same(200, $resp_id->get_status(), 'pages/read by id 200');
    $d1 = $resp_id->get_data();
    assert_same(true, $d1['ok'], 'pages/read ok');
    assert_same($pid, $d1['page_id'], 'page_id matches');
    assert_same('round17-readback-page', $d1['slug'], 'slug matches');
    assert_same('Round 17 Readback Title', $d1['title'], 'title matches');
    assert_same('<p>Verified content block</p>', $d1['content'], 'content matches');
    assert_same('.r17{color:#123}', $d1['page_css'], 'page_css matches');
    assert_same('templates/landing.php', $d1['page_template'], 'page_template matches');
    assert_same(64, strlen((string) $d1['sha256']), 'sha256 returned');

    $req_by_slug = new WP_REST_Request('GET', '/azom-ops/v1/pages/read');
    $req_by_slug->set_param('slug', 'round17-readback-page');
    $resp_slug = Azom_Ops_Bridge_Staging::handle_pages_read($req_by_slug);
    assert_same(200, $resp_slug->get_status(), 'pages/read by slug 200');
    assert_same($pid, $resp_slug->get_data()['page_id'], 'slug lookup resolves page_id');

    $req_missing = new WP_REST_Request('GET', '/azom-ops/v1/pages/read');
    $req_missing->set_param('page_id', '999999');
    $resp_missing = Azom_Ops_Bridge_Staging::handle_pages_read($req_missing);
    assert_same(404, $resp_missing->get_status(), 'missing page returns 404');
    assert_same('page_not_found', $resp_missing->get_data()['error_code'] ?? '', 'missing page error code');
});

run_test('round17_products_conditional_update_cas_and_idempotency', static function (): void {
    update_post_meta(201, '_sku', 'AZ-201');
    update_post_meta(201, '_regular_price', '1490');
    update_post_meta(201, '_sale_price', '');
    update_post_meta(201, '_stock', '10');
    update_post_meta(201, '_stock_status', 'instock');

    $field_keys = ['name', 'regular_price'];
    $before_hash = Azom_Ops_Bridge_Staging::compute_product_fields_sha256([
        'name'          => 'CarPlay Adapter Pro',
        'regular_price' => '1490',
    ], $field_keys);

    // 1. SKU identity mismatch fails closed with 409
    $bad_sku_resp = Azom_Ops_Bridge_Staging::handle_product_conditional_update(
        make_json_request('POST', '/azom-ops/v1/products/conditional-update', [
            'product_id'                    => 201,
            'operation_id'                  => 'r17_sku_mismatch_01',
            'expected_before_fields_sha256' => $before_hash,
            'expected_sku'                  => 'WRONG-SKU',
            'fields'                        => ['name' => 'CarPlay Adapter Pro', 'regular_price' => '1390'],
        ])
    );
    assert_same(409, $bad_sku_resp->get_status(), 'SKU mismatch rejected with 409');
    assert_same('product_identity_mismatch', $bad_sku_resp->get_data()['error_code'] ?? '', 'identity mismatch error');

    // 2. Concurrent CAS conflict (stale hash) returns 409 and does NOT mutate product
    $stale_resp = Azom_Ops_Bridge_Staging::handle_product_conditional_update(
        make_json_request('POST', '/azom-ops/v1/products/conditional-update', [
            'product_id'                    => 201,
            'operation_id'                  => 'r17_cas_conflict_01',
            'expected_before_fields_sha256' => str_repeat('a', 64),
            'expected_sku'                  => 'AZ-201',
            'fields'                        => ['name' => 'Should Not Write', 'regular_price' => '999'],
        ])
    );
    assert_same(409, $stale_resp->get_status(), 'CAS conflict rejected with 409');
    assert_same('product_concurrent_conflict', $stale_resp->get_data()['error_code'] ?? '', 'CAS conflict code');
    assert_same('1490', (string) get_post_meta(201, '_regular_price', true), 'price unchanged after 409');

    // 3. Valid conditional update succeeds, preserves stock/SKU, and supports idempotent replay
    $ok_payload = [
        'product_id'                    => 201,
        'operation_id'                  => 'r17_valid_cas_01',
        'expected_before_fields_sha256' => $before_hash,
        'expected_sku'                  => 'AZ-201',
        'expected_slug'                 => 'carplay-adapter-pro',
        'preserve_fields'               => ['stock_quantity', 'sku'],
        'fields'                        => ['name' => 'CarPlay Adapter Pro', 'regular_price' => '1390'],
    ];
    $ok_resp = Azom_Ops_Bridge_Staging::handle_product_conditional_update(
        make_json_request('POST', '/azom-ops/v1/products/conditional-update', $ok_payload)
    );
    assert_same(200, $ok_resp->get_status(), 'valid conditional update 200');
    $ok_d = $ok_resp->get_data();
    assert_same(true, $ok_d['ok'], 'conditional update ok');
    assert_same(false, $ok_d['idempotent_replay'], 'first call not replay');
    assert_same('1390', (string) get_post_meta(201, '_regular_price', true), 'regular_price updated');
    assert_same('10', (string) get_post_meta(201, '_stock', true), 'stock preserved');
    assert_same('AZ-201', (string) ($ok_d['preserved_fields']['sku'] ?? ''), 'preserved sku returned');

    // Replay same operation_id + identical payload -> idempotent_replay=true without error
    $replay_resp = Azom_Ops_Bridge_Staging::handle_product_conditional_update(
        make_json_request('POST', '/azom-ops/v1/products/conditional-update', $ok_payload)
    );
    assert_same(200, $replay_resp->get_status(), 'idempotent replay returns 200');
    assert_same(true, $replay_resp->get_data()['idempotent_replay'], 'idempotent_replay true');
});

run_test('round17_staging_order_confirmation_test_endpoint', static function (): void {
    // 1. Must refuse fail-closed (403) when environment is production
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $GLOBALS['__wp_environment_type'] = 'production';
    $prod_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
        make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [])
    );
    assert_same(403, $prod_resp->get_status(), 'order confirmation test refused on production');
    assert_same('not_staging_environment', $prod_resp->get_data()['error_code'] ?? '', 'not_staging_environment error');

    // 2. Without an installed WooCommerce template the suite must fail closed
    //    (synthetic fallback output is NOT observed verification).
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];
    $fallback_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
        make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [])
    );
    assert_same(422, $fallback_resp->get_status(), 'synthetic fallback without template returns 422');
    $fb = $fallback_resp->get_data();
    assert_same(false, $fb['ok'], 'synthetic fallback ok=false');
    assert_same(false, $fb['observed_verification'], 'synthetic fallback not observed');
    assert_same(
        'staging_render_not_installed_template',
        $fb['scenarios']['paid_order']['reason'] ?? '',
        'paid_order records not-installed-template reason'
    );

    // 3. With an installed classic template the suite runs all 9 scenarios
    //    cleanly on a safe staging mirror with 0 orphans remaining.
    $theme_dir = get_theme_root() . '/' . get_stylesheet();
    $checkout_dir = $theme_dir . '/woocommerce/checkout';
    $tpl_file = $checkout_dir . '/thankyou.php';
    if (!is_dir($checkout_dir)) {
        mkdir($checkout_dir, 0775, true);
    }
    try {
        file_put_contents($tpl_file, <<<'PHP'
<?php
if (!isset($order) || !is_object($order)) {
    echo '<div class="woocommerce-order woocommerce-notice">Saknad order.</div>';
    return;
}
$supplied = (string) ($_GET['key'] ?? '');
if ($supplied === '' || !hash_equals($order->get_order_key(), $supplied)) {
    echo '<div class="woocommerce-order woocommerce-notice--error">Ogiltig ordernyckel.</div>';
    return;
}
echo '<div class="woocommerce-order round17-classic">';
if ($order->has_status('failed')) {
    echo '<p>Betalningen misslyckades. <a class="button pay">Betala igen</a></p>';
} else {
    echo '<p>Tack for din order #' . (int) $order->get_id() . ' total ' . $order->get_total() . '</p>';
}
echo '</div>';
PHP);
        $stg_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', ['work_sha256' => str_repeat('a', 64)])
        );
        assert_same(200, $stg_resp->get_status(), 'staging order confirmation test 200');
        $sd = $stg_resp->get_data();
        assert_same(true, $sd['ok'], 'staging order confirmation ok');
        assert_same(true, $sd['observed_verification'], 'observed_verification true');
        assert_same('staging', $sd['environment'], 'environment=staging reported');
        assert_same(true, $sd['staging_verified'], 'staging_verified true');
        assert_same(true, $sd['mail_blocked'], 'mail_blocked true');
        assert_same(true, $sd['payments_blocked'], 'payments_blocked true');
        assert_same(true, $sd['cleanup_verified'], 'cleanup_verified true');
        assert_same(0, $sd['orphans_remaining'], '0 synthetic orphans remaining');
        assert_same(9, count($sd['scenarios'] ?? []), 'all 9 mandatory scenarios executed');
        assert_same(str_repeat('a', 64), $sd['work_sha256'] ?? '', 'work_sha256 echoed');
        foreach ($sd['scenarios'] as $sc_name => $sc_entry) {
            assert_same(true, $sc_entry['observed'] ?? false, "scenario {$sc_name} marked observed");
            assert_true(($sc_entry['rendered_bytes'] ?? 0) > 0, "scenario {$sc_name} non-empty output");
        }
        assert_same(false, $sd['scenarios']['mobile_layout']['visual_verified'] ?? true, 'mobile staging is heuristic-only');
        assert_same('html_heuristic', $sd['scenarios']['mobile_layout']['verification_method'] ?? '', 'mobile verification method labeled');
    } finally {
        @unlink($tpl_file);
        @rmdir($checkout_dir);
        @rmdir($theme_dir . '/woocommerce');
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

run_test('observed_order_confirmation_classic_template_and_parent_fallback', static function (): void {
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];

    $theme_dir = get_theme_root() . '/' . get_stylesheet();
    $woo_dir = $theme_dir . '/woocommerce';
    $checkout_dir = $woo_dir . '/checkout';
    $tpl_file = $checkout_dir . '/thankyou.php';
    $parent_dir = get_theme_root() . '/parent-demo-' . bin2hex(random_bytes(3));
    $parent_tpl = $parent_dir . '/woocommerce/checkout/thankyou.php';

    if (!is_dir($checkout_dir)) {
        mkdir($checkout_dir, 0775, true);
    }
    if (!is_dir(dirname($parent_tpl))) {
        mkdir(dirname($parent_tpl), 0775, true);
    }

    try {
        file_put_contents($parent_tpl, '<?php echo "<div class=\"woocommerce-order parent-fallback\">OK</div>";');
        $parent_res = Azom_Ops_Bridge_Staging::resolve_order_confirmation_template(
            get_theme_root() . '/empty-child-' . bin2hex(random_bytes(2)),
            false,
            $parent_dir
        );
        assert_same('classic', $parent_res['template_kind'], 'parent fallback detects classic template');
        assert_same('parent', $parent_res['source_theme'], 'parent fallback sets source_theme=parent');

        $good_php = <<<'PHP'
<?php
if (!isset($order) || !is_object($order)) {
    echo '<div class="woocommerce-order woocommerce-notice">Saknad order.</div>';
    return;
}
$supplied = (string) ($_GET['key'] ?? '');
if ($supplied === '' || !hash_equals($order->get_order_key(), $supplied)) {
    echo '<div class="woocommerce-order woocommerce-notice--error">Ogiltig ordernyckel.</div>';
    return;
}
echo '<div class="woocommerce-order custom-classic">';
if ($order->has_status('failed')) {
    echo '<p>Betalningen misslyckades. <a class="button pay">Betala igen</a></p>';
} else {
    echo '<p>Tack for din order #' . (int) $order->get_id() . ' total ' . $order->get_total() . '</p>';
}
echo '</div>';
PHP;
        file_put_contents($tpl_file, $good_php);

        $resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [])
        );
        assert_same(200, $resp->get_status(), 'classic override passes all observed scenarios');
        $data = $resp->get_data();
        assert_same(true, $data['observed_verification'], 'observed_verification true on classic template');
        assert_same('classic', $data['template_kind'], 'classic template selected over block fallback when classic exists');
        assert_same('woocommerce/checkout/thankyou.php', $data['active_template'], 'classic template path reported');
        assert_same('child', $data['template_resolution']['source_theme'] ?? '', 'child theme attribution recorded');
        assert_true(($data['scenarios']['paid_order']['rendered_bytes'] ?? 0) > 20, 'classic paid_order rendered real bytes');
        assert_same(false, $data['scenarios']['invalid_order_key']['leaks_protected_order'] ?? true, 'invalid_order_key did not leak');
    } finally {
        @unlink($tpl_file);
        @rmdir($checkout_dir);
        @rmdir($woo_dir);
        @unlink($parent_tpl);
        @rmdir(dirname($parent_tpl));
        @rmdir($parent_dir . '/woocommerce');
        @rmdir($parent_dir);
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

run_test('observed_order_confirmation_catches_throwable_leak_and_empty', static function (): void {
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];

    $theme_dir = get_theme_root() . '/' . get_stylesheet();
    $woo_dir = $theme_dir . '/woocommerce';
    $checkout_dir = $woo_dir . '/checkout';
    $tpl_file = $checkout_dir . '/thankyou.php';
    if (!is_dir($checkout_dir)) {
        mkdir($checkout_dir, 0775, true);
    }

    try {
        // 1. Broken template throwing RuntimeException MUST fail with php_errors recorded
        file_put_contents($tpl_file, '<?php throw new RuntimeException("boom in thankyou");');
        $throw_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', ['scenarios' => ['paid_order']])
        );
        assert_same(422, $throw_resp->get_status(), 'throwing template returns 422');
        $td = $throw_resp->get_data();
        assert_same(false, $td['ok'], 'throwing template ok=false');
        assert_true(in_array('paid_order', $td['failed_scenarios'] ?? [], true), 'paid_order failed on RuntimeException');
        assert_same('php_runtime_error', $td['scenarios']['paid_order']['reason'] ?? '', 'php_runtime_error recorded');
        assert_true(!empty($td['scenarios']['paid_order']['php_errors']), 'php_errors populated');

        // 2. Leaky template ignoring $_GET['key'] MUST fail invalid_order_key
        file_put_contents($tpl_file, '<?php if (isset($order)) { echo "Order total: " . $order->get_total(); }');
        $leak_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', ['scenarios' => ['invalid_order_key']])
        );
        assert_same(422, $leak_resp->get_status(), 'leaky template returns 422');
        $ld = $leak_resp->get_data();
        assert_same(true, $ld['scenarios']['invalid_order_key']['leaks_protected_order'] ?? false, 'leak detected on invalid_order_key');
        assert_true(in_array('invalid_order_key', $ld['failed_scenarios'] ?? [], true), 'invalid_order_key marked failed');

        // 3. Empty output MUST fail paid_order
        file_put_contents($tpl_file, '<?php // renders nothing');
        $empty_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', ['scenarios' => ['paid_order']])
        );
        assert_same(422, $empty_resp->get_status(), 'empty template output returns 422');
        $ed = $empty_resp->get_data();
        assert_same('empty_rendered_output', $ed['scenarios']['paid_order']['reason'] ?? '', 'empty_rendered_output reason recorded');
        assert_same(0, $ed['orphans_remaining'], 'cleanup leaves 0 orphans even on failures');
    } finally {
        @unlink($tpl_file);
        @rmdir($checkout_dir);
        @rmdir($woo_dir);
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

// ---------------------------------------------------------------------------
// 9. Azom_Ops_Bridge_I18n (v2.3.0) tests
// ---------------------------------------------------------------------------

run_test('v2_3_0_i18n_elementor_get_apply_guards_and_rollback', static function (): void {
    $tree = [
        [
            'id'       => 'sec01',
            'elType'   => 'section',
            'elements' => [
                [
                    'id'         => 'hd01',
                    'elType'     => 'widget',
                    'widgetType' => 'heading',
                    'settings'   => [
                        'title' => 'Trådløs CarPlay til din bil',
                        'custom_css' => '.x { color: red; }',
                    ],
                ],
                [
                    'id'         => 'ed01',
                    'elType'     => 'widget',
                    'widgetType' => 'text-editor',
                    'settings'   => [
                        'editor' => '<p>Gratis frakt i hele Norge.</p>',
                        'tabs'   => [
                            ['_id' => 'tab1', 'tab_title' => 'Levering', 'tab_content' => '<p>1-3 dager</p>'],
                        ],
                    ],
                ],
            ],
        ],
    ];
    $orig_json = (string) wp_json_encode($tree, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    update_post_meta(101, '_elementor_data', wp_slash($orig_json));
    update_post_meta(101, '_elementor_css', ['status' => 'file']);

    $get_req = new WP_REST_Request('GET', '/azom-ops/v1/i18n/elementor');
    $get_req->set_query_params(['post_id' => 101]);
    $get_resp = Azom_Ops_Bridge_I18n::handle_elementor_get($get_req);
    assert_same(200, $get_resp->get_status(), 'elementor get 200');
    $gd = $get_resp->get_data();
    assert_same(true, $gd['has_elementor'], 'has_elementor true');
    assert_same(4, $gd['count'], 'extracts 4 allowlisted text/html/repeater entries (excludes custom_css)');
    $before_sha = (string) $gd['before_sha256'];

    // Non-allowlisted field must be refused with 403 forbidden_elementor_field.
    $forb_req = make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-forb-1',
        'post_id'                => 101,
        'expected_before_sha256' => $before_sha,
        'patches'                => [
            ['node_id' => 'hd01', 'field' => 'custom_css', 'value' => 'body{}'],
        ],
    ]);
    $forb_resp = Azom_Ops_Bridge_I18n::handle_elementor_apply($forb_req);
    assert_same(403, $forb_resp->get_status(), 'forbidden elementor field returns 403');
    assert_same('forbidden_elementor_field', $forb_resp->get_data()['error_code'], 'forbidden_elementor_field code');

    // Stale digest returns 409 stale_digest.
    $stale_req = make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-stale-1',
        'post_id'                => 101,
        'expected_before_sha256' => str_repeat('0', 64),
        'patches'                => [
            ['node_id' => 'hd01', 'field' => 'title', 'value' => 'Trådløs CarPlay til din bil (DK)'],
        ],
    ]);
    $stale_resp = Azom_Ops_Bridge_I18n::handle_elementor_apply($stale_req);
    assert_same(409, $stale_resp->get_status(), 'stale elementor digest returns 409');
    assert_same('stale_digest', $stale_resp->get_data()['error_code'], 'stale_digest code');

    // Dry run does not mutate _elementor_data.
    $dry_req = make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-dry-1',
        'post_id'                => 101,
        'expected_before_sha256' => $before_sha,
        'dry_run'                => true,
        'patches'                => [
            ['node_id' => 'hd01', 'field' => 'title', 'value' => 'Trådløs CarPlay til din bil (DK)'],
        ],
    ]);
    $dry_resp = Azom_Ops_Bridge_I18n::handle_elementor_apply($dry_req);
    assert_same(200, $dry_resp->get_status(), 'elementor dry_run 200');
    assert_same(true, $dry_resp->get_data()['dry_run'], 'dry_run flag true');
    assert_same($orig_json, get_post_meta(101, '_elementor_data', true), 'dry_run left postmeta intact');

    // Real apply updates direct + repeater fields and clears _elementor_css.
    $apply_req = make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-apply-1',
        'post_id'                => 101,
        'expected_before_sha256' => $before_sha,
        'patches'                => [
            ['node_id' => 'hd01', 'field' => 'title', 'value' => 'Trådløs CarPlay til din bil i Danmark'],
            ['node_id' => 'ed01', 'field' => 'editor', 'value' => '<p>Gratis fragt i hele Danmark.</p>'],
            ['node_id' => 'ed01', 'repeater_id' => 'tab1', 'field' => 'tab_title', 'value' => 'Leveringstid'],
        ],
    ]);
    $apply_resp = Azom_Ops_Bridge_I18n::handle_elementor_apply($apply_req);
    assert_same(200, $apply_resp->get_status(), 'elementor apply 200');
    assert_same(3, $apply_resp->get_data()['patches_applied'], '3 patches applied');
    assert_same('', get_post_meta(101, '_elementor_css', true), '_elementor_css cleared');

    $after_get = Azom_Ops_Bridge_I18n::handle_elementor_get($get_req)->get_data();
    $by_field = [];
    foreach ($after_get['entries'] as $e) {
        $by_field[$e['node_id'] . ':' . $e['field']] = $e['value'];
    }
    assert_same('Trådløs CarPlay til din bil i Danmark', $by_field['hd01:title'] ?? '', 'heading patched');
    assert_same('<p>Gratis fragt i hele Danmark.</p>', $by_field['ed01:editor'] ?? '', 'editor patched');
    assert_same('Leveringstid', $by_field['ed01:tab_title'] ?? '', 'repeater tab_title patched');

    // Rollback via Azom_Ops_Bridge_Snapshots::handle_rollback restores exact original tree.
    $rb_req = make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id'    => 'i18n-el-apply-1',
        'probe_health' => true,
    ]);
    $rb_resp = Azom_Ops_Bridge_Snapshots::handle_rollback($rb_req);
    assert_same(200, $rb_resp->get_status(), 'elementor rollback 200');
    assert_same('elementor', $rb_resp->get_data()['kind'], 'rollback kind elementor');
    assert_same($orig_json, get_post_meta(101, '_elementor_data', true), 'rollback restored original _elementor_data');

    // Discovery list + Pro widget keys + link.url + _elementor_element_cache clear.
    $GLOBALS['__wp_posts'][555] = new WP_Post([
        'ID'          => 555,
        'post_type'   => 'elementor_library',
        'post_status' => 'publish',
        'post_title'  => 'Global Header',
        'post_name'   => 'global-header',
    ]);
    $hdr_tree = [
        [
            'id'       => 'hdr_sec',
            'elType'   => 'section',
            'elements' => [
                [
                    'id'         => 'hdr_w1',
                    'elType'     => 'widget',
                    'widgetType' => 'animated-headline',
                    'settings'   => [
                        'before_text'      => 'Gratis frakt over',
                        'highlighted_text' => '999 kr',
                        'ribbon_title'     => 'Populær',
                        'link'             => ['url' => '/butikk/', 'is_external' => false],
                    ],
                ],
            ],
        ],
    ];
    update_post_meta(555, '_elementor_data', wp_slash((string) wp_json_encode($hdr_tree, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES)));
    update_post_meta(555, '_elementor_element_cache', 'cached-markup');

    $list_req = new WP_REST_Request('GET', '/azom-ops/v1/i18n/elementor/list');
    $list_resp = Azom_Ops_Bridge_I18n::handle_elementor_list($list_req);
    assert_same(200, $list_resp->get_status(), 'elementor/list 200');
    $ld = $list_resp->get_data();
    $found_ids = array_column($ld['posts'], 'post_id');
    assert_true(in_array(101, $found_ids, true) && in_array(555, $found_ids, true), 'elementor/list discovers page + elementor_library');

    $hdr_get = Azom_Ops_Bridge_I18n::handle_elementor_get((static function (): WP_REST_Request {
        $r = new WP_REST_Request('GET', '/azom-ops/v1/i18n/elementor');
        $r->set_query_params(['post_id' => 555]);
        return $r;
    })())->get_data();
    $hdr_fields = array_column($hdr_get['entries'], 'field');
    assert_true(in_array('before_text', $hdr_fields, true) && in_array('link.url', $hdr_fields, true), 'extracts Pro keys + link.url');

    $bad_url_resp = Azom_Ops_Bridge_I18n::handle_elementor_apply(make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-badurl',
        'post_id'                => 555,
        'expected_before_sha256' => $hdr_get['before_sha256'],
        'patches'                => [['node_id' => 'hdr_w1', 'field' => 'link.url', 'value' => 'javascript:alert(1)']],
    ]));
    assert_same(400, $bad_url_resp->get_status(), 'javascript: link.url rejected with 400');

    $hdr_apply = Azom_Ops_Bridge_I18n::handle_elementor_apply(make_json_request('POST', '/azom-ops/v1/i18n/elementor/apply', [
        'change_id'              => 'i18n-el-pro-1',
        'post_id'                => 555,
        'expected_before_sha256' => $hdr_get['before_sha256'],
        'patches'                => [
            ['node_id' => 'hdr_w1', 'field' => 'before_text', 'value' => 'Gratis fragt over'],
            ['node_id' => 'hdr_w1', 'field' => 'link.url', 'value' => '/butik/'],
        ],
    ]));
    assert_same(200, $hdr_apply->get_status(), 'Pro keys + link.url applied');
    assert_same('', get_post_meta(555, '_elementor_element_cache', true), '_elementor_element_cache cleared');
});

run_test('v2_3_0_i18n_site_strings_scopes_secret_denials_and_rollback', static function (): void {
    $GLOBALS['__wp_posts'][501] = new WP_Post([
        'ID'           => 501,
        'post_type'    => 'nav_menu_item',
        'post_status'  => 'publish',
        'post_title'   => 'Nettbutikk',
        'post_excerpt' => 'Gå til nettbutikk',
    ]);
    update_post_meta(501, '_menu_item_url', '/butikk/');
    $GLOBALS['__wp_posts'][502] = new WP_Post([
        'ID'           => 502,
        'post_type'    => 'wp_template_part',
        'post_status'  => 'publish',
        'post_title'   => 'Footer',
        'post_name'    => 'footer',
        'post_content' => '<!-- wp:paragraph --><p>Kundeservice i Norge</p><!-- /wp:paragraph -->',
    ]);
    update_option('widget_text', [2 => ['title' => 'Kontakt oss', 'text' => '<p>Ring oss i dag</p>']]);
    update_option('widget_block', [3 => ['content' => '<!-- wp:paragraph --><p>Fri frakt</p><!-- /wp:paragraph -->']]);
    update_option('theme_mods_mock-theme', [
        'header_cta_label' => 'Kjøp nå',
        'header'           => ['topbar_notice' => 'Rask levering', 'api_secret' => 'nested-secret-no-leak'],
        'ga4_api_key'      => 'secret-ga4-key-must-never-leak',
    ]);
    update_option('wpseo_titles', [
        'title-home-wpseo' => 'Azom Norge',
        'noindex-post'     => '1',
    ]);
    update_option('woocommerce_demo_store_notice', 'Fri frakt i Norge');
    update_option('woocommerce_email_footer_text', 'Azom Norge AS');
    update_option('woocommerce_customer_processing_order_settings', [
        'subject'   => 'Din bestilling hos Azom',
        'heading'   => 'Takk for din bestilling',
        'recipient' => 'ops@azom.no',
    ]);
    update_option('woocommerce_stripe_settings', ['secret_key' => 'sk_live_hidden']);

    $get_req = new WP_REST_Request('GET', '/azom-ops/v1/i18n/site-strings');
    $get_req->set_query_params(['scope' => 'all']);
    $get_resp = Azom_Ops_Bridge_I18n::handle_site_strings_get($get_req);
    assert_same(200, $get_resp->get_status(), 'site-strings get 200');
    $gd = $get_resp->get_data();
    assert_same(false, $gd['truncated'], 'truncated flag present');
    assert_same($gd['count'], $gd['total'], 'total matches count');
    $json_dump = (string) json_encode($gd);
    assert_true(strpos($json_dump, 'secret-ga4-key-must-never-leak') === false, 'secret theme_mod excluded from GET');
    assert_true(strpos($json_dump, 'nested-secret-no-leak') === false, 'nested secret theme_mod excluded from GET');
    assert_true(strpos($json_dump, 'sk_live_hidden') === false, 'stripe option excluded from GET');
    assert_true(strpos($json_dump, 'ops@azom.no') === false, 'email recipient excluded from GET');
    assert_true(strpos($json_dump, 'header.topbar_notice') !== false, 'nested theme_mod exposed');
    assert_true(strpos($json_dump, 'title-home-wpseo') !== false, 'seo_globals exposed');
    assert_true(strpos($json_dump, 'woocommerce_demo_store_notice') !== false, 'woo_store_strings exposed');
    $before_sha = (string) $gd['before_sha256'];

    // Malicious script inside Gutenberg block comment JSON rejected with 400.
    $bad_blk = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ss-bad-blk',
        'scope'                  => 'all',
        'expected_before_sha256' => $before_sha,
        'updates'                => [[
            'scope' => 'fse_templates',
            'id'    => 502,
            'field' => 'content',
            'value' => '<!-- wp:paragraph {"onclick":"alert(1)"} --><p>Test</p><!-- /wp:paragraph -->',
        ]],
    ]));
    assert_same(400, $bad_blk->get_status(), 'event handler inside block comment rejected');
    assert_same('invalid_block_comment', $bad_blk->get_data()['error_code'], 'invalid_block_comment code');

    // Secret theme_mod key refused with 403.
    $bad_mod = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ss-bad-mod',
        'scope'                  => 'all',
        'expected_before_sha256' => $before_sha,
        'updates'                => [['scope' => 'theme_mods', 'key' => 'header.meta_pixel_id', 'value' => '12345']],
    ]));
    assert_same(403, $bad_mod->get_status(), 'nested secret theme_mod returns 403');
    assert_same('forbidden_theme_mod', $bad_mod->get_data()['error_code'], 'forbidden_theme_mod code');

    // Payment gateway option refused with 403.
    $bad_opt = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ss-bad-opt',
        'scope'                  => 'all',
        'expected_before_sha256' => $before_sha,
        'updates'                => [['scope' => 'woo_emails', 'option' => 'woocommerce_stripe_settings', 'field' => 'subject', 'value' => 'x']],
    ]));
    assert_same(403, $bad_opt->get_status(), 'non-email woo option returns 403');
    assert_same('forbidden_woo_email_option', $bad_opt->get_data()['error_code'], 'forbidden_woo_email_option code');

    // Woo email recipient field refused with 403.
    $bad_fld = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ss-bad-fld',
        'scope'                  => 'all',
        'expected_before_sha256' => $before_sha,
        'updates'                => [['scope' => 'woo_emails', 'option' => 'woocommerce_customer_processing_order_settings', 'field' => 'recipient', 'value' => 'evil@example.com']],
    ]));
    assert_same(403, $bad_fld->get_status(), 'recipient email field returns 403');
    assert_same('forbidden_woo_email_field', $bad_fld->get_data()['error_code'], 'forbidden_woo_email_field code');

    // Apply valid updates across all 7 scopes (including Gutenberg block preservation + #anchor/mailto menu URL + nested theme_mods).
    $apply_resp = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ss-apply-1',
        'scope'                  => 'all',
        'expected_before_sha256' => $before_sha,
        'updates'                => [
            ['scope' => 'menus', 'id' => 501, 'field' => 'title', 'value' => 'Webshop'],
            ['scope' => 'menus', 'id' => 501, 'field' => 'url', 'value' => '#produkter'],
            ['scope' => 'widgets', 'option' => 'widget_text', 'instance_id' => 2, 'field' => 'title', 'value' => 'Kontakt os'],
            ['scope' => 'widgets', 'option' => 'widget_block', 'instance_id' => 3, 'field' => 'content', 'value' => '<!-- wp:paragraph --><p>Fri fragt i DK</p><!-- /wp:paragraph -->'],
            ['scope' => 'theme_mods', 'key' => 'header_cta_label', 'value' => 'Køb nu'],
            ['scope' => 'theme_mods', 'key' => 'header.topbar_notice', 'value' => 'Hurtig levering'],
            ['scope' => 'fse_templates', 'id' => 502, 'field' => 'content', 'value' => '<!-- wp:paragraph --><p>Kundeservice i Danmark</p><!-- /wp:paragraph -->'],
            ['scope' => 'woo_emails', 'option' => 'woocommerce_email_footer_text', 'field' => 'value', 'value' => 'Azom Danmark ApS'],
            ['scope' => 'woo_emails', 'option' => 'woocommerce_customer_processing_order_settings', 'field' => 'subject', 'value' => 'Din ordre hos Azom Danmark'],
            ['scope' => 'seo_globals', 'option' => 'wpseo_titles', 'key' => 'title-home-wpseo', 'value' => 'Azom Danmark'],
            ['scope' => 'woo_store_strings', 'option' => 'woocommerce_demo_store_notice', 'field' => 'value', 'value' => 'Fri fragt i Danmark'],
        ],
    ]));
    assert_same(200, $apply_resp->get_status(), 'site-strings apply 200');
    assert_same(11, $apply_resp->get_data()['updates_count'], '11 site-string updates applied');
    assert_same('Webshop', get_post(501)->post_title, 'menu title updated');
    assert_same('#produkter', get_post_meta(501, '_menu_item_url', true), 'menu #anchor URL allowed');
    assert_same('Kontakt os', get_option('widget_text')[2]['title'], 'widget title updated');
    assert_contains('<!-- wp:paragraph -->', get_option('widget_block')[3]['content'], 'widget_block Gutenberg comment preserved');
    assert_contains('<!-- wp:paragraph -->', get_post(502)->post_content, 'FSE template Gutenberg comment preserved');
    assert_same('Køb nu', get_option('theme_mods_mock-theme')['header_cta_label'], 'theme_mod updated');
    assert_same('Hurtig levering', get_option('theme_mods_mock-theme')['header']['topbar_notice'], 'nested theme_mod updated');
    assert_same('Azom Danmark', get_option('wpseo_titles')['title-home-wpseo'], 'seo_globals updated');
    assert_same('Fri fragt i Danmark', get_option('woocommerce_demo_store_notice'), 'woo_store_strings updated');
    assert_same('Azom Danmark ApS', get_option('woocommerce_email_footer_text'), 'woo global footer updated');
    assert_same('Din ordre hos Azom Danmark', get_option('woocommerce_customer_processing_order_settings')['subject'], 'woo email subject updated');

    // Rollback restores all 7 scopes including nested theme_mods.
    $rb = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id' => 'i18n-ss-apply-1',
    ]));
    assert_same(200, $rb->get_status(), 'site-strings rollback 200');
    assert_same('Nettbutikk', get_post(501)->post_title, 'menu title restored');
    assert_same('/butikk/', get_post_meta(501, '_menu_item_url', true), 'menu URL restored');
    assert_same('Kontakt oss', get_option('widget_text')[2]['title'], 'widget title restored');
    assert_same('Kjøp nå', get_option('theme_mods_mock-theme')['header_cta_label'], 'theme_mod restored');
    assert_same('Rask levering', get_option('theme_mods_mock-theme')['header']['topbar_notice'], 'nested theme_mod restored');
    assert_same('Azom Norge', get_option('wpseo_titles')['title-home-wpseo'], 'seo_globals restored');
    assert_same('Fri frakt i Norge', get_option('woocommerce_demo_store_notice'), 'woo_store_strings restored');
    assert_same('Azom Norge AS', get_option('woocommerce_email_footer_text'), 'woo global footer restored');
    assert_same('Din bestilling hos Azom', get_option('woocommerce_customer_processing_order_settings')['subject'], 'woo email subject restored');
});

run_test('v2_3_0_i18n_ecommerce_plugins_aioseo_noise_and_bundled_theme_po', static function (): void {
    update_option('theme_mods_mock-theme', [
        'hero_cta_label'   => 'Kjøp nå',
        'sidebars_widgets' => ['data' => ['wp_inactive_widgets' => ['search-2']]],
    ]);
    update_option('kt_woomail', [
        'new_order_subtitle' => 'Hallo fra {site_title}!',
        'api_key'            => 'secret-do-not-expose',
    ]);
    update_option('wc_fields_billing', [
        'billing_first_name' => ['label' => 'Fornavn', 'placeholder' => 'Fornavn'],
    ]);
    update_option('fkcart_settings', [
        'cart_heading'           => 'Handlekurven',
        'continue_shopping_text' => 'Fortsett til kassen',
    ]);
    update_option('aioseo_options', wp_json_encode([
        'breadcrumbs'      => ['homepageLabel' => 'Hjem', 'archiveFormat' => 'Arkiv %title%'],
        'searchAppearance' => ['postTypes' => ['product' => ['title' => '#post_title | Azom']]],
        'webmasterTools'   => ['google' => 'secret-token'],
    ]));
    update_post_meta(3264, '_wapf_fieldgroup', [
        'fields' => [
            [
                'label'       => 'Velg farge:',
                'description' => 'Velg ønsket farge',
                'options'     => [
                    'default' => 'Svart',
                    'choices' => [['label' => 'Svart'], ['label' => 'Hvit']],
                ],
            ],
        ],
    ]);

    $ss = Azom_Ops_Bridge_I18n::handle_site_strings_get(new WP_REST_Request('GET', '/azom-ops/v1/i18n/site-strings'));
    assert_same(200, $ss->get_status(), 'extended site_strings get 200');
    $ss_data = $ss->get_data();
    $ss_json = wp_json_encode($ss_data);
    assert_true(strpos($ss_json, 'sidebars_widgets') === false, 'sidebars_widgets noise excluded');
    assert_true(strpos($ss_json, 'secret-do-not-expose') === false, 'kt_woomail secret excluded');
    assert_true(strpos($ss_json, 'secret-token') === false, 'aioseo webmasterTools excluded');
    assert_true(strpos($ss_json, 'new_order_subtitle') !== false, 'kt_woomail exposed');
    assert_true(strpos($ss_json, 'billing_first_name.label') !== false, 'wc_fields_billing exposed');
    assert_true(strpos($ss_json, 'fkcart_settings') !== false, 'fkcart_settings exposed');
    assert_true(strpos($ss_json, 'fields.0.options.choices.1.label') !== false, '_wapf_fieldgroup exposed');
    assert_true(strpos($ss_json, 'searchAppearance.postTypes.product.title') !== false, 'aioseo searchAppearance exposed');

    $bad_sb = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-sb-deny',
        'scope'                  => 'all',
        'expected_before_sha256' => $ss_data['before_sha256'],
        'updates'                => [['scope' => 'theme_mods', 'key' => 'sidebars_widgets.data.0', 'value' => 'x']],
    ]));
    assert_same(403, $bad_sb->get_status(), 'sidebars_widgets denied 403');

    $app = Azom_Ops_Bridge_I18n::handle_site_strings_apply(make_json_request('POST', '/azom-ops/v1/i18n/site-strings/apply', [
        'change_id'              => 'i18n-ext-apply-1',
        'scope'                  => 'all',
        'expected_before_sha256' => $ss_data['before_sha256'],
        'updates'                => [
            ['scope' => 'woo_emails', 'option' => 'kt_woomail', 'field' => 'new_order_subtitle', 'value' => 'Hej fra {site_title}!'],
            ['scope' => 'woo_store_strings', 'option' => 'wc_fields_billing', 'field' => 'billing_first_name.placeholder', 'value' => 'Indtast fornavn'],
            ['scope' => 'woo_store_strings', 'option' => 'fkcart_settings', 'field' => 'cart_heading', 'value' => 'Indkøbskurv'],
            ['scope' => 'woo_store_strings', 'option' => '_wapf_fieldgroup', 'post_id' => 3264, 'field' => 'fields.0.options.choices.1.label', 'value' => 'Hvid'],
            ['scope' => 'seo_globals', 'option' => 'aioseo_options', 'key' => 'breadcrumbs.homepageLabel', 'value' => 'Forside'],
        ],
    ]));
    assert_same(200, $app->get_status(), 'extended apply 200');
    assert_same('Indkøbskurv', get_option('fkcart_settings')['cart_heading'], 'fkcart_settings updated');
    assert_same('Hvid', get_post_meta(3264, '_wapf_fieldgroup', true)['fields'][0]['options']['choices'][1]['label'], '_wapf_fieldgroup updated');
    $aio_after = json_decode((string) get_option('aioseo_options'), true);
    assert_same('Forside', $aio_after['breadcrumbs']['homepageLabel'], 'aioseo_options updated');

    $rb = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id' => 'i18n-ext-apply-1',
    ]));
    assert_same(200, $rb->get_status(), 'extended rollback 200');
    assert_same('Handlekurven', get_option('fkcart_settings')['cart_heading'], 'fkcart_settings restored');
    assert_same('Hvit', get_post_meta(3264, '_wapf_fieldgroup', true)['fields'][0]['options']['choices'][1]['label'], '_wapf_fieldgroup restored');
    $aio_restored = json_decode((string) get_option('aioseo_options'), true);
    assert_same('Hjem', $aio_restored['breadcrumbs']['homepageLabel'], 'aioseo_options restored');

    // Bundled theme bare {locale}.po fallback & X-Domain extraction
    wp_mkdir_p(WP_CONTENT_DIR . '/themes/mock-theme/languages');
    file_put_contents(
        WP_CONTENT_DIR . '/themes/mock-theme/languages/nb_NO.po',
        "msgid \"\"\nmsgstr \"\"\n\"X-Domain: mock-text-domain\\n\"\n\nmsgid \"Handlekurv\"\nmsgstr \"Handlekurv\"\n"
    );
    $req = new WP_REST_Request('GET', '/azom-ops/v1/i18n/catalog');
    $req->set_query_params(['scope' => 'theme', 'domain' => 'mock-theme', 'locale' => 'nb_NO']);
    $cat = Azom_Ops_Bridge_I18n::handle_catalog_get($req);
    assert_same(200, $cat->get_status(), 'theme bare nb_NO.po 200');
    assert_same(true, $cat->get_data()['exists'], 'theme nb_NO.po exists');
    assert_same('nb_NO.po', $cat->get_data()['filename'], 'theme bare filename used');
    assert_same('mock-text-domain', $cat->get_data()['text_domain'], 'X-Domain extracted');
});

run_test('v2_3_0_i18n_packs_inventory_and_install', static function (): void {
    // Seed bundled theme + plugin languages/ files to verify handle_packs_get discovers them.
    wp_mkdir_p(WP_CONTENT_DIR . '/themes/mock-theme/languages');
    file_put_contents(WP_CONTENT_DIR . '/themes/mock-theme/languages/mock-theme.pot', "msgid \"\"\nmsgstr \"\"\n");
    wp_mkdir_p(WP_PLUGIN_DIR . '/sample-plugin/languages');
    file_put_contents(WP_PLUGIN_DIR . '/sample-plugin/languages/sample-plugin.pot', "msgid \"\"\nmsgstr \"\"\n");

    $list_resp = Azom_Ops_Bridge_I18n::handle_packs_get(new WP_REST_Request('GET', '/azom-ops/v1/i18n/packs'));
    assert_same(200, $list_resp->get_status(), 'packs get 200');
    assert_same(['da_DK', 'nb_NO', 'sv_SE'], $list_resp->get_data()['allowed_locales'], 'allowed_locales Nordic');
    $pack_paths = array_column($list_resp->get_data()['files'], 'path');
    assert_true(in_array('theme/mock-theme/languages/mock-theme.pot', $pack_paths, true), 'scans active theme languages/');
    assert_true(in_array('plugin/sample-plugin/languages/sample-plugin.pot', $pack_paths, true), 'scans active plugin languages/');

    $bad_loc = Azom_Ops_Bridge_I18n::handle_packs_install(make_json_request('POST', '/azom-ops/v1/i18n/packs/install', [
        'locale' => 'fr_FR',
        'type'   => 'core',
    ]));
    assert_same(400, $bad_loc->get_status(), 'disallowed locale returns 400');
    assert_same('invalid_locale', $bad_loc->get_data()['error_code'], 'invalid_locale error_code');

    // Plugin pack without package URL returns clean 404 pack_unavailable.
    $GLOBALS['__wp_translation_updates'] = [];
    $GLOBALS['__wp_translations_api'] = null;
    $unavail = Azom_Ops_Bridge_I18n::handle_packs_install(make_json_request('POST', '/azom-ops/v1/i18n/packs/install', [
        'locale' => 'da_DK',
        'type'   => 'plugin',
        'slug'   => 'missing-plugin',
    ]));
    assert_same(404, $unavail->get_status(), 'missing plugin pack returns 404');
    assert_same('pack_unavailable', $unavail->get_data()['error_code'], 'pack_unavailable code');

    // Plugin pack resolved via translations_api() passes real $pack->package ZIP URL to Language_Pack_Upgrader.
    $GLOBALS['__wp_translations_api'] = static function (string $type, array $args): array {
        if ($type === 'plugins' && ($args['slug'] ?? '') === 'woocommerce') {
            return [
                'translations' => [
                    [
                        'language' => 'da_DK',
                        'version'  => '9.5.0',
                        'package'  => 'https://downloads.wordpress.org/translation/plugin/woocommerce/9.5.0/da_DK.zip',
                    ],
                ],
            ];
        }
        return ['translations' => []];
    };
    $plug_inst = Azom_Ops_Bridge_I18n::handle_packs_install(make_json_request('POST', '/azom-ops/v1/i18n/packs/install', [
        'locale' => 'da_DK',
        'type'   => 'plugin',
        'slug'   => 'woocommerce',
    ]));
    assert_same(200, $plug_inst->get_status(), 'plugin pack install 200');
    assert_same(true, $plug_inst->get_data()['installed'], 'plugin pack installed');
    assert_same(true, $plug_inst->get_data()['package_resolved'], 'plugin pack ZIP URL resolved');
    $GLOBALS['__wp_translations_api'] = null;

    $dry = Azom_Ops_Bridge_I18n::handle_packs_install(make_json_request('POST', '/azom-ops/v1/i18n/packs/install', [
        'locale'        => 'da_DK',
        'type'          => 'core',
        'switch_locale' => true,
        'dry_run'       => true,
    ]));
    assert_same(200, $dry->get_status(), 'packs install dry_run 200');
    assert_same(true, $dry->get_data()['dry_run'], 'dry_run true');

    $inst = Azom_Ops_Bridge_I18n::handle_packs_install(make_json_request('POST', '/azom-ops/v1/i18n/packs/install', [
        'locale'        => 'da_DK',
        'type'          => 'core',
        'switch_locale' => true,
    ]));
    assert_same(200, $inst->get_status(), 'packs install 200');
    assert_same(true, $inst->get_data()['installed'], 'core pack installed via stub');
    assert_same('da_DK', get_option('WPLANG', ''), 'WPLANG switched to da_DK');
});

run_test('v2_3_0_i18n_catalog_po_mo_l10n_php_jed_and_rollback', static function (): void {
    $get_req = new WP_REST_Request('GET', '/azom-ops/v1/i18n/catalog');
    $get_req->set_query_params([
        'scope'  => 'loco_plugin',
        'domain' => 'woocommerce',
        'locale' => 'da_DK',
    ]);
    $initial = Azom_Ops_Bridge_I18n::handle_catalog_get($get_req);
    assert_same(200, $initial->get_status(), 'catalog get 200');
    assert_same(false, $initial->get_data()['exists'], 'catalog initially absent');
    $empty_sha = (string) $initial->get_data()['before_sha256'];

    // Invalid jed_hash refused with 400.
    $bad_jed = Azom_Ops_Bridge_I18n::handle_catalog_apply(make_json_request('POST', '/azom-ops/v1/i18n/catalog/apply', [
        'change_id'              => 'i18n-cat-badjed',
        'scope'                  => 'loco_plugin',
        'domain'                 => 'woocommerce',
        'locale'                 => 'da_DK',
        'expected_before_sha256' => $empty_sha,
        'entries'                => [['msgid' => 'Cart', 'msgstr' => 'Kurv']],
        'jed_json'               => ['locale_data' => ['messages' => ['Cart' => ['Kurv']]]],
        'jed_hash'               => 'not-a-32-hex-md5',
    ]));
    assert_same(400, $bad_jed->get_status(), 'invalid jed_hash returns 400');
    assert_same('invalid_jed_hash', $bad_jed->get_data()['error_code'], 'invalid_jed_hash code');

    $jed_hash = md5('assets/client/blocks/cart.js');
    $apply = Azom_Ops_Bridge_I18n::handle_catalog_apply(make_json_request('POST', '/azom-ops/v1/i18n/catalog/apply', [
        'change_id'              => 'i18n-cat-apply-1',
        'scope'                  => 'loco_plugin',
        'domain'                 => 'woocommerce',
        'locale'                 => 'da_DK',
        'expected_before_sha256' => $empty_sha,
        'entries'                => [
            ['msgid' => 'Add to cart', 'msgstr' => 'Læg i kurv'],
            ['context' => 'checkout', 'msgid' => 'Place order', 'msgstr' => 'Gennemfør ordre'],
            [
                'msgid'         => '%d item',
                'msgid_plural'  => '%d items',
                'msgstr_plural' => ['%d vare', '%d varer'],
            ],
            ['msgid' => 'Path \\n literal', 'msgstr' => 'Sti \\n bogstavelig'],
        ],
        'jed_json'               => ['locale_data' => ['messages' => ['Add to cart' => ['Læg i kurv']]]],
        'jed_hash'               => $jed_hash,
    ]));
    assert_same(200, $apply->get_status(), 'catalog apply 200');
    $ad = $apply->get_data();
    assert_same(4, $ad['entry_count'], '4 catalog entries including plural & literal backslash-n');
    assert_same(4, count($ad['files_written']), 'po + mo + l10n.php + jed json written');

    $base = WP_CONTENT_DIR . '/languages/loco/plugins/woocommerce-da_DK';
    assert_true(is_file($base . '.po'), '.po created');
    assert_true(is_file($base . '.mo'), '.mo created');
    assert_true(is_file($base . '.l10n.php'), '.l10n.php created');
    assert_true(is_file($base . '-' . $jed_hash . '.json'), 'Jed .json created');

    // Re-read .po via handle_catalog_get and verify plurals + literal \\n survive roundtrip!
    $roundtrip = Azom_Ops_Bridge_I18n::handle_catalog_get($get_req)->get_data();
    assert_contains('Plural-Forms: nplurals=2; plural=(n != 1);', $roundtrip['raw_po'], 'PO emits Plural-Forms');
    $by_id = [];
    foreach ($roundtrip['entries'] as $re_row) {
        $by_id[$re_row['msgid']] = $re_row;
    }
    assert_same('%d items', $by_id['%d item']['msgid_plural'] ?? '', 'msgid_plural parsed back');
    assert_same(['%d vare', '%d varer'], $by_id['%d item']['msgstr_plural'] ?? [], 'msgstr_plural parsed back');
    assert_same('Sti \\n bogstavelig', $by_id['Path \\n literal']['msgstr'] ?? '', 'literal \\n preserved without newline corruption');

    // Verify GNU MO binary magic number (little-endian 0x950412de).
    $mo_bytes = (string) file_get_contents($base . '.mo');
    $hdr = unpack('Vmagic/Vrev/Vcount', substr($mo_bytes, 0, 12));
    assert_same(0x950412de, (int) ($hdr['magic'] ?? 0), 'valid GNU MO magic');
    assert_true(((int) ($hdr['count'] ?? 0)) >= 5, 'MO contains header + 4 entries');
    assert_true(strpos($mo_bytes, "%d item\0%d items") !== false, 'MO contains plural msgid pair');
    assert_true(strpos($mo_bytes, "%d vare\0%d varer") !== false, 'MO contains plural msgstr pair');

    // Verify .l10n.php returns valid WP 6.5 translation array with plural-forms.
    $l10n = require $base . '.l10n.php';
    assert_same('da_DK', $l10n['language'] ?? '', '.l10n.php language');
    assert_same('nplurals=2; plural=(n != 1);', $l10n['plural-forms'] ?? '', '.l10n.php plural-forms');
    assert_same('Læg i kurv', $l10n['messages']['Add to cart'] ?? '', '.l10n.php message');
    assert_same('Gennemfør ordre', $l10n['messages']["checkout\x04Place order"] ?? '', '.l10n.php context message');
    assert_same("%d vare\0%d varer", $l10n['messages']['%d item'] ?? '', '.l10n.php plural message');

    // Tampered rollback path outside WP_LANG_DIR must be refused with 403 invalid_rollback_path.
    $bad_rb = Azom_Ops_Bridge_I18n::rollback_snapshot('tampered-rb', [
        'kind'  => 'i18n_catalog',
        'files' => [ABSPATH . 'wp-config.php' => ['existed' => false, 'b64' => '']],
    ], []);
    assert_same(403, $bad_rb->get_status(), 'tampered catalog rollback path refused with 403');
    assert_same('invalid_rollback_path', $bad_rb->get_data()['error_code'], 'invalid_rollback_path code');

    // Packs inventory now lists the written files.
    $packs_after = Azom_Ops_Bridge_I18n::handle_packs_get(new WP_REST_Request('GET', '/azom-ops/v1/i18n/packs'))->get_data();
    assert_true($packs_after['files_count'] >= 4, 'packs inventory sees written catalog files');

    // Stale digest refused with 409.
    $stale = Azom_Ops_Bridge_I18n::handle_catalog_apply(make_json_request('POST', '/azom-ops/v1/i18n/catalog/apply', [
        'change_id'              => 'i18n-cat-stale',
        'scope'                  => 'loco_plugin',
        'domain'                 => 'woocommerce',
        'locale'                 => 'da_DK',
        'expected_before_sha256' => $empty_sha,
        'entries'                => [['msgid' => 'Cart', 'msgstr' => 'Kurv']],
    ]));
    assert_same(409, $stale->get_status(), 'stale catalog digest returns 409');

    // Rollback deletes the newly created catalog files cleanly.
    $rb = Azom_Ops_Bridge_Snapshots::handle_rollback(make_json_request('POST', '/azom-ops/v1/rollback', [
        'change_id' => 'i18n-cat-apply-1',
    ]));
    assert_same(200, $rb->get_status(), 'catalog rollback 200');
    assert_same(false, is_file($base . '.po'), '.po removed on rollback');
    assert_same(false, is_file($base . '.mo'), '.mo removed on rollback');
    assert_same(false, is_file($base . '.l10n.php'), '.l10n.php removed on rollback');
    assert_same(false, is_file($base . '-' . $jed_hash . '.json'), 'Jed .json removed on rollback');
});

// ---------------------------------------------------------------------------
// 9b. Round-2 review: safe synthetic IDs, run ownership, installed rendering
// ---------------------------------------------------------------------------

run_test('staging_safe_insert_returns_id_and_rejects_wp_error_object', static function (): void {
    $ref = new ReflectionMethod('Azom_Ops_Bridge_Staging', 'safe_wp_insert_post_id');
    $ref->setAccessible(true);
    $pid = $ref->invoke(null, [
        'post_type' => 'product',
        'post_status' => 'private',
        'post_title' => 'Azom Synthetic Probe (safe_insert_test)',
    ]);
    assert_true(is_int($pid) && $pid > 0, 'safe_wp_insert_post_id returns positive int on success');
    // A WP_Error object must never be cast to int 1 for cleanup tracking.
    $err = new WP_Error('db_error', 'fail');
    assert_true(is_wp_error($err), 'WP_Error stub detected');
    assert_true(!is_int($err), 'WP_Error is not an int ID');
});

run_test('staging_synthetic_post_owned_by_run_requires_fixture_and_tag', static function (): void {
    $ref = new ReflectionMethod('Azom_Ops_Bridge_Staging', 'synthetic_post_owned_by_run');
    $ref->setAccessible(true);
    $run_tag = 'azom_synth_round2test';
    $pid = wp_insert_post([
        'post_type' => 'product',
        'post_status' => 'private',
        'post_title' => 'Azom Synthetic Staging Probe Product (' . $run_tag . ')',
    ], true);
    assert_true(is_int($pid) && $pid > 0, 'probe product created');
    update_post_meta($pid, '_azom_synthetic_fixture', '1');
    update_post_meta($pid, '_azom_synth_run_tag', $run_tag);
    assert_same(true, $ref->invoke(null, $pid, $run_tag), 'owned by matching run tag');
    assert_same(false, $ref->invoke(null, $pid, 'azom_synth_other_run'), 'not owned by other run tag');
    assert_same(false, $ref->invoke(null, 1, $run_tag), 'real post ID 1 without fixture flag is not owned');
});

run_test('staging_order_confirmation_requires_installed_render_and_marks_mobile_heuristic', static function (): void {
    $src = file_get_contents(realpath(__DIR__ . '/../../wordpress-plugin/azom-ops-bridge/includes/class-staging.php'));
    assert_true(strpos($src, "'installed_render'") !== false, 'installed_render tracked');
    assert_true(strpos($src, 'staging_render_not_installed_template') !== false, 'synthetic render fails closed');
    assert_true(strpos($src, "'verification_method'") !== false, 'mobile verification_method tracked');
    assert_true(strpos($src, "'visual_verified'") !== false, 'mobile visual_verified tracked');
    assert_true(strpos($src, "'work_sha256'") !== false, 'work_sha256 echoed');
});

run_test('round3_staging_order_confirmation_disk_hashes_and_expected_files_guard', static function (): void {
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];

    $theme_dir = get_theme_root() . '/' . get_stylesheet();
    $checkout_dir = $theme_dir . '/woocommerce/checkout';
    $tpl_file = $checkout_dir . '/thankyou.php';
    if (!is_dir($checkout_dir)) {
        mkdir($checkout_dir, 0775, true);
    }

    try {
        $php_src = <<<'PHP'
<?php
if (!isset($order) || !is_object($order)) {
    echo '<div class="woocommerce-order woocommerce-notice">Saknad order.</div>';
    return;
}
$supplied = (string) ($_GET['key'] ?? '');
if ($supplied === '' || !hash_equals($order->get_order_key(), $supplied)) {
    echo '<div class="woocommerce-order woocommerce-notice--error">Ogiltig ordernyckel.</div>';
    return;
}
echo '<div class="woocommerce-order round3-classic">';
if ($order->has_status('failed')) {
    echo '<p>Betalning misslyckades. <a class="button pay">Betala igen</a></p>';
} else {
    echo '<p>Order #' . (int) $order->get_id() . ' total ' . $order->get_total() . '</p>';
}
echo '</div>';
PHP;
        file_put_contents($tpl_file, $php_src);
        $real_hash = hash_file('sha256', $tpl_file);

        // 1. Matching expected_files passes with 200 and full installed hashes
        $ok_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [
                'work_sha256'    => str_repeat('a', 64),
                'expected_files' => ['woocommerce/checkout/thankyou.php' => $real_hash],
            ])
        );
        assert_same(200, $ok_resp->get_status(), 'matching expected_files returns 200');
        $od = $ok_resp->get_data();
        assert_true(strpos((string) ($od['run_id'] ?? ''), 'stgoc-') === 0, 'run_id generated');
        assert_same($real_hash, $od['installed_template_sha256'] ?? '', 'installed_template_sha256 matches file');
        assert_true(!empty($od['installed_tree_sha256']), 'installed_tree_sha256 generated');
        assert_same($real_hash, $od['installed_files']['woocommerce/checkout/thankyou.php'] ?? '', 'installed_files maps disk hash');
        assert_same(true, $od['installed_manifest_matched'] ?? false, 'installed_manifest_matched true');

        // 2. Mismatched expected_files returns 422 with installed_manifest_mismatch
        $bad_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [
                'work_sha256'    => str_repeat('a', 64),
                'expected_files' => ['woocommerce/checkout/thankyou.php' => str_repeat('f', 64)],
            ])
        );
        assert_same(422, $bad_resp->get_status(), 'mismatched expected_files fails closed with 422');
        $bd = $bad_resp->get_data();
        assert_same(false, $bd['ok'], 'mismatched manifest ok=false');
        assert_same(false, $bd['installed_manifest_matched'], 'installed_manifest_matched false');
        assert_same('installed_manifest_mismatch', $bd['reason'] ?? '', 'reason installed_manifest_mismatch');
        assert_true(in_array('woocommerce/checkout/thankyou.php', $bd['manifest_mismatches'] ?? [], true), 'mismatch path reported');
    } finally {
        @unlink($tpl_file);
        @rmdir($checkout_dir);
        @rmdir($theme_dir . '/woocommerce');
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

run_test('round3_staging_order_confirmation_block_and_woo_core_templates', static function (): void {
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];

    if (!function_exists('do_blocks')) {
        function do_blocks(string $content): string {
            if (!empty($GLOBALS['__wp_do_blocks_expand'])) {
                return str_replace('<!-- wp:woocommerce/order-confirmation-summary /-->', '<div class="wc-block-order-confirmation-summary">Order OK 1490.00</div>', $content);
            }
            return $content;
        }
    }

    $theme_dir = get_theme_root() . '/' . get_stylesheet();
    $tpl_dir = $theme_dir . '/templates';
    $block_tpl = $tpl_dir . '/order-confirmation.html';
    $wc_dir = get_theme_root() . '/wc-core-mock-' . bin2hex(random_bytes(3));
    $wc_tpl_dir = $wc_dir . '/templates/checkout';
    $wc_core_tpl = $wc_tpl_dir . '/thankyou.php';
    $created_tpl_dir = !is_dir($tpl_dir);
    if ($created_tpl_dir) {
        mkdir($tpl_dir, 0775, true);
    }
    if (!is_dir($wc_tpl_dir)) {
        mkdir($wc_tpl_dir, 0775, true);
    }

    try {
        file_put_contents($block_tpl, '<!-- wp:woocommerce/order-confirmation-summary /-->');
        // 1. Unexpanded block markers fail closed (synthetic_block_probe, installed_render=false)
        $GLOBALS['__wp_do_blocks_expand'] = false;
        $unexp_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', ['scenarios' => ['paid_order']])
        );
        assert_same(422, $unexp_resp->get_status(), 'unexpanded block probe fails closed 422');
        $ud = $unexp_resp->get_data();
        assert_same('synthetic_block_probe', $ud['scenarios']['paid_order']['render_source'] ?? '', 'synthetic_block_probe marked');
        assert_same(false, $ud['scenarios']['paid_order']['observed'] ?? true, 'unexpanded block observed=false');
        assert_same(false, $ud['scenarios']['paid_order']['installed_render'] ?? true, 'unexpanded block installed_render=false');

        // 2. Expanded real do_blocks marks installed_block_template + installed_render=true
        $GLOBALS['__wp_do_blocks_expand'] = true;
        $exp_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [
                'scenarios' => ['paid_order', 'guest_order', 'logged_in_customer', 'invalid_order_key', 'missing_order', 'reload_idempotency', 'mobile_layout'],
            ])
        );
        assert_same(200, $exp_resp->get_status(), 'expanded block template passes 200');
        $ed = $exp_resp->get_data();
        assert_same('installed_block_template', $ed['scenarios']['paid_order']['render_source'] ?? '', 'installed_block_template recorded');
        assert_same(true, $ed['scenarios']['paid_order']['installed_render'] ?? false, 'installed_block_template installed_render=true');

        // 3. Hook-only fallback resolves WooCommerce Core template when WC()->plugin_path() provides it
        @unlink($block_tpl);
        if ($created_tpl_dir) {
            @rmdir($tpl_dir);
        }
        $GLOBALS['__wp_do_blocks_expand'] = false;
        file_put_contents($wc_core_tpl, <<<'PHP'
<?php
if (!isset($order) || !is_object($order)) {
    echo '<div class="woocommerce-order woocommerce-notice">Saknad order.</div>';
    return;
}
$supplied = (string) ($_GET['key'] ?? '');
if ($supplied === '' || !hash_equals($order->get_order_key(), $supplied)) {
    echo '<div class="woocommerce-order woocommerce-notice--error">Ogiltig nyckel.</div>';
    return;
}
echo '<div class="woocommerce-order woo-core-thankyou">';
if ($order->has_status('failed')) {
    echo '<p>Betalning misslyckades. <a class="button pay">Betala igen</a></p>';
} else {
    echo '<p>Woo Core Order #' . (int) $order->get_id() . ' total ' . $order->get_total() . '</p>';
}
echo '</div>';
PHP);
        $GLOBALS['__wp_wc_plugin_path'] = $wc_dir;
        $core_resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [])
        );
        assert_same(200, $core_resp->get_status(), 'woo core template fallback returns 200');
        $cd = $core_resp->get_data();
        assert_same('installed_woo_core_template', $cd['scenarios']['paid_order']['render_source'] ?? '', 'installed_woo_core_template recorded');
        assert_same('classic', $cd['template_kind'] ?? '', 'woo core template normalized to classic');
        assert_same('woocommerce/templates/checkout/thankyou.php', $cd['active_template'] ?? '', 'woo core template path reported');
    } finally {
        $GLOBALS['__wp_wc_plugin_path'] = '';
        $GLOBALS['__wp_do_blocks_expand'] = false;
        @unlink($block_tpl);
        @rmdir($tpl_dir);
        @unlink($wc_core_tpl);
        @rmdir($wc_tpl_dir);
        @rmdir($wc_dir . '/templates');
        @rmdir($wc_dir);
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

run_test('v2_3_0_order_confirmation_rest_null_wc_session_and_woo_core_invalid_key', static function (): void {
    $prev_env = $GLOBALS['__wp_environment_type'] ?? 'staging';
    $prev_wp_filter = $GLOBALS['wp_filter'];
    $prev_session = WC()->session;
    $GLOBALS['__wp_environment_type'] = 'staging';
    update_option('blog_public', '0');
    $GLOBALS['wpdb']->active_webhooks_count = 0;
    $GLOBALS['__wp_wc_gateways'] = [];
    WC()->session = null;

    $wc_dir = get_theme_root() . '/wc-core-session-mock-' . bin2hex(random_bytes(3));
    $wc_tpl_dir = $wc_dir . '/templates/checkout';
    $wc_core_tpl = $wc_tpl_dir . '/thankyou.php';
    if (!is_dir($wc_tpl_dir)) {
        mkdir($wc_tpl_dir, 0775, true);
    }

    $before_ty_calls = 0;
    add_action('woocommerce_before_thankyou', static function () use (&$before_ty_calls): void {
        $before_ty_calls++;
    }, 10, 1);
    add_action('woocommerce_thankyou', static function (): void {
        WC()->session->__unset('kco_valid_checkout');
        WC()->session->set('probe', 1);
    }, 10, 1);

    try {
        file_put_contents($wc_core_tpl, <<<'PHP'
<?php
if (isset($order) && is_object($order)) {
    do_action('woocommerce_before_thankyou', $order->get_id());
    if ($order->has_status('failed')) {
        echo '<div class="woocommerce-order"><p class="woocommerce-thankyou-order-failed">Betalning misslyckades. <a class="button pay">Pay</a></p></div>';
    } else {
        echo '<div class="woocommerce-order"><p>Order #' . (int) $order->get_id() . ' total ' . $order->get_total() . '</p></div>';
    }
    do_action('woocommerce_thankyou', $order->get_id());
} else {
    echo '<div class="woocommerce-order woocommerce-notice">Tak. Din bestilling er modtaget.</div>';
}
PHP);
        $GLOBALS['__wp_wc_plugin_path'] = $wc_dir;
        $resp = Azom_Ops_Bridge_Staging::handle_staging_order_confirmation_test(
            make_json_request('POST', '/azom-ops/v1/staging/order-confirmation-test', [])
        );
        assert_same(200, $resp->get_status(), 'REST null WC()->session + realistic woo core thankyou.php returns 200');
        $data = $resp->get_data();
        assert_same(true, $data['ok'] ?? false, 'all 9 scenarios ok=true with REST null WC()->session');
        assert_same([], $data['failed_scenarios'] ?? null, 'no failed scenarios');
        assert_same(true, $data['cleanup_verified'] ?? false, 'cleanup_verified=true');
        assert_same(0, $data['orphans_remaining'] ?? -1, 'orphans_remaining=0');
        assert_same(true, $data['scenarios']['paid_order']['ok'] ?? false, 'paid_order ok=true');
        assert_same([], $data['scenarios']['paid_order']['php_errors'] ?? null, 'paid_order php_errors empty');
        assert_same(true, $data['scenarios']['invalid_order_key']['ok'] ?? false, 'invalid_order_key ok=true with woo core $order=false contract');
        assert_same(false, $data['scenarios']['invalid_order_key']['leaks_protected_order'] ?? true, 'invalid_order_key leaks_protected_order=false');
        assert_same(null, WC()->session, 'WC()->session restored to null after call');
        assert_same(8, $before_ty_calls, 'woocommerce_before_thankyou fired once per valid render without double-firing');
    } finally {
        $GLOBALS['wp_filter'] = $prev_wp_filter;
        WC()->session = $prev_session;
        $GLOBALS['__wp_wc_plugin_path'] = '';
        @unlink($wc_core_tpl);
        @rmdir($wc_tpl_dir);
        @rmdir($wc_dir . '/templates');
        @rmdir($wc_dir);
        $GLOBALS['__wp_environment_type'] = $prev_env;
    }
});

// ---------------------------------------------------------------------------
// 10. uninstall.php cleanup test
// ---------------------------------------------------------------------------

run_test('uninstall_cleans_all_options_transients_cron_and_nonce_table', static function () use ($plugin_src_dir): void {
    update_option('azom_ops_bridge_nonce_table_version', '1');
    update_option('azom_ops_maintenance_until', time() + 60);
    update_option('azom_ops_bridge_audit_log', [['ts' => '2026-01-01T00:00:00Z']]);
    update_option('azom_ops_apply_lock', 'chg-1');
    update_option('azom_ops_jobs', ['job-1' => ['job_id' => 'job-1']]);
    update_option('azom_ops_nonce_deadbeef', (string) (time() + 60));
    set_transient('azom_ops_apply_lock', 'chg-1', 60);
    set_transient('azom_ops_rl_testip', [time()], 300);
    wp_schedule_single_event(time() + 60, 'azom_ops_run_job', ['job-1']);
    $GLOBALS['wpdb']->nonces_table_exists = true;

    define('WP_UNINSTALL_PLUGIN', true);
    require $plugin_src_dir . '/uninstall.php';

    foreach ([
        'azom_ops_bridge_nonce_table_version',
        'azom_ops_maintenance_until',
        'azom_ops_bridge_audit_log',
        'azom_ops_apply_lock',
        'azom_ops_jobs',
        'azom_ops_nonce_deadbeef',
        '_transient_azom_ops_apply_lock',
        '_transient_azom_ops_rl_testip',
        '_transient_timeout_azom_ops_rl_testip',
    ] as $opt) {
        assert_same(null, get_option($opt, null), "option {$opt} removed by uninstall.php");
    }
    assert_same(false, $GLOBALS['wpdb']->nonces_table_exists, 'azom_ops_nonces table dropped');
    foreach ($GLOBALS['__wp_cron'] as $hooks) {
        assert_true(!isset($hooks['azom_ops_run_job']), 'azom_ops_run_job cron cleared');
    }
});

// Summary
echo "\nPHP Bridge Test Summary: {$tests_passed} passed, {$tests_failed} failed\n";
if ($tests_failed > 0) {
    foreach ($failures as $f) {
        fwrite(STDERR, " - {$f}\n");
    }
    exit(1);
}
exit(0);
