<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use Throwable;

defined('ABSPATH') || exit;

final class Worker
{
    public const MAX_ATTEMPTS = 3;
    // Store::json emits compact JSON. Only manually grouped requests carry this field.
    private const GROUPED = "task IN ('photo','copy','image') AND LOCATE('\"batch\":\"',payload)>0";

    public static function interval(array $schedules): array
    {
        $schedules['azmk_minute'] = ['interval' => 60, 'display' => 'AZOM produktkö varje minut'];
        return $schedules;
    }

    public static function schedule(): void
    {
        if (!wp_next_scheduled(HOOK)) {
            wp_schedule_event(time() + 60, 'azmk_minute', HOOK);
        }
        if (!Settings::get()['daily']) {
            wp_clear_scheduled_hook(DAILY);
        } elseif (!wp_next_scheduled(DAILY)) {
            wp_schedule_event(current_datetime()->modify('tomorrow 03:15')->getTimestamp(), 'daily', DAILY);
        }
    }

    public static function daily(): void
    {
        if (!Settings::paused() && Settings::get()['daily'] && !Catalogue::progress()['open']) {
            try {
                Catalogue::start(false);
            } catch (Throwable $e) {
                Store::event('daily_failed', self::message($e));
            }
        }
        self::prune();
    }

    public static function prune(): void
    {
        global $wpdb;
        $jobs = Store::table('jobs');
        $events = Store::table('events');
        $scan = get_option('azmk_scan', []);
        $removed = $wpdb->query($wpdb->prepare(
            "DELETE FROM $jobs WHERE status IN ('done','error') AND finished>0 AND finished<%d AND run_id<>%s LIMIT 5000",
            time() - 21 * DAY_IN_SECONDS, $scan['id'] ?? 'none'
        ));
        $expired = $wpdb->query($wpdb->prepare("DELETE FROM $events WHERE created<%d LIMIT 5000", time() - 180 * DAY_IN_SECONDS));
        $more = $removed === false || $expired === false || $removed === 5000 || $expired === 5000;
        update_option('azmk_prune_at', time() + ($more ? 600 : DAY_IN_SECONDS), false);
    }

    public static function enqueue(string $task, int $item, array $data, string $run, string $identity, int $priority = 2): void
    {
        global $wpdb;
        $table = Store::table('jobs');
        $ok = $wpdb->query($wpdb->prepare(
            "INSERT INTO $table (job_key,run_id,task,item_id,payload,priority,status,due)
             VALUES (%s,%s,%s,%d,%s,%d,'waiting',%d) ON DUPLICATE KEY UPDATE job_key=job_key",
            hash('sha256', $run . '|' . $identity), $run, $task, $item, Store::json($data), $priority, time()
        ));
        if ($ok === false) {
            throw new RuntimeException('Jobbet kunde inte läggas i kön.');
        }
    }

    public static function cron(): void
    {
        if (Settings::paused()) {
            return;
        }
        try {
            self::work(20, 19);
            // Manual inventories also need retention when daily discovery is disabled.
            if ((int) get_option('azmk_prune_at', 0) <= time()) {
                self::prune();
            }
        } catch (Busy) {
            // Another worker owns the queue. It alone performs recovery.
        } catch (Throwable $e) {
            Store::event('worker_error', self::message($e));
        }
    }

    /** Serialize supplier requests and billing. Each task is checkpointed separately. */
    public static function work(int $limit = 1, int $seconds = 15, bool $discoveryOnly = false): int
    {
        return Store::lock('worker', static function () use ($limit, $seconds, $discoveryOnly): int {
            global $wpdb;
            $table = Store::table('jobs');
            $began = microtime(true);
            $count = 0;
            if (Settings::paused()) {
                return 0;
            }
            self::recover();
            while ($count < $limit && microtime(true) - $began < $seconds) {
                // A long WP-CLI process must observe another request's pause and budget changes.
                Settings::refresh();
                if (Settings::paused()) {
                    break;
                }
                $gate = $discoveryOnly ? "AND task IN ('index','product')" : '';
                if (!$discoveryOnly && get_option('azmk_ai_stop', '')) {
                    // Finish drafts and collect outstanding results. Do not spend a group
                    // attempt, fetch a new photo or block unrelated catalogue work.
                    $items = Store::table('items');
                    // A suspended result whose item has since been cancelled/changed
                    // still needs local settlement, even if Codex is unavailable.
                    $gate .= ' AND NOT (' . self::GROUPED . ')'
                        . " AND (LOCATE('\"connection_wait\":true',payload)=0 OR NOT EXISTS (
                            SELECT 1 FROM $items i WHERE i.id=$table.item_id AND i.state='queued'))";
                }
                if (!$discoveryOnly && $wpdb->get_var("SELECT id FROM $table WHERE status='waiting' AND priority=0 AND task='image_wait' LIMIT 1")) {
                    // The single-account service processes one turn at a time. Let other
                    // catalogue work continue without reserving a second AI attempt.
                    // A template or editorial copy has no model route. It can finish
                    // even when an outstanding receipt is waiting for reconnection.
                    $gate .= " AND (task NOT IN ('copy','image')
                        OR (task='copy' AND LOCATE('\"route\":\"\"',payload)>0))";
                }
                if ((float) get_option('azmk_next_request', 0) > microtime(true) + 4) {
                    $gate .= " AND task NOT IN ('index','product','photo','copy')";
                }
                $row = $wpdb->get_row($wpdb->prepare(
                    "SELECT * FROM $table WHERE status='waiting' AND due<=%d $gate ORDER BY priority,due,id LIMIT 1", time()
                ), ARRAY_A);
                if (!$row) {
                    if ($gate === '' && Studio::autofill()) {
                        continue;
                    }
                    break;
                }
                // A cancelled or superseded image can still be finishing on the server.
                // Leave the next job untouched until the account becomes available.
                $config = Settings::get();
                if ((($row['task'] === 'copy' && $config['text_auth'] === 'codex'
                    && !empty(json_decode($row['payload'], true, 8)['route']))
                    || ($row['task'] === 'image' && AI::usesCodexImage($config))) && Codex::busy()) {
                    $wpdb->update($table, ['due' => time() + 15], ['id' => $row['id'], 'status' => 'waiting']);
                    break;
                }
                $row['attempts'] = (int) $row['attempts'] + ($row['task'] === 'image_wait' ? 0 : 1);
                if (1 !== $wpdb->update($table, [
                    'status' => 'running', 'started' => time(), 'attempts' => $row['attempts'],
                ], ['id' => $row['id'], 'task' => $row['task'], 'status' => 'waiting'])) {
                    break;
                }
                self::execute($row);
                $count++;
                if ($count % 50 === 0 && function_exists('wp_cache_flush_runtime') && !wp_using_ext_object_cache()) {
                    wp_cache_flush_runtime();
                }
            }
            if ($count) {
                update_option('azmk_last_tick', time(), false);
            }
            return $count;
        });
    }

    private static function recover(): void
    {
        global $wpdb;
        $table = Store::table('jobs');
        // A job is abandoned only once the previous worker lock is gone. Never replay a model request.
        foreach ($wpdb->get_results("SELECT * FROM $table WHERE status='running' LIMIT 20", ARRAY_A) as $row) {
            $id = (int) $row['id'];
            $item = (int) $row['item_id'];
            if ($item && $wpdb->get_var($wpdb->prepare(
                "SELECT id FROM $table WHERE item_id=%d AND run_id=%s AND id>%d AND status='waiting' LIMIT 1",
                $item, $row['run_id'], $id
            ))) {
                // Studio saves the work before inserting its successor. A crash in the final
                // status update must not discard that checkpoint or replay its provider call.
                $wpdb->update($table, ['status' => 'done', 'finished' => time(), 'payload' => '{}'], ['id' => $id]);
                continue;
            }
            $paid = in_array($row['task'], ['copy', 'image', 'image_wait'], true);
            if (!$paid && (int) $row['attempts'] < self::MAX_ATTEMPTS) {
                $wpdb->update($table, ['status' => 'waiting', 'due' => time()], ['id' => $id]);
                continue;
            }
            $error = $paid ? 'AI-jobbet avbröts. Kontrollera kostnaden innan nytt försök.' : 'Jobbet avbröts flera gånger.';
            $update = ['status' => 'error', 'finished' => time(), 'error' => $error];
            if ($row['task'] === 'image_wait') {
                $update['payload'] = '{}';
            }
            $wpdb->update($table, $update, ['id' => $id]);
            if ($paid) {
                $uncertain = $wpdb->update(Store::table('ledger'), ['state' => 'uncertain'], ['job_id' => $id, 'state' => 'reserved']);
                if ($uncertain && !get_option('azmk_ai_stop', '')) {
                    update_option('azmk_ai_stop', $error, false);
                }
            }
            if ($item) {
                Studio::fail($row, $error);
            }
            Store::event('interrupted', $error, $item);
        }
        // A PHP exit between saving the item and inserting its first job leaves no
        // running row. One orphan would otherwise block every future automatic product.
        $items = Store::table('items');
        $orphans = $wpdb->get_col("SELECT i.id FROM $items i WHERE i.state='queued'
            AND NOT EXISTS (SELECT 1 FROM $table j WHERE j.item_id=i.id AND j.status IN ('waiting','running')) LIMIT 20");
        foreach ($orphans as $orphan) {
            $item = (int) $orphan;
            try {
                Store::lock('item:' . $item, static function () use ($wpdb, $table, $item): void {
                    $current = Store::one($item);
                    if ($current['state'] !== 'queued' || (string) $wpdb->get_var($wpdb->prepare(
                        "SELECT COUNT(*) FROM $table WHERE item_id=%d AND run_id=%s AND status IN ('waiting','running')",
                        $item, $current['work']['token'] ?? ''
                    )) !== '0') {
                        return;
                    }
                    $message = 'Körningen saknade köjobb. Granska underlaget innan du försöker igen.';
                    Studio::restore($current, $message);
                    Store::event('orphan', $message, $item);
                });
            } catch (Busy) {
                // A manual preparation still holds its item lock. Recheck on the next tick.
            }
        }
    }

    private static function execute(array $row): void
    {
        global $wpdb;
        $table = Store::table('jobs');
        $id = (int) $row['id'];
        $item = (int) $row['item_id'];
        $update = ['status' => 'done', 'finished' => time(), 'error' => ''];
        try {
            $row['payload'] = Store::unpack($row['payload']);
            if (in_array($row['task'], ['index', 'product'], true)) {
                Catalogue::fetch($row);
            } else {
                $ticket = Store::lock('item:' . $item, static fn() => Studio::execute($row), 2);
                if ($ticket !== null) {
                    $row['payload']['ticket'] = $ticket;
                    unset($row['payload']['poll_errors'], $row['payload']['connection_wait']);
                    $update = ['task' => 'image_wait', 'status' => 'waiting', 'priority' => 0,
                        'due' => time() + 15, 'payload' => Store::json($row['payload'])];
                }
            }
        } catch (BatchPaused) {
            // The stop flag changed after selection. The same queued step may resume
            // once the operator resets it, without consuming a retry or a reservation.
            $poll = $row['task'] === 'image_wait';
            $update = ['status' => 'waiting', 'attempts' => $poll ? $row['attempts'] : max(0, $row['attempts'] - 1),
                'started' => 0];
            if ($poll || !empty($row['payload']['auto'])) {
                // These jobs are outside the ordinary group selector. Retain the same
                // receipt when collecting an existing Codex image after reconnection.
                $row['payload']['connection_wait'] = true;
                $update['payload'] = Store::json($row['payload']);
            }
        } catch (Throwable $e) {
            $error = self::message($e);
            $canRetry = $e instanceof Busy || ($e instanceof FetchFailure && $e->retryAfter > 0);
            $attempt = $row['attempts'];
            if ($canRetry && $row['task'] === 'image_wait') {
                $attempt = (int) ($row['payload']['poll_errors'] ?? 0) + 1;
            }
            if ($canRetry && $attempt < self::MAX_ATTEMPTS) {
                $delay = $e instanceof FetchFailure ? $e->retryAfter : 10;
                $update = ['status' => 'waiting', 'due' => time() + $delay * $attempt, 'error' => $error];
                if ($row['task'] === 'image_wait') {
                    $row['payload']['poll_errors'] = $attempt;
                    $update['payload'] = Store::json($row['payload']);
                }
            } else {
                $update = ['status' => 'error', 'finished' => time(), 'error' => $error];
                if ($item) {
                    Studio::fail($row, $error);
                }
                Store::event('job_failed', $error, $item);
            }
        }
        if ($row['task'] === 'image_wait' && $update['status'] !== 'waiting') {
            // A cancellation or a changed account can end the wait without a usable result.
            // Keep the original attempt counted and never put the original photo back on the wire.
            $wpdb->update(Store::table('ledger'), ['state' => 'uncertain'], ['job_id' => $id, 'state' => 'reserved']);
            if (is_array($row['payload'])) {
                unset($row['payload']['ticket']);
                $update['payload'] = Store::json($row['payload']);
            }
        }
        if (1 !== $wpdb->update($table, $update, ['id' => $id, 'status' => 'running'])) {
            throw new RuntimeException('Kön kunde inte spara jobbets status. Kontrollera körningen innan du försöker igen.');
        }
    }

    /** Never persist arbitrary exception messages, provider responses, URLs or stack traces. */
    public static function message(Throwable $e): string
    {
        if ($e instanceof AIFailure) {
            return match ($e->getMessage()) {
                'auth' => 'OpenAI nekade åtkomst. Kontrollera din inloggning eller API-nyckel.',
                'config' => 'Kontrollera modellen, bildformatet och AI-inställningarna.',
                'rate_limit' => 'OpenAI har begränsat anropen. Kontrollera kvot och budget.',
                default => 'OpenAI svarade inte med ett användbart resultat. Kontrollera kostnadsjournalen.',
            };
        }
        if ($e instanceof RuntimeException && dirname($e->getFile()) === __DIR__) {
            return mb_substr(sanitize_text_field($e->getMessage()), 0, 400);
        }
        return 'Jobbet kunde inte slutföras. Kontrollera WordPress, WooCommerce och kön.';
    }

    public static function summary(): array
    {
        global $wpdb;
        $table = Store::table('jobs');
        $stats = ['waiting' => 0, 'running' => 0, 'error' => 0, 'done' => 0];
        foreach ($wpdb->get_results("SELECT status,COUNT(*) AS n FROM $table GROUP BY status", ARRAY_A) as $row) {
            $stats[$row['status']] = (int) $row['n'];
        }
        return $stats;
    }

    /** Waiting work only. Already requested images must be collected and paid copy saved. */
    private static function groupedJobs(): array
    {
        global $wpdb;
        $table = Store::table('jobs');
        $items = Store::table('items');
        return $wpdb->get_results("SELECT j.id,j.task,j.item_id,j.run_id,j.payload FROM $table j JOIN $items i ON i.id=j.item_id
            WHERE i.state='queued' AND j.status='waiting' AND " . self::GROUPED . ' ORDER BY j.id', ARRAY_A) ?: [];
    }

    public static function batches(): array
    {
        $groups = [];
        foreach (self::groupedJobs() as $row) {
            $batch = json_decode($row['payload'], true, 8)['batch'] ?? '';
            if (is_string($batch) && preg_match('/\A[a-f0-9]{20}\z/', $batch)) {
                $groups[$batch] = ($groups[$batch] ?? 0) + 1;
            }
        }
        return $groups;
    }

    public static function cancelBatch(string $batch): int
    {
        if (!preg_match('/\A[a-f0-9]{20}\z/', $batch) || !current_user_can('manage_woocommerce')) {
            throw new RuntimeException('Omgången kunde inte stoppas. Kontrollera din behörighet.');
        }
        // Never wait behind a running model call on another item. Claim only rows
        // that are still waiting in the same step as when the group was listed.
        $count = 0;
        foreach (self::groupedJobs() as $row) {
            if ((json_decode($row['payload'], true, 8)['batch'] ?? '') !== $batch) {
                continue;
            }
            $id = (int) $row['item_id'];
            try {
                $count += Store::lock('item:' . $id, static function () use ($id, $batch, $row): int {
                    global $wpdb;
                    $item = Store::one($id);
                    if ($item['state'] !== 'queued' || ($item['work']['batch'] ?? '') !== $batch
                        || ($item['work']['token'] ?? '') !== $row['run_id']
                        || ($item['wc_id'] && !current_user_can('edit_post', (int) $item['wc_id']))) {
                        return 0;
                    }
                    $keepText = $row['task'] === 'image' && !empty($item['work']['copy']);
                    $update = $keepText ? ['task' => 'draft', 'due' => time(), 'attempts' => 0]
                        : ['status' => 'done', 'finished' => time()];
                    if (1 !== $wpdb->update(Store::table('jobs'), $update, [
                        'id' => (int) $row['id'], 'run_id' => $row['run_id'], 'task' => $row['task'], 'status' => 'waiting',
                    ])) {
                        return 0;
                    }
                    if ($keepText) {
                        $work = $item['work'];
                        $work['errors']['image'] = 'Omgången avbröts före bildbeställningen. Texten har sparats.';
                        Store::save($item, ['work' => $work]);
                    } else {
                        Studio::restore($item, 'Omgången avbröts av användaren.');
                    }
                    Store::event('cancel', 'Återstående jobb i omgången stoppades.', $id);
                    return 1;
                });
            } catch (Busy) {
                // This product has already started or is being edited by another user.
            }
        }
        return $count;
    }

    public static function retry(int $id): void
    {
        global $wpdb;
        $changed = $wpdb->query($wpdb->prepare(
            'UPDATE ' . Store::table('jobs') . " SET status='waiting',attempts=0,due=%d,finished=0,error=''
                WHERE id=%d AND status='error' AND task IN ('index','product')", time(), $id
        ));
        if (1 !== $changed) {
            throw new RuntimeException('Bara misslyckade källhämtningar kan köras om här.');
        }
        Store::event('retry', 'Hämtning ' . $id . ' köad igen.');
    }
}
