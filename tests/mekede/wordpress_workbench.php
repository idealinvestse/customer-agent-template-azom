<?php
declare(strict_types=1);

use Azom\Mekede\Admin;
use Azom\Mekede\Budget;
use Azom\Mekede\Pricing;
use Azom\Mekede\Settings;
use Azom\Mekede\Store;
use Azom\Mekede\Woo;
use Azom\Mekede\Workbench;
use Azom\Mekede\Worker;

if (PHP_SAPI !== 'cli' || !defined('ABSPATH')) {
    exit(1);
}

function mekedeCatalogueTools(array $config, int $first, int $second, MekedeFixtures $fixtures): void
{
    global $wpdb;
    $table = Store::table('items');
    $requests = $fixtures->requests;
    $original = Settings::get();
    mekedeCheck($wpdb->query('SAVEPOINT workbench_cases') !== false, 'Isolate workbench review');
    $one = Store::one($first);
    $two = Store::one($second);
    $ref = $one['external_id'];
    $count = static fn(array $filters) => Store::browse($filters + ['kind' => 'player'], 24, 0, true);
    mekedeCheck(Store::yearSpan('1998–02') === [1998, 2002] && Store::yearSpan('2017 to present') === [2017, 2099]
        && Store::yearSpan('2019-13') === null && Store::yearSpan('2009-2012/2015') === null
        && Store::yearSpan('') === null, 'Do not invent a year for ambiguous, missing or inverted periods');
    mekedeCheck($count(['q' => 'Volvo V90 2018']) === 1 && $count(['year' => '2013']) === 1
        && $count(['year' => '2016']) === 0 && $count(['q' => '#' . $ref]) === 1
        && $count(['q' => 'Volvo %_']) === 0 && $count(['focus' => 'mapped']) === 2
        && $count(['focus' => 'unmapped']) === 0 && $count(['focus' => 'recent']) === 2,
        'Combine free text and precise range filters, safely escape LIKE and match exact supplier IDs');
    mekedeCheck($count(Admin::filters(['year' => 'oops'])) === 0, 'Invalid year does not expand the selection');
    $near = Store::neighbours($first, ['kind' => 'player']);
    $compare = ['mode' => 'compare', 'rows' => [$first => $one['revision'], $second => $two['revision']]];
    mekedeCheck(mekedePost('bulk', $compare)[0] === 'success'
        && $GLOBALS['mekede_redirect']['compare_ids'] === "$first,$second", 'Open a comparison of different supplier titles');
    $side = mekedeScreen(['compare_ids' => "$first,$second"], ['bulk']);
    mekedeCheck($side->query('//tr[@data-difference="1"]')->length >= 2 && !$side->query('//img')->length,
        'The comparison flags different fields without silently loading photos');
    mekedeRefused(static fn() => Workbench::compare("$first,$first"), 'olika');
    mekedeRefused(static fn() => Workbench::compare('1,2,3,4,5'), 'fyra');
    mekedeCheck($near['next'] === $second && !$near['previous'] && $near['total'] === 2, 'Filtered review position');
    $wp = wp_get_current_user();
    mekedeCheck(!Workbench::saved() && mekedePost('save_item', [], $one)[0] === 'success'
        && $count(['mine' => '1']) === 1 && Workbench::saved() === [$first], 'Personal shortlist');
    wp_set_current_user(0);
    mekedeCheck(!Workbench::saved() && $count(['mine' => '1']) === 0, 'No user may inherit someone else’s list');
    wp_set_current_user($wp->ID);
    mekedeCheck(mekedePost('bulk', ['mode' => 'drop', 'rows' => [$first => $one['revision']]])[0] === 'success'
        && !Workbench::saved() && Store::one($first) === $one, 'Removing a bookmark leaves the catalogue untouched');
    $previewArgs = ['scope_present' => '1', 'auto_scope' => 'selected', 'auto_brands' => ['Volvo'],
        'auto_fit' => '1', 'auto_mapped' => '1', 'rules' => "M700S = D6\nVolvo = MX"];
    $preview = Workbench::preview($previewArgs);
    mekedeCheck($preview['checked'] === 4 && $preview['conflicts'] === 2 && $preview['eligible'] === 0
        && $preview['changed'] >= 2 && Settings::get() === $original && Store::one($first) === $one,
        'Preview conflicts without changes or model calls');
    mekedeCheck(Workbench::preview(['rules' => 'M700S = D6'] + $previewArgs)['eligible'] === 2
        && !Workbench::preview(['auto_future' => '1', 'rules' => 'M700S = D6'] + $previewArgs)['eligible'],
        'Future-only scope excludes previously discovered players');
    mekedeRefused(static fn() => Workbench::preview(['auto_brands' => []] + $previewArgs), 'minst ett');
    mekedeRefused(static fn() => Workbench::preview(['auto_brands' => ['no such brand']] + $previewArgs), 'märke');

    $unlock = mekedeForm(mekedeScreen(['tab' => 'settings'], ['unlock']), 'unlock');
    $unlock['consent'] = '1';
    mekedeCheck(mekedeSubmit($unlock)[0] === 'success' && Settings::publishing(), 'An explicit, current admin unlock is valid');
    $settings = ['lock_publication' => '1', 'limit' => '100', 'per_day' => '2'] + $config;
    Settings::save($settings);
    mekedeCheck(!Settings::publishing() && mekedeSubmit($unlock)[0] === 'error'
        && Settings::get()['limit'] === 100000000 && !Settings::publishing(), 'Old consent cannot undo a new lock or budget');
    $again = mekedeForm(mekedeScreen(['tab' => 'settings'], ['unlock']), 'unlock');
    $again['consent'] = '1';
    mekedeCheck(mekedeSubmit($again)[0] === 'success', 'Fresh unlock form after budget adjustment');
    Settings::save($settings);
    mekedeCheck(mekedeSubmit($again)[0] === 'error' && !Settings::publishing(), 'Even identical values cannot revive stale consent');

    mekedeCheck(mekedePost('park', [], $one)[0] === 'success', 'Pause test player');
    Settings::save(['rules' => 'M700S = DN9'] + $settings);
    $parked = Store::one($first);
    mekedeCheck($parked['series'] === 'D7' && mekedePost('park', [], $parked)[0] === 'success'
        && Store::one($first)['series'] === 'DN9', 'Unparking recomputes rule-driven mappings');
    $old = Store::one($second);
    $groupSettings = ['rules' => '', 'auto' => '0'] + $settings;
    Settings::save($groupSettings);
    mekedeCheck(!Settings::autofillAllowed($old, Settings::get()), 'An automatic pipeline with obsolete series must stop');
    $one = Store::one($first);
    $two = Store::one($second);
    $selection = [$first => $one['revision'], $second => $two['revision']];
    $mass = ['context' => ['kind' => 'player'], 'rows' => $selection, 'mode' => 'series', 'group_series' => 'MANUAL'];
    mekedeCheck(mekedePost('bulk', $mass)[0] === 'success' && Store::one($first)['series'] === 'MANUAL'
        && Store::one($second)['work']['series_override'], 'Assign explicitly verified vacant series');
    $one = Store::one($first);
    $two = Store::one($second);
    $selection = [$first => $one['revision'], $second => $two['revision']];
    mekedeCheck(mekedePost('bulk', ['rows' => $selection, 'group_series' => 'REPLACE'] + $mass)[0] === 'error'
        && Store::one($first)['series'] === 'MANUAL', 'No silent override of prior choices');
    $group = ['settings_pin' => Settings::snapshot(Settings::get()), 'mode' => 'ai', 'rows' => $selection] + $mass;
    mekedeCheck(Workbench::capacity(Settings::get()) === 2 && mekedePost('bulk', $group)[0] === 'success'
        && Workbench::capacity(Settings::get()) === 0 && array_values(Worker::batches()) === [2],
        'Group cost estimate includes work already waiting for its first model call');
    $progress = Workbench::progress(Store::one($first));
    mekedeCheck($progress['queued'] && $progress['total'] === 2 && $progress['photos'] === 0
        && !isset($progress['urls']) && !isset($progress['token']), 'Only public stage counters are returned');
    $stop = mekedeForm(mekedeScreen(['tab' => 'queue'], ['stop_batch']), 'stop_batch');
    mekedeCheck(mekedeSubmit($stop)[0] === 'success' && !Worker::batches() && !Worker::summary()['waiting']
        && Workbench::capacity(Settings::get()) === 2 && !$fixtures->count('/v1/responses') && !Budget::usage()['spent'],
        'A cancelled batch retires the correct steps before any attempt is billed');
    foreach ([$first => '2008', $second => '3008'] as $id => $model) {
        $wpdb->update($table, ['brand' => 'Peugeot', 'model' => $model, 'title' => 'Peugeot ' . $model,
            'years' => $id === $first ? '2014-2016' : '2007-15'], ['id' => $id]);
    }
    mekedeCheck($count(['q' => 'Peugeot 2008']) === 1 && $count(['q' => 'Peugeot 2008 2015']) === 1
        && $count(['q' => 'Peugeot 3008 2012']) === 1 && $count(['q' => 'Peugeot 2008 2009']) === 0,
        'Peugeot model numbers and numeric years are independent');
    $wpdb->update($table, ['title' => 'Peugeot 3008'], ['id' => $first]);
    mekedeCheck($count(['focus' => 'variants']) === 2 && !$count(['focus' => 'mixed']), 'Shared title across two players');
    mekedeCheck($wpdb->query('ROLLBACK TO SAVEPOINT workbench_cases') !== false, 'Restore pre-review fixtures');
    wp_cache_flush();
    mekedeCheck($fixtures->requests === $requests && Settings::get() === $original, 'Review tools did not call suppliers or providers');
    mekedeCheck($wpdb->query('SAVEPOINT fit_hint') !== false, 'Isolate older parsing');
    $item = Store::one($first);
    $before = $item;
    $item['source']['years'] = '';
    $old = Store::save($item, ['years' => '', 'source' => $item['source']]);
    $scope = ['kind' => 'player', 'focus' => 'refine'];
    $candidate = Store::selection($scope);
    mekedeCheck(isset($candidate['_updates'][$first]) && (int) Store::browse($candidate)[0]['id'] === $first,
        'An earlier parser missed the years preserved in the title');
    $update = ['mode' => 'refine', 'rows' => [$first => $old['revision']], 'context' => $scope];
    mekedeCheck(mekedePost('bulk', $update)[0] === 'error', 'A title-based correction requires review');
    $update['fit_checked'] = '1';
    mekedeCheck(mekedePost('bulk', $update)[0] === 'success', 'Re-interpret a selected new player');
    $after = Store::one($first);
    mekedeCheck($after['years'] === $before['years'] && $after['source']['years'] === $before['years']
        && $after['last_seen'] === $before['last_seen'] && $after['source_hash'] === $before['source_hash']
        && !$after['wc_id'] && $after['state'] === 'new' && $fixtures->requests === $requests
        && mekedePost('bulk', $update)[0] === 'error', 'No new producer access, stale revisions or false recency');
    mekedeRefused(static fn() => \Azom\Mekede\Catalogue::refineFit(['work' => ['series_override' => true]] + $old), 'orörda');
    mekedeCheck($wpdb->query('ROLLBACK TO SAVEPOINT fit_hint') !== false, 'Restore title evidence');
    wp_cache_flush();
}

function mekedePricingTools(int $first, int $second, MekedeFixtures $fixtures): void
{
    $requests = $fixtures->requests;
    $ledger = Budget::usage();
    $wp = wp_get_current_user();
    $one = Store::one($first);
    $two = Store::one($second);
    $a = (int) $one['wc_id'];
    $b = (int) $two['wc_id'];
    $inspect = static fn(array $item) => Woo::inspect((int) $item['wc_id'], $item['external_id']);
    $firstWoo = $inspect($one);
    $secondWoo = $inspect($two);
    $tab = ['tab' => 'pricing'];
    $screen = mekedeScreen($tab, ['price_preview']);
    $form = mekedeForm($screen, 'price_preview');
    $needs = Workbench::signals([$second]);
    mekedeCheck(in_array('price', $needs[$second], true) && in_array('stock', $needs[$second], true)
        && in_array('cover', $needs[$second], true) && in_array('configuration', $needs[$second], true)
        && in_array($second, Workbench::pending('stock'), true), 'Show concrete pending tasks on an unpriced draft');
    mekedeCheck(Store::browse(Admin::filters(['q' => $firstWoo['sku']] + $tab), 24, 0, true) === 1
        && Store::browse(Admin::filters(['q' => (string) $b] + $tab), 24, 0, true) >= 1,
        'Use the actual SKU or linked ID to find drafts');
    $priceFilter = mekedeScreen(['tab' => 'drafts', 'need' => 'stock'], ['export']);
    mekedeCheck($priceFilter->query('//ul[@class="mk-needs"]')->length > 0, 'Draft needs links are visible');
    mekedeCheck(!isset($form['selected']) && $form['prices'][$second]['stock'] === '' && $form['prices'][$second]['price'] === ''
        && mekedeSubmit($form)[0] === 'error', 'No invented price, zero stock or default selection');
    $form['selected'] = [$first => $one['revision'], $second => $two['revision']];
    $form['prices'][$first]['price'] = '2799,90';
    $form['prices'][$first]['stock'] = '0';
    $form['prices'][$second]['price'] = '1900';
    $form['prices'][$second]['stock'] = '5';
    foreach ([['price', '1e3'], ['stock', '-1'], ['price', '0'], ['stock', ''], ['price', '1,000'], ['hash', 'changed']] as [$field, $bad]) {
        $invalid = $form;
        $invalid['prices'][$second][$field] = $bad;
        mekedeCheck(mekedeSubmit($invalid)[0] === 'error' && $inspect($two) === $secondWoo && $inspect($one) === $firstWoo,
            'Invalid input anywhere on a price sheet must stop the preview');
    }
    $preview = static function (array $form) use ($tab): array {
        mekedeCheck(mekedeSubmit($form)[0] === 'success', 'Prepare a signed, read-only price preview');
        $token = $GLOBALS['mekede_redirect']['plan'];
        $screen = mekedeScreen(['plan' => $token] + $tab, ['price_apply', 'price_cancel', 'price_revise']);
        $approve = mekedeForm($screen, 'price_apply');
        mekedeCheck($approve['snapshot'] === $token && !isset($approve['prices'], $approve['selected'])
            && str_contains($screen->evaluate('string(//*[@id="mk-main"])'), 'Slut i lager'),
            'Review amounts on the server and flag explicit zero quantity');
        return [$token, $screen, ['consent' => '1'] + $approve];
    };
    [$token, $screen, $approve] = $preview($form);
    wp_set_current_user(0);
    mekedeRefused(static fn() => Pricing::plan($token), 'Förhandsvisningen');
    wp_set_current_user($wp->ID);
    mekedeCheck(mekedeSubmit(mekedeForm($screen, 'price_cancel'))[0] === 'success'
        && mekedeSubmit($approve)[0] === 'error' && $inspect($one) === $firstWoo, 'Cancel invalidates a previous tab');
    [$token, $screen, $approve] = $preview($form);
    mekedeCheck(mekedeSubmit(mekedeForm($screen, 'price_revise'))[0] === 'success', 'Take rows back for editing');
    $edit = $GLOBALS['mekede_redirect']['revise'];
    mekedeRefused(static fn() => Pricing::plan($edit), 'Förhandsvisningen');
    $prefill = mekedeForm(mekedeScreen(['revise' => $edit] + $tab, ['price_preview']), 'price_preview');
    mekedeCheck($prefill['prices'][$first]['stock'] === '0' && $prefill['prices'][$first]['price'] === '2799,90'
        && mekedeSubmit($approve)[0] === 'error', 'The working copy can never execute as a reviewed price plan');
    [$token, $screen, $approve] = $preview($prefill);
    mekedeCheck(mekedeSubmit(mekedeForm($screen, 'price_apply'))[0] === 'error'
        && $inspect($one) === $firstWoo && $inspect($two) === $secondWoo, 'No write before explicit confirmation');
    $changed = wc_get_product($b);
    $changed->set_name('AZOM kontrol efter forhåndsvisning');
    $changed->save();
    $concurrent = $inspect($two);
    $res = mekedeSubmit(['prices' => [$first => ['price' => '99999999', 'stock' => '5000']]] + $approve);
    $after = $inspect($one);
    $receipt = Pricing::receipt();
    mekedeCheck($res[0] === 'warning' && array_keys($res[2]) === [$second] && $inspect($two) === $concurrent
        && $after['price'] === '2799.90' && $after['stock'] === 0 && $after['stock_status'] === 'outofstock'
        && $after['status'] === 'draft' && $after['visibility'] === 'hidden' && $after['description'] === $firstWoo['description']
        && $receipt['rows'][$first]['state'] === 'saved' && $receipt['rows'][$second]['state'] === 'skipped',
        'Apply only the reviewed server-side values and skip an externally edited row with a receipt');
    mekedeCheck(mekedeSubmit($approve)[0] === 'error' && $inspect($one) === $after, 'An applied review cannot be replayed');
    mekedeCheck(!in_array($first, Workbench::pending('stock'), true), 'Explicit stock zero counts as known');
    $special = wc_get_product($b);
    $special->set_date_on_sale_from(time() + DAY_IN_SECONDS);
    $special->set_sale_price('1800');
    $special->save();
    mekedeRefused(static fn() => Pricing::read($two), 'kampanj');
    $recheck = mekedeScreen($tab, ['price_preview']);
    mekedeCheck(!$recheck->query('//tr[@data-price-id="' . $two['external_id'] . '"]')->length,
        'A scheduled sale has no editable price fields');
    mekedeCheck($requests === $fixtures->requests && $ledger === Budget::usage() && !Settings::publishing()
        && get_post_status($a) === 'draft' && get_post_status($b) === 'draft', 'Commercial workflow is local, draft-only and free of model calls');
}
