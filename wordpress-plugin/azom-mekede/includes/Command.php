<?php
declare(strict_types=1);

namespace Azom\Mekede;

defined('WP_CLI') && WP_CLI || exit;

/** No command can publish, replace an existing product, save keys or enable paid work. */
final class Command
{
    /** Inventory the public catalogue without authorizing any model.
     *
     * [--new-only]
     * [--source=<url>]
     * [--daily]
     */
    public function scan(array $args, array $flags): void
    {
        $this->run(static function () use ($flags): array {
            $daily = isset($flags['daily']);
            if ($daily && (!current_user_can('manage_options') || isset($flags['source']))) {
                throw new \RuntimeException('Daglig inventering kräver --user och en fullständig katalog som mål.');
            }
            $run = Catalogue::start(!isset($flags['new-only']), (string) ($flags['source'] ?? ''));
            if ($daily) {
                update_option('azmk_settings', ['daily' => true] + Settings::get(), false);
                Worker::schedule();
                Store::event('daily', 'Daglig sökning efter nya modeller aktiverad.');
            }
            return ['run' => $run, 'daily' => Settings::get()['daily']];
        });
    }

    /** Process the queue within a bounded time slice.
     *
     * [--limit=<count>]
     * [--seconds=<seconds>]
     * [--discovery-only]
     */
    public function work(array $args, array $flags): void
    {
        $this->run(static fn() => ['processed' => Worker::work(
            max(1, min(20000, (int) ($flags['limit'] ?? 10))),
            max(1, min(21600, (int) ($flags['seconds'] ?? 30))),
            isset($flags['discovery-only'])
        ), 'scan' => Catalogue::progress(), 'queue' => Worker::summary()]);
    }

    /** Show queue counts, inventory and budget totals. */
    public function status(): void
    {
        $this->run(static fn() => [
            'version' => VERSION, 'catalogue' => Store::counts(), 'scan' => Catalogue::progress(),
            'queue' => Worker::summary(), 'paused' => Settings::paused(), 'ai' => Settings::get()['ai'],
            'daily' => Settings::get()['daily'], 'automatic' => Settings::get()['auto'],
            'draft_only' => !Settings::publishing(), 'usage' => Budget::usage(),
        ]);
    }

    /** Read a single catalogue record by supplier ID, without raw content.
     *
     * <external_id>
     */
    public function inspect(array $args): void
    {
        $this->run(static function () use ($args): array {
            global $wpdb;
            $id = (int) $wpdb->get_var($wpdb->prepare('SELECT id FROM ' . Store::table('items') . ' WHERE external_id=%s', $args[0]));
            $row = Store::one($id);
            return array_intersect_key($row, array_flip(['id', 'external_id', 'source_hash', 'title', 'state',
                'wc_id', 'kind', 'category', 'brand', 'model', 'years', 'series', 'revision'])) + [
                'gallery' => count($row['source']['gallery'] ?? []), 'spec_images' => count($row['source']['spec_images'] ?? []),
                'originals' => count($row['work']['photos'] ?? []), 'image_proposal' => !empty($row['work']['generated']),
            ];
        });
    }

    /** Queue one free, hidden Danish template draft by MEKEDE ID. Requires --user and edit rights.
     *
     * <external_id>
     */
    public function template(array $args): void
    {
        $this->run(static function () use ($args): array {
            global $wpdb;
            if (!current_user_can('manage_woocommerce') || !current_user_can('edit_products') || !current_user_can('upload_files')) {
                throw new \RuntimeException('Ange ett behörigt WordPress-konto med --user.');
            }
            $id = (int) $wpdb->get_var($wpdb->prepare('SELECT id FROM ' . Store::table('items') . ' WHERE external_id=%s', $args[0]));
            $row = Store::one($id);
            if ($row['kind'] !== 'player' || $row['wc_id'] || $row['state'] !== 'new') {
                throw new \RuntimeException('Välj en ny spelare utan WooCommerce-koppling.');
            }
            Studio::prepare($id, (int) $row['revision'], 'template');
            return ['queued' => $id];
        });
    }

    /** Queue a new editorial draft from bounded JSON on STDIN. No updates, model calls or publication. */
    public function brief(): void
    {
        $this->run(static function (): array {
            global $wpdb;
            if (!current_user_can('manage_options') || !current_user_can('manage_woocommerce')
                || !current_user_can('edit_products') || !current_user_can('upload_files') || Settings::paused()) {
                throw new \RuntimeException('Kontrollera status och administratörskonto.');
            }
            $json = stream_get_contents(STDIN, 6291457);
            $input = Store::unpack($json);
            $table = Store::table('items');
            $id = (int) $wpdb->get_var($wpdb->prepare("SELECT id FROM $table WHERE external_id=%s", $input['external_id'] ?? ''));
            $item = Store::one($id);
            $data = Editor::brief($item, $json);
            Studio::prepare($id, (int) $item['revision'], 'editorial', false, (int) ($input['original_index'] ?? 0), $data);
            return ['queued' => $id];
        });
    }

    private function run(callable $fn): void
    {
        try {
            \WP_CLI::line(Store::json($fn()));
        } catch (\Throwable $e) {
            \WP_CLI::error(Worker::message($e));
        }
    }
}
