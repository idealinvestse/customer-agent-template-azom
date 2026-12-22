<?php
declare(strict_types=1);

use Azom\Mekede\Editor;
use Azom\Mekede\Fetch;
use Azom\Mekede\Settings;
use Azom\Mekede\Studio;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
define('Azom\Mekede\ROOT_URL', 'https://www.mekede.com/');
foreach (['Fetch', 'Settings', 'Studio', 'Editor'] as $module) {
    require_once __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/' . $module . '.php';
}
function sanitize_text_field(string $value): string { return trim($value); }
function sanitize_textarea_field(string $value): string { return trim($value); }
function must(bool $ok, string $test): void
{
    if (!$ok) {
        throw new LogicException($test);
    }
}
function blocked(callable $fn): void
{
    try {
        $fn();
    } catch (RuntimeException) {
        return;
    }
    throw new LogicException('Expected an invalid value to be rejected');
}

$rules = Fetch::rules("\xEF\xBB\xBFUser-Agent: *\nDisallow: /unsafe/\nAllow: /unsafe/ok$\nCrawl-delay: 2.2\n");
must($rules['delay'] === 3 && !Fetch::allowed($rules, '/unsafe/folder'), 'Honor exclusions and crawl delay');
must(Fetch::allowed($rules, '/unsafe/ok') && !Fetch::allowed($rules, '/unsafe/ok/extra'), 'Anchored exception');
$exact = Fetch::rules("User-Agent: *\nDisallow: /\nUser-agent: AzomCatalogue\nDisallow: /*test$\n");
must(Fetch::allowed($exact, '/path') && !Fetch::allowed($exact, '/badtest'), 'Named crawler rules and wildcards');
blocked(fn() => Fetch::rules("User-agent: *\nDisallow: " . str_repeat('*', 17)));

foreach (['', '-1', '+0.1', '00.10', '1e2', '1,234', '10000', '2 320'] as $invalid) {
    blocked(fn() => Settings::money($invalid));
}
must(Settings::money('12,3') === 12300000 && Settings::money('9999.99') === 9999990000
    && Settings::money('0') === 0, 'Strict decimal budgets in microdollars');
$rules = Settings::parseRules("P7 = AZOM K1\nP70=K2");
must(Settings::match(['title' => 'Model P70'], $rules) === 'K2', 'Only whole explicit model names match');
must(Settings::match(['title' => 'BMW model', 'category' => 'P70 Series'], $rules) === 'K2', 'Source series can come from the breadcrumb');
must(Settings::match(['title' => 'P7 module', 'category' => 'P70 Series'], $rules) === '', 'Rules cannot disagree between title and category');
foreach (['P7/P70', 'P73', 'BMW E87', 'MEKEDE'] as $title) {
    must(Settings::match(compact('title'), $rules) === '', 'No guessed or conflicting series');
}
blocked(fn() => Settings::parseRules("P7=K1\np7=K2"));
blocked(fn() => Settings::parseRules("P7=.*"));
$hero = 'https://www.mekede.com/uploads/allimg/230626/3-2306261A5450-L.jpg';
$photo = 'https://www.mekede.com/uploads/230626/3-2306261A6102I.jpg';
must(Studio::preferred([$hero, $photo]) === 1 && Studio::preferred([$photo, $hero]) === 0
    && Studio::preferred([$hero]) === 0 && Studio::preferred([]) === 0, 'Prefer a suitable photo over a promo tile');
$data = array_fill_keys(array_keys(Editor::FIELDS), 'Til bilen');
$data['title'] = 'AZOM bilradio';
$data['configuration'] = '';
$data['specs'] = ['RAM' => '4 GB', 'price' => '19 kr'];
must(Editor::copy($data)['extracted_specs'] === ['RAM' => '4 GB'], 'Use only known specification fields');
foreach (['<script>', '[shortcode]', 'https://vendor.invalid/', 'www.invalid.test', str_repeat('ä', 601)] as $invalid) {
    blocked(fn() => Editor::copy(['short' => $invalid] + $data));
}
blocked(fn() => Editor::copy(['title' => 'Other Brand'] + $data));
echo "MEKEDE policy checks passed\n";
