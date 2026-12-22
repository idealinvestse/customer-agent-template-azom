<?php
declare(strict_types=1);

/** Standalone CLI regression tests with an in-memory WordPress/WooCommerce store. */
use Azom\Mekede\Woo;
use Azom\Mekede\Editor;
use Azom\Mekede\Studio;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__ . '/');
define('DB_NAME', 'synthetic');
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Store.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/AI.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Settings.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Woo.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Editor.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Studio.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Source.php';

function ensure(bool $condition, string $reason): void
{
    if (!$condition) {
        throw new LogicException($reason);
    }
}

function denied(callable $fn, string $needle): void
{
    try {
        $fn();
    } catch (RuntimeException $error) {
        ensure(str_contains($error->getMessage(), $needle), "Unexpected refusal. {$error->getMessage()}");
        return;
    }
    throw new LogicException("Expected refusal for $needle");
}

$wpdb = new class {
    public string $prefix = 'test_';
    public bool $busy = false;
    public bool $failCommit = false;
    public int $transactionalTables = 6;
    public ?Closure $beforeTransaction = null;
    public array $rowLocks = [];
    public array $itemChanges = [];
    public function update(string $table, array $values, array $where): int
    {
        ensure($table === 'test_azmk_items' && isset($where['revision']), 'Versioned studio edit');
        $this->itemChanges = $values;
        return 1;
    }
    public function insert(string $table, array $values): void
    {
        ensure($table === 'test_azmk_events' && $values['event'] === 'edit', 'Record manual edits');
    }
    private array $backup = [];
    public function __get(string $name): string { return $this->prefix . $name; }
    public function prepare(string $sql, ...$args): string { return sprintf($sql, ...$args); }
    public function get_var(string $sql): int
    {
        if (str_contains($sql, 'information_schema.TABLES')) {
            return $this->transactionalTables;
        }
        if (preg_match('/WHERE ID=(\d+) .*FOR UPDATE/', $sql, $m)) {
            return (int) $m[1];
        }
        if (str_contains($sql, 'GET_LOCK') && $this->busy) {
            return 0;
        }
        $this->busy = str_contains($sql, 'GET_LOCK');
        return 1;
    }
    public function query(string $sql): bool
    {
        global $meta, $products, $options;
        if ($sql === 'START TRANSACTION') {
            if ($this->beforeTransaction) {
                ($this->beforeTransaction)();
                $this->beforeTransaction = null;
            }
            $this->backup = [$meta, $products, $options];
            $this->rowLocks = [];
            return true;
        }
        if (str_starts_with($sql, 'SELECT ') && str_ends_with($sql, 'FOR UPDATE')) {
            $this->rowLocks[] = $sql;
            return true;
        }
        if ($sql === 'COMMIT' && $this->failCommit) {
            return false;
        }
        if ($sql === 'ROLLBACK') {
            [$meta, $products, $options] = $this->backup;
        }
        $this->backup = [];
        return true;
    }
};
$options = ['woocommerce_currency' => 'DKK'];
$products = $hooks = $meta = [];
$images = [10, 11, 12, 13];
$caps = ['manage_woocommerce' => true, 'publish_products' => true, 'edit_post' => true];
$queriedId = 0;
$_SERVER['REQUEST_METHOD'] = 'POST';

function add_action($name, $function, $priority = 10, $argc = 1): void { add_filter($name, $function, $priority, $argc); }
function add_filter($name, $function, $priority = 10, $argc = 1): void { $GLOBALS['hooks'][$name][] = $function; }
function remove_filter($name, $function, $priority = 10): void
{
    $i = array_search($function, $GLOBALS['hooks'][$name], true);
    unset($GLOBALS['hooks'][$name][$i]);
}
function apply_filters(string $name, $value, ...$args)
{
    foreach ($GLOBALS['hooks'][$name] ?? [] as $function) {
        $value = $function($value, ...$args);
    }
    return $value;
}
function do_action(string $name, ...$args): void
{
    foreach ($GLOBALS['hooks'][$name] ?? [] as $function) {
        $function(...$args);
    }
}
function get_option(string $key, mixed $default = false): mixed { return $GLOBALS['options'][$key] ?? $default; }
function update_option(string $key, $value): void { $GLOBALS['options'][$key] = $value; }
function add_option(string $key, $value): bool
{
    if (isset($GLOBALS['options'][$key])) {
        return false;
    }
    update_option($key, $value);
    return true;
}
function current_user_can(string $cap): bool { return $GLOBALS['caps'][$cap] ?? false; }
function sanitize_text_field(string $value): string { return trim(strip_tags($value)); }
function sanitize_textarea_field(string $value): string { return trim(strip_tags($value)); }
function sanitize_key(string $value): string { return $value; }
function get_current_user_id(): int { return 7; }
function sanitize_title(string $value): string { return strtolower(str_replace(' ', '-', $value)); }
function wp_unique_post_slug(string $value): string { return $value; }
function wp_strip_all_tags(string $value): string { return strip_tags($value); }
function wp_json_encode(mixed $value): string { return json_encode($value, JSON_THROW_ON_ERROR); }
function esc_html(string $value): string { return htmlspecialchars($value, ENT_QUOTES, 'UTF-8'); }
function esc_attr(string $value): string { return esc_html($value); }
function esc_url_raw(string $value): string { return $value; }
function get_queried_object_id(): int { return $GLOBALS['queriedId']; }
function is_singular(string $type): bool { return $type === 'product' && get_queried_object_id() > 0; }
function get_post_meta(int $id, string $key): mixed { return $GLOBALS['meta'][$id][$key] ?? ''; }
function update_post_meta(int $id, string $key, mixed $value): void { $GLOBALS['meta'][$id][$key] = $value; }
function wp_cache_delete(mixed $id, string $group): void {}
function clean_post_cache(int $id): void {}
function metadata_exists(string $type, int $id, string $key): bool { return isset($GLOBALS['meta'][$id][$key]); }
function get_post_stati(): array { return ['draft' => 'draft', 'publish' => 'publish', 'trash' => 'trash']; }
function get_post_type(int $id): string { return isset($GLOBALS['products'][$id]) ? 'product' : 'attachment'; }
function get_post_status(int $id): string { return $GLOBALS['products'][$id]->data['status'] ?? 'inherit'; }
function wp_attachment_is_image(int $id): bool { return in_array($id, $GLOBALS['images'], true); }
function wp_get_attachment_url(int $id): string { return "https://example.test/$id.jpg"; }
function wp_get_upload_dir(): array { return ['basedir' => __DIR__]; }
function get_attached_file(int $id): string { return __FILE__; }
class WP_Term {}
class WP_Post
{
    public string $post_type = 'product';
    public function __construct(public int $ID) {}
}
function get_term(int $id, string $type): ?WP_Term { return in_array($id, [8, 9], true) && $type === 'product_cat' ? new WP_Term() : null; }
function get_posts(array $query): array
{
    $result = [];
    foreach ($GLOBALS['products'] as $id => $product) {
        if (!in_array(get_post_status($id), $query['post_status'], true)) {
            continue;
        }
        if (isset($query['title']) ? $query['title'] === $product->get_name()
            : get_post_meta($id, $query['meta_key']) === $query['meta_value']) {
            $result[] = $id;
        }
    }
    return $result;
}
function wp_update_post(array $post): int
{
    $id = $post['ID'];
    $data = apply_filters('wp_insert_post_data', $post + ['post_type' => 'product'], $post);
    $before = get_post_status($id);
    $GLOBALS['products'][$id]->data['status'] = $data['post_status'];
    do_action('transition_post_status', $data['post_status'], $before, new WP_Post($id));
    return $id;
}
function wp_publish_post(int $id): void
{
    $sql = "UPDATE `test_posts` SET `post_status` = 'publish' WHERE `ID` = $id";
    if (apply_filters('query', $sql)) {
        $GLOBALS['products'][$id]->set_status('publish');
    }
    // Core continues even if the statement returns false.
    do_action('transition_post_status', 'publish', 'draft', new WP_Post($id));
    do_action('publish_product', $id);
}
function wc_get_product(int $id): ?WC_Product
{
    return isset($GLOBALS['products'][$id]) ? clone $GLOBALS['products'][$id] : null;
}
function wc_get_product_id_by_sku(string $sku): int
{
    foreach ($GLOBALS['products'] as $id => $product) {
        if ($product->get_sku() === $sku) {
            return $id;
        }
    }
    return 0;
}
class FakeProps
{
    public array $data = [];
    public function get_data(): array { return $this->data; }
    public function __call(string $name, array $args): mixed
    {
        $key = substr($name, 4);
        if (str_starts_with($name, 'set_')) {
            $this->data[$key] = $args[0];
            return null;
        }
        ensure(str_starts_with($name, 'get_'), "Missing method $name");
        return $this->data[$key] ?? '';
    }
}
class WC_Product_Attribute extends FakeProps {}
class WC_Product extends FakeProps
{
    public array $data = ['id' => 0, 'category_ids' => [], 'gallery_image_ids' => [], 'image_id' => 0];
    private array $pending = [];
    public function is_type(string $type): bool { return $type === 'simple'; }
    public function get_meta(string $key): string { return $this->pending[$key] ?? get_post_meta($this->get_id(), $key); }
    public function update_meta_data(string $key, $value): void { $this->pending[$key] = $value; }
    public function save(): int
    {
        global $meta, $products;
        do_action('woocommerce_before_product_object_save', $this);
        if ($this->get_manage_stock()) {
            $this->set_stock_status($this->get_stock_quantity() > 0 ? 'instock' : 'outofstock');
        }
        if (!$this->get_id()) {
            $this->set_id(100 + count($products));
            $data = apply_filters('woocommerce_new_product_data', [
                'post_name' => $this->get_slug(), 'post_type' => 'product', 'post_status' => $this->get_status(),
            ]);
            $meta[$this->get_id()] = $data['meta_input'] ?? [];
        }
        $id = $this->get_id();
        $meta[$id] = $this->pending + ($meta[$id] ?? []);
        $this->pending = [];
        $products[$id] = clone $this;
        wp_update_post(['ID' => $id, 'post_status' => $this->get_status()]);
        do_action('woocommerce_after_product_object_save', $this);
        return $id;
    }
}
class WC_Product_Simple extends WC_Product {}

Woo::hooks();
$source = [
    'external_id' => '3776', 'url' => 'https://example.test/3776.html', 'kind' => 'player',
    'brand' => 'Volvo', 'model' => 'XC60', 'years' => '2008-2015',
    'specs' => ['Skærmstørrelse' => '10,1″', 'RAM' => '4 GB', 'Price' => '399 USD', 'Mål' => 'http://example.test'],
    'price' => '399', 'stock' => 135,
];
$copy = [
    'title' => 'Bilradio til Volvo XC60', 'short' => 'Ny skærm i din bil',
    'description' => "Brug bilens skærm.\n\n[bad_shortcode] <img src=x onerror=alert(1)>",
    'seo_title' => 'Bilradio til Volvo | Azom', 'seo_description' => 'Se skærm og specifikationer.',
    'azom_model' => 'AZ-X', 'brand_category_id' => 9, 'source_hash' => hash('sha256', 'mock'),
];
$wpdb->busy = true;
denied(fn() => Woo::draft($source, $copy, []), 'annat jobb');
$wpdb->busy = false;
denied(fn() => Woo::draft($source, $copy, [99]), 'bild');
denied(fn() => Woo::draft($source, $copy, ['11invalid']), 'bild');
denied(fn() => Woo::draft($source, ['brand_category_id' => 12] + $copy, [11]), 'kategori');
denied(fn() => Woo::draft($source, $copy, [11], 12), 'kategori');
$id = Woo::draft($source, $copy, [10, 11, 12, 11], 8);
$snapshot = static fn() => Woo::inspect($id, '3776');
$s = $snapshot();
ensure(Woo::find('3776') === $id && $s['status'] === 'draft' && $s['visibility'] === 'hidden', 'Hidden draft');
ensure($s['price'] === '' && $s['stock'] === null && $s['stock_status'] === 'outofstock', 'Unknown stock and price');
ensure(count($s['blockers']) >= 2 && $s['gallery_ids'] === [11, 12] && $s['category_ids'] === [8, 9], 'Gallery/category');
ensure(str_contains($s['description'], "Passer til</h2>\n<p>Volvo XC60 2008-2015") && str_contains($s['description'], '10,1″'), 'Danish vehicle and specs');
ensure(!preg_match('/399 USD|http|<img|\[bad_shortcode\]/', $s['description']), 'No price, links, shortcodes or vendor markup');
ensure(count($products[$id]->get_attributes()) === 6, 'Structured local attributes');
denied(fn() => Woo::inspect($id, '3777'), 'Kopplingen');
denied(fn() => Woo::draft(['external_id' => '3777'] + $source, $copy, [10]), 'samma namn');
denied(fn() => Woo::publish($id, '3776', $s['hash']), 'avstängd');
$options['azmk_settings'] = ['draft_only' => false];
denied(fn() => Woo::publish($id, '3776', $s['hash']), 'pris');
foreach (['publish', 'future', 'private'] as $status) {
    wp_update_post(['ID' => $id, 'post_status' => $status]);
    ensure(get_post_status($id) === 'draft', "Native $status blocked");
    $p = wc_get_product($id);
    $p->set_status($status);
    $p->set_catalog_visibility('visible');
    $p->save();
    ensure(get_post_status($id) === 'draft' && $snapshot()['visibility'] === 'hidden', "CRUD $status blocked");
}
$published = 0;
add_action('publish_product', static function () use (&$published) { $published++; });
denied(fn() => wp_publish_post($id), 'publiceras');
ensure(get_post_status($id) === 'draft' && !$published, 'Direct SQL stopped before notices');
$products[$id]->set_status('future');
do_action('publish_future_post', $id);
ensure(get_post_status($id) === 'draft', 'Previously scheduled draft stays unpublished');
$products[$id]->set_status('publish');
denied(fn() => do_action('transition_post_status', 'publish', 'draft', new WP_Post($id)), 'publiceras');
ensure(get_post_status($id) === 'draft', 'Fallback restores draft and interrupts callbacks');
foreach ([
    "SELECT post_status FROM test_posts WHERE ID = $id",
    "UPDATE `other_posts` SET `post_status` = 'publish' WHERE `ID` = $id",
    "UPDATE `test_posts` SET `post_status` = 'publish', `post_title` = 'A' WHERE `ID` = $id",
] as $query) {
    ensure(apply_filters('query', $query) === $query, 'Unrelated query was modified');
}
$queriedId = $id;
ensure(apply_filters('pre_get_document_title', '') === $copy['seo_title'], 'SEO fallback title');
ob_start();
do_action('wp_head');
ensure(str_contains((string) ob_get_clean(), $copy['seo_description']), 'SEO fallback description');
class FakeAioseoPost
{
    public static string $title = '';
    public static function getPost(int $id): object { return (object) ['title' => self::$title, 'description' => '']; }
}
class_alias(FakeAioseoPost::class, 'AIOSEO\Plugin\Common\Models\Post');
define('AIOSEO_VERSION', 'test');
ensure(apply_filters('pre_get_document_title', '') === '', 'No duplicate title when AIOSEO is active');
ensure(apply_filters('aioseo_title', 'default') === $copy['seo_title'], 'AIOSEO title');
ensure(apply_filters('aioseo_description', 'default') === $copy['seo_description'], 'AIOSEO description');
FakeAioseoPost::$title = 'Manuel titel';
ensure(apply_filters('aioseo_title', 'Manuel titel') === 'Manuel titel', 'Manual AIOSEO overrides');
ensure($snapshot()['hash'] !== $s['hash'] && $snapshot()['seo_title'] === 'Manuel titel', 'Bind manual SEO edits to review');
FakeAioseoPost::$title = '';
$queriedId = 0;
ensure(apply_filters('pre_get_document_title', '') === '', 'SEO scoped to imported product');
ensure(apply_filters('aioseo_title', 'other') === 'other', 'AIOSEO scope');
foreach ([['', ''], ['0', '1'], ['-1', '1'], ['1e4', '3'], ['3.210,00', '2'], ['1.235', '4'], ['2', '-1'], ['1', '2.5'], ['1', '']] as [$price, $qty]) {
    denied(fn() => Woo::commercial($id, '3776', $s['hash'], $price, $qty), 'positivt');
    denied(fn() => Woo::parseCommercial($price, $qty), 'positivt');
}
ensure(Woo::parseCommercial(' 0,01 ', ' 0 ') === ['price' => '0.01', 'stock' => 0], 'Explicit zero and smallest positive DKK price');
ensure(Woo::parseCommercial('99999999.9', '99999999') === ['price' => '99999999.90', 'stock' => 99999999], 'Exact upper bounds');
denied(fn() => Woo::parseCommercial('100000000', '0'), 'positivt');
denied(fn() => Woo::parseCommercial('2.51', '100000000'), 'positivt');
$wpdb->failCommit = true;
denied(fn() => Woo::cover($id, '3776', $s['hash'], 11), 'verifieras');
denied(fn() => Woo::commercial($id, '3776', $s['hash'], '1234', '6'), 'verifieras');
$wpdb->failCommit = false;
ensure($snapshot() === $s, 'Failed cover and price commits must preserve both the product and its confirmation');
$changeTitle = static function (WC_Product $product) {
    $product->set_name('Oväntad titeländring');
};
add_action('woocommerce_before_product_object_save', $changeTitle);
denied(fn() => Woo::commercial($id, '3776', $s['hash'], '1234', '6'), 'bekräfta pris');
denied(fn() => Woo::cover($id, '3776', $s['hash'], 11), 'bildvalet');
remove_filter('woocommerce_before_product_object_save', $changeTitle);
ensure($snapshot() === $s, 'An unexpected extension edit during a cover or pricing change must roll back');
denied(fn() => Woo::cover($id, '3776', $s['hash'], 13), 'bild');
Woo::cover($id, '3776', $s['hash'], 11);
ensure($snapshot()['image_id'] === 11 && $snapshot()['gallery_ids'] === [10, 12], 'Cover swap preserves gallery');
denied(fn() => Woo::commercial($id, '3776', $s['hash'], '1999', '2'), 'ändrats');
$options['woocommerce_currency'] = 'NOK';
denied(fn() => Woo::commercial($id, '3776', $snapshot()['hash'], '1999', '2'), 'DKK');
$options['woocommerce_currency'] = 'DKK';
Woo::commercial($id, '3776', $snapshot()['hash'], '1999,90', '0');
$s = $snapshot();
ensure(!$s['blockers'] && $s['price'] === '1999.90' && $s['stock'] === 0 && $s['stock_status'] === 'outofstock', 'Human zero is valid');
$products[$id]->set_stock_quantity(4);
ensure((bool) $snapshot()['blockers'], 'Manual change must be reconfirmed');
Woo::commercial($id, '3776', $snapshot()['hash'], '1999,90', '4');
$s = $snapshot();
ensure(!$s['blockers'] && $s['stock_status'] === 'instock', 'Human stock');
$products[$id]->set_name('Manuelt navn');
denied(fn() => Woo::publish($id, '3776', $s['hash']), 'ändrats');
ensure(Woo::draft($source, $copy, [10]) === $id && $snapshot()['title'] === 'Manuelt navn', 'Rerun preserves manual edits');
$s = $snapshot();
$meta[11]['_wp_attachment_image_alt'] = 'Ny alttekst';
denied(fn() => Woo::publish($id, '3776', $s['hash']), 'ändrats');
$images = [10, 12];
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'bild');
$images = [10, 11, 12];
$caps['publish_products'] = false;
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'behörighet');
$caps['publish_products'] = true;
$_SERVER['REQUEST_METHOD'] = 'GET';
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'behörighet');
$_SERVER['REQUEST_METHOD'] = 'POST';
$products[$id]->set_sale_price('1750');
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'kampanjpris');
$products[$id]->set_sale_price('');
$options['azmk_paused'] = true;
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'avstängd');
$options['azmk_paused'] = false;
$wpdb->transactionalTables = 5;
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'transaktioner');
$wpdb->transactionalTables = 6;
$wpdb->beforeTransaction = static function () use ($id) {
    $GLOBALS['products'][$id]->set_short_description('Sen redigering');
};
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'ändrats');
ensure($snapshot()['status'] === 'draft' && $snapshot()['short'] === 'Sen redigering', 'Late native edit lost');
$locks = implode(' ', $wpdb->rowLocks);
foreach (['postmeta', 'term_relationships', 'term_taxonomy', 'wc_product_meta_lookup', 'options'] as $table) {
    ensure(str_contains($locks, 'test_' . $table), 'Missing row locks for ' . $table);
}
$reviewed = $snapshot();
foreach ([
    'attributes' => [],
    'price' => '0.01',
    'backorders' => 'yes',
    'tax_class' => 'changed',
    '_tax_class' => 'unrecognized',
] as $field => $value) {
    $mutate = static function (WC_Product $product) use ($field, $value) {
        if ($field === '_tax_class') {
            update_post_meta($product->get_id(), $field, $value);
            return;
        }
        $GLOBALS['products'][$product->get_id()]->data[$field] = $value;
    };
    add_action('woocommerce_after_product_object_save', $mutate);
    denied(fn() => Woo::publish($id, '3776', $reviewed['hash']), 'verifieras');
    remove_filter('woocommerce_after_product_object_save', $mutate);
    ensure($snapshot() === $reviewed, "Publication drift in $field was not rolled back");
}
$wpdb->failCommit = true;
denied(fn() => Woo::publish($id, '3776', $reviewed['hash']), 'verifieras');
$wpdb->failCommit = false;
ensure($snapshot() === $reviewed, 'Publication commit failure rolls back');
wp_update_post(['ID' => $id, 'post_status' => 'publish']);
ensure($snapshot()['status'] === 'draft', 'A failed publish never leaves permission enabled');
Woo::publish($id, '3776', $snapshot()['hash']);
ensure($snapshot()['status'] === 'publish' && $snapshot()['visibility'] === 'visible', 'Approved publication');
ensure(Woo::draft($source, $copy, [10]) === $id && $snapshot()['title'] === 'Manuelt navn', 'Published item untouched');
denied(fn() => Woo::commercial($id, '3776', $snapshot()['hash'], '20', '1'), 'status');
denied(fn() => Woo::publish($id, '3776', $snapshot()['hash']), 'status');
denied(fn() => Woo::apply($id, '3776', $snapshot()['hash'], $source, $copy, []), 'status');
$other = new WC_Product_Simple();
$other->set_name('Original');
$other->set_sku('AZ-DK-MK-3800');
$other->set_status('publish');
$control = $other->save();
ensure(get_post_status($control) === 'publish', 'Unrelated products unaffected');
wp_publish_post($control);
ensure($published === 1, 'Unmanaged direct publish unaffected');
denied(fn() => Woo::find('3800'), 'artikelnummer');
$meta[$control] = $meta[$id];
denied(fn() => Woo::find('3776'), 'dubbletterna');
denied(fn() => Woo::inspect($control, '3776'), 'Kopplingen');
unset($meta[$control]);
$accessory = Woo::draft(['external_id' => '3801', 'kind' => 'accessory'], ['title' => 'Bakkamera'] + $copy, []);
$a = Woo::inspect($accessory, '3801');
ensure(!str_contains($a['description'], 'Passer til') && $a['image_id'] === 0, 'No invented compatibility');
wp_update_post(['ID' => $accessory, 'post_status' => 'trash']);
denied(fn() => Woo::draft(['external_id' => '3801'], $copy, []), 'papperskorgen');

// Reviewed replacement is a separate action. A retry in the worker must never do this.
$seed = ['external_id' => '3811', 'kind' => 'player'];
$seedCopy = ['title' => 'Udkast til bilradio'] + $copy;
$revision = Woo::draft($seed, $seedCopy, [10], 8);
$review = static fn() => Woo::inspect($revision, '3811');
Woo::commercial($revision, '3811', $review()['hash'], '3000', '6');
$before = $review();
$next = [
    'title' => 'AZOM radio', 'description' => 'Lyt til musik i din bil.',
    'source_hash' => hash('sha256', 'second'), 'seo_title' => 'Ny radio', 'alt' => 'Bilradio med skærm',
    'configuration' => '8 GB RAM / 128 GB',
] + $copy;
$images[] = 13;
$meta[13] = [
    '_azmk_origin' => 'generated', '_azmk_product' => '3811',
    '_azmk_image_digest' => hash('sha256', '3811|generated|' . hash_file('sha256', __FILE__)),
];
denied(fn() => Woo::apply($revision, '3811', $before['hash'], $source, $next, [13]), 'annan produkt');
denied(fn() => Woo::apply($revision, '3811', 'outdated', $seed, $next, [13]), 'ändrats');
denied(fn() => Woo::apply($revision, '3811', $before['hash'], $seed, $next, [99]), 'bild');
$wpdb->transactionalTables = 5;
denied(fn() => Woo::apply($revision, '3811', $before['hash'], $seed, $next, [13]), 'transaktioner');
$wpdb->transactionalTables = 6;
$wpdb->failCommit = true;
denied(fn() => Woo::apply($revision, '3811', $before['hash'], $seed, $next, [13]), 'verifieras');
ensure($review() === $before && get_post_meta(13, '_wp_attachment_image_alt') === '', 'Failed replacement rolls back');
$wpdb->failCommit = false;
Woo::apply($revision, '3811', $before['hash'], $seed, $next, [13, 10, 11], 9);
$after = $review();
ensure($after['status'] === 'draft' && $after['title'] === 'AZOM radio' && $after['description'] !== $before['description'], 'Draft replaced');
ensure($before['slug'] === $after['slug'], 'Reviewed proposals retain the edited permalink');
ensure($after['hash'] !== $before['hash'] && $after['source_hash'] === $next['source_hash'], 'Replaced source hash');
ensure($after['price'] === '3000.00' && $after['stock'] === 6 && $after['sku'] === $before['sku'], 'Commercial fields retained');
ensure($after['category_ids'] === [9] && $after['image_id'] === 13 && $after['gallery_ids'] === [10, 11], 'Replacement categories/gallery');
$configuration = array_values(array_filter($products[$revision]->get_attributes(), fn($a) => $a->get_name() === 'Konfiguration'));
ensure(count($configuration) === 1 && $configuration[0]->get_visible() && $configuration[0]->get_options() === ['8 GB RAM / 128 GB'], 'Manual configuration');
ensure($after['configuration'] === $next['configuration'], 'Published configuration reflects Woo attribute');
$configuration[0]->set_visible(false);
ensure($review()['configuration'] === '' && $review()['hash'] !== $after['hash'], 'Hidden configuration is not confirmed');
$configuration[0]->set_visible(true);
ensure(get_post_meta(13, '_wp_attachment_image_alt') === $next['alt'] && !$after['blockers'], 'Replacement cover alt');
denied(fn() => Woo::publish($revision, '3811', $before['hash']), 'ändrats');
Woo::cover($revision, '3811', $after['hash'], 11);
ensure($review()['image_id'] === 11 && $review()['gallery_ids'] === [10], 'Switching to an original removes rejected studio images');
denied(fn() => Woo::cover($revision, '3811', $review()['hash'], 13), 'bild');
denied(fn() => Woo::cover($revision, '3811', $review()['hash'], 13, 12), 'bild');
denied(fn() => Woo::cover($revision, '3811', $review()['hash'], 12, 12), 'bild');
$digest = $meta[13]['_azmk_image_digest'];
$meta[13]['_azmk_image_digest'] = str_repeat('0', 64);
denied(fn() => Woo::cover($revision, '3811', $review()['hash'], 13, 13), 'bild');
$meta[13]['_azmk_image_digest'] = $digest;
Woo::cover($revision, '3811', $review()['hash'], 13, 13);
ensure($review()['image_id'] === 13 && $review()['gallery_ids'] === [11, 10], 'Current generated candidate restored');
$meta[13]['_azmk_image_digest'] = str_repeat('0', 64);
denied(fn() => Woo::publish($revision, '3811', $review()['hash']), 'oförändrade');
$meta[13]['_azmk_product'] = '3776';
denied(fn() => Woo::cover($revision, '3811', $review()['hash'], 13), 'bild');
// A manual edit and a reviewed, full proposal have different overwrite permissions.
$brief = [
    'title' => 'AZOM radio til Volvo XC60', 'short' => 'Ny bilradio til din Volvo.',
    'description' => "Tilpas din radio.\nSammenlign med instrumentbrættet.",
    'configuration' => 'NBT | 8 GB RAM', 'specs' => ['RAM' => '8 GB'], 'alt' => 'Skærm og stik',
] + $copy;
$local = Editor::copy($brief);
ensure($local['configuration'] === 'NBT / 8 GB RAM', 'Woo separators are normalized in the editorial brief');
denied(fn() => Editor::copy(['configuration' => '0'] + $brief), 'utförande');
denied(fn() => Editor::copy(['specs' => ['RAM' => '19 USD']] + $brief), 'RAM');
$local['configuration'] = '';
$local['source_hash'] = $copy['source_hash'];
$local['azom_model'] = 'S4';
$local['warnings'] = ['Kontrollera passformen.'];
$manual = [
    'id' => 28, 'revision' => 1, 'state' => 'draft', 'external_id' => '3882', 'source_hash' => $copy['source_hash'],
    'series' => 'S4', 'kind' => 'player', 'category_id' => 8, 'source' => ['external_id' => '3882', 'specs' => []] + $source,
    'work' => ['copy' => $local, 'series' => 'S4', 'source_hash' => $copy['source_hash'], 'confirmed_cover' => 10],
];
$manualId = $manual['wc_id'] = Woo::draft(Studio::source($manual), $local, [10, 11], 8);
$inspectEdit = static fn() => Woo::inspect($manualId, '3882');
$form = static function () use (&$manual, $inspectEdit): array {
    ['values' => $values, 'source' => $source] = Editor::draft($manual, $inspectEdit());
    return $values + ['series' => $manual['series'], 'vehicle' => array_intersect_key($source, Editor::VEHICLE),
        'specs' => $source['specs'] + array_fill_keys(Editor::SPECS, '')];
};
$save = static function (array $input) use (&$manual, $inspectEdit, $wpdb): void {
    Editor::edit($manual, $inspectEdit()['hash'], $input);
    $changes = $wpdb->itemChanges;
    $changes['work'] = json_decode($changes['work'], true, flags: JSON_THROW_ON_ERROR);
    $manual = array_replace($manual, $changes);
};
ensure(!Editor::draft($manual, $inspectEdit())['conflicts'], 'An untouched draft needs no extra approval');
Woo::commercial($manualId, '3882', $inspectEdit()['hash'], '1599', '2');
$custom = new WC_Product_Attribute();
$custom->set_name('Eget tillval');
$custom->set_options(['A', 'B']);
$custom->set_visible(false);
$custom->set_position(31);
$product = wc_get_product($manualId);
$product->set_category_ids([9, 8]);
$product->set_slug('eget-valg-123');
$product->set_description('<section><b>Egen beskrivelse</b></section>');
$product->set_short_description('<em>Bemærk!</em>');
$attributes = $product->get_attributes();
foreach ($attributes as $attribute) {
    if ($attribute->get_name() === 'RAM') {
        $attribute->set_options(['12 GB']);
    }
}
$product->set_attributes(array_merge($attributes, [$custom]));
$product->save();
FakeAioseoPost::$title = 'Min egen SEO-titel';
$before = $inspectEdit();
$draft = Editor::draft($manual, $before);
ensure(isset($draft['conflicts']['short'], $draft['conflicts']['description'], $draft['conflicts']['specs[RAM]'],
    $draft['readonly']['alt'], $draft['readonly']['seo_title']), 'Show existing HTML, attribute conflicts and external field ownership');
denied(fn() => $save(['alt' => 'Ingen rätt till delad bild'] + $form()), 'mediebiblioteket');
denied(fn() => $save(['seo_title' => 'Ny titel'] + $form()), 'All in One SEO');
denied(fn() => $save(['description' => 'Ny beskrivelse.'] + $form()), 'separat');
denied(fn() => $save(['short' => 'Ny tekst.'] + $form()), 'separat');
$changedSpecs = $form();
$changedSpecs['specs']['RAM'] = '16 GB';
denied(fn() => $save($changedSpecs), 'separat');
$narrower = $form();
$narrower['vehicle']['years'] = '2011';
denied(fn() => $save($narrower), 'separat');
ensure($inspectEdit() === $before && !$wpdb->itemChanges, 'Missing separate consent never mutates the product or studio');
$input = ['configuration' => 'NBT | 8 GB RAM', 'description' => str_replace("\n", "\r\n", $form()['description'])] + $form();
$save($input);
$edited = $inspectEdit();
foreach (['title', 'slug', 'short', 'description', 'category_ids', 'price', 'stock', 'gallery_ids', 'image_id', 'seo_title', 'seo_description'] as $field) {
    ensure($edited[$field] === $before[$field], 'Configuration-only edit changed ' . $field);
}
ensure($edited['attributes']['RAM'] === '12 GB' && $edited['configuration'] === 'NBT / 8 GB RAM'
    && $manual['work']['copy']['configuration'] === $edited['configuration'] && !Studio::blockers($manual, $edited),
    'Configuration and studio agree after a single save without replacing external specifications');
ensure(in_array($custom, wc_get_product($manualId)->get_attributes(), true) && $manual['work']['copy']['warnings'] === $local['warnings'],
    'Custom attributes and manual review warnings retained');
denied(fn() => Editor::edit($manual, $before['hash'], $input), 'ändrats');
$save(['replace_conflicts' => '1', 'short' => 'Kun kort tekst.'] + $form());
ensure($inspectEdit()['short'] === 'Kun kort tekst.' && $inspectEdit()['description'] === $before['description'],
    'A reviewed short-text conflict cannot authorize replacing the long description');
$changedSpecs = $form();
$changedSpecs['specs']['RAM'] = '16 GB';
$save(['replace_conflicts' => '1'] + $changedSpecs);
ensure(str_contains($inspectEdit()['description'], '16 GB') && $inspectEdit()['attributes']['RAM'] === '16 GB'
    && !Editor::draft($manual, $inspectEdit())['conflicts'], 'Explicitly approved content becomes the new baseline');
$removeSpec = $form();
$removeSpec['specs']['RAM'] = '';
$save($removeSpec);
ensure(!isset($inspectEdit()['attributes']['RAM']) && !str_contains($inspectEdit()['description'], '16 GB')
    && in_array($custom, wc_get_product($manualId)->get_attributes(), true), 'Clear one spec without removing external attributes');
$save(['title' => 'AZOM ny titel'] + $form());
ensure($inspectEdit()['slug'] === 'eget-valg-123' && $inspectEdit()['category_ids'] === [9, 8], 'Title edits retain custom slug and categories');
FakeAioseoPost::$title = '';
$wpdb->beforeTransaction = static function () use ($manualId) {
    $GLOBALS['products'][$manualId]->set_description('En samtidig WooCommerce-ændring');
};
denied(fn() => $save(['short' => 'Min tekst'] + $form()), 'ändrats');
ensure($inspectEdit()['description'] === 'En samtidig WooCommerce-ændring' && $inspectEdit()['short'] === 'Kun kort tekst.',
    'A native edit between validation and row locking survives');
$manual['series'] = 'S5';
$manual['state'] = 'changed';
$manual['note'] = 'Ny modellkoppling.';
$save(['seo_description' => 'Læs om denne bilradio.'] + $form());
ensure($manual['series'] === 'S5' && $manual['state'] === 'changed' && $manual['note'] === 'Ny modellkoppling.'
    && $inspectEdit()['attributes']['AZOM-model'] === 'S4', 'An unrelated SEO edit cannot apply or erase a pending series mapping');
$before = $inspectEdit();
add_action('woocommerce_before_product_object_save', $changeTitle);
$save($form());
remove_filter('woocommerce_before_product_object_save', $changeTitle);
ensure($before === $inspectEdit(), 'Confirming an unchanged form must not invoke native Woo save hooks');
ensure(!$wpdb->busy, 'Locks released');
echo "Woo smoke passed\n";
