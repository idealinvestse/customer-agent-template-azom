<?php
declare(strict_types=1);

/**
 * Run with AZMK_TEST_BOOTSTRAP=/absolute/path/to/bootstrap.php php tests/mekede/wordpress.php.
 * The bootstrap must load a disposable local WP + WooCommerce installation (mkit_ prefix),
 * set a synthetic administrator, block external HTTP and disable WP-Cron. Never use a store.
 * Tables are installed once. Fixture writes roll back and temporary uploads are removed.
 */
use Azom\Mekede\Admin;
use Azom\Mekede\Budget;
use Azom\Mekede\BudgetStop;
use Azom\Mekede\Catalogue;
use Azom\Mekede\Media;
use Azom\Mekede\Settings;
use Azom\Mekede\Store;
use Azom\Mekede\Studio;
use Azom\Mekede\Woo;
use Azom\Mekede\Worker;
use Automattic\WooCommerce\StoreApi\StoreApi;
use const Azom\Mekede\DAILY;
use const Azom\Mekede\HOOK;

function mekedeCheck(bool $ok, string $reason): void
{
    if (!$ok) {
        $caller = debug_backtrace(DEBUG_BACKTRACE_IGNORE_ARGS, 1)[0];
        throw new LogicException(basename($caller['file']) . ' line ' . $caller['line'] . ' ' . $reason);
    }
}

function mekedeRefused(callable $action, string $reason, string $class = RuntimeException::class): void
{
    try {
        $action();
    } catch (RuntimeException $error) {
        mekedeCheck($error instanceof $class && str_contains($error->getMessage(), $reason), 'Unexpected refusal for ' . $reason);
        return;
    }
    throw new LogicException('Expected refusal for ' . $reason);
}

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
$bootstrap = realpath(getenv('AZMK_TEST_BOOTSTRAP') ?: '');
if (!$bootstrap || !is_file($bootstrap) || pathinfo($bootstrap, PATHINFO_EXTENSION) !== 'php') {
    fwrite(STDERR, "Set AZMK_TEST_BOOTSTRAP to a disposable local WordPress bootstrap.\n");
    exit(2);
}
// A preinitialized filter also blocks requests made by WordPress during bootstrap.
define('WP_DISABLE_FATAL_ERROR_HANDLER', true);
set_exception_handler(static function (Throwable $e): void {
    $detail = $e instanceof LogicException ? $e->getMessage()
        : basename($e->getFile()) . ' line ' . $e->getLine() . ' ' . $e::class;
    fwrite(STDERR, $detail . "\n");
    exit(1);
});
$GLOBALS['wp_filter']['pre_http_request'][PHP_INT_MAX][] = [
    'function' => static fn() => new WP_Error('offline'), 'accepted_args' => 0,
];
$GLOBALS['wp_filter']['pre_wp_mail'][PHP_INT_MAX][] = [
    'function' => static fn() => false, 'accepted_args' => 0,
];
require $bootstrap;
mekedeCheck(defined('WP_ENVIRONMENT_TYPE') && WP_ENVIRONMENT_TYPE === 'local' && wp_get_environment_type() === 'local'
    && defined('WP_HOME') && in_array(parse_url(WP_HOME, PHP_URL_HOST), ['127.0.0.1', 'localhost', '[::1]'], true)
    && preg_match('~^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$~D', DB_HOST)
    && defined('WP_HTTP_BLOCK_EXTERNAL') && WP_HTTP_BLOCK_EXTERNAL === true
    && defined('DISABLE_WP_CRON') && DISABLE_WP_CRON === true && !wp_doing_cron()
    && !is_multisite() && !wp_using_ext_object_cache() && $wpdb->prefix === 'mkit_',
    'Refusing to run outside an isolated mkit_ local test site with HTTP and WP-Cron disabled.');
mekedeCheck(class_exists(WC_Product_Simple::class) && current_user_can('manage_woocommerce')
    && current_user_can('manage_options') && extension_loaded('gd') && extension_loaded('mbstring')
    && !defined('AZOM_MEKEDE_TEXT_KEY') && !defined('AZOM_MEKEDE_IMAGE_KEY')
    && !defined('AZOM_MEKEDE_DRAFT_ONLY') && !defined('Azom\Mekede\FILE'),
    'Load WooCommerce and a test administrator with GD and mbstring, without Mekede or credentials.');

define('AZOM_MEKEDE_TEXT_KEY', 'offline-text-only');
define('AZOM_MEKEDE_IMAGE_KEY', '');
$pluginDir = realpath(__DIR__ . '/../../wordpress-plugin/azom-mekede');
set_error_handler(static function (int $severity, string $message, string $file, int $line) use ($pluginDir): bool {
    if (($severity & error_reporting()) && (str_starts_with($file, $pluginDir) || str_starts_with($file, __DIR__))) {
        throw new ErrorException($message, 0, $severity, $file, $line);
    }
    return false;
});
require __DIR__ . '/../../wordpress-plugin/azom-mekede/azom-mekede.php';
// Our isolated site loaded plugins before this test included the checkout.
require __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Admin.php';
require __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Views.php';
Admin::hooks();
require __DIR__ . '/wordpress_fixtures.php';
require __DIR__ . '/wordpress_workbench.php';
require __DIR__ . '/oauth_wordpress.php';
Store::install();
mekedeCheck(get_option('azmk_schema') === Store::SCHEMA, 'Schema installation failed');
foreach (['items', 'jobs', 'ledger', 'events'] as $name) {
    $table = Store::table($name);
    mekedeCheck($wpdb->get_var("SELECT COUNT(*) FROM $table") === '0', 'Use a fresh disposable plugin database.');
}
$engines = $wpdb->get_col($wpdb->prepare(
    'SELECT DISTINCT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME LIKE %s',
    $wpdb->esc_like($wpdb->prefix) . '%'
));
mekedeCheck($engines === ['InnoDB'], 'The disposable site must use transactional tables');
$postCount = "SELECT COUNT(*) FROM {$wpdb->posts} WHERE post_type IN ('product','attachment')";
$initialPosts = $wpdb->get_var($postCount);
mekedeCheck($wpdb->get_var("SELECT COUNT(*) FROM {$wpdb->posts} WHERE post_type = 'product'") === '0',
    'Use a fresh disposable WooCommerce installation without any products.');
$fixtures = new MekedeFixtures();
add_filter('pre_http_request', [$fixtures, 'intercept'], PHP_INT_MAX, 3);
// Skip the artificial delay between intercepted requests while preserving server backoff.
add_filter('option_azmk_next_request', static fn($due) => $due > microtime(true) + 4 ? $due : 0);
$uploads = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'azmk-test-' . bin2hex(random_bytes(10));
mekedeCheck(mkdir($uploads, 0700), 'Cannot isolate test uploads');
add_filter('upload_dir', static fn() => [
    'path' => $uploads, 'basedir' => $uploads, 'subdir' => '',
    'url' => WP_HOME . '/test', 'baseurl' => WP_HOME . '/test', 'error' => false,
]);

function mekedeRun(MekedeFixtures $fixtures): void
{
    global $wpdb;
    $jobs = Store::table('jobs');
    $settings = Settings::get();
    mekedeCheck(!Settings::publishing() && !$settings['auto'] && !$settings['ai'] && !$settings['daily']
        && !Worker::work(), 'Fresh installations must remain idle and draft-only');
    $manager = static fn(array $caps) => ['manage_options' => false] + $caps;
    add_filter('user_has_cap', $manager);
    mekedeCheck(current_user_can('manage_woocommerce') && !current_user_can('manage_options')
        && mekedePost('pause')[0] === 'error' && !Settings::paused(), 'Store managers cannot change administrator controls');
    $screen = mekedeScreen(['tab' => 'settings'], ['scan']);
    mekedeCheck(!$screen->query('//input[@name="op" and @value="settings"]')->length,
        'The settings URL must not expose administrator actions to managers');
    remove_filter('user_has_cap', $manager);
    update_option('woocommerce_currency', 'DKK');
    update_option('woocommerce_manage_stock', 'yes');
    $category = wp_insert_term('Afspillere', 'product_cat');
    $brand = wp_insert_term('Volvo', 'product_cat');
    mekedeCheck(!is_wp_error($category) && !is_wp_error($brand), 'Cannot create test categories');
    $config = [
        'text_model' => $settings['text_model'], 'image_model' => $settings['image_model'],
        'auto' => '1', 'ai' => '1', 'generate' => '1', 'daily' => '1', 'rules' => 'M700S = AZOM D7',
        'limit' => '0.01', 'per_day' => '1', 'gallery' => '2', 'accessory_cat' => '0',
        'player_cat' => $category['term_id'],
    ];
    mekedeCheck(mekedePost('settings', $config)[0] === 'success', 'Save the initial budget as an administrator');
    mekedeCheck(wp_next_scheduled(HOOK) && wp_next_scheduled(DAILY) && !Settings::publishing(), 'Daily draft scheduling');
    $fixtures->fault = 'retry';
    Catalogue::start();
    mekedeRefused(static fn() => Catalogue::start(), 'inventering');
    mekedeCheck(Worker::work(10) === 1 && Catalogue::progress()['open'] === 1
        && (int) get_option('azmk_next_request') >= time() + 115 && Worker::work() === 0,
        'The supplier requested a delay. The worker must yield without losing the job.');
    $fixtures->fault = '';
    delete_option('azmk_next_request');
    $wpdb->query("UPDATE $jobs SET due = 0 WHERE status='waiting'");
    update_option('azmk_paused', true, false);
    mekedeCheck(Worker::work() === 0 && $fixtures->count('/') === 1, 'Pause stops the worker before HTTP');
    delete_option('azmk_paused');
    Worker::work(20, 20, true);
    $scan = Catalogue::progress();
    $counts = Store::counts();
    mekedeCheck(!$scan['open'] && !$scan['errors'] && $scan['indexes'] === 3 && $scan['products'] === 4
        && $scan['completed'] === 7 && $fixtures->count($fixtures->paths['one']) === 1,
        'Paginated discovery must deduplicate repeated supplier cards');
    mekedeCheck($counts['player'] === 2 && $counts['unknown'] === 1 && $counts['accessory'] === 1
        && $counts['new'] === 4 && $counts['linked'] === 0, 'Catalog inventory by product kind');
    $catalogue = mekedeScreen(['kind' => 'player', 'brand' => 'Volvo'], ['discover', 'bulk', 'export', 'single']);
    mekedeCheck($catalogue->query('//tbody/tr')->length === 2, 'Filtered catalogue must render both players only');
    $front = mekedeScreen([], ['bulk']);
    $visual = mekedeScreen(['photos' => '1'], ['bulk', 'export']);
    mekedeCheck(!$front->query('//table//img[contains(@src,"mekede.com")]')->length
        && $visual->query('//table//img[@loading="lazy" and @referrerpolicy="no-referrer" and contains(@src,"mekede.com")]')->length === 2,
        'Supplier thumbnails must be allowlisted and opt-in per view');
    $parts = Store::browse(['kind' => 'accessory']);
    $part = $parts[0];
    $mass = ['mode' => 'template', 'rows' => [$part['id'] => $part['revision']], 'context' => ['kind' => 'player']];
    mekedeCheck($front->query('//tbody/tr')->length === 2 && mekedePost('bulk', $mass)[0] === 'error'
        && Store::one((int) $part['id'])['state'] === 'new',
        'The landing page and player bulk actions must exclude accessories even with an injected row');
    $players = Store::browse(['kind' => 'player', 'brand' => 'Volvo', 'q' => 'D7']);
    mekedeCheck(count($players) === 2 && Worker::work(10) === 0 && !Budget::usage()['spent']
        && !$fixtures->count('/v1/responses'), 'Insufficient monthly budget must prevent all automatic work');
    $first = (int) $players[0]['id'];
    $second = (int) $players[1]['id'];
    mekedeScreen(['item' => $first], ['mapping', 'prepare', 'template', 'park', 'single']);
    mekedeCatalogueTools($config, $first, $second, $fixtures);
    // Supplier names can be identical even for a frame and a head unit. Never merge by title.
    mekedeCheck($wpdb->query('SAVEPOINT same_name_fixture') !== false, 'Isolate title hints');
    $itemTable = Store::table('items');
    $testTitle = "Volvo C30 8' 50%_Ö";
    foreach ([$first => $testTitle, $second => $testTitle . ' extra', $part['id'] => mb_strtolower($testTitle)] as $key => $title) {
        mekedeCheck(1 === $wpdb->update($itemTable, ['title' => $title], ['id' => $key]), 'Set temporary source title');
    }
    $display = Store::browse(['kind' => 'player']);
    $shared = Store::sharedTitles($display);
    $group = $shared[mb_strtolower($testTitle)] ?? [];
    mekedeCheck(count($shared) === 1 && (int) $group['pages'] === 2 && (int) $group['accessories'] === 1
        && (int) $group['players'] === 1 && Store::sharedTitles([]) === [], 'Group exact names across types without wildcard matches');
    $hints = Store::sameTitle(Store::one($first));
    mekedeCheck(count($hints) === 1 && (int) $hints[0]['id'] === (int) $part['id'] && !isset($hints[0]['source'])
        && !isset($hints[0]['work']) && $hints[0]['url'] === Store::one((int) $part['id'])['source']['url'],
        'Other sources are read-only hints with a verified public URL');
    $list = mekedeScreen(['kind' => 'player'], ['bulk']);
    mekedeCheck($list->query('//a[@class="mk-compare-link" and contains(@href,"compare=1") and contains(.,"Även som tillbehör")]')->length === 1
        && $list->query('//tbody/tr')->length === 2, 'The accessory hint must not modify the selection');
    $comparison = mekedeScreen(['item' => $first, 'compare' => '1'], ['mapping', 'prepare']);
    mekedeCheck($comparison->query('//details[@id="mk-compare" and @open]//li')->length === 2
        && $comparison->query('//details[@id="mk-compare"]//li[@aria-current="true"]')->length === 1
        && $comparison->query('//details[@id="mk-compare"]//a[@target="_blank" and contains(@href,"#mk-compare")]')->length === 1
        && !$comparison->query('//details[@id="mk-compare"]//form')->length, 'Comparison never applies a mapping or creates a draft');
    $falseSource = Store::one((int) $part['id'])['source'];
    $falseSource['url'] = 'https://other.invalid/1234.html';
    $wpdb->update($itemTable, ['source' => Store::json($falseSource)], ['id' => $part['id']]);
    mekedeCheck(Store::sameTitle(Store::one($first))[0]['url'] === '', 'Do not expose a substituted supplier link');
    mekedeCheck($wpdb->query('ROLLBACK TO SAVEPOINT same_name_fixture') !== false, 'Restore titles');
    mekedeRefused(static fn() => Studio::prepare($first, 1, 'ai'), 'Månadsbudgeten', BudgetStop::class);
    $config['limit'] = '5,00';
    Settings::save($config);
    update_option('azmk_next_request', time() + 120, false);
    mekedeCheck(Worker::work(20) === 0 && !Store::counts()['queued'] && !Worker::summary()['waiting']
        && !$fixtures->count('/v1/responses'), 'Supplier backoff must not silently queue every new player');
    delete_option('azmk_next_request');
    $admin = get_current_user_id();
    wp_set_current_user(0); // A cron invocation has no logged-in editor.
    do_action(HOOK);
    wp_set_current_user($admin);
    $item = Store::one($first);
    mekedeCheck($item['state'] === 'draft' && (int) $item['wc_id'] > 0 && !$item['work']['errors'],
        'First automated player did not become a Woo draft. Inspect the worker failure and budget state.');
    $id = (int) $item['wc_id'];
    $ref = $item['external_id'];
    $inspect = static fn() => Woo::inspect($id, $ref);
    $snapshot = $inspect();
    $usage = Budget::usage();
    mekedeCheck($fixtures->count('/v1/responses') === 1 && $fixtures->count('/v1/images/edits') === 1
        && $usage['today'] === 1 && $usage['completed'] === 2 && $usage['spent'] > 0 && !$usage['held']
        && Store::counts()['linked'] === 1 && Store::one($second)['state'] === 'new',
        'Daily cap counts distinct products, allowing copy and image for only one player');
    mekedeCheck($snapshot['status'] === 'draft' && $snapshot['visibility'] === 'hidden'
        && $snapshot['price'] === '' && $snapshot['stock'] === null && $snapshot['stock_status'] === 'outofstock'
        && count($snapshot['blockers']) >= 2 && !wc_get_product($id)->is_purchasable(), 'Hidden and unsellable draft');
    mekedeCheck(str_starts_with($snapshot['title'], 'AZOM D7 bilradio til Volvo ')
        && str_contains($snapshot['description'], 'Tekniske specifikationer') && str_contains($snapshot['description'], '8 GB')
        && $snapshot['seo_title'] === $snapshot['title'] && str_contains($snapshot['seo_description'], 'Volvo')
        && !array_diff([$category['term_id'], $brand['term_id']], $snapshot['category_ids']),
        'Danish title, specifications, model mapping, SEO and brand taxonomy');
    $work = $item['work'];
    mekedeCheck(count($work['photos']) === 2 && $snapshot['gallery_ids'] === $work['photos']
        && $snapshot['image_id'] === $work['generated'] && $work['generated'] > 0 && count($work['refs']) === 2,
        'Generated main image with two supplier originals and separate evidence');
    foreach (Studio::images($work) as $attachment) {
        $path = get_attached_file($attachment);
        mekedeCheck(get_post_status($attachment) === 'private' && is_file($path) && getimagesize($path)[2] === IMAGETYPE_JPEG
            && !str_contains(file_get_contents($path), 'trailing-fixture')
            && get_post_meta($attachment, '_azmk_product', true) === $ref
            && get_post_meta($attachment, '_wp_attachment_image_alt', true) !== '', 'Cleaned, traceable media');
    }
    do_action(DAILY);
    Worker::work(20);
    mekedeCheck(Catalogue::progress()['products'] === 0 && Woo::find($ref) === $id && $inspect() === $snapshot
        && Budget::usage() === $usage && $fixtures->count('/robots.txt') === 1, 'Daily scan skips unchanged rows');
    mekedeReview($fixtures, $item);
    mekedeCheck($wpdb->query('SAVEPOINT offline_codex') !== false, 'Could not isolate Codex cover tests');
    $fixtures->owner = wp_get_current_user();
    MekedeFixtures::$codex = $fixtures;
    try {
        mekedeCodexCover($fixtures, $config, $first, $inspect);
    } finally {
        MekedeFixtures::$codex = null;
        $fixtures->fault = '';
        wp_set_current_user($admin);
        mekedeCheck($wpdb->query('ROLLBACK TO SAVEPOINT offline_codex') !== false, 'Rollback Codex cover test');
        wp_cache_flush();
    }
    mekedeFailures($fixtures, $config, $second);
    mekedePricingTools($first, $second, $fixtures);
    mekedeCheck(!$fixtures->unexpected, 'Unexpected HTTP request or missing reservation');
}

final class MekedeFormResponse extends Exception {}

/** Drive admin-post, including real capability checks, nonce validation and notice readback. */
function mekedePost(string $op, array $fields = [], array $item = [], string $hash = ''): array
{
    if ($op === 'settings' && $hash === '') {
        $hash = Settings::snapshot(Settings::get());
    }
    $id = (int) ($item['id'] ?? 0);
    $revision = (int) ($item['revision'] ?? 0);
    $nonce = wp_create_nonce(Admin::nonce($op, $id, $revision, $hash));
    return mekedeSubmit([
        'action' => 'azmk', 'op' => $op, 'item' => $id, 'revision' => $revision,
        'snapshot' => $hash, 'azmk_nonce' => $nonce,
    ] + $fields);
}

function mekedeSubmit(array $post): array
{
    $redirect = static function (string $url, int $status): never {
        mekedeCheck($status === 303, 'Admin form must redirect after processing');
        parse_str(parse_url($url, PHP_URL_QUERY), $args);
        $GLOBALS['mekede_redirect'] = $args;
        throw new MekedeFormResponse($args['notice_id']);
    };
    $deny = static fn() => static fn() => throw new MekedeFormResponse('denied');
    add_filter('wp_redirect', $redirect, PHP_INT_MAX, 2);
    add_filter('wp_die_handler', $deny);
    $_POST = $_REQUEST = wp_slash($post);
    $_SERVER['REQUEST_METHOD'] = 'POST';
    try {
        do_action('admin_post_' . $post['action']);
        throw new LogicException('Admin controller returned without a response');
    } catch (MekedeFormResponse $response) {
        if ($response->getMessage() === 'denied') {
            return ['denied', ''];
        }
        return get_transient('azmk_notice_' . \Azom\Mekede\get_current_user_id() . '_' . $response->getMessage());
    } finally {
        remove_filter('wp_redirect', $redirect, PHP_INT_MAX);
        remove_filter('wp_die_handler', $deny);
        $_POST = $_REQUEST = [];
    }
}

function mekedeReview(MekedeFixtures $fixtures, array $item): void
{
    $id = (int) $item['wc_id'];
    $ref = $item['external_id'];
    $first = (int) $item['id'];
    $inspect = static fn() => Woo::inspect($id, $ref);
    $snapshot = $inspect();
    $photos = $item['work']['photos'];
    $generated = $item['work']['generated'];
    $_SERVER['REQUEST_METHOD'] = 'GET';
    mekedeRefused(static fn() => Woo::cover($id, $ref, $snapshot['hash'], $photos[0]), 'behörighet');
    $_SERVER['REQUEST_METHOD'] = 'POST';
    $admin = get_current_user_id();
    wp_set_current_user(0);
    mekedeRefused(static fn() => Woo::commercial($id, $ref, $snapshot['hash'], '1499', '3'), 'behörighet');
    // Woo skips Store API setup on admin requests. Register its real storefront routes.
    if (is_admin()) {
        (new StoreApi())->init();
    }
    $public = rest_do_request(new WP_REST_Request('GET', '/wc/store/v1/products/' . $id));
    mekedeCheck($public->get_status() === 404 && ($public->get_data()['code'] ?? '') === 'woocommerce_rest_product_invalid_id',
        'The public WooCommerce Store API must not serve a hidden draft');
    $private = rest_do_request(new WP_REST_Request('GET', '/wp/v2/media/' . $generated));
    mekedeCheck(in_array($private->get_status(), [401, 403, 404], true)
        && ($private->get_data()['code'] ?? '') !== 'rest_no_route', 'The public media API must not serve draft attachments');
    wp_set_current_user($admin);
    $screen = mekedeScreen(['item' => $first], ['commercial', 'cover', 'edit', 'image']);
    $cover = mekedeForm($screen, 'cover');
    mekedeCheck(str_contains(implode(' ', Studio::blockers($item, $snapshot)), 'Använd vald huvudbild'),
        'Publication requires a human cover choice even when a generated photo is present');
    mekedeCheck((int) $cover['attachment'] === $generated && $cover['snapshot'] === $snapshot['hash']
        && mekedeSubmit(['attachment' => $photos[0]] + $cover)[0] === 'success', 'Select an original from the admin review');
    $original = $inspect();
    mekedeCheck($original['image_id'] === $photos[0] && $original['gallery_ids'] === [$photos[1]],
        'Switch to an original without exposing the generated cover in the gallery');
    mekedeRefused(static fn() => Woo::cover($id, $ref, $snapshot['hash'], $generated), 'ändrats');
    $screen = mekedeScreen(['item' => $first], ['commercial', 'cover', 'edit']);
    mekedeCheck($screen->query('//input[@name="attachment" and @value="' . $generated . '"]')->length === 1
        && mekedeSubmit(['attachment' => $generated] + mekedeForm($screen, 'cover'))[0] === 'success'
        && $inspect()['image_id'] === $generated && $inspect()['gallery_ids'] === $photos,
        'The verified generated alternative remains selectable without another model call');
    $item = Store::one($first);
    mekedeCheck($item['work']['confirmed_cover'] === $generated
        && !str_contains(implode(' ', Studio::blockers($item, $inspect())), 'Använd vald huvudbild'),
        'Saved cover approval must be bound to the selected picture');
    $commercial = mekedeForm(mekedeScreen(['item' => $first], ['commercial']), 'commercial');
    mekedeCheck($commercial['price'] === '' && $commercial['stock'] === ''
        && mekedeSubmit(['price' => '1499,90', 'stock' => '3'] + $commercial)[0] === 'success', 'Confirm price and stock');
    $priced = $inspect();
    mekedeCheck(!$priced['blockers'] && $priced['stock'] === 3 && $priced['stock_status'] === 'instock'
        && $priced['currency'] === 'DKK' && (float) $priced['price'] === 1499.90, 'Explicit DKK price and stock');
    mekedeCheck((bool) Studio::blockers($item, $priced), 'An unconfirmed model configuration must block publication');
    $screen = mekedeScreen(['item' => $first], ['edit']);
    $form = mekedeForm($screen, 'edit');
    mekedeCheck($form['title'] === $priced['title'] && $form['specs']['RAM'] === '8 GB'
        && $form['series'] === 'D7' && $form['snapshot'] === $priced['hash'] && !isset($form['consent'])
        && $screen->query('//textarea[@lang="da" and @name="description"]')->length === 1,
        'The Danish edit form must reflect the current Woo draft and start without consent');
    $edits = ['configuration' => '8 GB RAM', 'short' => 'Sammenlign med radioen i din bil.',
        'alt' => 'Bilradio med skærm i sort ramme'] + $form;
    $edits['vehicle']['years'] = '2015–2016';
    mekedeCheck(mekedeSubmit(['consent' => '1', 'vehicle' => ['years' => '2019']] + $edits)[0] === 'error'
        && $inspect() === $priced, 'Incomplete vehicle overrides must not change the draft');
    mekedeCheck(mekedeSubmit(['snapshot' => $original['hash']] + $edits)[0] === 'denied'
        && mekedeSubmit($edits)[0] === 'error'
        && $inspect() === $priced, 'Invalid nonce or missing review consent cannot change a draft');
    // Simulate a competing Woo extension changing a reviewed field during save.
    $drift = static function (WC_Product $product) use ($id): void {
        if ($product->get_id() === $id) {
            $product->set_name('Unreviewed change');
        }
    };
    add_action('woocommerce_before_product_object_save', $drift);
    $failedEdit = mekedeSubmit(['consent' => '1'] + $edits);
    remove_action('woocommerce_before_product_object_save', $drift);
    mekedeCheck($failedEdit[0] === 'error' && $inspect() === $priced
        && Store::one($first)['revision'] === $item['revision'], 'Failed verification must roll back a partial Woo save');
    mekedeCheck(mekedeSubmit(['consent' => '1'] + $edits)[0] === 'success',
        'The administrator can explicitly confirm a reviewed edit');
    $edited = $inspect();
    $manual = Store::one($first);
    mekedeCheck(str_contains($edited['description'], '2015–2016') && Studio::source($manual)['years'] === '2015–2016'
        && $manual['source']['years'] !== '2015–2016', 'Sale fitment can be narrowed without silently editing evidence');
    mekedeCheck($edited['short'] === $edits['short'] && !$edited['blockers'] && !Studio::blockers($manual, $edited)
        && $edited['image_id'] === $generated && $edited['stock'] === 3 && $edited['price'] === $priced['price']
        && get_post_meta($generated, '_wp_attachment_image_alt', true) === $edits['alt']
        && wc_get_product($id)->get_attribute('Konfiguration') === '8 GB RAM', 'Verified manual draft edit');
    $drafts = mekedeScreen(['tab' => 'drafts'], ['export']);
    mekedeCheck($drafts->query('//tbody/tr')->length === 1 && str_contains($drafts->evaluate('string(//tbody)'), $edited['title']),
        'Drafts view reads the actual WooCommerce title');
    mekedeRefused(static fn() => Woo::publish($id, $ref, $edited['hash']), 'avstängd');
    $checked = ['fit' => '1', 'images' => '1', 'facts' => '1', 'consent' => '1'];
    mekedeCheck(mekedePost('publish', $checked, $manual, $edited['hash'])[0] === 'error'
        && $inspect() === $edited, 'Even a complete checklist must respect draft-only mode');
    define('AZOM_MEKEDE_DRAFT_ONLY', true);
    mekedeCheck(mekedePost('unlock', ['consent' => '1'])[0] === 'error' && !Settings::publishing(),
        'The server draft-only flag also blocks the administrator unlock operation');
    $settings = mekedeScreen(['tab' => 'settings'], ['settings']);
    mekedeCheck(!$settings->query('//input[@name="op" and @value="unlock"]')->length
        && $settings->query('//input[@name="limit" or @name="per_day"]')->length === 2,
        'Locked settings show budget controls and no publication unlock');
    $request = new WP_REST_Request('PUT', '/wc/v3/products/' . $id);
    $request->set_body_params(['status' => 'publish', 'catalog_visibility' => 'visible']);
    $result = rest_do_request($request);
    mekedeCheck($result->get_status() === 200 && ($result->get_data()['status'] ?? '') === 'draft'
        && $inspect()['status'] === 'draft' && $inspect()['visibility'] === 'hidden',
        'Even an authenticated Woo REST update cannot publish the draft');
    foreach (['publish', 'future', 'private'] as $status) {
        mekedeCheck(wp_update_post(['ID' => $id, 'post_status' => $status], true) === $id
            && get_post_status($id) === 'draft', 'Native WordPress status bypass ' . $status);
        $product = wc_get_product($id);
        $product->set_status($status);
        $product->set_catalog_visibility('visible');
        $product->save();
        mekedeCheck($inspect()['status'] === 'draft' && $inspect()['visibility'] === 'hidden',
            'Woo CRUD status bypass ' . $status);
    }
    mekedeCheck(!did_action('publish_product'), 'No publication event from the queue, admin forms or native editors');
    mekedeRefused(static fn() => wp_publish_post($id), 'publiceras');
    clean_post_cache($id);
    mekedeCheck(get_post_status($id) === 'draft' && $inspect()['visibility'] === 'hidden'
        && !did_action('publish_product'), 'Direct core publishing must stop before any publication event');
    $before = $inspect();
    Studio::prepare($first, (int) $manual['revision'], 'template');
    wp_set_current_user(0);
    Worker::work(10);
    wp_set_current_user($admin);
    $pending = Store::one($first);
    $screen = mekedeScreen(['item' => $first], ['discard', 'apply']);
    mekedeCheck(!empty($pending['work']['proposed']) && $pending['state'] === 'review' && $pending['work']['photos'] === $photos
        && mekedeSubmit(mekedeForm($screen, 'discard'))[0] === 'success', 'An existing draft proposal can be dismissed');
    $restored = Store::one($first);
    mekedeCheck($restored['state'] === $manual['state'] && $restored['work'] === $manual['work'] && $inspect() === $before
        && mekedePost('apply', ['consent' => '1'], $pending, $before['hash'])[0] === 'error',
        'Dismissal restores the earlier review and invalidates the discarded proposal');
    $fixtures->ram = '16 GB';
    Catalogue::start(false, $item['source']['url']);
    Worker::work(10);
    $changed = Store::one($first);
    mekedeCheck($changed['state'] === 'changed' && $changed['previous']['specs']['RAM'] === '8 GB'
        && $changed['source']['specs']['RAM'] === '16 GB' && $inspect() === $before,
        'Updated supplier data must never overwrite a reviewed draft');
    mekedeRefused(static fn() => Studio::prepare($first, (int) $restored['revision'], 'template'), 'ändrades');
    Studio::prepare($first, (int) $changed['revision'], 'template', false, 1);
    Worker::work(10);
    $proposal = Store::one($first);
    mekedeCheck($proposal['state'] === 'review' && $proposal['work']['proposed'] && $inspect() === $before
        && $proposal['work']['photos'] === array_reverse($photos) && $proposal['work']['copy']['route'] === 'template'
        && (bool) Studio::blockers($proposal, $before), 'Template proposal reuses originals and awaits review');
    update_post_meta($generated, '_wp_attachment_image_alt', 'Ny beskrivelse efter gennemgang');
    mekedeRefused(static fn() => Studio::apply($proposal, $before['hash']), 'ändrats');
    $apply = mekedeForm(mekedeScreen(['item' => $first], ['apply', 'discard']), 'apply');
    mekedeCheck(!isset($apply['consent']) && mekedeSubmit($apply)[0] === 'error'
        && mekedeSubmit(['consent' => '1'] + $apply)[0] === 'success',
        'Proposal replacement requires explicit review consent');
    $after = $inspect();
    mekedeCheck(!Store::one($first)['work']['proposed'] && $after['source_hash'] === $changed['source_hash']
        && $after['status'] === 'draft' && $after['visibility'] === 'hidden' && $after['price'] === $priced['price']
        && $after['stock'] === 3 && $after['image_id'] === $photos[1] && str_contains($after['description'], '16 GB')
        && $fixtures->count('/v1/responses') === 1, 'Explicit proposal approval preserves stock, price and draft isolation');

    // The operator may have changed Woo copy independently of the studio.
    $product = wc_get_product($id);
    $product->set_name('AZOM D7 bilradio efter manuel gennemgang');
    $product->set_description('<p>Redigeret direkte i WooCommerce.</p>');
    $product->save();
    $manual = $inspect();
    $form = mekedeForm(mekedeScreen(['item' => $first], ['image']), 'image');
    mekedeCheck(mekedeSubmit(['photo' => '1'] + $form)[0] === 'success', 'Request a separate studio image proposal');
    Worker::work(10);
    $proposal = Store::one($first);
    $picture = $proposal['work']['generated'];
    $reference = Media::reference($proposal['work']['photos'][1], $ref);
    mekedeCheck($picture > 0 && $proposal['work']['proposed'] && $inspect() === $manual
        && $fixtures->lastImageInput === hash('sha256', $reference) && $fixtures->count('/v1/responses') === 1,
        'Use the chosen original for the image without sending text or touching independent edits');
    $screen = mekedeScreen(['item' => $first], ['apply', 'discard']);
    $apply = mekedeForm($screen, 'apply');
    mekedeCheck(str_contains($screen->evaluate('string(//*[@id="mk-main"])'), 'Jämför huvudbild')
        && mekedeSubmit(['consent' => '1'] + $apply)[0] === 'success', 'Confirm the reviewed image proposal');
    $selected = $inspect();
    mekedeCheck(get_post_meta($manual['image_id'], '_wp_attachment_image_alt', true) === $manual['alt'],
        'Switching covers must preserve the previous image alt text');
    $manual['alt'] = get_post_meta($picture, '_wp_attachment_image_alt', true);
    $manual['image_id'] = $picture;
    $manual['gallery_ids'] = array_reverse($photos);
    mekedeCheck($manual['hash'] !== $selected['hash'] && $manual['content_hash'] !== $selected['content_hash'],
        'The approved image change must invalidate old snapshots');
    unset($manual['hash'], $selected['hash'], $manual['content_hash'], $selected['content_hash']);
    mekedeCheck($selected === $manual, 'An image-only approval must preserve manual copy, SEO, categories and commercial data');
}

/** Use the signed broker transport on a manually edited Woo draft with an already approved cover. */
function mekedeCodexCover(MekedeFixtures $fixtures, array $config, int $first, callable $inspect): void
{
    $requests = $fixtures->requests;
    $usage = Budget::usage();
    $profile = str_repeat('b', 32);
    $settings = ['auto' => '0', 'text_auth' => 'codex', 'image_auth' => 'codex', 'limit' => '0',
        'codex_profile' => $profile, 'codex_model' => 'vision-1', 'chat_limit' => '1',
        'codex_image_day' => '2', 'codex_image_limit' => '2'] + $config;
    mekedeCheck(mekedePost('settings', $settings)[0] === 'success' && !Settings::get()['limit'],
        'Codex cover generation needs no API budget or image key');
    $run = static function (int $photo) use ($first, $fixtures): void {
        global $wpdb;
        $form = mekedeForm(mekedeScreen(['item' => $first], ['image']), 'image');
        mekedeCheck(mekedeSubmit(['photo' => (string) $photo] + $form)[0] === 'success', 'Queue a Codex cover');
        $admin = get_current_user_id();
        wp_set_current_user(0);
        $jobs = Store::table('jobs');
        $calls = $fixtures->codexPolls;
        $attempts = Budget::usage()['codex_images'];
        $fixtures->codexBusy = true;
        mekedeCheck(!Worker::work(10) && Budget::usage()['codex_images'] === $attempts
            && Store::one($first)['state'] === 'queued'
            && $wpdb->get_var("SELECT attempts FROM $jobs WHERE task='image' AND status='waiting'") === '0',
            'A previous background job must not consume a new attempt or trigger the global AI stop');
        $fixtures->codexBusy = false;
        $wpdb->update($jobs, ['due' => time()], ['task' => 'image', 'status' => 'waiting']);
        mekedeCheck(Worker::work(10) === 1 && Store::one($first)['state'] === 'queued', 'Begin one background image');
        $prior = Settings::get();
        $pin = Settings::imageAccount($prior);
        $rotatedText = ['text_auth' => 'api', 'limit' => 10000000] + $prior;
        update_option('azmk_settings', ['codex_profile' => str_repeat('c', 32)] + $prior, false);
        mekedeRefused(static fn() => Settings::collectImage($pin), 'konto');
        update_option('azmk_settings', $rotatedText, false);
        mekedeCheck(!isset(Settings::collectImage($pin)['text_key']) && Settings::routeId($prior) !== Settings::routeId($rotatedText),
            'An outstanding receipt is bound to the unchanged image account independently of the text route');
        for ($poll = 0; $poll < 2; $poll++) {
            $job = $wpdb->get_row("SELECT * FROM $jobs WHERE task='image_wait' AND status='waiting'", ARRAY_A);
            mekedeCheck($job && (int) $job['attempts'] === 1 && $job['priority'] == 0
                && !str_contains($job['payload'], 'base64') && Budget::usage()['codex_images'] === $attempts + 1,
                'Hold a single reservation while waiting without persisting the image');
            $wpdb->update($jobs, ['due' => time()], ['id' => $job['id']]);
            Worker::work(10);
        }
        mekedeCheck($fixtures->codexPolls === $calls + 2 && Budget::usage()['codex_images'] === $attempts + 1
            && !str_contains($wpdb->get_var("SELECT payload FROM $jobs WHERE id=" . (int) $job['id']), 'ticket'),
            'One billable attempt regardless of how many checks it takes, then forget the receipt');
        update_option('azmk_settings', $prior, false);
        wp_set_current_user($admin);
    };
    $before = $inspect();
    $item = Store::one($first);
    $originals = array_map(static fn(int $id) => Media::reference($id, $item['external_id']), $item['work']['photos']);
    mekedeCheck(count($originals) === 2 && $originals[0] !== $originals[1], 'Two distinct originals required');
    $run(1);
    $proposal = Store::one($first);
    $picture = $proposal['work']['generated'];
    mekedeCheck($fixtures->codexImages === [['op' => 'image', 'profile' => $profile, 'model' => 'vision-1',
        'image' => 'data:image/jpeg;base64,' . base64_encode($originals[1])]],
        'Codex must receive only the selected original and the bound account and model');
    mekedeCheck($proposal['state'] === 'review' && $proposal['work']['proposed']
        && $proposal['work']['image_route'] === 'codex/gpt-image-2' && $picture > 0
        && $picture !== $before['image_id'] && get_post_status($picture) === 'private' && $inspect() === $before,
        'A new Codex cover must stay private and leave the approved Woo draft untouched');
    $apply = mekedeForm(mekedeScreen(['item' => $first], ['apply', 'discard']), 'apply');
    mekedeCheck(mekedeSubmit(['consent' => '0'] + $apply)[0] === 'error' && $inspect() === $before
        && mekedeSubmit(['consent' => '1'] + $apply)[0] === 'success', 'Require explicit cover approval');
    $approved = Store::one($first);
    $selected = $inspect();
    mekedeCheck(get_post_meta($before['image_id'], '_wp_attachment_image_alt', true) === $before['alt'],
        'The former cover retains its approved alt text');
    $before['alt'] = get_post_meta($picture, '_wp_attachment_image_alt', true);
    mekedeCheck(!$approved['work']['proposed'] && $approved['work']['confirmed_cover'] === $picture
        && $selected['image_id'] === $picture && $selected['status'] === 'draft' && $selected['visibility'] === 'hidden'
        && array_diff_key($selected, array_flip(['hash', 'content_hash', 'image_id']))
            === array_diff_key($before, array_flip(['hash', 'content_hash', 'image_id'])),
        'Explicit approval must change only the draft cover');
    $fixtures->fault = 'codex';
    $run(0);
    $restored = Store::one($first);
    $after = Budget::usage();
    mekedeCheck(count($fixtures->codexImages) === 2
        && $fixtures->codexImages[1]['image'] === 'data:image/jpeg;base64,' . base64_encode($originals[0])
        && $restored['state'] === $approved['state'] && $restored['work'] === $approved['work']
        && $restored['note'] === get_option('azmk_ai_stop') && str_contains($restored['note'], 'Bild misslyckades')
        && $inspect() === $selected && !did_action('publish_product'),
        'A rejected Codex request must report the error and restore the previously approved draft');
    mekedeCheck($fixtures->requests === $requests && $after['codex_images'] === $usage['codex_images'] + 2
        && $after['codex_images_today'] === $usage['codex_images_today'] + 2 && $after['spent'] === $usage['spent']
        && $after['chat_calls'] === $usage['chat_calls'] && $after['completed'] === $usage['completed'] + 1,
        'Reserve both Codex attempts without any HTTP fallback, text quota or API charge');
}

function mekedeFailures(MekedeFixtures $fixtures, array $config, int $second): void
{
    global $wpdb;
    $ledger = Store::table('ledger');
    $jobs = Store::table('jobs');
    $imageAttempts = $fixtures->count('/v1/images/edits') + 1;
    $config['per_day'] = '10';
    Settings::save($config);
    $fixtures->ram = '8 GB';
    $fixtures->fault = 'image';
    Worker::work(20);
    $failedImage = Store::one($second);
    $imageWork = $failedImage['work'];
    $original = Woo::inspect((int) $failedImage['wc_id'], $failedImage['external_id']);
    $cost = Budget::usage();
    mekedeCheck($failedImage['state'] === 'review' && !empty($imageWork['errors']['image'])
        && !$imageWork['generated'] && $original['image_id'] === $imageWork['photos'][0]
        && $original['status'] === 'draft' && $original['visibility'] === 'hidden'
        && $cost['held'] > 0 && $cost['today'] === 2 && get_option('azmk_ai_stop')
        && $wpdb->get_var("SELECT state FROM $ledger ORDER BY id DESC LIMIT 1") === 'uncertain',
        'Image timeout retains the reservation, keeps the original and stops automation');
    $fixtures->paths['third'] = '/Volvo02/' . ((int) basename($fixtures->paths['one'], '.html') + 4) . '.html';
    $fixtures->titles['third'] = 'M700S For Volvo V70 2006-2009';
    Catalogue::start(false, $fixtures->paths['third']);
    Worker::work(20);
    mekedeCheck(Store::counts()['player'] === 3 && Store::counts()['linked'] === 2
        && $fixtures->count('/v1/responses') === 2 && $fixtures->count('/v1/images/edits') === $imageAttempts,
        'No further paid calls after a provider failure');
    $fixtures->fault = 'auth';
    mekedeCheck(mekedePost('reset_ai')[0] === 'success', 'Explicit reset permits a new run');
    Worker::work(20);
    $last = Store::one((int) Store::browse(['q' => 'V70'])[0]['id']);
    $template = Woo::inspect((int) $last['wc_id'], $last['external_id']);
    mekedeCheck($last['state'] === 'review' && !empty($last['work']['errors']['copy'])
        && $last['work']['copy']['route'] === 'template_failed' && $template['status'] === 'draft'
        && $template['visibility'] === 'hidden' && get_option('azmk_ai_stop')
        && $fixtures->count('/v1/images/edits') === $imageAttempts && Budget::usage()['spent'] === $cost['spent']
        && $wpdb->get_var("SELECT state FROM $ledger ORDER BY id DESC LIMIT 1") === 'rejected',
        'Rejected copy call gives a clearly failed, uncharged template draft with no image request');
    $fixtures->fault = '';
    $id = (int) $last['id'];
    Studio::prepare($id, (int) $last['revision'], 'ai');
    mekedeCheck(Worker::work(2) === 2, 'Original photos must be ready before interrupted copy simulation');
    $job = (int) $wpdb->get_var("SELECT id FROM $jobs WHERE task='copy' AND status='waiting'");
    mekedeCheck($job && $wpdb->update($jobs, ['status' => 'running', 'attempts' => 1], ['id' => $job]) === 1,
        'Could not stage an interrupted paid request');
    $wpdb->insert($ledger, [
        'job_id' => $job, 'item_id' => $id, 'task' => 'copy', 'state' => 'reserved', 'created' => time(),
        'model' => $config['text_model'], 'reserved' => 5000, 'charged' => 5000,
    ]);
    Worker::work(20);
    $restored = Store::one($id);
    mekedeCheck($restored['state'] === $last['state'] && $restored['work'] === $last['work']
        && Woo::inspect((int) $last['wc_id'], $last['external_id']) === $template && $fixtures->count('/v1/responses') === 3
        && Budget::usage()['held'] === $cost['held'] + 5000
        && $wpdb->get_var("SELECT state FROM $ledger ORDER BY id DESC LIMIT 1") === 'uncertain'
        && $wpdb->get_var("SELECT status FROM $jobs ORDER BY id DESC LIMIT 1") === 'error',
        'The worker must never replay interrupted model jobs');
    mekedeRefused(static fn() => Worker::retry($job), 'källhämtningar');
    $saved = Store::json([Store::events(), $last, $failedImage, get_option('azmk_ai_stop')]);
    mekedeCheck(!str_contains($saved, 'private-provider-error') && !str_contains($saved, AZOM_MEKEDE_TEXT_KEY)
        && !str_contains($saved, 'base64,') && Store::counts()['linked'] === 3 && Store::counts()['published'] === 0,
        'Only players get drafts and operational records must exclude provider payloads and credentials');
    $queue = mekedeScreen(['tab' => 'queue'], ['pause', 'run', 'reset_ai']);
    $text = $queue->evaluate('string(//*[@id="mk-main"])');
    mekedeCheck(str_contains($text, 'Osäker kostnad') && str_contains($text, 'Nekad')
        && str_contains($text, 'Automatisk AI-bearbetning stoppad'), 'Queue explains rejected and uncertain charges');

    // A different supplier SKU can share a title. Keep it separate and require a unique name.
    $duplicateRef = (string) ((int) $last['external_id'] + 2);
    $fixtures->paths['duplicate'] = '/Volvo02/' . $duplicateRef . '.html';
    $fixtures->titles['duplicate'] = $failedImage['title'];
    Catalogue::start(false, $fixtures->paths['duplicate']);
    Worker::work(10);
    $duplicate = Store::one((int) Store::browse(['q' => $duplicateRef])[0]['id']);
    mekedeCheck(mekedePost('template', [], $duplicate)[0] === 'success', 'Prepare a free duplicate-title draft');
    Worker::work(10);
    $duplicate = Store::one((int) $duplicate['id']);
    $copy = Woo::inspect((int) $duplicate['wc_id'], $duplicateRef);
    mekedeCheck($copy['id'] !== $original['id'] && $duplicate['work']['duplicate'] === $original['id']
        && str_contains($copy['title'], 'Kladde ') && str_contains(implode(' ', Studio::blockers($duplicate, $copy)), 'dubblett')
        && Woo::inspect($original['id'], $failedImage['external_id']) === $original,
        'Same-title products need distinct hidden drafts with a duplicate warning');

    // Another request stops automation after the photos, before the next charge.
    $fixtures->paths['fourth'] = '/Volvo02/' . ((int) $last['external_id'] + 1) . '.html';
    $fixtures->titles['fourth'] = 'M700S For Volvo V40 2013-2017';
    Catalogue::start(false, $fixtures->paths['fourth']);
    Worker::work(10, 10, true);
    mekedeCheck(mekedePost('reset_ai')[0] === 'success' && Worker::work(2) === 2, 'Prepare a pending automatic copy');
    $fourth = (int) Store::browse(['q' => 'V40'])[0]['id'];
    mekedeCheck(Store::one($fourth)['state'] === 'queued' && !get_option('azmk_ai_stop'), 'Expected an enabled pipeline');
    $wpdb->insert($wpdb->options, ['option_name' => 'azmk_ai_stop', 'option_value' => 'offline stop', 'autoload' => 'no']);
    $usage = Budget::usage();
    Worker::work(10);
    $stopped = Store::one($fourth);
    mekedeCheck($stopped['state'] === 'failed' && !$stopped['wc_id'] && $fixtures->count('/v1/responses') === 3
        && Budget::usage() === $usage, 'Refresh the stop flag before charging a queued job');

    $fixtures->fault = 'overrun';
    mekedeCheck(mekedePost('reset_ai')[0] === 'success', 'Explicitly reset before overrun test');
    Studio::prepare($fourth, (int) $stopped['revision'], 'ai');
    Worker::work(20);
    $line = $wpdb->get_row("SELECT * FROM $ledger ORDER BY id DESC LIMIT 1", ARRAY_A);
    mekedeCheck($line['state'] === 'uncertain' && (int) $line['charged'] > (int) $line['reserved']
        && Budget::usage()['held'] === $usage['held'] + (int) $line['charged'] && Settings::paused()
        && !Worker::work() && $fixtures->count('/v1/images/edits') === $imageAttempts && !Store::one($fourth)['wc_id'],
        'An overrun retains the higher cost and pauses before any further image work');
}

// MySQL would commit all fixtures when the editor starts its own transaction.
// Nest the editor's actual writes and rollback checks inside the test transaction.
$savepoints = static fn(string $sql) => match (strtoupper(trim($sql))) {
    'START TRANSACTION' => 'SAVEPOINT mekede_edit',
    'ROLLBACK' => 'ROLLBACK TO SAVEPOINT mekede_edit',
    'COMMIT' => 'RELEASE SAVEPOINT mekede_edit',
    default => $sql,
};
try {
    mekedeCheck($wpdb->query('START TRANSACTION') !== false, 'Could not start test transaction');
    add_filter('query', $savepoints);
    mekedeCheck($wpdb->query('SAVEPOINT offline_pairing') !== false, 'Could not isolate OAuth tests');
    $account = new MkPlanFixture();
    remove_filter('pre_http_request', [$fixtures, 'intercept'], PHP_INT_MAX);
    add_filter('pre_http_request', [$account, 'http'], PHP_INT_MAX, 3);
    mekedeOAuth($account);
    remove_filter('pre_http_request', [$account, 'http'], PHP_INT_MAX);
    add_filter('pre_http_request', [$fixtures, 'intercept'], PHP_INT_MAX, 3);
    mekedeCheck($wpdb->query('ROLLBACK TO SAVEPOINT offline_pairing') !== false, 'Rollback OAuth test');
    wp_cache_flush();
    mekedeRun($fixtures);
} finally {
    remove_filter('query', $savepoints);
    $rolledBack = $wpdb->query('ROLLBACK');
    foreach (new DirectoryIterator($uploads) as $file) {
        if ($file->isFile() && !$file->isLink()) {
            unlink($file->getPathname());
        }
    }
    rmdir($uploads);
}
mekedeCheck($rolledBack !== false && $wpdb->get_var($postCount) === $initialPosts && !is_dir($uploads),
    'Test products or uploads were left behind');
foreach (['items', 'jobs', 'ledger', 'events'] as $name) {
    mekedeCheck($wpdb->get_var('SELECT COUNT(*) FROM ' . Store::table($name)) === '0', 'Test rollback failed');
}
echo "MEKEDE WordPress integration passed\n";
