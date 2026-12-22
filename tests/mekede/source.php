<?php
declare(strict_types=1);

// Run with php tests/mekede/source.php. Synthetic data only. No WP or network access.
use Azom\Mekede\AICopy;
use Azom\Mekede\Catalogue;
use Azom\Mekede\Source;
use Azom\Mekede\Store;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/AI.php';

set_error_handler(static function (int $severity, string $message, string $file, int $line): never {
    throw new ErrorException($message, 0, $severity, $file, $line);
});

function sourceSame(mixed $actual, mixed $expected, string $reason): void
{
    if ($actual !== $expected) {
        throw new RuntimeException($reason . ' ' . var_export(compact('actual', 'expected'), true));
    }
}

$home = 'https://www.mekede.com';
$article = $home . '/Volvo02/7351.html';
$upload = $home . '/uploads/demo/';
sourceSame(Source::canonical('http://mekede.com/index.html'), $home . '/', 'Legacy homepage');
sourceSame(Source::canonical('//www.MEkede.com/MN-X'), $home . '/MN-X/', 'Preserve case');
sourceSame(Source::canonical('For Skoda'), $home . '/For%20Skoda/', 'Spaces in category names');
sourceSame(Source::canonical('/For%20Skoda/'), $home . '/For%20Skoda/', 'Repeated normalization');
sourceSame(Source::canonical('/Volvo02/7351.html?utm_source=x#view'), $article, 'Tracking and fragments');
sourceSame(Source::canonical('7351.html', $home . '/Volvo02/'), $article, 'Relative product');
sourceSame(Source::canonical('../Volvo02/7351.html', $home . '/bc8/'), $article, 'Relative parent');
sourceSame(Source::canonical('?page=3', $home . '/bc8/'), $home . '/bc8/?page=3', 'Numeric page');
sourceSame(Source::canonical('/robots.txt'), $home . '/robots.txt', 'Robot rules');
sourceSame(Source::canonical('x', 'https://elsewhere.test/'), '', 'Untrusted base');
sourceSame(Source::asset('../uploads/demo/item%20one.JPEG?v=42', $article), $upload . 'item%20one.JPEG', 'Photo');
sourceSame(Source::asset('http://mekede.com/uploads/demo/high.webp'), $upload . 'high.webp', 'Legacy asset');
foreach ([
    '', '#', 'javascript:void(0)', 'https://www.mekede.com.attacker.test/x/', '//127.0.0.1/',
    'https://user:pass@www.mekede.com/', 'https://www.mekede.com@elsewhere.test/uploads/demo/x.jpg',
    'https://www.mekede.com:8443/uploads/demo/x.png', 'http://www.mekede.com\@example.test/x/',
    'https://www.mekede.com./uploads/x.jpg', 'file:///uploads/x.jpg', '/bc8/%2e%2e/news/',
    '/uploads/%252e%252e/secret.jpg', '/uploads/pic%0a.jpg', '/uploads/%2f..%2fother.jpg', '/uploads/code.php.jpg',
    '/uploads/foo.SVG', '/static/icons/share.png', '/uploads/logo.jpg', '/uploads/no.png.php',
    '/video/5.html', '/aboutus/', '/news/900.html', '/bc8/?url=http://elsewhere.test', "/q4/\n",
] as $bad) {
    sourceSame(Source::canonical($bad), '', 'Refuse page ' . $bad);
    sourceSame(Source::asset($bad), '', 'Refuse image ' . $bad);
}

$index = <<<'HTML'
<html><body>
<div class="banner"><a href="/qa10/351.html"><img src="/uploads/demo/ad.jpg"></a></div>
<div class="list_type">
 <h1>Product List</h1>
 <li>
  <a href="/bc8/">9/10inch Big Screen Model</a>
  <p><a href="/Volvo02">/For Volvo</a><a href="/For Skoda">/For Skoda</a></p>
  <a href="/bc16/">9/10inch frame+cables</a>
  <p><a href="/Honda04">/Honda</a></p>
  <a href="/video/">Support</a>
  <p><a href="/M7_Series">M7 Series</a><a href="/MSeries">MS Series</a></p>
  <a href="/news/">News</a>
  <a href="/FutureUnits/">Future Units</a>
 </li>
</div>
<ul class="list_pro">
 <li><a href="/Volvo02/7351.html"><img src="/uploads/demo/front.jpg"><span>/Volvo V90 2017-2019</span></a>
 <a href="/Honda04/818.html"><img alt="Honda Civic 2017+" src="/uploads/demo/frame.png"></a>
 <a href="/bc12/917.html">Camera</a><a href="//other.test/Q/14.html">No</a>
 <a href="/news/30.html">News</a><a href="/FutureUnits/3032.html">Demo head unit</a></li>
 <div class="page_style_dh"><ul class="pagination">
  <li><a href="javascript:void(0)">First</a><a href="list_40_2.html">2</a>
  <a href="?page=3">3</a><a href="/other/">Wrong</a></li>
 </ul></div>
</ul>
<footer><a href="/qa10/111.html">Extra</a></footer>
</body></html>
HTML;
$result = Source::parse($index, $home . '/bc8/');
sourceSame($result['product'], null, 'Never infer a product from the category heading');
$links = array_column($result['links'], null, 'url');
sourceSame(count($links), 11, 'Only catalog navigation, pagination and cards');
sourceSame($links[$article]['category'], '9/10inch Big Screen Model / For Volvo', 'Keep parent and make');
sourceSame($links[$article]['product_kind'], 'player', 'Vehicle head unit');
sourceSame($links[$article]['image'], $upload . 'front.jpg', 'Thumbnail');
sourceSame($links[$home . '/Honda04/818.html']['title'], 'Honda Civic 2017+', 'Alt fallback');
sourceSame($links[$home . '/Honda04/818.html']['product_kind'], 'accessory', 'Vehicle frame');
sourceSame($links[$home . '/FutureUnits/3032.html']['kind'], 'product', 'Unseen product family');
sourceSame($links[$home . '/FutureUnits/']['kind'], 'index', 'Unseen category');
sourceSame($links[$home . '/For%20Skoda/']['kind'], 'index', 'Nested category');
sourceSame($links[$home . '/bc8/list_40_2.html']['kind'], 'index', 'Static list pagination');
sourceSame($links[$home . '/bc8/?page=3']['kind'], 'index', 'Query pagination');

$detail = <<<'HTML'
<h1>Product List</h1><a href="/bc7/120.html">Banner</a><img src="/uploads/demo/banner.jpg">
<div id="detailed">
 <div class="location"><a href="/">Home</a><a href="/Volvo02/">/For Volvo</a>
 <a href="/Volvo02/7351.html">Short name</a></div>
 <h1>/Volvo V90 (2017 – 2019) 12.3inch</h1>
 <img src="/uploads/demo/front.jpg">
 <div class="cont">
  <div data-title="Key Feature">
   <p>Android 14</p><p>1920x1080</p><img src="http://mekede.com/uploads/demo/display.jpg">
   <a href="/Volvo02/7352.html">Related Android 10 unit</a>
   <a href="//elsewhere.test/42.html">No</a>
   <script>alert("wrong")</script><style>body{display:none}</style>
   <p>[shortcode] &lt;script&gt; test@example.test</p>
  </div>
  <div data-title="Main Parameter" style="display:none">
   <img data-src="/uploads/demo/diagram.jpg" src="/uploads/demo/loading.jpg">
   <table><tr><th>CPU</th><td>Example X</td><th>RAM</th><td>8 GB</td></tr></table>
   ROM: 128 GB<br>Bluetooth：5.2
   <dl><dt>Weight</dt><dd>980 g</dd></dl>
   <p>Phone: +0000</p>
  </div>
  <div data-title="Picture Gallery">
   <a href="/uploads/demo/front.jpg"><img src="/uploads/demo/small.jpg"></a>
   <a href="/uploads/demo/back.jpg"><img src="/uploads/demo/back-small.jpg"></a>
   <img src="/uploads/demo/diagram.jpg">
   <a href=""><img src=""></a>
   <img src="//elsewhere.test/uploads/test.jpg">
  </div>
  <div data-title="Video"><img src="/uploads/demo/watch.jpg"></div>
  <div data-title="What car fit ?"><img src="/uploads/demo/fit.png"></div>
 </div>
</div>
<footer><img src="/uploads/demo/social.jpg">Contact us</footer>
HTML;
$result = Source::parse($detail, $article);
$product = $result['product'];
sourceSame(array_column($result['links'], 'url'), [$home . '/Volvo02/7352.html'], 'Linked model in feature panel');
sourceSame($product['external_id'], '7351', 'Stable numeric supplier article ID');
sourceSame($product['title'], 'Volvo V90 (2017 – 2019) 12.3inch', 'Detailed heading');
sourceSame($product['kind'], 'player', 'Model-based head unit');
sourceSame([$product['brand'], $product['model'], $product['years']], ['Volvo', 'V90', '2017-2019'], 'Fitment');
sourceSame($product['gallery'], [$upload . 'front.jpg', $upload . 'back.jpg'], 'Full-size photos only');
sourceSame($product['spec_images'], [$upload . 'diagram.jpg', $upload . 'fit.png'], 'Parameter panels');
sourceSame($product['detail_images'], [$upload . 'display.jpg'], 'Feature panels');
sourceSame($product['images'], array_merge($product['gallery'], $product['spec_images'], $product['detail_images']), 'All evidence');
sourceSame($product['specs']['RAM'], '8 GB', 'RAM row');
sourceSame($product['specs']['Lagerplads'], '128 GB', 'ROM label');
sourceSame($product['specs']['Bluetooth'], '5.2', 'Unicode colon');
sourceSame($product['specs']['Processor'], 'Example X', 'CPU row');
sourceSame($product['specs']['Vægt'], '980 g', 'Definition list');
sourceSame($product['specs']['Skærmstørrelse'], '12,3″', 'Screen size');
sourceSame($product['specs']['Opløsning'], '1920 × 1080', 'Resolution');
sourceSame($product['specs']['Styresystem'], 'Android 14', 'System');
sourceSame($product['warnings'], [], 'Complete data');
sourceSame(preg_match('/alert|<|>|@|shortcode|body\{|0000|Contact us/i', $product['text']), 0, 'No scripts, contacts or shortcodes');
sourceSame(Source::parse($detail, $home . '/Volvo02/7352.html')['product'], null, 'Misrouted breadcrumb');
sourceSame(Source::parse($detail, 'https://elsewhere.test/Volvo02/7351.html')['product'], null, 'Untrusted host');
sourceSame(Source::parse($index, $article)['product'], null, 'Soft error page');
sourceSame(Source::parse('<!ENTITY x SYSTEM "file:///never">' . $detail, $article)['product'], null, 'No entities');
sourceSame(Source::parse(str_repeat('a', 2 * 1024 * 1024) . $detail, $article)['product'], null, 'HTML ceiling');
$malformed = str_replace('<p>Android 14</p>', str_repeat('[', 100000) . '<br>Android 14', $detail);
sourceSame(Source::parse($malformed, $article)['product']['specs']['Styresystem'], 'Android 14', 'Bound malformed input per field');
$extra = str_replace('Android 14', str_repeat('å', 4096), $detail);
sourceSame(preg_match('//u', Source::parse($extra, $article)['product']['text']), 1, 'Valid UTF-8 after limiting');

$photoOnly = '<div id="detailed"><h1>%s</h1><img src="/uploads/demo/photo.jpg">'
    . '<div data-title="Main Parameter"><img alt="RAM: 512 GB" src="/uploads/demo/spec.jpg"></div></div>';
foreach ([
    ['Volvo04', 'Volvo V90 2017-2019', 'accessory', 'Volvo', 'V90', '2017-2019'],
    ['Volvo02', 'Volvo V90 2017-2019', 'player', 'Volvo', 'V90', '2017-2019'],
    ['MN-X', 'BMW X1 F48 (2016-2017)', 'player', 'BMW', 'X1 F48', '2016-2017'],
    ['Toyota02', 'M700S For Toyota RAV4 2015+', 'player', 'Toyota', 'RAV4', '2015+'],
    ['For%20Skoda', 'ŠKODA Octavia 2018+', 'player', 'Škoda', 'Octavia', '2018+'],
    ['Products', 'Tesla style 10inch', 'player', '', '', ''],
    ['BMW02', 'BMW X1 2016-2', 'player', 'BMW', '', ''],
    ['bc12', 'Reverse Camera', 'accessory', '', '', ''],
    ['q9', 'Portable Navigator', 'accessory', '', '', ''],
    ['q8', 'Model 402', 'player', '', '', ''],
    ['bc18', 'Model 006', 'player', '', '', ''],
    ['--Audi%20A3', 'Audi A3', 'player', 'Audi', 'A3', ''],
    ['-For%20BMW%20Series', 'BMW E87', 'player', 'BMW', 'E87', ''],
    ['For%20Benz%20Series', 'Benz W211', 'player', 'Mercedes-Benz', 'W211', ''],
    ['For%20M700S%2002', 'Model 009', 'player', '', '', ''],
    ['For%20M700S', 'Camera', 'accessory', '', '', ''],
    ['Volvo02', 'Volvo V90 2017-2019 Android car stereo with 360 camera', 'player', 'Volvo', 'V90', '2017-2019'],
    ['Volvo02', 'Camera for car stereo', 'accessory', '', '', ''],
    ['Volvo04', 'Volvo V90 car radio with cables', 'accessory', 'Volvo', 'V90', ''],
    ['Volvo02', 'Volvo V90 2017 to 2019', 'player', 'Volvo', 'V90', '2017-2019'],
    ['Volvo02', 'Volvo V90 2017 to present', 'player', 'Volvo', 'V90', '2017+'],
    ['Volvo02', 'Volvo V90 2019-2017', 'player', 'Volvo', '', ''],
    ['Volvo02', '2010-2012 Volvo V90 2017-2019', 'player', 'Volvo', '', ''],
    ['KIA01', '2017-19 Kia Rio', 'player', 'Kia', 'Rio', '2017-19'],
    ['Peugeot02', 'Peugeot 2008 2014-2016', 'player', 'Peugeot', '2008', '2014-2016'],
    ['Mazda01', 'MAZDA6 2002-2008', 'player', 'Mazda', '6', '2002-2008'],
    ['VW02', 'VW Volkswagen Beetle 2005-2013', 'player', 'Volkswagen', 'Beetle', '2005-2013'],
    ['BMW02', 'BMW X5, models from 2014 - 2017', 'player', 'BMW', 'X5', '2014-2017'],
    ['Audi02', 'Audi TT (8J) 2006-2014', 'player', 'Audi', 'TT (8J)', '2006-2014'],
    ['qqw10', 'DUDU Host', 'player', '', '', ''],
    ['Novel', 'New gadget', 'unknown', '', '', ''],
] as [$section, $name, $kind, $brand, $model, $years]) {
    $item = Source::parse(sprintf($photoOnly, $name), "$home/$section/144.html")['product'];
    sourceSame([$item['kind'], $item['brand'], $item['model'], $item['years']], [$kind, $brand, $model, $years], $name);
    $fromTitle = $name === 'Tesla style 10inch' ? ['Skærmstørrelse' => '10″'] : [];
    sourceSame($item['specs'], $fromTitle, 'Use only visible title facts, never alt labels');
    sourceSame(str_contains(implode(' ', $item['warnings']), 'bilderna'), true, 'Explicit image evidence warning');
}
$multiple = Source::parse(sprintf($photoOnly, 'For BMW X1 2010-2012 BMW X5 2016-2018'), $article)['product'];
sourceSame([$multiple['model'], $multiple['years']], ['', ''], 'Do not collapse different fitments');
$different = str_replace('<p>Android 14</p>', '<p>RAM: 2 GB</p>', $detail);
$multiple = Source::parse($different, $article)['product'];
sourceSame(isset($multiple['specs']['RAM']), false, 'Conflicting values require review');
sourceSame($multiple['spec_conflicts'], ['RAM'], 'Expose structured conflict for copy validation');
sourceSame(str_contains(implode(' ', $multiple['warnings']), 'RAM'), true, 'Conflicting label');
foreach (['2005–09' => '2005-09', '2005 TO 2009' => '2005-2009', '2005 ~ 2009' => '2005-2009',
    '2016 to present' => '2016+', '2014-2018, 2020+' => '2014-2018, 2020+'] as $raw => $expected) {
    sourceSame(Source::normalizeYears($raw), $expected, 'Only normalize complete year ranges');
}
foreach (['Audi A4 (Left Hand Driver)' => 'rattens', 'BMW E87 2005-2011 NBT' => 'originalsystem'] as $name => $needle) {
    $item = Source::parse(sprintf($photoOnly, $name), $article)['product'];
    sourceSame(str_contains(implode(' ', $item['warnings']), $needle), true, 'Explicit fitment check');
}
$parameter = static fn(string $text) => Source::parse('<div id="detailed"><h1>Volvo V90</h1>'
    . '<div data-title="Main Parameter">' . $text . '</div></div>', $article)['product'];
$dimension = $parameter('<p>Dimensions: 200 x 150 mm</p>');
sourceSame($dimension['specs'], ['Mål' => '200 x 150 mm'], 'Millimetres are not screen pixels');
sourceSame($parameter('<p>Dimensions: 200 x 150</p><p>Display 1920 × 1080 px</p>')['specs']['Opløsning'],
    '1920 × 1080', 'Independent display resolution remains usable');
sourceSame($parameter('<p>Resolution: 200 x 150 mm</p>')['specs'], [], 'A misleading label does not override the unit');
sourceSame($parameter('<p>Screen Size: 10.1 inches</p><p>Display 10,1″</p>')['specs']['Skærmstørrelse'],
    '10,1″', 'Equivalent screen units are not contradictory');
$mismatch = $parameter('<p>Screen Size: 10.1 inches</p><p>9 inch Android 14</p><p>OS: Android 13</p>');
sourceSame($mismatch['spec_conflicts'], ['Skærmstørrelse', 'Styresystem'], 'A table cannot silently supersede conflicting prose');
foreach (['RAM: 4 / 8 GB' => 'RAM', 'Storage: 64 GB or 128 GB' => 'Lagerplads',
    'RAM: 4GB,8GB' => 'RAM',
    '9/10 inch' => 'Skærmstørrelse', 'Android 13/14' => 'Styresystem',
    'Resolution: 1280x720 / 1920x1080' => 'Opløsning'] as $text => $label) {
    $variant = $parameter($text);
    sourceSame(isset($variant['specs'][$label]), false, 'Do not select a configuration from ' . $text);
    sourceSame(in_array($label, $variant['spec_conflicts'], true), true, 'Block disputed facts in AI copy');
}
$variant = $parameter('<p>RAM: 4 GB</p><p>2GB + 32GB, 4GB+64GB</p>');
sourceSame($variant['spec_conflicts'], ['RAM', 'Lagerplads'], 'Memory bundles override a single advertised option');
sourceSame($parameter('<p>RAM: 4 GB</p><p>4GB+64GB</p>')['specs']['RAM'], '4 GB', 'One configuration is unambiguous');
$message = ['title' => '{{navn}} bilradio', 'short' => 'En radio til bilen.', 'description' => 'Se, om den passer i din bil.',
    'seo_title' => '{{navn}} bilradio', 'seo_description' => 'En radio til din bil.', 'alt' => 'Bilradio', 'warnings' => [],
    'extracted_specs' => [
        ['label' => 'Opløsning', 'value' => '200 x 150', 'source' => 0, 'evidence' => '200 x 150'],
        ['label' => 'RAM', 'value' => '128 GB', 'source' => 1, 'evidence' => 'RAM 4 GB ROM 128 GB'],
        ['label' => 'Lagerplads', 'value' => '128 GB', 'source' => 1, 'evidence' => 'ROM 128 GB'],
    ]];
sourceSame((new AICopy($dimension, '', 1))->validate($message)['extracted_specs'], ['Lagerplads' => '128 GB'],
    'Do not promote cropped dimensions or a neighboring storage capacity to another property');
$mass = '<ul class="list_pro">';
for ($i = 1; $i <= 1200; $i++) {
    $mass .= '<a href="/q4/' . $i . '.html">Item</a>';
}
sourceSame(count(Source::parse($mass . '</ul>', $home . '/q4/')['links']), 1000, 'Bound discovery');
$media = '<div id="detailed"><h1>Model</h1><div data-title="Key Feature">';
for ($i = 1; $i <= 200; $i++) {
    $media .= '<img src="/uploads/demo/image-' . $i . '.png">';
}
$item = Source::parse($media . '</div></div>', $article)['product'];
sourceSame(count($item['images']), 128, 'Bound media');
sourceSame(count($item['gallery']), 0, 'Never promote diagrams to photos');
sourceSame(str_contains(implode(' ', $item['warnings']), 'Bildlistan'), true, 'Warn on media ceiling');

// Exercise the real record, comparison and mapping methods with one in-memory catalogue row.
define('DB_NAME', 'synthetic');
define('ARRAY_A', 'ARRAY_A');
define('WEEK_IN_SECONDS', 604800);
define('Azom\Mekede\ROOT_URL', $home . '/');
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Store.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Settings.php';
require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/Catalogue.php';
function get_option(string $key, mixed $default): mixed
{
    return $key === 'azmk_settings' ? ['rules' => ['Alpha' => 'A', 'Bravo' => 'B']] : $default;
}
function wp_json_encode(array $data, int $options): string { return json_encode($data, $options | JSON_THROW_ON_ERROR); }
function sanitize_text_field(string $value): string { return $value; }
function sanitize_key(string $value): string { return $value; }
function get_current_user_id(): int { return 0; }
$wpdb = new class {
    public string $prefix = 'test_';
    public int $insert_id = 1;
    public array $row = [];
    public int $jobs = 0;
    public string $last_error = '';
    public function prepare(string $sql, mixed ...$args): string { return $sql; }
    public function get_var(string $sql): int
    {
        return str_starts_with($sql, 'SELECT id FROM') ? (int) (bool) $this->row : 1;
    }
    public function get_row(string $sql, string $format): array { return $this->row; }
    public function get_results(string $sql, string $format): array { return [$this->row]; }
    public function query(string $sql): int
    {
        sourceSame(str_starts_with($sql, 'INSERT INTO test_azmk_jobs'), true, 'Only insert discovery jobs');
        return ++$this->jobs;
    }
    public function insert(string $table, array $data): int
    {
        if ($table === 'test_azmk_items') {
            $this->row = $data + ['id' => 1, 'state' => 'new', 'revision' => 1, 'wc_id' => 0];
        }
        return 1;
    }
    public function update(string $table, array $data, array $where): int
    {
        sourceSame(array_intersect_assoc($where, $this->row), $where, 'Compare before catalogue update');
        $this->row = $data + $this->row;
        return 1;
    }
};
$fixture = $parameter('<p>RAM: 4 GB</p>');
Catalogue::record($fixture, 'Alpha');
sourceSame(Store::one(1)['series'], 'A', 'Initial category selects an explicit rule');
Catalogue::record($fixture);
sourceSame(Store::one(1)['revision'], 1, 'A direct scan without a breadcrumb retains the listing category');
$fixture['years'] = '2017-2019';
Catalogue::record($fixture, 'Alpha');
sourceSame(Store::one(1)['state'], 'new', 'An improved interpretation does not park a never-prepared row');
$fixture['warnings'][] = 'Ny varning';
Catalogue::record($fixture, 'Alpha');
sourceSame(Store::one(1)['source']['warnings'], $fixture['warnings'], 'Update warnings without a false change task');
Catalogue::record($fixture, 'Bravo');
$changed = Store::one(1);
sourceSame([$changed['category'], $changed['series'], $changed['previous']['category']], ['Bravo', 'B', 'Alpha'],
    'A category change alone refreshes the automatic series while retaining previous evidence');
$fixture['title'] = 'Alpha';
Catalogue::record($fixture, 'Bravo');
sourceSame(Store::one(1)['series'], '', 'A conflicting title and category clear the previous automatic choice');
$manual = ['series_override' => true, 'kind_override' => true, 'copy' => ['title' => 'AZOM kladde']];
Store::save(Store::one(1), ['series' => 'Manual', 'kind' => 'accessory', 'state' => 'draft', 'wc_id' => 31, 'work' => $manual]);
$fixture['url'] = $home . '/Volvo03/7351.html';
Catalogue::record($fixture, 'Bravo');
$moved = Store::one(1);
sourceSame([$moved['state'], $moved['source']['url'], $moved['previous']['url'], $moved['wc_id'], $moved['work']],
    ['changed', $fixture['url'], $article, 31, $manual], 'Moving a page flags the draft and preserves its contents');
Catalogue::record($fixture, 'Alpha');
$mapped = Store::one(1);
sourceSame([$mapped['series'], $mapped['kind'], $mapped['previous']['url']], ['Manual', 'accessory', $article],
    'Repeated changes preserve original evidence and manual mappings');
$light = new ReflectionMethod(Catalogue::class, 'expand');
$link = ['url' => $fixture['url'], 'title' => 'Alpha', 'category' => 'Parent / Alpha', 'kind' => 'product', 'product_kind' => 'player'];
$light->invoke(null, [$link], 'test', false);
sourceSame($wpdb->jobs, 0, 'A parent path on the listing does not trigger a repeat scan');
$light->invoke(null, [['url' => $article] + $link], 'test', false);
$light->invoke(null, [['category' => 'Bravo'] + $link], 'test', false);
sourceSame($wpdb->jobs, 2, 'Light scan revisits a moved or recategorized page even when its title is unchanged');
$wpdb->row = [];
Catalogue::record($fixture, 'Frame + cables / For Volvo');
sourceSame(Store::one(1)['kind'], 'accessory', 'A missing breadcrumb must not auto-prepare a frame as a player');
Catalogue::record($fixture);
sourceSame(Store::one(1)['kind'], 'accessory', 'Refreshing by ID retains the previous listing exclusion');
restore_error_handler();
echo "MEKEDE source tests passed\n";
