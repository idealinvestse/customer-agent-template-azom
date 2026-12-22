<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

class BudgetStop extends RuntimeException {}
final class ConnectionStop extends BudgetStop {}
final class BatchPaused extends RuntimeException {}

/** Integer millionths of a US dollar. An uncertain charge keeps its entire reservation. */
final class Budget
{
    public static function usage(int $itemId = 0): array
    {
        global $wpdb;
        $table = Store::table('ledger');
        $midnight = current_datetime()->setTime(0, 0);
        $today = $midnight->getTimestamp();
        $month = $midnight->modify('first day of this month')->getTimestamp();
        $row = $wpdb->get_row($wpdb->prepare(
            "SELECT COALESCE(SUM(charged),0) AS spent,
                COALESCE(SUM(IF(state IN ('reserved','uncertain'),charged,0)),0) AS held,
                COUNT(DISTINCT IF(created>=%d AND state<>'rejected',item_id,NULL)) AS today,
                COALESCE(SUM(task IN ('chatgpt','codex')),0) AS chat_calls,
                COALESCE(SUM(task='codex_image' AND created>=%d),0) AS codex_images_today,
                COALESCE(SUM(task='codex_image'),0) AS codex_images,
                COALESCE(MAX(created>=%d AND item_id=%d AND state<>'rejected'),0) AS started,
                COALESCE(SUM(state='complete'),0) AS completed
             FROM $table WHERE created>=%d", $today, $today, $today, $itemId, $month
        ), ARRAY_A);
        if (!$row) {
            throw new BudgetStop('Kostnadsjournalen går inte att läsa. AI-jobb har stoppats.');
        }
        return array_map('intval', $row);
    }

    public static function available(#[\SensitiveParameter] array $config, int $itemId, int $amount, bool $withCopy = true,
        bool $withImage = true): void
    {
        $usage = self::usage($itemId);
        if ($withCopy && in_array($config['text_auth'], AI::PLAN_ROUTES, true) && $usage['chat_calls'] >= $config['chat_limit']) {
            throw new BudgetStop('Månadens gemensamma gräns för ChatGPT-anrop och textjobb med Codex har nåtts.');
        }
        // Check before starting a combined draft as well as before reserving an individual image.
        // An unsuccessful or interrupted attempt still consumes one image slot.
        if ($withImage && AI::usesCodexImage($config)) {
            if ($usage['codex_images'] >= $config['codex_image_limit']) {
                throw new BudgetStop('Månadens gräns för bildjobb med Codex har nåtts.');
            }
            if ($usage['codex_images_today'] >= $config['codex_image_day']) {
                throw new BudgetStop('Dagens gräns för bildjobb med Codex har nåtts.');
            }
        }
        if ($amount > 0 && (!$config['limit'] || $usage['spent'] + $amount > $config['limit'])) {
            throw new BudgetStop('Månadsbudgeten räcker inte för nästa reservation.');
        }
        if (!$config['per_day'] || (!$usage['started'] && $usage['today'] >= $config['per_day'])) {
            throw new BudgetStop('Dagens gräns för nya AI-produkter är nådd.');
        }
    }

    /** A preflight outage is reversible. Keep queued work and avoid one failed check per product. */
    public static function pauseConnection(ConnectionStop $error, int $itemId): void
    {
        if (!get_option('azmk_ai_stop', '')) {
            $message = 'AI-anslutningen behöver kontrolleras. ' . Worker::message($error);
            update_option('azmk_ai_stop', $message, false);
            Store::event('connection_stop', $message, $itemId);
        }
    }

    /** Keep the latest automatic scope and durable cost reservation under the same lock. */
    public static function call(array $job, string $task, callable $invoke): array
    {
        global $wpdb;
        $table = Store::table('ledger');
        $itemId = (int) $job['item_id'];
        [$id, $config, $reserve] = Store::lock('budget', static function () use ($wpdb, $table, $itemId, $task, $job): array {
            Settings::refresh();
            $collect = ($job['task'] ?? '') === 'image_wait';
            $auto = !empty($job['payload']['auto']);
            $batch = !empty($job['payload']['batch']);
            if ($batch && !$collect && get_option('azmk_ai_stop', '')) {
                throw new BatchPaused();
            }
            if ($auto && !$collect) {
                // Studio holds the item lock. An operator can have narrowed the scope
                // while optional supplier evidence was downloaded for this very step.
                $current = Store::one($itemId);
                $settings = Settings::get();
                if (!$settings['auto'] || get_option('azmk_ai_stop', '') || $current['state'] !== 'queued'
                    || ($current['work']['token'] ?? '') !== ($job['run_id'] ?? '')
                    || !Settings::autofillAllowed($current, $settings)) {
                    throw new BudgetStop('Automatiken är avstängd eller urvalet har ändrats. Granska produkten och starta vid behov manuellt.');
                }
            }
            $existingImage = $collect && $task === 'image' && is_string($job['payload']['image_account'] ?? null);
            try {
                $config = $existingImage ? Settings::collectImage($job['payload']['image_account']) : Settings::credentials();
            } catch (ConnectionStop $error) {
                if (!$batch && !$auto && !$existingImage) {
                    throw $error;
                }
                self::pauseConnection($error, $itemId);
                throw new BatchPaused();
            }
            $route = $job['payload']['route'] ?? null;
            if (!$existingImage && (!is_string($route) || !hash_equals($route, Settings::routeId($config)))) {
                throw new BudgetStop('Modell eller inloggning ändrades efter köläggning. Granska inställningarna och starta om produkten.');
            }
            if ($task === 'copy') {
                unset($config['image_key']);
            } else {
                unset($config['text_key']);
            }
            if ($task === 'image' && !$config['generate']) {
                throw new BudgetStop('Den här typen av AI-jobb är avstängd.');
            }
            $entry = match (true) {
                $task === 'copy' && in_array($config['text_auth'], AI::PLAN_ROUTES, true) => $config['text_auth'],
                $task === 'image' && AI::usesCodexImage($config) => 'codex_image',
                default => $task,
            };
            // A result check consumes no additional slot. Require the exact outstanding
            // reservation and image account even when today's cap has since been reached.
            if ($collect) {
                $id = $wpdb->get_var($wpdb->prepare(
                    "SELECT id FROM $table WHERE job_id=%d AND item_id=%d AND task='codex_image'
                     AND state='reserved' AND model=%s AND charged=0 AND reserved=0",
                    (int) $job['id'], $itemId, AI::CODEX_IMAGE_MODEL
                ));
                if (!$id || $entry !== 'codex_image' || !is_string($job['payload']['ticket'] ?? null)
                    || !preg_match('/\A[0-9a-f]{32}\z/', $job['payload']['ticket'])) {
                    throw new BudgetStop('Det går inte att verifiera bildjobbet. Ingen ny bild har beställts.');
                }
                return [(int) $id, $config, 0];
            }
            $reserve = $entry === $task ? AI::estimate($task, $config) : 0;
            // A whole batch can pass the initial check against the same balance. Recheck both
            // steps here, but reserve only this request so an unused cover is never charged.
            $withImage = $task === 'image' || ($job['payload']['with_image'] ?? $config['generate']);
            $required = $reserve + ($task === 'copy' && $withImage ? self::imageQuote($config) : 0);
            self::available($config, $itemId, $required, $task === 'copy', $withImage);
            if ($entry === 'chatgpt') {
                $config['chat_token'] = Connection::access($config['chat_profile'], $config['chat_model']);
            }
            if (1 !== $wpdb->insert($table, [
                'item_id' => $itemId, 'job_id' => (int) $job['id'], 'task' => $entry,
                'model' => match ($entry) {
                    'codex' => $config['codex_model'],
                    'codex_image' => AI::CODEX_IMAGE_MODEL,
                    'chatgpt' => $config['chat_model'],
                    'copy' => $config['text_model'],
                    'image' => $config['image_model'],
                },
                'state' => 'reserved', 'reserved' => $reserve, 'charged' => $reserve, 'created' => time(),
            ])) {
                throw new BudgetStop('Kostnaden kunde inte reserveras. Kontrollera journalen innan du försöker igen.');
            }
            return [(int) $wpdb->insert_id, $config, $reserve];
        }, 2);
        try {
            $response = $invoke($config);
            if ($task === 'image' && AI::usesCodexImage($config) && isset($response['pending'])) {
                return $response;
            }
        } catch (\Throwable $e) {
            $failure = $e instanceof AIFailure ? $e : new AIFailure('unavailable');
            $wpdb->update($table, [
                'state' => $failure->billable ? 'uncertain' : 'rejected',
                'charged' => $failure->billable ? $reserve : 0,
            ], ['id' => $id]);
            throw $failure;
        }
        $cost = max(0, (int) ($response['cost_micros'] ?? $reserve));
        if ($cost > $reserve || 1 !== $wpdb->update($table, ['state' => 'complete', 'charged' => $cost], ['id' => $id])) {
            $wpdb->update($table, ['state' => 'uncertain', 'charged' => max($cost, $reserve)], ['id' => $id]);
            update_option('azmk_paused', true, false);
            Store::event('cost_guard', 'Kön pausades. Avvikelse mot reserverad kostnad eller fel i journalen.', $itemId);
        }
        return $response;
    }

    public static function quote(array $config): int
    {
        $copy = in_array($config['text_auth'] ?? 'api', AI::PLAN_ROUTES, true) ? 0 : AI::estimate('copy', $config);
        return $copy + self::imageQuote($config);
    }

    public static function imageQuote(array $config): int
    {
        return $config['generate'] && !AI::usesCodexImage($config) ? AI::estimate('image', $config) : 0;
    }
}
