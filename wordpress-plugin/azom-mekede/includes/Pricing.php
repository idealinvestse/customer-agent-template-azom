<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

/** A price sheet is a short-lived personal review, never a queue job or a publishing route. */
final class Pricing
{
    private static function key(string $token): string
    {
        if (!preg_match('/\A[a-f0-9]{32}\z/', $token) || !get_current_user_id()) {
            throw new RuntimeException('Förhandsvisningen saknas. Kontrollera raderna på nytt.');
        }
        return 'azmk_prices_' . get_current_user_id() . '_' . $token;
    }

    private static function check(array $item): void
    {
        if (!current_user_can('manage_woocommerce') || !current_user_can('edit_products')
            || !$item['wc_id'] || !current_user_can('edit_post', (int) $item['wc_id'])
            || !in_array($item['state'], ['draft', 'review'], true) || !empty($item['work']['proposed'])) {
            throw new RuntimeException('Kontrollera din behörighet och slutför pågående arbete eller öppna förslag först.');
        }
    }

    public static function read(array $item): array
    {
        self::check($item);
        $woo = Woo::inspect((int) $item['wc_id'], $item['external_id']);
        if ($woo['discounts_or_backorders']) {
            throw new RuntimeException('Kontrollera restorder, kampanjdatum och kampanjpris i WooCommerce först.');
        }
        if ($woo['status'] !== 'draft' || $woo['currency'] !== 'DKK' || get_option('woocommerce_manage_stock', 'yes') !== 'yes'
            || $woo['source_hash'] !== $item['source_hash']) {
            throw new RuntimeException('Kontrollera utkastet, underlaget och butikens inställningar för DKK och lager.');
        }
        return $woo;
    }

    public static function preview(array $input): array
    {
        $selected = $input['selected'] ?? [];
        if (!is_array($selected) || !$selected || count($selected) > 24) {
            throw new RuntimeException('Markera mellan en och 24 rader som du vill förhandsgranska.');
        }
        $rows = [];
        foreach ($selected as $id => $revision) {
            $row = $input['prices'][$id] ?? null;
            if (!is_int($id) || $id < 1 || !is_string($revision) || !ctype_digit($revision)
                || !is_array($row) || !is_string($row['price'] ?? null) || !is_string($row['stock'] ?? null)
                || !is_string($row['hash'] ?? null)) {
                throw new RuntimeException('En markerad rad är ofullständig. Ladda om och kontrollera tabellen.');
            }
            $item = Store::one($id, (int) $revision);
            $woo = self::read($item);
            if (!hash_equals($woo['hash'], $row['hash'])) {
                throw new RuntimeException('MEKEDE #' . $item['external_id'] . ' har ändrats. Ladda om sidan och jämför värdena.');
            }
            try {
                $values = Woo::parseCommercial($row['price'], $row['stock']);
            } catch (RuntimeException $e) {
                throw new RuntimeException('MEKEDE #' . $item['external_id'] . ' · ' . Worker::message($e));
            }
            $rows[$id] = [
                'revision' => (int) $revision, 'wc' => (int) $item['wc_id'], 'external' => $item['external_id'],
                'hash' => $woo['hash'], 'title' => $woo['title'], 'configuration' => $woo['configuration'],
                'before_price' => $woo['price'], 'before_stock' => $woo['stock'],
            ] + $values;
        }
        $token = bin2hex(random_bytes(16));
        $plan = ['rows' => $rows, 'until' => time() + 900];
        if (!set_transient(self::key($token), $plan, 900)) {
            throw new RuntimeException('Förhandsvisningen kunde inte sparas. Inga utkast har ändrats.');
        }
        return ['token' => $token, 'count' => count($rows)];
    }

    public static function plan(string $token, bool $editOnly = false): array
    {
        $plan = get_transient(self::key($token) . ($editOnly ? '_edit' : ''));
        if (!is_array($plan) || empty($plan['rows']) || ($plan['until'] ?? 0) <= time()) {
            throw new RuntimeException('Förhandsvisningen har använts eller gått ut. Förhandsgranska aktuella rader igen.');
        }
        foreach ($plan['rows'] as $row) {
            if (!current_user_can('edit_post', $row['wc'])) {
                throw new RuntimeException('Du saknar nu behörighet för ett av utkasten. Gör ett nytt urval.');
            }
        }
        return $plan;
    }

    public static function withdraw(string $token, bool $revise): string
    {
        return Store::lock('plan:' . $token, static function () use ($token, $revise): string {
            $plan = self::plan($token);
            if (!delete_transient(self::key($token))) {
                throw new RuntimeException('Det gick inte att återkalla förhandsvisningen. Kontrollera planen på nytt.');
            }
            if (!$revise) {
                return '';
            }
            // Separate namespace: even a valid nonce for the old plan cannot execute this working copy.
            $copy = bin2hex(random_bytes(16));
            $plan['until'] = time() + 900;
            if (!set_transient(self::key($copy) . '_edit', $plan, 900)) {
                throw new RuntimeException('Granskningen avbröts. Dina värden kunde inte återföras till tabellen.');
            }
            return $copy;
        });
    }

    /** A terminated request can leave exactly one row in the 'check' state. Never replay it. */
    public static function receipt(): array
    {
        $user = get_current_user_id();
        $token = get_transient('azmk_receipt_' . $user);
        if (!is_string($token) || !preg_match('/\A[a-f0-9]{32}\z/', $token)) {
            return [];
        }
        $receipt = get_transient(self::key($token) . '_receipt');
        if (!is_array($receipt) || empty($receipt['rows'])) {
            return [];
        }
        foreach ($receipt['rows'] as $id => $row) {
            if (!current_user_can('edit_post', $row['wc'])) {
                unset($receipt['rows'][$id]);
            }
        }
        return $receipt['rows'] ? $receipt : [];
    }

    private static function checkpoint(string $token, array $receipt): void
    {
        $key = self::key($token) . '_receipt';
        if (!set_transient($key, $receipt, 6 * HOUR_IN_SECONDS) && get_transient($key) !== $receipt) {
            throw new RuntimeException('Kunde inte spara kvittot. Kontrollera de markerade utkasten innan du fortsätter.');
        }
    }

    /** Consume before writing. Retrying an interrupted submission must never replay successful rows. */
    public static function apply(string $token): array
    {
        return Store::lock('plan:' . $token, static function () use ($token): array {
            $plan = self::plan($token);
            if (!delete_transient(self::key($token))) {
                throw new RuntimeException('Det gick inte att låsa förhandsvisningen. Kontrollera tabellen igen.');
            }
            $receipt = ['at' => time(), 'rows' => []];
            foreach ($plan['rows'] as $id => $row) {
                $receipt['rows'][$id] = ['state' => 'pending'] + array_intersect_key($row,
                    array_flip(['wc', 'external', 'before_price', 'before_stock', 'price', 'stock']));
            }
            self::checkpoint($token, $receipt);
            if (!set_transient('azmk_receipt_' . get_current_user_id(), $token, 6 * HOUR_IN_SECONDS)) {
                throw new RuntimeException('Kunde inte spara kvittot. Inga priser har ändrats.');
            }
            $errors = [];
            $success = 0;
            foreach ($plan['rows'] as $id => $row) {
                $receipt['rows'][$id]['state'] = 'check';
                self::checkpoint($token, $receipt);
                try {
                    Store::lock('item:' . $id, static function () use ($id, $row): void {
                        $item = Store::one($id, $row['revision']);
                        self::check($item);
                        if ($item['external_id'] !== $row['external'] || (int) $item['wc_id'] !== $row['wc']) {
                            throw new RuntimeException('Kopplingen har ändrats. Kontrollera utkastet.');
                        }
                        Woo::commercial($row['wc'], $row['external'], $row['hash'], $row['price'], (string) $row['stock']);
                        Store::event('commercial', 'Pris och saldo bekräftade i pristabellen. ' . $row['price']
                            . ' DKK, ' . $row['stock'] . ' st.', $id);
                    });
                    $success++;
                    $receipt['rows'][$id]['state'] = 'saved';
                } catch (Throwable $e) {
                    $errors[$id] = ['external' => $row['external'], 'reason' => Worker::message($e)];
                    $receipt['rows'][$id]['state'] = 'skipped';
                }
                self::checkpoint($token, $receipt);
            }
            return ['success' => $success, 'count' => count($plan['rows']), 'errors' => $errors];
        });
    }
}
