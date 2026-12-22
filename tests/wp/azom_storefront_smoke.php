<?php
// Offline template fixture: actual Core hooks, HTML API and responsive image selection,
// synthetic requests, media metadata and theme. No WordPress installation is booted.
defined('STDIN') || exit;
define('ABSPATH', rtrim($argv[1], '/\\') . '/');
define('WPINC', 'wp-includes');
$includes = ABSPATH . WPINC . '/';
require $includes . 'plugin.php';
require $includes . 'shortcodes.php';
require $includes . 'template.php';
require $includes . 'class-wp-token-map.php';
require $includes . 'utf8.php';
foreach (['attribute-token', 'span', 'doctype-info', 'text-replacement', 'decoder', 'tag-processor'] as $name) {
    require $includes . 'html-api/class-wp-html-' . $name . '.php';
}
require $includes . 'media.php';

$fixture = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
$_SERVER['REQUEST_METHOD'] = $fixture['method'] ?? 'GET';
function __(string $s): string {return $s;}
function _doing_it_wrong($name, $message, $version) {throw new Exception($name . ' ' . $message);}
function wp_kses_uri_attributes() {return ['src','href'];}
function esc_url($s) {return htmlspecialchars($s, ENT_QUOTES, 'UTF-8');}
function esc_attr($s) {return htmlspecialchars($s, ENT_QUOTES, 'UTF-8');}
function esc_url_raw($s) {return $s;}
function wp_json_encode($v, $flags = 0) {return json_encode($v, $flags | JSON_THROW_ON_ERROR);}
function wp_parse_url($url, $component) {return parse_url($url, $component);}
function wp_basename($file) {return basename($file);}
function trailingslashit($dir) {return rtrim($dir, '/') . '/';}
function wp_fuzzy_number_match($a, $b, $precision = 1) {return abs($a - $b) <= $precision;}
function is_ssl() {return true;}
function home_url() {return 'https://' . ($GLOBALS['fixture']['host'] ?? 'azom.dk');}
function get_template() {return $GLOBALS['fixture']['theme'] ?? 'azom-no-woocommerce-26-1-5';}
function get_template_directory_uri() {return home_url() . '/wp-content/themes/' . get_template();}
function wp_get_upload_dir() {
    return [
        'baseurl' => $GLOBALS['fixture']['baseurl'] ?? home_url() . '/wp-content/uploads',
        'basedir' => $GLOBALS['fixture']['directory'] ?? __DIR__ . '/no-such-fixture',
        'error' => $GLOBALS['fixture']['error'] ?? false,
    ];
}
function wp_get_attachment_metadata($id) {return $GLOBALS['fixture']['media'][$id] ?? false;}
function get_attached_file($id, $unfiltered = false) {
    return wp_get_upload_dir()['basedir'] . '/' . wp_get_attachment_metadata($id)['file'];
}
function update_meta_cache($type, $ids) {$GLOBALS['batches'][] = [$type, $ids];}
function is_admin() {return !empty($GLOBALS['fixture']['admin']);}
function wp_doing_ajax() {return !empty($GLOBALS['fixture']['ajax']);}
function wp_is_json_request() {return !empty($GLOBALS['fixture']['json']);}
function is_feed() {return !empty($GLOBALS['fixture']['feed']);}
function is_embed() {return false;}
function is_trackback() {return false;}
function is_robots() {return false;}
function is_preview() {return !empty($GLOBALS['fixture']['preview']);}
function is_customize_preview() {return false;}
function is_404() {return !empty($GLOBALS['fixture']['not_found']);}
function is_account_page() {return !empty($GLOBALS['fixture']['account']);}
function is_checkout() {return !empty($GLOBALS['fixture']['checkout']);}
function is_cart() {return !empty($GLOBALS['fixture']['cart']);}
function is_post_type_archive($type) {return !empty($GLOBALS['fixture']['shop']);}
function is_tax($type) {return !empty($GLOBALS['fixture']['category']);}
function is_search() {return false;}
function is_front_page() {return !empty($GLOBALS['fixture']['front']);}
function get_queried_object_id() {return $GLOBALS['fixture']['page_id'] ?? 3918;}
function is_singular($type) {return !empty($GLOBALS['fixture']['product']);}
function is_page($slug) {
    $current = $GLOBALS['fixture']['slug'] ?? (!empty($GLOBALS['fixture']['guide']) ? 'instruktioner' : '');
    return in_array($current, (array) $slug, true);
}
function plugins_url($file, $plugin) {return '/plugin/' . $file;}
function wp_enqueue_style($id, $url, $dependencies, $version) {$GLOBALS['styles'][] = $url;}
function wp_enqueue_script($id, $url, $dependencies, $version, $options) {$GLOBALS['scripts'][] = $url;}
function get_option($name, $default = false) {
    return $name === 'azom_dk_storefront_controls' ? ($GLOBALS['fixture']['controls'] ?? []) : $default;
}
function wp_add_inline_style($id, $css) {$GLOBALS['inline'][] = $css;}
function wp_print_inline_script_tag($script, $attrs) {$GLOBALS['head'][] = $script;}

if (!empty($fixture['disabled'])) define('AZOM_DK_STOREFRONT_DISABLED', true);
if (!empty($fixture['editor'])) $_GET['elementor-preview'] = '3918';
if (!empty($fixture['covers'])) {
    require dirname(__DIR__, 2) . '/wordpress-plugin/azom-produktsida/includes/mobile-images.php';
}
add_action('wp_before_include_template', 'wp_start_template_enhancement_output_buffer', 1000);
if (!empty($fixture['seo'])) {
    require dirname(__DIR__, 2) . '/wordpress-plugin/azom-dk-seo/azom-dk-seo.php';
    if (is_front_page()) add_action('wp_head', 'AzomDK\Search\hero_image', 2);
    AzomDK\Search\register_html_filter('AzomDK\Search\enhance');
}
if (empty($fixture['inactive'])) {
    require dirname(__DIR__, 2) . '/wordpress-plugin/azom-site-azom-dk/azom-site-azom-dk.php';
}
if (!empty($fixture['render_panel'])) {
    require_once $includes . 'general-template.php';
    function current_user_can($permission) {
        return $permission === 'manage_options' && !empty($GLOBALS['fixture']['admin']);
    }
    function admin_url($path) {return '/wp-admin/' . $path;}
    function esc_html($s) {return htmlspecialchars($s, ENT_QUOTES, 'UTF-8');}
    function wp_nonce_field($action) {} // No real users or submissions in this fixture.
    ob_start();
    AzomDK\StorefrontControls\panel();
    echo wp_json_encode(['html' => ob_get_clean()]);
    exit;
}
if (!empty($fixture['nested_buffer'])) {
    // A second output handler may wrap the Danish template before our hook runs.
    add_action('wp_before_include_template', static function () {
        ob_start(static fn(string $html): string => $html . '<!-- prior handler -->');
    }, 1001);
}
do_action('wp');
if (!empty($fixture['stream'])) add_filter('wp_should_output_buffer_template_for_enhancement', '__return_false');
function __return_false() {return false;}
ob_start();
$outer_level = ob_get_level();
do_action('wp_before_include_template', __FILE__);
$buffered = (bool) did_action('wp_template_enhancement_output_buffer_started');
$handlers = array_slice(ob_list_handlers(), $outer_level);
do_action('wp_enqueue_scripts');
ob_start();
do_action('wp_head');
$head_markup = ob_get_clean();
foreach ($fixture['media'] ?? [] as $id => $meta) {
    if (isset($meta['from_id'])) {
        if ($id !== apply_filters($meta['from_id'], $id)) throw new Exception('ID changed');
        continue;
    }
    $src = $meta['url'] ?? wp_get_upload_dir()['baseurl'] . '/' . $meta['file'];
    if ($src !== apply_filters('wp_get_attachment_url', $src, $id)) throw new Exception('URL changed');
}
echo $fixture['html'] ?? '';
do_action('wp_footer');
$start = hrtime(true);
while (ob_get_level() > $outer_level) ob_end_flush();
$output = ob_get_clean();
$elapsed = hrtime(true) - $start;
echo wp_json_encode([
    'html' => $output, 'buffered' => $buffered, 'elapsed_ns' => $elapsed,
    'handlers' => $handlers, 'head_markup' => $head_markup,
    'styles' => $styles ?? [], 'head' => $head ?? [],
    'scripts' => $scripts ?? [], 'inline' => $inline ?? [], 'batches' => $batches ?? [],
    'preloads' => apply_filters('wp_preload_resources', []),
]);
